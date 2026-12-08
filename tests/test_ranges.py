"""Tests for the week / month / year levels, the full-fidelity cache and the subagent-parent cache.

Run from the repo root:  python3 -m pytest tests/test_ranges.py -q
The same file runs against the workspace script (credit-usage-app/tests/): it looks for
credit_usage_report.py next to server.py first, then in the parent folders.

The real ledger and session files are only ever READ. Anything that changes a file works on a
temporary copy of the ledger.
"""
import datetime
import hashlib
import hmac
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import HTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.environ.get("CREDIT_USAGE_BACKEND") or os.path.join(os.path.dirname(HERE), "backend")
_candidates = [BACKEND, os.path.dirname(os.path.dirname(BACKEND)), os.path.dirname(os.path.dirname(os.path.dirname(BACKEND)))]
REPORT_DIR = next((d for d in _candidates if os.path.exists(os.path.join(d, "credit_usage_report.py"))), BACKEND)
os.environ["CREDIT_USAGE_REPORT_DIR"] = REPORT_DIR
os.environ.setdefault("KIROCREW_PROXY_SECRET", "test-secret")
sys.path.insert(0, BACKEND)
import server  # noqa: E402

cur = server._load_report()
D = datetime.date
TODAY = D(2026, 12, 8)          # a Tuesday; the current month is December, the current week starts 2026-12-07
REAL_LEDGER = cur.LEDGER_DIR
HAVE_LEDGER = os.path.isdir(REAL_LEDGER) and any(n.startswith("2026-11-") for n in os.listdir(REAL_LEDGER))
needs_ledger = pytest.mark.skipif(not HAVE_LEDGER, reason="needs the real ledger (2026-11)")


@pytest.fixture(scope="session")
def ledger_copy(tmp_path_factory):
    """A private copy of the ledger so tests can touch files freely and totals cannot drift."""
    if not HAVE_LEDGER:
        pytest.skip("needs the real ledger")
    dst = tmp_path_factory.mktemp("ledger")
    for n in os.listdir(REAL_LEDGER):
        if n.endswith(".jsonl"):
            shutil.copy2(os.path.join(REAL_LEDGER, n), dst / n)
    return str(dst) + os.sep


