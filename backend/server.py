"""Credit Spend Reporting backend.

Serves period data (week, month, year) computed by credit_usage_report so the app page draws the
same numbers as the standalone report, with native components.

GET /health                          unsigned liveness probe
GET /api/data?range=week|month|year&start=<id>&sessions_offset=N&sessions_limit=N
    week start YYYY-MM-DD (a Monday) | month YYYY-MM | year YYYY; default: the current period.
    400 when malformed or outside [earliest, latest] (earliest = the period holding the first ledger
    day, latest = the current one). ETag + Last-Modified; honors If-None-Match / If-Modified-Since
    (304). Order of checks: 401, 400, 304, 200.

GET /api/data also takes nodes=local,<peer id>,... (default: local only). Selected peers' data is fetched
    from their GET /api/instance and summed into the local data (see nodes.py); one that fails is
    reported in `nodes` and left out.
GET /api/instance?range=&start=      this instance's full-fidelity aggregate for one period, as one JSON blob
                                     (accepts the gateway signature OR `Authorization: Bearer <share token>`)
GET /api/nodes                       local node, saved peers (no tokens)
POST /api/peers {name,url,token}     add a peer;  DELETE /api/peers/<id> removes it
GET /api/share                       opens the Share panel: starts the Tailscale share listener (see share.py)
                                     and returns its URL, this backend's port and the share token
GET /api/share/status                the panel's heartbeat (keeps an ephemeral listener alive)
POST /api/share/close                the panel closed: stop the listener unless a peer connected
POST /api/share/stop                 stop sharing: turn persistence off and stop the listener

Closed periods are cached on disk as full-fidelity aggregates (see "Cache"); the current period is
always recomputed. Every route but /health requires the gateway's X-KiroCrew-Proxy signature.
"""
import datetime
import email.utils
import glob
import json
import re
import hashlib
import hmac
import os
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import nodes
import share

PORT = int(os.environ.get("PORT", 9100))
APP_NAME = os.environ.get("KIROCREW_APP_NAME", "credit-usage-app")
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# credit_usage_report.py is vendored next to this file; CREDIT_USAGE_REPORT_DIR optionally overrides.
REPORT_DIR = os.environ.get("CREDIT_USAGE_REPORT_DIR") or os.path.dirname(os.path.abspath(__file__))
LOCK = threading.Lock()  # credit_usage_report keeps module-level state


def _load_report():
    if REPORT_DIR not in sys.path:
        sys.path.insert(0, REPORT_DIR)
    import credit_usage_report
    return credit_usage_report


# --- Periods ----------------------------------------------------------------------------------
# GET /api/data?range=week|month|year&start=<id>&sessions_offset=N&sessions_limit=N
#   week  start = the Monday (YYYY-MM-DD, Mon-Sun, local dates)
#   month start = YYYY-MM (or YYYY-MM-01)        year start = YYYY (calendar year)
# Bounds come from the ledger itself: earliest = the period holding the first day file, latest = the
# current period (today in the host's local zone, resolved on every request). Anything outside, or malformed, is a 400.
DEFAULT_LIMIT = 100
MAX_LIMIT = 500


def parse_request(cur, q):
    """-> (level, start_date, offset, limit); ValueError (a 400) when anything is malformed or out of bounds."""
    one = lambda k: (q.get(k) or [None])[0]
    level = one("range") or "month"
    start = cur.parse_period(level, one("start"), cur.today_local())
    nums = []
    for key, default, lo, hi in (("sessions_offset", 0, 0, 10 ** 9), ("sessions_limit", DEFAULT_LIMIT, 1, MAX_LIMIT)):
        raw = one(key)
        if raw is None:
            nums.append(default)
            continue
        if not re.fullmatch(r"\d{1,9}", raw) or not lo <= int(raw) <= hi:
            raise ValueError(f"{key} must be an integer between {lo} and {hi}")
        nums.append(int(raw))
    return level, start, nums[0], nums[1]


