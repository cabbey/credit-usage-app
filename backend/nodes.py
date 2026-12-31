"""Multi-instance support: the peer registry, the peer fetch, and the merge of several instances' data.

An *instance* is one Kiro Crew gateway running this app. Each instance exposes its own period data
as a JSON blob (GET /api/instance, see server.py). The instance the page is open on is the "local"
node; other instances are "peers" the user adds by URL. Selected peers' blobs are fetched by THIS
backend and summed into the local data before the chart view is built.

Why a URL and a token instead of the Remote Crew list: the hub's peer proxy only forwards the remote
chat surface (`api/chat`, `api/stream`, room routes) with the owner's credential and refuses app
routes, and an app backend holds no credential for another gateway. A peer's *app backend* is
reachable directly (it listens on 127.0.0.1 on its own port), so a peer is that backend's base URL,
usually an SSH port-forward to it, plus the peer's share token.
"""
import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

LOCAL_ID = "local"
MAX_PEERS = 20
MAX_BODY = 64 * 1024 * 1024        # a peer's blob is refused above this
FETCH_TIMEOUT = 15                 # seconds, per peer
PEER_TTL = 30                      # seconds a fetched peer blob is reused (Load more, quick re-clicks)
_ID = re.compile(r"^p-[0-9a-f]{8}$")


def node_name():
    """Display name of this instance: $CREDIT_USAGE_NODE_NAME, else the short host name."""
    name = os.environ.get("CREDIT_USAGE_NODE_NAME") or socket.gethostname() or "local"
    return name.split(".")[0] or "local"


# --- Peer registry ----------------------------------------------------------------------------
class PeerStore:
    """peers.json and share-token in the app's data dir. Tokens are stored 0600 and never returned."""

    def __init__(self, data_dir):
        self.dir = data_dir
        self.path = os.path.join(data_dir, "peers.json")
        self.token_path = os.path.join(data_dir, "share-token")
        self._lock = threading.Lock()

    # -- peers
    def _read(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                rows = json.load(fh)
        except (OSError, ValueError):
            return []
        ok = []
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ("id", "name", "url", "token")) \
                    and _ID.match(r["id"]):
                ok.append(r)
        return ok

    def _write(self, rows):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(rows, fh, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            tmp = None
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def list(self):
        with self._lock:
            return self._read()

    def public(self):
        """Peers without their tokens, for the UI."""
        return [{"id": p["id"], "name": p["name"], "url": p["url"], "has_token": bool(p["token"])}
                for p in self.list()]

    def add(self, name, url, token):
        name, url, token = clean_name(name), clean_url(url), clean_token(token)
        with self._lock:
            rows = self._read()
            if len(rows) >= MAX_PEERS:
                raise ValueError(f"at most {MAX_PEERS} instances")
            if any(p["name"].lower() == name.lower() for p in rows) or name.lower() in (LOCAL_ID, node_name().lower()):
                raise ValueError("an instance with that name already exists")
            row = {"id": "p-" + uuid.uuid4().hex[:8], "name": name, "url": url, "token": token}
            rows.append(row)
            self._write(rows)
        return {"id": row["id"], "name": name, "url": url, "has_token": bool(token)}

    def remove(self, pid):
        with self._lock:
            rows = self._read()
            keep = [p for p in rows if p["id"] != pid]
            if len(keep) == len(rows):
                return False
            self._write(keep)
            return True

    # -- this instance's own share token (what a peer must present to read /api/instance)
    def share_token(self):
        with self._lock:
            try:
                with open(self.token_path, encoding="utf-8") as fh:
                    tok = fh.read().strip()
                if len(tok) >= 32:
                    return tok
            except OSError:
                pass
            tok = secrets.token_urlsafe(32)
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            fd = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
            return tok


def clean_name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or not name.strip().isprintable():
        raise ValueError("name must be 1 to 40 printable characters")
    return name.strip()


def clean_token(token):
    if not isinstance(token, str) or not 1 <= len(token.strip()) <= 256 or not token.strip().isprintable():
        raise ValueError("token must be 1 to 256 printable characters")
    return token.strip()


def clean_url(url):
    """http(s) base URL of a peer's app backend; no credentials, query or fragment in it."""
    if not isinstance(url, str):
        raise ValueError("url must be text")
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("url must be http:// or https:// with a host")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError("url must not contain credentials, a query or a fragment")
    try:
        u.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise ValueError("url has an invalid port") from None
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path.rstrip("/"), "", ""))


# --- Fetching a peer --------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the token must only ever go to the URL the user typed
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_peer_cache = {}   # (peer id, url, level, start) -> (monotonic time, blob)
_cache_lock = threading.Lock()


def fetch_peer(peer, level, start, valid_agg):
    """-> the peer's blob {"instance": {...}, "agg": {...}}; ValueError(message) on any failure."""
    key = (peer["id"], peer["url"], level, start)
    now = time.monotonic()
    with _cache_lock:
        hit = _peer_cache.get(key)
        if hit and now - hit[0] < PEER_TTL:
            return hit[1]
    url = f"{peer['url']}/api/instance?" + urllib.parse.urlencode({"range": level, "start": start})
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + peer["token"], "Accept": "application/json"})
    try:
        with _opener.open(req, timeout=FETCH_TIMEOUT) as resp:
            raw = resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        raise ValueError(f"HTTP {e.code}" + (" (bad token)" if e.code in (401, 403) else "")) from None
    except (urllib.error.URLError, OSError) as e:
        raise ValueError("unreachable: " + str(getattr(e, "reason", e))[:120]) from None
    if len(raw) > MAX_BODY:
        raise ValueError("reply too large")
    try:
        blob = json.loads(raw)
    except ValueError:
        raise ValueError("reply is not JSON") from None
    if not isinstance(blob, dict) or blob.get("v") != 1 or not isinstance(blob.get("instance"), dict) \
            or not valid_agg(blob.get("agg")):
        raise ValueError("reply is not an instance blob this version understands")
    with _cache_lock:
        if len(_peer_cache) > 64:
            _peer_cache.clear()
        _peer_cache[key] = (now, blob)
    return blob