@pytest.fixture()
def env(tmp_path, ledger_copy, monkeypatch):
    """Server + report module wired to a fresh data dir, a ledger copy and a fixed 'today'."""
    led = tmp_path / "ledger"
    shutil.copytree(ledger_copy, led)
    monkeypatch.setattr(cur, "LEDGER_DIR", str(led) + os.sep)
    monkeypatch.setattr(cur, "today_pacific", lambda: TODAY)
    monkeypatch.setattr(server, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(cur, "SUBMAP_CACHE", None)
    monkeypatch.setattr(cur, "AGENT_TOTALS_CACHE", None)
    server._VIEWS.clear()
    cur._HEADERS = None
    yield tmp_path
    cur.SUBMAP_CACHE = cur.AGENT_TOTALS_CACHE = None
    cur._HEADERS = None


def view(agg, level, agents=None):
    cur.set_agents(agents)
    return cur.view_data(agg, level)


def approx_series(a, b, tol=0.011):
    assert list(a) == list(b)
    for k in a:
        assert len(a[k]) == len(b[k])
        assert all(abs(x - y) <= tol for x, y in zip(a[k], b[k])), k


# (a) year == sum of months == one pass ---------------------------------------------------------
@needs_ledger
def test_year_equals_months_and_one_pass(env):
    months = [D(2026, m, 1) for m in range(8, 13)]
    aggs = [cur.collect(m, cur.period_end("month", m)) for m in months]
    merged = cur.merge_aggs(aggs)
    merged["start"], merged["end"] = "2026-01-01", "2027-01-01"
    one = cur.collect(D(2026, 1, 1), D(2027, 1, 1))
    ym, y1 = view(merged, "year"), view(one, "year")

    assert ym["total"] == y1["total"]
    assert ym["active"] == y1["active"] and ym["ndays"] == y1["ndays"] == 365
    assert ym["cumulative"] == y1["cumulative"]
    for dim in ("agents", "surfaces", "models", "users"):
        approx_series(ym[dim], y1[dim])
    for name in ym["pies"]:
        assert ym["pies"][name].keys() == y1["pies"][name].keys()
        assert all(abs(ym["pies"][name][k] - y1["pies"][name][k]) < 1e-3 for k in ym["pies"][name])
    # sessions: merged from raw per-day values, so the count is the one-pass count
    assert len(ym["sessions"]) == len(y1["sessions"])
    assert [r["key"] for r in ym["sessions"]] == [r["key"] for r in y1["sessions"]]
    monthly_rows = sum(len(view(a, "month")["sessions"]) for a in aggs)
    assert monthly_rows >= len(ym["sessions"])  # summing monthly tables would double count
    # and the year equals the sum of the monthly views
    mviews = [view(a, "month") for a, _ in zip(aggs, months)]
    assert abs(ym["total"] - sum(v["total"] for v in mviews)) < 1e-9
    for i, v in enumerate(mviews):
        assert abs(ym["agents"]["kirocrew"][7 + i] - sum(v["agents"].get("kirocrew", [0]))) < 0.02 if "kirocrew" in ym["agents"] else True


# (b) a week that crosses a month boundary ---------------------------------------------------------
@needs_ledger
def test_week_crossing_month_boundary(env):
    start = D(2026, 11, 30)
    wk = cur.collect(start, cur.period_end("week", start), hourly=True)
    v = view(wk, "week")
    assert len(v["keys"]) == 168 and v["keys"][0] == "2026-11-30T00" and v["keys"][-1] == "2026-12-06T23"
    assert v["ndays"] == 7
    day_sum = {}
    for d in range(7):
        ds = (start + datetime.timedelta(days=d)).isoformat()
        day_sum[ds] = round(sum(wk["day"].get(ds, {}).get("agent", {}).values()), 2)
    hourly = [sum(vals[i] for vals in v["agents"].values()) for i in range(168)]
    for d, (ds, tot) in enumerate(day_sum.items()):
        assert abs(sum(hourly[d * 24:(d + 1) * 24]) - tot) < 0.13   # 24 hourly roundings
    assert abs(v["total"] - sum(day_sum.values())) < 1e-6
    # the same days seen through the two months
    nov = cur.collect(D(2026, 11, 1), D(2026, 12, 1))["day"].get("2026-11-30", {}).get("agent", {})
    assert abs(sum(nov.values()) - day_sum["2026-11-30"]) < 0.01
    assert v["cumulative"][-1] is not None      # the whole week is in the past


# (c) Monday logic and bounds from the first ledger file -----------------------------------------------
def test_week_start_is_monday():
    assert cur.week_start(D(2026, 12, 9)) == D(2026, 12, 7)
    assert cur.week_start(D(2026, 12, 7)) == D(2026, 12, 7)
    assert cur.week_start(D(2026, 12, 13)) == D(2026, 12, 7)     # Sunday belongs to the week before Monday
    assert cur.week_start(D(2026, 12, 14)) == D(2026, 12, 14)


def test_bounds_from_first_ledger_day(tmp_path, monkeypatch):
    for n in ("2026-08-04", "2026-09-01"):
        (tmp_path / (n + ".jsonl")).write_text("")
    monkeypatch.setattr(cur, "LEDGER_DIR", str(tmp_path) + os.sep)
    t = D(2026, 12, 8)
    assert cur.period_bounds("week", t) == (D(2026, 8, 3), D(2026, 12, 7))
    assert cur.period_bounds("month", t) == (D(2026, 8, 1), D(2026, 12, 1))
    assert cur.period_bounds("year", t) == (D(2026, 1, 1), D(2026, 1, 1))
    assert cur.parse_period("week", "2026-08-03", t) == D(2026, 8, 3)
    assert cur.parse_period("week", None, t) == D(2026, 12, 7)
    assert cur.parse_period("month", "2026-12-01", t) == D(2026, 12, 1)
    for level, bad in (("week", "2026-07-27"), ("week", "2026-12-08"), ("week", "2026-12-14"), ("week", "x"),
                       ("month", "2026-07"), ("month", "2027-01"), ("month", "2026-12-05"), ("year", "2025"),
                       ("year", "2027"), ("day", "2026-12-08")):
        with pytest.raises(ValueError):
            cur.parse_period(level, bad, t)
    (tmp_path / "2026-02-01.jsonl").write_text("")       # an earlier day file moves the bound
    assert cur.period_bounds("month", t)[0] == D(2026, 2, 1)


# (d) cache -------------------------------------------------------------------------------------------
@needs_ledger
def test_cache_entry_is_full_fidelity_and_round_trips(env):
    nov = D(2026, 11, 1)
    data, etag, _, closed = server.build_data("month", nov)
    assert closed
    path = server._cache_path("month", "2026-11")
    entry = json.load(open(path))
    fresh = cur.collect(nov, cur.period_end("month", nov))
    assert entry["data"] == json.loads(json.dumps(fresh))           # nothing lost before the write
    raw_agents = {a for d in entry["data"]["day"].values() for a in d["agent"]}
    assert raw_agents == {a for d in fresh["day"].values() for a in d["agent"]}
    assert "other" not in raw_agents or len(raw_agents) > 1         # not folded to the top-N set
    again, etag2, _, _ = server.build_data("month", nov)
    assert etag2 == etag and again == data


@needs_ledger
def test_cache_invalidated_by_ledger_mtime(env):
    nov = D(2026, 11, 1)
    server.build_data("month", nov)
    path = server._cache_path("month", "2026-11")
    first = json.load(open(path))
    f = os.path.join(cur.LEDGER_DIR, sorted(n for n in os.listdir(cur.LEDGER_DIR) if n.startswith("2026-11-"))[0])
    st = os.stat(f)
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    ctx = server.Ctx(cur)
    assert server.fingerprint(ctx, "month", nov)[0] != first["fp"]
    server._VIEWS.clear()
    server.build_data("month", nov)
    second = json.load(open(path))
    assert second["fp"] != first["fp"] and second["computed_at"] >= first["computed_at"]
    assert second["data"] == first["data"]


@needs_ledger
def test_agent_set_applies_at_read_time(env):
    nov = D(2026, 11, 1)
    big = cur.discover_top_agents(8)
    small = big[:2]
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(server, "_agent_set", lambda c: big)
        v1, *_ = server.build_data("month", nov)       # fills the cache under the big set
        monkey.setattr(server, "_agent_set", lambda c: small)
        server._VIEWS.clear()
        v2, *_ = server.build_data("month", nov)       # served from the same cache entry
    finally:
        monkey.undo()
    assert v1["agent_order"] == big + ["other"] and v2["agent_order"] == small + ["other"]
    fresh = view(cur.collect(nov, cur.period_end("month", nov)), "month", small)
    assert v2["total"] == fresh["total"]
    assert [c["name"] for c in v2["charts"][0]["categories"]] == list(fresh["agents"])
    for c in v2["charts"][0]["categories"]:
        assert c["values"] == fresh["agents"][c["name"]]
    if len(big) > 2:
        assert v1["charts"][0]["categories"] != v2["charts"][0]["categories"]


@needs_ledger
def test_corrupt_cache_recomputes_and_open_period_is_never_cached(env):
    nov = D(2026, 11, 1)
    good, *_ = server.build_data("month", nov)
    path = server._cache_path("month", "2026-11")
    open(path, "w").write("{not json")
    server._VIEWS.clear()
    again, *_ = server.build_data("month", nov)
    assert again == good and json.load(open(path))["data"]["day"]
    # the current month is computed fresh and leaves no entry
    d1, _, _, closed = server.build_data("month", D(2026, 12, 1))
    assert not closed and not os.path.exists(server._cache_path("month", "2026-12"))
    day = sorted(n for n in os.listdir(cur.LEDGER_DIR) if n.startswith("2026-12-"))[-1]
    rec = {"ts": day[:10] + "T12:00:00-08:00", "slot": "cron:x", "agent": "kirocrew", "credits": 100.0, "surface": "cron"}
    with open(os.path.join(cur.LEDGER_DIR, day), "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    d2, *_ = server.build_data("month", D(2026, 12, 1))
    assert abs(d2["total"] - d1["total"] - 100.0) < 0.011


# (e) HTTP: 401 / 400 / 304 ordering and ETags ------------------------------------------------------------
@pytest.fixture()
def http_server(env):
    srv = HTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def GET(port, path, headers=None, sign=True):
    h = dict(headers or {})
    if sign:
        ts = str(time.time())
        mac = hmac.new(os.environ["KIROCREW_PROXY_SECRET"].encode(),
                       f"{ts}:GET:{path}:{hashlib.sha256(b'').hexdigest()}".encode(), hashlib.sha256).hexdigest()
        h["X-KiroCrew-Proxy"] = f"{ts}:{mac}"
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request("GET", path, headers=h)
    r = c.getresponse()
    body = r.read()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, body


@needs_ledger
def test_status_order_and_etag_per_range(http_server):
    p = http_server
    closed = {"week": "2026-11-30", "month": "2026-11", "year": None}
    # 401 beats 400 beats 304
    assert GET(p, "/api/data?range=zz", sign=False, headers={"If-None-Match": "*"})[0] == 401
    assert GET(p, "/api/data?range=week&start=2026-12-08", headers={"If-None-Match": "*"})[0] == 400
    assert GET(p, "/api/data?range=month&start=2026-01", headers={"If-None-Match": "*"})[0] == 400
    assert GET(p, "/api/data?range=month&start=2026-11&sessions_limit=0")[0] == 400
    assert GET(p, "/api/data?range=month&start=2026-11&sessions_offset=-1")[0] == 400
    tags = {}
    for level, start in closed.items():
        q = f"/api/data?range={level}" + (f"&start={start}" if start else "&start=2026")
        if level == "year":      # 2026 is the current year, so it is open: body-hash ETag, still 200 -> 304
            pass
        s, h, body = GET(p, q)
        assert s == 200 and h["etag"] and h["last-modified"]
        tags[level] = h["etag"]
        assert json.loads(body)["range"] == level
        s2, h2, b2 = GET(p, q, headers={"If-None-Match": h["etag"]})
        assert s2 == 304 and b2 == b""
        assert GET(p, q, headers={"If-None-Match": '"nope"'})[0] == 200
    assert len(set(tags.values())) == 3
    q = "/api/data?range=month&start=2026-11"
    assert GET(p, q + "&start=2026-10")[0] in (200, 400)   # duplicate param: first wins, no crash
    assert GET(p, "/api/data?range=month&start=2026-10")[1]["etag"] != tags["month"]
    assert GET(p, q + "&sessions_limit=10")[1]["etag"] != tags["month"]
    s, h, _ = GET(p, "/api/data?range=month&start=2026-11")
    assert h["cache-control"] == "private, max-age=0, must-revalidate"
    s, h, _ = GET(p, "/api/data?range=week")
    assert h["cache-control"] == "private, no-cache"                      # the current week is open


@needs_ledger
def test_current_period_is_fresh(http_server, env):
    p = http_server
    s, h, b = GET(p, "/api/data?range=week")
    before = json.loads(b)
    day = sorted(n for n in os.listdir(cur.LEDGER_DIR) if n.startswith("2026-12-0"))[-1]
    with open(os.path.join(cur.LEDGER_DIR, day), "a") as fh:
        fh.write(json.dumps({"ts": day[:10] + "T13:00:00-08:00", "slot": "cron:x", "agent": "kirocrew",
                             "credits": 50.0, "surface": "cron"}) + "\n")
    s, h2, b2 = GET(p, "/api/data?range=week", headers={"If-None-Match": h["etag"]})
    assert s == 200 and abs(json.loads(b2)["total"] - before["total"] - 50.0) < 0.011


# (f) pagination ------------------------------------------------------------------------------------------
def _rows(n_groups):
    rows = []
    for g in range(n_groups):
        rows.append({"key": f"g{g}", "depth": 0})
        rows += [{"key": f"g{g}.{c}", "depth": 1 + c % 2} for c in range(g % 4)]
    return rows


def test_paginate_keeps_children_with_parents():
    rows = _rows(60)
    assert server.paginate(rows[:5], 0, 100) == (rows[:5], 0, None)
    got, off = [], 0
    while off is not None:
        page, first, nxt = server.paginate(rows, off, 25)
        assert page and page[0]["depth"] == 0 and first == (len(got))
        got += page
        off = nxt
    assert [r["key"] for r in got] == [r["key"] for r in rows]


@needs_ledger
def test_year_sessions_pages_have_no_duplicates(env):
    full, *_ = server.build_data("year", D(2026, 1, 1), 0, 500)
    total = full["sessions_total"]
    assert total > 100 and len(full["sessions"]) == min(total, 500)
    keys, off = [], 0
    while off is not None:
        page, *_ = server.build_data("year", D(2026, 1, 1), off, 100)
        keys += [r["key"] for r in page["sessions"]]
        assert all(r["depth"] == 0 for r in page["sessions"])
        off = page["sessions_next"]
    assert len(keys) == len(set(keys)) == total
    assert keys[:len(full["sessions"])] == [r["key"] for r in full["sessions"]]
    assert [r["total"] for r in full["sessions"]] == sorted((r["total"] for r in full["sessions"]), reverse=True)


@needs_ledger
def test_month_pages_keep_nesting(env):
    full, *_ = server.build_data("month", D(2026, 11, 1), 0, 500)
    keys, off = [], 0
    while off is not None:
        page, *_ = server.build_data("month", D(2026, 11, 1), off, 10)
        assert page["sessions"][0]["depth"] == 0          # a page never starts inside a family
        keys += [r["key"] for r in page["sessions"]]
        off = page["sessions_next"]
    assert keys == [r["key"] for r in full["sessions"]]


# (g) subagent parent cache -----------------------------------------------------------------------------
def _fake_world(tmp_path, monkeypatch):
    sess, led, subs = tmp_path / "sessions", tmp_path / "ledger", tmp_path / "subagents"
    for d in (sess, led, subs):
        d.mkdir()
    monkeypatch.setattr(cur, "SESSIONS_DIR", str(sess) + os.sep)
    monkeypatch.setattr(cur, "LEDGER_DIR", str(led) + os.sep)
    monkeypatch.setattr(cur, "SUBAGENTS_DIR", str(subs) + os.sep)
    monkeypatch.setattr(cur, "SUBMAP_CACHE", str(tmp_path / "cache" / "subagent-parents.json"))
    monkeypatch.setattr(cur, "_SUBMAP_RUNS", {"n": 0})

    def ledger(day, *recs):
        with open(led / f"{day}.jsonl", "a") as fh:
            for slot, ts in recs:
                fh.write(json.dumps({"ts": ts, "slot": slot, "credits": 1, "agent": "a"}) + "\n")

    def transcript(slot, text):
        (sess / f"dashboard_{slot}.jsonl").write_text(json.dumps({"title": slot}) + "\n" + text + "\n")
    return ledger, transcript


def test_subagent_map_incremental_final_and_retried(tmp_path, monkeypatch):
    ledger, transcript = _fake_world(tmp_path, monkeypatch)
    ledger("2026-11-01", ("chat-1-1", "2026-11-01T10:00:00-08:00"), ("subagent:aaaaaaaa1111", "2026-11-01T10:05:00-08:00"))
    transcript("chat-1-1", "spawned subagent:aaaaaaaa1111 ok")
    opened = []
    real_open = open
    monkeypatch.setattr(cur, "open", lambda p, *a, **k: (opened.append(os.path.basename(str(p))) if not str(p).endswith("subagent-parents.json") else None, real_open(p, *a, **k))[1], raising=False)

    assert cur.build_subagent_parent_map() == {"aaaaaaaa": "chat-1-1"}
    assert {"dashboard_chat-1-1.jsonl", "2026-11-01.jsonl"} <= set(opened)
    opened.clear()
    assert cur.build_subagent_parent_map() == {"aaaaaaaa": "chat-1-1"}
    assert opened == []                                   # nothing re-read: unchanged files are skipped

    # a new, unseen subagent with no transcript reference: unresolved, and remembered as such
    ledger("2026-11-02", ("subagent:bbbbbbbb2222", "2026-11-02T09:00:00-08:00"))
    opened.clear()
    assert cur.build_subagent_parent_map() == {"aaaaaaaa": "chat-1-1"}
    assert opened == ["2026-11-02.jsonl"]                 # only the new day file was scanned
    st = json.load(real_open(cur.SUBMAP_CACHE))
    assert st["unresolved"] == {"bbbbbbbb": []} and "bbbbbbbb" not in st["resolved"]
    assert cur.SUBMAP_LEDGER_SUBS["2026-11-02.jsonl"] == ["bbbbbbbb"]

    # its parent shows up later: the changed transcript is re-read and the id is retried
    transcript("chat-1-1", "spawned subagent:aaaaaaaa1111 and subagent:bbbbbbbb2222")
    opened.clear()
    assert cur.build_subagent_parent_map()["bbbbbbbb"] == "chat-1-1"
    assert opened == ["dashboard_chat-1-1.jsonl"]

    # resolved entries are final: the evidence disappearing, or a rival transcript, changes nothing
    transcript("chat-1-1", "nothing here")
    transcript("chat-2-2", "also subagent:bbbbbbbb2222")
    assert cur.build_subagent_parent_map() == {"aaaaaaaa": "chat-1-1", "bbbbbbbb": "chat-1-1"}
    # a fresh scan with no cache sees only what is there now
    monkeypatch.setattr(cur, "SUBMAP_CACHE", None)
    assert cur.build_subagent_parent_map() == {"bbbbbbbb": "chat-2-2"}


@needs_ledger
def test_subagent_cache_matches_a_full_scan_on_real_data(tmp_path, monkeypatch):
    monkeypatch.setattr(cur, "SUBMAP_CACHE", None)
    full = cur.build_subagent_parent_map()
    monkeypatch.setattr(cur, "SUBMAP_CACHE", str(tmp_path / "sp.json"))
    monkeypatch.setattr(cur, "_SUBMAP_RUNS", {"n": 0})
    cold = cur.build_subagent_parent_map()
    warm = cur.build_subagent_parent_map()
    assert cold == warm == full


# (h) November, and the standalone script ---------------------------------------------------------------
@needs_ledger
def test_november_total_unchanged():
    assert cur.report_json(2026, 11)["total"] == 11048.43


@needs_ledger
def test_standalone_script_output_matches_saved_copy(tmp_path):
    base = os.environ.get("CREDIT_USAGE_BASELINE_HTML", "/tmp/zb/orig-2026-11.html")
    if not os.path.exists(base):
        pytest.skip("no saved baseline HTML (set CREDIT_USAGE_BASELINE_HTML)")
    out = tmp_path / "nov.html"
    r = subprocess.run([sys.executable, cur.__file__, "2026-11", "-o", str(out)], capture_output=True, text=True,
                       env={**os.environ, "CREDIT_USAGE_SUBMAP_CACHE": "", "CREDIT_USAGE_AGENT_TOTALS_CACHE": ""})
    assert r.returncode == 0 and "11,048.43 credits over 20 active of 30 days" in r.stdout
    assert out.read_bytes() == open(base, "rb").read()