def parse_nodes(q):
    """-> sorted peer ids from nodes=local,p-1234abcd,... ('local' is always included); ValueError on an unknown id."""
    raw = (q.get("nodes") or [""])[0]
    ids = [t for t in (x.strip() for x in raw.split(",")) if t and t != nodes.LOCAL_ID]
    known = {p["id"] for p in STORE.list()}
    bad = [i for i in ids if i not in known]
    if bad:
        raise ValueError("unknown instance: " + ", ".join(bad[:3]))
    return sorted(set(ids))


# --- Cache ------------------------------------------------------------------------------------
# Crew gives an app its own data dir, ~/.kiro/crew/apps/<name>/data/ (manager.app_data_dir). It
# is not exported to Python backends under a documented env var, so resolve it the way the
# built-in design-tweak backend does: KIROCREW_APP_DATA_DIR / KIROCREW_APP_DATA if set, else
# <KIROCREW_HOME or ~/.kiro/crew>/apps/<name>/data.
def _data_dir():
    env = os.environ.get("KIROCREW_APP_DATA_DIR") or os.environ.get("KIROCREW_APP_DATA")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    home = os.environ.get("KIROCREW_HOME")
    base = os.path.expanduser(home) if home else os.path.expanduser("~/.kiro/crew")
    return os.path.join(base, "apps", APP_NAME, "data")


CACHE_DIR = os.path.join(_data_dir(), "cache")
STORE = nodes.PeerStore(_data_dir())
CACHE_VERSION = 2  # bump when the cached aggregate's shape changes
# What a cache entry holds: cur.collect()'s FULL-FIDELITY aggregate (raw agent names, every
# model/surface/user, every session row with per-day, and for weeks per-hour, credits). Nothing
# data-losing happens before the write: the top-N agent fold, colour slots, pie buckets, the
# year's session cut and pagination are all applied at read time.
_VIEWS = {}      # small in-process memo of finished closed-period payloads (before pagination)
_VIEWS_MAX = 12


def _wire_caches(cur):
    """Point the report module's own caches (subagent parents, per-file agent totals) at our data dir."""
    cur.SUBMAP_CACHE = os.path.join(CACHE_DIR, "subagent-parents.json")
    cur.AGENT_TOTALS_CACHE = os.path.join(CACHE_DIR, "agent-totals.json")


def _cache_path(level, pid):
    return os.path.join(CACHE_DIR, f"{level}-{pid}.json")


def _num_map(m):
    return isinstance(m, dict) and all(isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
                                       for k, v in m.items())


def _valid_agg(a):
    """True when `a` has the shape collect() returns. Anything else in a cache file is a miss.
    shortcut: checks shape and number types, not that the numbers add up (see the fingerprint note)."""
    try:
        if not isinstance(a, dict) or not all(isinstance(a.get(k), str) for k in ("start", "end")):
            return False
        for store in (a["day"], a["hour"]):
            if not isinstance(store, dict) or not all(
                    isinstance(d, dict) and all(_num_map(d.get(dim)) for dim in ("agent", "surface", "model", "user"))
                    for d in store.values()):
                return False
        if not all(isinstance(a.get(k), dict) for k in ("user_labels", "user_rows", "sessions", "links")):
            return False
        if not all(isinstance(r, list) for r in a["user_rows"].values()):
            return False
        if not all(isinstance(v, list) and len(v) == 2 for v in a["links"].values()):
            return False
        return all(isinstance(s, dict) and isinstance(s.get("total"), (int, float)) and isinstance(s.get("label"), str)
                   and _num_map(s.get("agents")) and _num_map(s.get("days")) and _num_map(s.get("hours"))
                   and isinstance(s.get("start_ts"), str) for s in a["sessions"].values())
    except (KeyError, TypeError, AttributeError):
        return False