def fetch_all(peers, level, start, valid_agg):
    """Fetch peers concurrently -> {peer id: (blob or None, error or None)}."""
    def one(p):
        try:
            return p["id"], (fetch_peer(p, level, start, valid_agg), None)
        except ValueError as e:
            return p["id"], (None, str(e))
    if not peers:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(peers))) as ex:
        return dict(ex.map(one, peers))


# --- Merging ----------------------------------------------------------------------------------
def _add_into(dst, src):
    for dim, m in src.items():
        d = dst.setdefault(dim, {})
        for k, v in m.items():
            d[k] = d.get(k, 0.0) + v


def agg_total(agg):
    return round(sum(sum(d["agent"].values()) for d in agg["day"].values()), 2)


def person_of(key, label):
    """The person a user key stands for, for matching users across instances: the email in its label,
    lowercased, or None. Labels look like 'cabbey@smugmug.com (U025512J8)' or 'cabbey@smugmug.com'."""
    name = (label or "").strip()
    if name.endswith(f" ({key})"):
        name = name[: -len(key) - 3].strip()
    return name.lower() if "@" in name and " " not in name else None


def merge_nodes(parts):
    """Sum the full-fidelity aggregates of the SAME period taken on several instances.

    `parts` is [(node_id, node_name, agg)], the local node first. Day and hour buckets add up per
    dimension. A real session (titled) is renamed `<node id>:<key>` and labelled with its instance, so
    two instances' `chat-3` stay two rows and their fork/worker links keep pointing at the right row.
    The fixed buckets ("(cron)", "(taskrunner)", ...) keep their key and combine across instances.
    Users are matched by person: the same email on two instances is one user even when the keys differ
    (a Slack id on one install, a local-app id on another). The merged user keeps the first key seen and
    is labelled by the email alone. Users with no email stay apart.
    This differs from collect.merge_aggs, which joins ADJACENT periods and refuses overlapping days.
    """
    first = parts[0][2]
    out = {"start": first["start"], "end": first["end"], "hourly": any(a.get("hourly") for _, _, a in parts),
           "day": {}, "hour": {}, "user_labels": {}, "user_rows": {}, "sessions": {}, "links": {}}
    person_keys = {}   # email -> user keys seen for it, first one is the merged key
    for nid, name, agg in parts:
        local = nid == LOCAL_ID

        def rk(key, _t=agg["sessions"], _p=nid):
            s = _t.get(key)
            return key if local or (s is not None and not s["titled"]) else f"{_p}:{key}"

        umap = {}
        for u in set(agg["user_labels"]) | set(agg["user_rows"]) | {u for d in agg["day"].values() for u in d["user"]}:
            who = person_of(u, agg["user_labels"].get(u, u))
            if who is None:
                umap[u] = u
                continue
            keys = person_keys.setdefault(who, [])
            if u not in keys:
                keys.append(u)
            umap[u] = keys[0]
        for store in ("day", "hour"):
            for k, d in agg[store].items():
                d = dict(d, user={})
                for u, v in agg[store][k]["user"].items():
                    d["user"][umap[u]] = d["user"].get(umap[u], 0.0) + v
                _add_into(out[store].setdefault(k, {}), d)
        for u, lab in agg["user_labels"].items():
            out["user_labels"].setdefault(umap[u], lab)
        for u, rows in agg["user_rows"].items():
            cu = umap[u]
            out["user_rows"][cu] = sorted(set(out["user_rows"].get(cu, ())) | {rk(r) for r in rows})
        for child, (kind, parent) in agg["links"].items():
            out["links"][rk(child)] = [kind, rk(parent)]
        for key, s in agg["sessions"].items():
            nk = rk(key)
            label = s["label"] if local or not s["titled"] else f"{s['label']} ({name})"
            t = out["sessions"].get(nk)
            if t is None:
                out["sessions"][nk] = {"label": label, "chat_slot": nk if s["chat_slot"] else None, "total": s["total"],
                                       "agents": dict(s["agents"]), "days": dict(s["days"]),
                                       "hours": dict(s["hours"]), "start_ts": s["start_ts"], "titled": s["titled"]}
                continue
            t["total"] += s["total"]
            for field in ("agents", "days", "hours"):
                for k, v in s[field].items():
                    t[field][k] = t[field].get(k, 0.0) + v
            if s["start_ts"] and (not t["start_ts"] or s["start_ts"] < t["start_ts"]):
                t["start_ts"] = s["start_ts"]
            t["titled"] = t["titled"] or s["titled"]
    for who, keys in person_keys.items():
        if len(keys) > 1:  # one person under several keys: label by the email alone
            lab = out["user_labels"].get(keys[0], who)
            out["user_labels"][keys[0]] = lab[: -len(keys[0]) - 3].strip() if lab.endswith(f" ({keys[0]})") else lab
    return out


def rank_agents(agg, top_n, prefer=()):
    """Agents of the merged period by credits, highest first (ties: `prefer` order, then name)."""
    tot = {}
    for d in agg["day"].values():
        for a, v in d["agent"].items():
            if a != "other":
                tot[a] = tot.get(a, 0.0) + v
    pos = {a: i for i, a in enumerate(prefer)}
    return sorted(tot, key=lambda a: (-tot[a], pos.get(a, len(pos)), a))[:top_n]
