"""Credit Spend Reporting backend.

Serves the month data computed by credit_usage_report.report_json() so the app
page draws the same numbers as the standalone report, with native components.

GET /health                         unsigned liveness probe
GET /api/data?month=YYYY-MM         JSON; month defaults to now. 400 outside 2026-02 .. current month.
                                    ETag + Last-Modified; honors If-None-Match / If-Modified-Since (304).

Closed months are cached on disk (see "Closed-month cache"); the current month is always recomputed.

Every route but /health requires the gateway's X-KiroCrew-Proxy signature.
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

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


EARLIEST = (2026, 2)  # first month the app offers


def parse_month(arg):
    """'YYYY-MM' (default: current month) -> (year, month); ValueError when malformed or out of range."""
    today = datetime.date.today()
    if not arg:
        return today.year, today.month
    m = re.fullmatch(r"(\d{4})-(\d{2})", arg.strip())
    if not m or not 1 <= int(m.group(2)) <= 12:
        raise ValueError(f"month must be YYYY-MM, got {arg!r}")
    ym = (int(m.group(1)), int(m.group(2)))
    if ym < EARLIEST or ym > (today.year, today.month):
        raise ValueError(f"month must be between {EARLIEST[0]}-{EARLIEST[1]:02d} and {today.year}-{today.month:02d}")
    return ym


# --- Closed-month cache -----------------------------------------------------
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
CACHE_VERSION = 1  # bump when the cached payload shape changes


def _month_bounds(year, mon):
    """Local-time epoch [start, end) of a month."""
    start = datetime.datetime(year, mon, 1)
    end = datetime.datetime(year + (mon == 12), mon % 12 + 1, 1)
    return start.timestamp(), end.timestamp()


def _stat_set(patterns, end_ts):
    """(count, newest mtime) over files matching patterns whose mtime is before end_ts."""
    n, newest = 0, 0.0
    for pat in patterns:
        for path in glob.glob(pat):
            try:
                m = os.stat(path).st_mtime
            except OSError:
                continue
            if m < end_ts:
                n += 1
                newest = max(newest, m)
    return n, newest


def fingerprint(cur, year, mon):
    """(key, newest_mtime) for a closed month. Changes when any input the report reads changes.

    Ledger: every file of that month (all of them, whatever their mtime). Session headers and
    transcripts, workflow runs, subagent state: files last modified before the month ended.
    A later write moves a file's mtime past the month end, so it leaves the set and the count
    drops, which invalidates. shortcut: a session file CREATED after the month ended is ignored
    (it cannot change a closed month's ledger rows), and the report script's size/mtime is
    included so a code change invalidates too.
    """
    _, end_ts = _month_bounds(year, mon)
    led = glob.glob(os.path.join(cur.LEDGER_DIR, f"{year:04d}-{mon:02d}-*.jsonl"))
    parts, newest = [], 0.0
    for path in sorted(led):
        try:
            st = os.stat(path)
        except OSError:
            continue
        parts.append((os.path.basename(path), st.st_mtime_ns, st.st_size))
        newest = max(newest, st.st_mtime)
    sess = _stat_set([os.path.join(cur.SESSIONS_DIR, "dashboard_*.jsonl"),
                      os.path.join(cur.SESSIONS_DIR, "slack_*.jsonl")], end_ts)
    wf = _stat_set([os.path.join(cur.WF_RUNS_DIR, "wf_*.json")], end_ts)
    sub = _stat_set([os.path.join(cur.SUBAGENTS_DIR, "*", "*.json")], end_ts)
    try:
        st = os.stat(cur.__file__)
        code = (st.st_mtime_ns, st.st_size)
    except OSError:
        code = (0, 0)
    for n, m in (sess, wf, sub):
        newest = max(newest, m)
    key = json.dumps([CACHE_VERSION, year, mon, parts, sess, wf, sub, code], sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest(), newest


def _cache_path(year, mon):
    return os.path.join(CACHE_DIR, f"month-{year:04d}-{mon:02d}.json")


def _cache_read(year, mon, fp):
    try:
        with open(_cache_path(year, mon), encoding="utf-8") as fh:
            entry = json.load(fh)
        if entry.get("fp") == fp and isinstance(entry.get("data"), dict):
            return entry["data"]
    except (OSError, ValueError):
        pass  # missing or corrupt: recompute
    return None


def _cache_write(year, mon, fp, data):
    tmp = None
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, prefix=".tmp-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"fp": fp, "computed_at": time.time(), "data": data}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _cache_path(year, mon))  # atomic
        tmp = None
    except OSError:
        pass  # cache is best effort
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _compute(cur, year, mon):
    cur._HEADERS = None  # re-read session headers
    return cur.report_json(year, mon)


def _decorate(data):
    t = datetime.date.today()
    data["earliest"] = f"{EARLIEST[0]}-{EARLIEST[1]:02d}"
    data["latest"] = f"{t.year}-{t.month:02d}"
    return data


def is_closed(year, mon):
    t = datetime.date.today()
    return (year, mon) < (t.year, t.month)


def month_etag(month):
    """For a closed month: (etag, last_modified_epoch) from the fingerprint alone, no compute. Else None."""
    cur = _load_report()
    year, mon = parse_month(month)
    if not is_closed(year, mon):
        return None
    fp, newest = fingerprint(cur, year, mon)
    t = datetime.date.today()
    # `latest` is part of the body, so it is part of the validator.
    return '"%s"' % hashlib.sha256(f"{fp}:{t.year}-{t.month:02d}".encode()).hexdigest()[:32], newest


def build_data(month):
    """-> (data, etag, last_modified_epoch, closed). Closed months come from the disk cache when valid."""
    cur = _load_report()
    year, mon = parse_month(month)
    with LOCK:
        if is_closed(year, mon):
            fp, newest = fingerprint(cur, year, mon)
            data = _cache_read(year, mon, fp)
            if data is None:
                data = _compute(cur, year, mon)
                _cache_write(year, mon, fp, data)
            data = _decorate(dict(data))
            etag, _ = month_etag(month)
            return data, etag, newest, True
        data = _decorate(_compute(cur, year, mon))
    body = json.dumps(data).encode("utf-8")
    return data, '"%s"' % hashlib.sha256(body).hexdigest()[:32], time.time(), False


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


def verify(handler):
    """HMAC check of X-KiroCrew-Proxy: ts:hex(HMAC(secret, ts:method:target:sha256(body)))."""
    secret = os.environ.get("KIROCREW_PROXY_SECRET", "")
    header = handler.headers.get("X-KiroCrew-Proxy", "")
    if not secret or ":" not in header:
        return False
    ts, mac = header.split(":", 1)
    try:
        if abs(time.time() - float(ts)) > 60:
            return False
    except ValueError:
        return False
    body_hash = hashlib.sha256(b"").hexdigest()  # GET only
    msg = f"{ts}:GET:{handler.path}:{body_hash}".encode()
    want = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, mac)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/health":
            return self._send(200, b'{"status":"ok"}', "application/json")
        if not verify(self):
            return self._send(401, b'{"error":"unauthorized"}', "application/json")
        if url.path.endswith("/data"):
            q = parse_qs(url.query)
            try:
                month = (q.get("month") or [None])[0]
                parse_month(month)  # 400 before any 304
                pre = month_etag(month)  # closed month: validate without computing
                if pre and _not_modified(self, *pre):
                    return self._send(304, b"", "application/json", etag=pre[0], last_mod=pre[1], closed=True)
                data, etag, last_mod, closed = build_data(month)
            except ValueError as e:
                return self._send(400, json.dumps({"error": str(e)}).encode(), "application/json")
            if _not_modified(self, etag, last_mod):
                return self._send(304, b"", "application/json", etag=etag, last_mod=last_mod, closed=closed)
            return self._send(200, json.dumps(data).encode("utf-8"), "application/json",
                              etag=etag, last_mod=last_mod, closed=closed)
        self._send(404, b'{"error":"not found"}', "application/json")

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


class Server(HTTPServer):
    allow_reuse_address = not sys.platform.startswith("win")


if __name__ == "__main__":
    print(f"{APP_NAME} backend on port {PORT}")
    Server(("127.0.0.1", PORT), Handler).serve_forever()