def _cache_read(level, pid, fp):
    try:
        with open(_cache_path(level, pid), encoding="utf-8") as fh:
            entry = json.load(fh)
        if isinstance(entry, dict) and entry.get("fp") == fp and _valid_agg(entry.get("data")):
            return entry["data"]
    except Exception:  # noqa: BLE001 - missing, unreadable, corrupt or odd-shaped: recompute
        pass
    return None


def _cache_write(level, pid, fp, data):
    tmp = None
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, prefix=".tmp-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"fp": fp, "computed_at": time.time(), "data": data}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _cache_path(level, pid))  # atomic
        tmp = None
    except OSError:
        pass  # cache is best effort
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


class Ctx:
    """Everything a request reads once: today, the ledger listing, one stat pass over the session,
    workflow and subagent files, and the subagent parent map (incremental, see the report module)."""

    def __init__(self, cur):
        self.cur = cur
        self.zone = cur.local_zone()          # the host's zone, resolved once per request
        self.tz = cur.zone_name(self.zone)
        self.today = cur.today_local(self.zone)
        self.days = cur.ledger_days()
        self.parents = cur.build_subagent_parent_map()
        self.sub_ids = dict(cur.SUBMAP_LEDGER_SUBS)
        self.sess = self._mtimes([os.path.join(cur.SESSIONS_DIR, "dashboard_*.jsonl"),
                                  os.path.join(cur.SESSIONS_DIR, "slack_*.jsonl")])
        self.wf = self._mtimes([os.path.join(cur.WF_RUNS_DIR, "wf_*.json")])
        self.sub = self._mtimes([os.path.join(cur.SUBAGENTS_DIR, "*", "*.json")])
        try:
            st = os.stat(cur.__file__)
            self.code = (st.st_mtime_ns, st.st_size)
        except OSError:
            self.code = (0, 0)

    @staticmethod
    def _mtimes(patterns):
        out = []
        for pat in patterns:
            for path in glob.glob(pat):
                try:
                    out.append(os.stat(path).st_mtime)
                except OSError:
                    continue
        return out


def _count_before(mtimes, end_ts):
    old = [m for m in mtimes if m < end_ts]
    return len(old), max(old, default=0.0)


def fingerprint(ctx, level, start):
    """(key, newest_mtime) for a closed week or month. Changes when any input the report reads changes.

    Ledger: every file of the period (name, mtime, size). Session headers and transcripts, workflow
    runs, subagent state: files last modified before the period ended (a later write moves a file's
    mtime past the end, so it leaves the set and the count drops). Subagent parents: the resolved
    parent (or none) of every subagent id that has spend in the period, so a parent found later
    invalidates exactly the periods it affects. The report script's size/mtime is included.
    The zone name is part of it: a host zone change re-buckets every closed period.
    The agent set is NOT part of it: entries are agent-independent, the set is applied on read.
    shortcut: a session file CREATED after the period ended is ignored (it cannot change a closed
    period's ledger rows).
    """
    cur = ctx.cur
    end = cur.period_end(level, start)
    end_ts = datetime.datetime(end.year, end.month, end.day, tzinfo=ctx.zone).timestamp()
    parts, newest, subs = [], 0.0, {}
    # Day files are named by the zone they were written in, so a period can hold records of the file
    # before its start and of its end day (see collect()).
    lo_file = (start - datetime.timedelta(days=1)).isoformat()
    for ds in ctx.days:
        if not lo_file <= ds <= end.isoformat():
            continue
        name = ds + ".jsonl"
        try:
            st = os.stat(os.path.join(cur.LEDGER_DIR, name))
        except OSError:
            continue
        parts.append((name, st.st_mtime_ns, st.st_size))
        newest = max(newest, st.st_mtime)
        for sid in ctx.sub_ids.get(name, ()):
            subs[sid] = ctx.parents.get(sid)
    sess, wf, sub = (_count_before(m, end_ts) for m in (ctx.sess, ctx.wf, ctx.sub))
    newest = max(newest, sess[1], wf[1], sub[1])
    key = json.dumps([CACHE_VERSION, level, start.isoformat(), ctx.tz, parts, sess, wf, sub, sorted(subs.items()), ctx.code],
                     sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest(), newest


def is_closed(ctx, level, start):
    return ctx.cur.period_end(level, start) <= ctx.today


def _months(year):
    return [datetime.date(year, m, 1) for m in range(1, 13)]


def period_fp(ctx, level, start):
    """(fp, newest) of a CLOSED period without computing anything. A year is its twelve months."""
    if level != "year":
        return fingerprint(ctx, level, start)
    fps, newest = [], 0.0
    for ms in _months(start.year):
        fp, n = fingerprint(ctx, "month", ms)
        fps.append(fp)
        newest = max(newest, n)
    return hashlib.sha256(json.dumps([CACHE_VERSION, "year", start.year, ctx.tz, fps]).encode()).hexdigest(), newest


def _fresh(ctx, start, end, hourly):
    ctx.cur._HEADERS = None  # re-read session headers
    return ctx.cur.collect(start, end, hourly, ctx.zone)


def _closed_agg(ctx, level, start):
    cur = ctx.cur
    fp, _ = fingerprint(ctx, level, start)
    pid = cur.period_id(level, start)
    agg = _cache_read(level, pid, fp)
    if agg is None:
        agg = _fresh(ctx, start, cur.period_end(level, start), level == "week")
        if agg["day"]:  # an empty period (before the ledger starts) is free to rebuild
            _cache_write(level, pid, fp, agg)
    return agg


def get_agg(ctx, level, start):
    """Full-fidelity aggregate of a period. Closed week/month: from the disk cache when valid. The open
    period is always computed now. A year is merged from its months (closed ones from the cache, the
    current one fresh), which is exactly equal to a one-pass computation of the year."""
    cur = ctx.cur
    if level != "year":
        if is_closed(ctx, level, start):
            return _closed_agg(ctx, level, start)
        return _fresh(ctx, start, cur.period_end(level, start), level == "week")
    parts = []
    for ms in _months(start.year):
        if ms > ctx.today:
            break
        if is_closed(ctx, "month", ms):
            parts.append(_closed_agg(ctx, "month", ms))
        else:
            parts.append(_fresh(ctx, ms, cur.period_end("month", ms), False))
    agg = cur.merge_aggs(parts)
    agg["start"], agg["end"] = start.isoformat(), cur.period_end("year", start).isoformat()
    return agg


def _agent_set(cur):
    return cur.discover_top_agents(cur.DEFAULT_TOP_N) or ["kirocrew"]


def base_of(ctx, agg, level, start, agents):
    """Chart data of one aggregate with `agents` broken out (call with LOCK held: the agent set is module state)."""
    cur = ctx.cur
    cur.set_agent_set(agents)
    base = cur.data_json(cur.view_data(agg, level, ctx.today))
    end = cur.period_end(level, start)
    base.update({"range": level, "start": start.isoformat(), "end": end.isoformat(),
                 "resolution": {"week": "hour", "month": "day", "year": "month"}[level],
                 "hourly": level == "week"})
    if level == "month":
        base["month"] = cur.period_id(level, start)
    return base


def view_of(ctx, level, start, closed, fp, agents):
    """The period's payload before pagination. Bucketing happens here, with the agent set of NOW."""
    cur = ctx.cur
    key = (level, start, fp, tuple(agents)) if closed else None
    base = _VIEWS.get(key) if key else None
    if base is None:
        base = base_of(ctx, get_agg(ctx, level, start), level, start, agents)
        if key:
            if len(_VIEWS) >= _VIEWS_MAX:
                _VIEWS.pop(next(iter(_VIEWS)))
            _VIEWS[key] = base
    return finish_view(ctx, base, level)


def finish_view(ctx, base, level):
    """What depends on today and the ledger listing is applied on every call, to a copy: a memoized
    closed period must not keep an old "latest" after a week or month rolls over."""
    cur = ctx.cur
    data = dict(base)
    lo, hi = cur.period_bounds(level, ctx.today, ctx.days)
    data.update({"earliest": cur.period_id(level, lo), "latest": cur.period_id(level, hi),
                 "today": ctx.today.isoformat(), "tz": ctx.tz, "first_day": ctx.days[0] if ctx.days else None})
    return data


def paginate(rows, offset, limit):
    """-> (page rows, first row index, next offset or None). Pages break only between top-level rows,
    so children stay with their parent. A table of <= limit rows is returned whole."""
    total = len(rows)
    if total <= limit and offset == 0:
        return rows, 0, None
    starts = [i for i, r in enumerate(rows) if not r.get("depth")] + [total]
    first = next((s for s in starts if s >= offset), total)
    end = first
    for s in starts:
        if s <= first:
            continue
        if end > first and s - first > limit:
            break
        end = s
    return rows[first:end], first, (end if end < total else None)


def page_of(view, offset, limit):
    page, first, nxt = paginate(view["sessions"], offset, limit)
    out = dict(view)
    out.update({"sessions": page, "sessions_total": len(view["sessions"]), "sessions_offset": first,
                "sessions_limit": limit, "sessions_next": nxt})
    return out


def _etag(*parts):
    return '"%s"' % hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()[:32]


def period_etag(level, start, offset, limit):
    """For a closed period: (etag, last_modified_epoch) from the fingerprint alone, no compute. Else None."""
    cur = _load_report()
    _wire_caches(cur)
    with LOCK:
        ctx = Ctx(cur)
        if not is_closed(ctx, level, start):
            return None
        fp, newest = period_fp(ctx, level, start)
        agents = _agent_set(cur)
        lo, hi = cur.period_bounds(level, ctx.today, ctx.days)
        # earliest/latest/today are part of the body, so they are part of the validator.
        return _etag(level, start, fp, ",".join(agents), lo, hi, ctx.today, ctx.tz, offset, limit), newest


def build_data(level, start, offset=0, limit=DEFAULT_LIMIT):
    """-> (data, etag, last_modified_epoch, closed)."""
    cur = _load_report()
    _wire_caches(cur)
    with LOCK:
        ctx = Ctx(cur)
        if is_closed(ctx, level, start):
            fp, newest = period_fp(ctx, level, start)
            agents = _agent_set(cur)
            view = view_of(ctx, level, start, True, fp, agents)
            lo, hi = cur.period_bounds(level, ctx.today, ctx.days)
            etag = _etag(level, start, fp, ",".join(agents), lo, hi, ctx.today, ctx.tz, offset, limit)
            return page_of(view, offset, limit), etag, newest, True
        data = page_of(view_of(ctx, level, start, False, None, _agent_set(cur)), offset, limit)
    body = json.dumps(data).encode("utf-8")
    return data, _etag("open", level, start, offset, limit, hashlib.sha256(body).hexdigest()), time.time(), False


def instance_blob(level, start):
    """This instance's full-fidelity aggregate for one period, as served at GET /api/instance."""
    cur = _load_report()
    _wire_caches(cur)
    with LOCK:
        ctx = Ctx(cur)
        agg = get_agg(ctx, level, start)
        return {"v": 1, "instance": {"name": nodes.node_name(), "tz": ctx.tz, "today": ctx.today.isoformat(),
                                     "earliest": cur.period_id(level, cur.period_bounds(level, ctx.today, ctx.days)[0])},
                "range": level, "start": start.isoformat(), "agg": agg}


def build_merged(level, start, offset, limit, peer_ids):
    """Local data plus the selected peers', summed. -> (data, etag). A peer that fails is listed in `nodes`
    with its error and left out; the page still renders."""
    cur = _load_report()
    _wire_caches(cur)
    peers = [p for p in STORE.list() if p["id"] in peer_ids]
    got = nodes.fetch_all(peers, level, cur.period_id(level, start), _valid_agg)   # network, outside LOCK
    with LOCK:
        ctx = Ctx(cur)
        local = get_agg(ctx, level, start)
        parts = [(nodes.LOCAL_ID, nodes.node_name(), local)]
        info = [{"id": nodes.LOCAL_ID, "name": nodes.node_name(), "ok": True, "error": None,
                 "total": nodes.agg_total(local), "tz": ctx.tz}]
        for p in peers:
            blob, err = got[p["id"]]
            if blob is None:
                info.append({"id": p["id"], "name": p["name"], "ok": False, "error": err, "total": 0, "tz": None})
                continue
            parts.append((p["id"], p["name"], blob["agg"]))
            info.append({"id": p["id"], "name": p["name"], "ok": True, "error": None,
                         "total": nodes.agg_total(blob["agg"]), "tz": str(blob["instance"].get("tz") or "")[:64] or None})
        merged = nodes.merge_nodes(parts) if len(parts) > 1 else local
        agents = nodes.rank_agents(merged, cur.DEFAULT_TOP_N, prefer=_agent_set(cur)) or ["kirocrew"]
        data = page_of(finish_view(ctx, base_of(ctx, merged, level, start, agents), level), offset, limit)
    data["nodes"] = info
    data["merged"] = len(parts) > 1
    body = json.dumps(data).encode("utf-8")
    return data, _etag("merged", level, start, offset, limit, hashlib.sha256(body).hexdigest())


def _not_modified(handler, etag, last_mod):
    inm = handler.headers.get("If-None-Match")
    if inm:
        tags = [t.strip() for t in inm.split(",")]
        return "*" in tags or any(t == etag or t == "W/" + etag for t in tags)
    ims = handler.headers.get("If-Modified-Since")
    if ims:
        try:
            return int(last_mod) <= email.utils.parsedate_to_datetime(ims).timestamp()
        except (TypeError, ValueError):
            return False
    return False


def verify(handler, method="GET", body=b""):
    """HMAC check of X-KiroCrew-Proxy: ts:hex(HMAC(secret, ts:method:target:sha256(body)))."""
    secret = os.environ.get("KIROCREW_PROXY_SECRET", "")
    header = handler.headers.get("X-KiroCrew-Proxy", "")
    if not secret or ":" not in header:
        return False
    ts, mac = header.split(":", 1)
    try:
        if not abs(time.time() - float(ts)) <= 60:  # also rejects nan
            return False
    except ValueError:
        return False
    body_hash = hashlib.sha256(body).hexdigest()
    msg = f"{ts}:{method}:{handler.path}:{body_hash}".encode()
    want = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, mac)


def verify_share(handler):
    """True when the request carries this instance's share token (a peer reading /api/instance)."""
    auth = handler.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    return hmac.compare_digest(auth[7:].strip().encode(), STORE.share_token().encode())


MAX_POST = 8 * 1024


def serve_instance(handler, url):
    """Answer GET /api/instance on `handler` (the loopback Handler or the tailnet listener's)."""
    try:
        cur = _load_report()
        level, start, _, _ = parse_request(cur, parse_qs(url.query))
        body = json.dumps(instance_blob(level, start)).encode("utf-8")
        code = 200
    except ValueError as e:
        body, code = json.dumps({"error": str(e)}).encode(), 400
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        body, code = b'{"error":"internal error"}', 500
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


SHARE = share.ShareListener(_data_dir(), STORE.share_token, serve_instance)


def share_payload(status):
    return {"name": nodes.node_name(), "port": PORT, "token": STORE.share_token(), "tailnet": status}


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # socket timeout: an idle or half-sent request cannot hold a thread forever

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/health":
            return self._send(200, b'{"status":"ok"}', "application/json")
        # A peer reads /api/instance with the share token (it reaches this backend directly, not through
        # the gateway); everything else needs the gateway's signature.
        if not (verify(self) or (url.path.endswith("/instance") and verify_share(self))):
            return self._send(401, b'{"error":"unauthorized"}', "application/json")
        try:
            if url.path.endswith("/instance"):
                return serve_instance(self, url)
            if url.path.endswith("/share/status"):
                return self._json(200, share_payload(SHARE.open()))
            if url.path.endswith("/nodes"):
                st = SHARE.status()
                return self._json(200, {"local": {"id": nodes.LOCAL_ID, "name": nodes.node_name()},
                                        "peers": STORE.public(),
                                        "sharing": {"listening": st["listening"], "persistent": st["persistent"]}})
            if url.path.endswith("/share"):
                return self._json(200, share_payload(SHARE.open()))
            if url.path.endswith("/data"):
                return self._data(url)
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception:  # noqa: BLE001 - never drop the connection; the traceback goes to stderr
            traceback.print_exc()
            return self._json(500, {"error": "internal error"})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        body = self._body()
        if body is None:
            return
        if not verify(self, "POST", body):
            return self._json(401, {"error": "unauthorized"})
        if url.path.endswith("/share/close"):
            return self._json(200, share_payload(SHARE.close()))
        if url.path.endswith("/share/stop"):
            return self._json(200, share_payload(SHARE.stop_sharing()))
        if not url.path.endswith("/peers"):
            return self._json(404, {"error": "not found"})
        try:
            req = json.loads(body or b"null")
            if not isinstance(req, dict):
                raise ValueError("body must be a JSON object")
            return self._json(200, STORE.add(req.get("name"), req.get("url"), req.get("token")))
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return self._json(500, {"error": "internal error"})

    def do_DELETE(self):
        url = urlparse(self.path)
        if self._body() is None:
            return
        if not verify(self, "DELETE"):
            return self._json(401, {"error": "unauthorized"})
        m = re.search(r"/peers/(p-[0-9a-f]{8})$", url.path)
        if not m:
            return self._json(404, {"error": "not found"})
        removed = STORE.remove(m.group(1))
        return self._json(200 if removed else 404, {"ok": removed})

    def _body(self):
        """The request body (<= MAX_POST), or None after answering 413/400."""
        raw = self.headers.get("Content-Length") or "0"
        if not raw.isdigit() or int(raw) > MAX_POST:
            self._json(413 if raw.isdigit() else 400, {"error": "bad or oversized body"})
            return None
        return self.rfile.read(int(raw))

    def _json(self, code, obj):
        return self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def _data(self, url):
        q = parse_qs(url.query)
        cur = _load_report()
        level, start, offset, limit = parse_request(cur, q)  # 400 before any 304
        peer_ids = parse_nodes(q)
        if peer_ids:
            data, etag = build_merged(level, start, offset, limit, peer_ids)
            return self._send(200, json.dumps(data).encode("utf-8"), "application/json",
                              etag=etag, last_mod=time.time(), closed=False)
        pre = period_etag(level, start, offset, limit)  # closed period: validate without computing
        if pre and _not_modified(self, *pre):
            return self._send(304, b"", "application/json", etag=pre[0], last_mod=pre[1], closed=True)
        data, etag, last_mod, closed = build_data(level, start, offset, limit)
        if _not_modified(self, etag, last_mod):
            return self._send(304, b"", "application/json", etag=etag, last_mod=last_mod, closed=closed)
        return self._send(200, json.dumps(data).encode("utf-8"), "application/json",
                          etag=etag, last_mod=last_mod, closed=closed)

    def _send(self, code, body, ctype, etag=None, last_mod=None, closed=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if etag:
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", email.utils.formatdate(last_mod, usegmt=True))
            # Always revalidate: the 304 path is cheap (stat only) for closed months.
            self.send_header("Cache-Control", "private, max-age=0, must-revalidate" if closed else "private, no-cache")
        else:
            self.send_header("Cache-Control", "no-store")  # errors, health
        if code != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if code != 304:
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = not sys.platform.startswith("win")
    daemon_threads = True  # shared state is guarded by LOCK


if __name__ == "__main__":
    print(f"{APP_NAME} backend on port {PORT}")
    SHARE.resume()
    Server(("127.0.0.1", PORT), Handler).serve_forever()
