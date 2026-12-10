"""Tests for the week / month / year levels, the full-fidelity cache and the subagent-parent cache.

Run from the repo root:  python3 -m pytest tests -q
The suite is self-contained: every test runs against a small synthetic ledger written to a temporary
directory (sessions, workflow and subagent folders too), so nothing under ~/.kiro is needed. The
`env` fixture is also parametrized over a copy of the real ledger ("real"); those variants are
optional extras and skip cleanly when no ledger exists. The real files are only ever READ.
The same file runs against the workspace script (credit-usage-app/tests/): it looks for
credit_usage_report.py next to server.py first, then in the parent folders.
"""
import datetime
import hashlib
import hmac
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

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
REAL_LEDGER = cur.LEDGER_DIR    # captured at import, before any test patches it
HAVE_LEDGER = os.path.isdir(REAL_LEDGER) and any(n.startswith("2026-11-") for n in os.listdir(REAL_LEDGER))
needs_ledger = pytest.mark.skipif(not HAVE_LEDGER, reason="needs the real ledger (2026-11)")

N_AGENTS = 10                   # more than the top-8 fold keeps
SYN_DAYS = ([D(2026, 8, 4), D(2026, 8, 5), D(2026, 9, 1), D(2026, 9, 2), D(2026, 10, 15)]
            + [D(2026, 11, d) for d in range(1, 31)] + [D(2026, 12, d) for d in range(1, 9)])


def synthetic_records():
    """Deterministic records: 12 sessions a day, agents a0..a9, one subagent under chat-2-0 (Nov 3)."""
    out = []
    for n, day in enumerate(SYN_DAYS):
        off = "-07:00" if day.month < 11 else "-08:00"
        for i in range(12):
            out.append((day, {"ts": f"{day.isoformat()}T{(i * 2) % 24:02d}:30:00{off}", "slot": f"chat-{n}-{i}",
                              "agent": f"a{i % N_AGENTS}", "credits": round((i + 1) * 1.5 + n * 0.25, 2),
                              "surface": "chat" if i % 2 else "cron", "model": f"m{i % 3}"}))
    out.append((D(2026, 11, 3), {"ts": "2026-11-03T09:15:00-08:00", "slot": "subagent:aaaaaaaa1111", "agent": "a0",
                                 "credits": 7.0, "surface": "chat", "model": "m0"}))
    return out


def write_world(root):
    """Ledger, sessions, workflow and subagent dirs under `root`; returns the four paths with a trailing sep."""
    paths = {k: root / k for k in ("ledger", "sessions", "workflows", "subagents")}
    for p in paths.values():
        p.mkdir(parents=True)
    by_day = {}
    for day, rec in synthetic_records():
        by_day.setdefault(day.isoformat(), []).append(rec)
    for ds, recs in by_day.items():
        (paths["ledger"] / f"{ds}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    nov = [k for k, d in enumerate(SYN_DAYS) if d == D(2026, 11, 3)][0]
    (paths["sessions"] / f"dashboard_chat-{nov}-0.jsonl").write_text(
        json.dumps({"title": "parent chat"}) + "\n" + "spawned subagent:aaaaaaaa1111\n")
    return {k: str(v) + os.sep for k, v in paths.items()}


def synthetic_total(prefix):
    return round(sum(r["credits"] for day, r in synthetic_records() if day.isoformat().startswith(prefix)), 2)


@pytest.fixture(scope="session")
def ledger_copy(tmp_path_factory):
    """A private copy of the real ledger so tests can touch files freely and totals cannot drift."""
    if not HAVE_LEDGER:
        pytest.skip("needs the real ledger")
    dst = tmp_path_factory.mktemp("ledger")
    for n in os.listdir(REAL_LEDGER):
        if n.endswith(".jsonl"):
            shutil.copy2(os.path.join(REAL_LEDGER, n), dst / n)
    return str(dst) + os.sep


def _wire(kind, tmp_path, monkeypatch, real_copy=None):
    if kind == "real":
        led = tmp_path / "ledger"
        shutil.copytree(real_copy, led)
        monkeypatch.setattr(cur, "LEDGER_DIR", str(led) + os.sep)
    else:
        w = write_world(tmp_path / "world")
        monkeypatch.setattr(cur, "LEDGER_DIR", w["ledger"])
        monkeypatch.setattr(cur, "SESSIONS_DIR", w["sessions"])
        monkeypatch.setattr(cur, "WF_RUNS_DIR", w["workflows"])
        monkeypatch.setattr(cur, "SUBAGENTS_DIR", w["subagents"])
    monkeypatch.setenv("TZ", "America/Los_Angeles")   # the synthetic ledger is written in Pacific time
    monkeypatch.setattr(cur, "today_local", lambda zone=None: TODAY)
    monkeypatch.setattr(server, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(cur, "SUBMAP_CACHE", None)
    monkeypatch.setattr(cur, "AGENT_TOTALS_CACHE", None)
    monkeypatch.setattr(cur, "_SUBMAP_RUNS", {"n": 0})
    server._VIEWS.clear()
    cur._HEADERS = None


@pytest.fixture()
def syn(tmp_path, monkeypatch):
    """Synthetic world only: wired to a fresh data dir, tmp ledger/sessions dirs and a fixed 'today'."""
    _wire("synthetic", tmp_path, monkeypatch)
    yield "synthetic"
    server._VIEWS.clear()
    cur._HEADERS = None


@pytest.fixture(params=["synthetic", "real"])
def env(request, tmp_path, monkeypatch):
    """Like `syn`, and also the same test on a copy of the real ledger (skips when there is none)."""
    copy = request.getfixturevalue("ledger_copy") if request.param == "real" else None
    _wire(request.param, tmp_path, monkeypatch, copy)
    yield request.param
    server._VIEWS.clear()
    cur._HEADERS = None


def view(agg, level, agents=None):
    cur.set_agents(agents)
    return cur.view_data(agg, level)


def approx_series(a, b, tol=0.011):
    assert list(a) == list(b)
    for k in a:
        assert len(a[k]) == len(b[k])
        assert all(abs(x - y) <= tol for x, y in zip(a[k], b[k])), k


def ledger_files(prefix):
    return sorted(n for n in os.listdir(cur.LEDGER_DIR) if n.startswith(prefix))


def append_record(day_file, credits, ts_time="12:00:00"):
    rec = {"ts": day_file[:10] + f"T{ts_time}-08:00", "slot": "cron:x", "agent": "a0", "credits": credits, "surface": "cron"}
    with open(os.path.join(cur.LEDGER_DIR, day_file), "a") as fh:
        fh.write(json.dumps(rec) + "\n")


# (a) year == sum of months == one pass ---------------------------------------------------------
def test_year_equals_months_and_one_pass(env):
    months = [D(2026, m, 1) for m in range(8, 13)]
    aggs = [cur.collect(m, cur.period_end("month", m)) for m in months]
    merged = cur.merge_aggs(aggs)
    merged["start"], merged["end"] = "2026-01-01", "2027-01-01"
    one = cur.collect(D(2026, 1, 1), D(2027, 1, 1))
    ym, y1 = view(merged, "year"), view(one, "year")

    assert ym["total"] == y1["total"] > 0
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
    mviews = [view(a, "month") for a in aggs]
    assert sum(len(v["sessions"]) for v in mviews) >= len(ym["sessions"])  # summing monthly tables would double count
    # the year equals the sum of the monthly views, month by month (every agent series summed)
    assert abs(ym["total"] - sum(v["total"] for v in mviews)) < 1e-9
    for m, v in zip(months, mviews):
        year_month = sum(series[m.month - 1] for series in ym["agents"].values())
        assert abs(year_month - v["total"]) < 0.006 * len(ym["agents"]) + 0.01, m   # one rounding per series
    if env == "synthetic":
        assert ym["total"] == pytest.approx(synthetic_total("2026"), abs=0.011)


# (b) a week that crosses a month boundary ---------------------------------------------------------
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
    assert sum(day_sum.values()) > 0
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
    assert len(raw_agents) > cur.DEFAULT_TOP_N                      # more agents than the top-N fold keeps ...
    assert "other" not in raw_agents or env == "real"               # ... and none of them was folded away
    again, etag2, _, _ = server.build_data("month", nov)
    assert etag2 == etag and again == data
    if env == "synthetic":
        assert data["total"] == synthetic_total("2026-11") and len(raw_agents) == N_AGENTS


def test_cache_invalidated_by_ledger_mtime_and_by_value(env):
    nov = D(2026, 11, 1)
    server.build_data("month", nov)
    path = server._cache_path("month", "2026-11")
    first = json.load(open(path))
    f = os.path.join(cur.LEDGER_DIR, ledger_files("2026-11-")[0])
    st = os.stat(f)
    # (1) touch only: the fingerprint moves, the recomputed aggregate is identical
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert server.fingerprint(server.Ctx(cur), "month", nov)[0] != first["fp"]
    server._VIEWS.clear()
    d1, *_ = server.build_data("month", nov)
    second = json.load(open(path))
    assert second["fp"] != first["fp"] and second["computed_at"] >= first["computed_at"]
    assert second["data"] == first["data"]
    # (2) a changed credit value: the fingerprint moves and the served total follows the new value
    append_record(os.path.basename(f), 1000.0)
    assert server.fingerprint(server.Ctx(cur), "month", nov)[0] != second["fp"]
    server._VIEWS.clear()
    d2, *_ = server.build_data("month", nov)
    assert abs(d2["total"] - d1["total"] - 1000.0) < 0.011
    assert json.load(open(path))["fp"] != second["fp"]


def test_agent_set_applies_at_read_time(env, monkeypatch):
    nov = D(2026, 11, 1)
    big = cur.discover_top_agents(8)
    small = big[:2]
    assert len(big) == 8
    monkeypatch.setattr(server, "_agent_set", lambda c: big)
    v1, *_ = server.build_data("month", nov)       # fills the cache under the big set
    monkeypatch.setattr(server, "_agent_set", lambda c: small)
    server._VIEWS.clear()
    v2, *_ = server.build_data("month", nov)       # served from the same cache entry
    assert v1["agent_order"] == big + ["other"] and v2["agent_order"] == small + ["other"]
    fresh = view(cur.collect(nov, cur.period_end("month", nov)), "month", small)
    assert v2["total"] == fresh["total"]
    assert [c["name"] for c in v2["charts"][0]["categories"]] == list(fresh["agents"])
    for c in v2["charts"][0]["categories"]:
        assert c["values"] == fresh["agents"][c["name"]]
    assert v1["charts"][0]["categories"] != v2["charts"][0]["categories"]
    # the agent chart is what folds: both views still add up to the same month
    assert abs(sum(sum(c["values"]) for c in v1["charts"][0]["categories"]) - v1["total"]) < 0.2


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
    append_record(ledger_files("2026-12-")[-1], 100.0)
    d2, *_ = server.build_data("month", D(2026, 12, 1))
    assert abs(d2["total"] - d1["total"] - 100.0) < 0.011


def _bad_inner(fp):
    return {"fp": fp, "computed_at": 0, "data": {"day": {"x": "oops"}, "hour": {}, "start": "2026-11-01", "end": "2026-12-01",
                                                  "user_labels": {}, "user_rows": {}, "sessions": {}, "links": {}}}


@pytest.mark.parametrize("kind", ["list", "string", "null", "bad_data", "bad_inner", "bad_inner_sessions"])
def test_cache_entry_of_the_wrong_shape_is_a_miss(env, kind):
    nov = D(2026, 11, 1)
    good, *_ = server.build_data("month", nov)
    path = server._cache_path("month", "2026-11")
    entry = json.load(open(path))
    sessions_bad = json.loads(json.dumps(entry))
    k = next(iter(sessions_bad["data"]["sessions"]))
    sessions_bad["data"]["sessions"][k]["days"] = "oops"
    bad = {"list": [], "string": "x", "null": None, "bad_data": {"fp": entry["fp"], "data": 5},
           "bad_inner": _bad_inner(entry["fp"]), "bad_inner_sessions": sessions_bad}[kind]
    with open(path, "w") as fh:
        json.dump(bad, fh)
    assert server._cache_read("month", "2026-11", entry["fp"]) is None
    server._VIEWS.clear()
    again, *_ = server.build_data("month", nov)
    assert again == good
    assert server._cache_read("month", "2026-11", entry["fp"]) is not None      # rewritten with a good entry


def test_memo_does_not_freeze_latest_today_or_earliest(env, monkeypatch):
    start = D(2026, 11, 30)                               # a closed week, so its view is memoized
    a, *_ = server.build_data("week", start)
    assert a["latest"] == "2026-12-07" and a["today"] == "2026-12-08" and a["earliest"] <= "2026-11-30"
    assert server._VIEWS                                  # the memo is in use
    monkeypatch.setattr(cur, "today_local", lambda zone=None: D(2026, 12, 14))      # next week
    b, etag_b, *_ = server.build_data("week", start)
    assert b["latest"] == "2026-12-14" and b["today"] == "2026-12-14"
    assert a["latest"] != b["latest"]
    # and the cached memo entry itself was not changed by adding the per-request fields
    assert all(v.get("latest") is None for v in server._VIEWS.values())
    # an earlier ledger day moves `earliest`/`first_day` without touching the period's own fingerprint
    open(os.path.join(cur.LEDGER_DIR, "2026-06-01.jsonl"), "w").close()
    c, *_ = server.build_data("week", start)
    assert c["first_day"] == "2026-06-01" and c["earliest"] == "2026-06-01"
    # the validator follows the body
    other = server.period_etag("week", start, 0, 100)[0]
    monkeypatch.setattr(cur, "today_local", lambda zone=None: D(2026, 12, 21))
    assert server.period_etag("week", start, 0, 100)[0] != other


# (e) HTTP: 401 / 400 / 304 ordering and ETags ------------------------------------------------------------
@pytest.fixture()
def http_server(env):
    srv = server.Server(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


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


def test_status_order_and_etag_per_range(http_server):
    p = http_server
    # 401 beats 400 beats 304
    assert GET(p, "/api/data?range=zz", sign=False, headers={"If-None-Match": "*"})[0] == 401
    assert GET(p, "/api/data?range=week&start=2026-12-08", headers={"If-None-Match": "*"})[0] == 400
    assert GET(p, "/api/data?range=month&start=2026-01", headers={"If-None-Match": "*"})[0] == 400
    assert GET(p, "/api/data?range=month&start=2026-11&sessions_limit=0")[0] == 400
    assert GET(p, "/api/data?range=month&start=2026-11&sessions_offset=-1")[0] == 400
    tags = {}
    for level, start in (("week", "2026-11-30"), ("month", "2026-11"), ("year", "2026")):
        q = f"/api/data?range={level}&start={start}"
        s, h, body = GET(p, q)
        assert s == 200 and h["etag"] and h["last-modified"]
        tags[level] = h["etag"]
        assert json.loads(body)["range"] == level
        s2, h2, b2 = GET(p, q, headers={"If-None-Match": h["etag"]})      # 2026 is open: body-hash ETag, still 304
        assert s2 == 304 and b2 == b""
        assert GET(p, q, headers={"If-None-Match": '"nope"'})[0] == 200
    assert len(set(tags.values())) == 3
    q = "/api/data?range=month&start=2026-11"
    s, h, _ = GET(p, q + "&start=2026-10")                    # duplicate param: the first one wins
    assert s == 200 and h["etag"] == tags["month"]
    assert GET(p, "/api/data?range=month&start=2026-10")[1]["etag"] != tags["month"]
    assert GET(p, q + "&sessions_limit=10")[1]["etag"] != tags["month"]
    s, h, _ = GET(p, "/api/data?range=month&start=2026-11")
    assert h["cache-control"] == "private, max-age=0, must-revalidate"
    s, h, _ = GET(p, "/api/data?range=week")
    assert h["cache-control"] == "private, no-cache"                      # the current week is open


def test_closed_year_etag_and_304_without_computing(http_server, monkeypatch):
    p = http_server
    monkeypatch.setattr(cur, "today_local", lambda zone=None: D(2027, 1, 5))      # 2026 is now a closed year
    q = "/api/data?range=year&start=2026"
    s, h, body = GET(p, q)
    assert s == 200 and h["cache-control"] == "private, max-age=0, must-revalidate"
    etag = h["etag"]
    assert json.loads(body)["total"] > 0
    assert os.path.exists(server._cache_path("month", "2026-11"))         # a year is its months' cache entries
    assert GET(p, q)[1]["etag"] == etag                                    # stable across requests
    # a conditional request is answered from fingerprints: collecting anything would fail the test
    monkeypatch.setattr(cur, "collect", lambda *a, **k: pytest.fail("304 must not compute"))
    s, h2, b2 = GET(p, q, headers={"If-None-Match": etag})
    assert s == 304 and b2 == b"" and h2["etag"] == etag
    s, _, _ = GET(p, q, headers={"If-Modified-Since": "Thu, 01 Jan 2099 00:00:00 GMT"})
    assert s == 304
    assert GET(p, q, headers={"If-Modified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"})[0] == 200


def test_internal_error_is_a_500_json_body(http_server, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(server, "build_data", boom)
    monkeypatch.setattr(server.traceback, "print_exc", lambda *a, **k: None)
    s, h, body = GET(http_server, "/api/data?range=week")
    assert s == 500 and json.loads(body) == {"error": "internal error"}
    assert GET(http_server, "/health", sign=False)[0] == 200              # the server survives


def test_non_object_cache_over_http_still_answers_200(http_server):
    q = "/api/data?range=month&start=2026-11"
    s, _, good = GET(http_server, q)
    assert s == 200
    with open(server._cache_path("month", "2026-11"), "w") as fh:
        fh.write("[]")
    server._VIEWS.clear()
    s, _, again = GET(http_server, q)
    assert s == 200 and again == good


def test_idle_connection_does_not_block_other_requests(http_server):
    assert server.Handler.timeout == 10 and server.Server.daemon_threads
    idle = socket.create_connection(("127.0.0.1", http_server))
    idle.sendall(b"GET /health HT")                                       # half a request line, then silence
    try:
        t0 = time.time()
        c = http.client.HTTPConnection("127.0.0.1", http_server, timeout=5)
        c.request("GET", "/health")
        assert c.getresponse().status == 200
        assert time.time() - t0 < 3
    finally:
        idle.close()


def test_nan_timestamp_is_rejected(http_server):
    h = {"X-KiroCrew-Proxy": "nan:" + "0" * 64}
    assert GET(http_server, "/api/data", headers=h, sign=False)[0] == 401


def test_current_period_is_fresh(http_server, env):
    p = http_server
    s, h, b = GET(p, "/api/data?range=week")
    before = json.loads(b)
    append_record(ledger_files("2026-12-0")[-1], 50.0, "13:00:00")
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
def test_synthetic_november_total(syn):
    assert cur.report_json(2026, 11)["total"] == synthetic_total("2026-11")


@needs_ledger
def test_november_total_unchanged():
    assert cur.report_json(2026, 11)["total"] == 11048.43


@needs_ledger
def test_standalone_script_output_matches_saved_copy(tmp_path):
    base = os.environ.get("CREDIT_USAGE_BASELINE_HTML", "")
    if not base or not os.path.exists(base):
        pytest.skip("no saved baseline HTML (set CREDIT_USAGE_BASELINE_HTML)")
    out = tmp_path / "nov.html"
    r = subprocess.run([sys.executable, cur.__file__, "2026-11", "-o", str(out)], capture_output=True, text=True,
                       env={**os.environ, "CREDIT_USAGE_SUBMAP_CACHE": "", "CREDIT_USAGE_AGENT_TOTALS_CACHE": ""})
    assert r.returncode == 0 and "11,048.43 credits over 20 active of 30 days" in r.stdout
    assert out.read_bytes() == open(base, "rb").read()


# (i) the host's local zone ---------------------------------------------------------------------------------
LA, TOKYO, LONDON = "America/Los_Angeles", "Asia/Tokyo", "Europe/London"
ZONE_RECORDS = [   # (day file, ts as written, credits). Files are named by the writer's (Pacific) day.
    ("2026-11-30", "2026-11-30T20:00:00-08:00", 2.0),   # Pacific Mon Nov 30 20:00 = Tokyo Dec 1 13:00
    ("2026-12-06", "2026-12-06T23:30:00-08:00", 5.0),   # Pacific Sunday night = Tokyo Monday 16:30
    ("2026-12-07", "2026-12-07T10:00:00-08:00", 3.0),   # Pacific Mon 10:00 = Tokyo Tue 03:00
    ("2026-12-07", "2026-12-08T01:00:00Z", 4.0),        # Z suffix: Pacific Mon 17:00 = Tokyo Tue 10:00
    ("2026-12-08", "2026-12-08T09:00:00", 1.0),         # naive: wall clock of whatever zone is in use
]


def _zone_world(tmp_path, monkeypatch, records, tz):
    ledger, _ = _fake_world(tmp_path, monkeypatch)
    for day, ts, credits in records:
        with open(os.path.join(cur.LEDGER_DIR, f"{day}.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": ts, "slot": "cron:x", "agent": "a", "credits": credits, "surface": "cron"}) + "\n")
    monkeypatch.setenv("TZ", tz)
    cur._HEADERS = None


def _days(tz, start=D(2026, 11, 1), end=D(2027, 1, 1), hourly=False):
    agg = cur.collect(start, end, hourly)
    return agg, {d: round(sum(v["agent"].values()), 2) for d, v in agg["day"].items()}


def test_same_ledger_two_zones_moves_days_but_not_the_total(tmp_path, monkeypatch):
    _zone_world(tmp_path, monkeypatch, ZONE_RECORDS, LA)
    _, la = _days(LA)
    assert la == {"2026-11-30": 2.0, "2026-12-06": 5.0, "2026-12-07": 7.0, "2026-12-08": 1.0}
    monkeypatch.setenv("TZ", TOKYO)
    _, tk = _days(TOKYO)
    assert tk == {"2026-12-01": 2.0, "2026-12-07": 5.0, "2026-12-08": 8.0}   # naive 09:00 stays on Dec 8
    monkeypatch.setenv("TZ", LONDON)
    _, ld = _days(LONDON)
    assert ld == {"2026-12-01": 2.0, "2026-12-07": 8.0, "2026-12-08": 5.0}
    assert sum(la.values()) == sum(tk.values()) == sum(ld.values()) == 15.0


def test_month_and_week_boundaries_follow_the_zone(tmp_path, monkeypatch):
    _zone_world(tmp_path, monkeypatch, ZONE_RECORDS, LA)
    assert cur.collect(D(2026, 11, 1), D(2026, 12, 1))["day"].keys() == {"2026-11-30"}
    monkeypatch.setenv("TZ", TOKYO)
    assert cur.collect(D(2026, 11, 1), D(2026, 12, 1))["day"] == {}              # Nov 30 20:00 Pacific is December in Tokyo
    # the Sunday-night record: last hour of the Pacific week of Nov 30, first week of Tokyo's Dec 7
    monkeypatch.setenv("TZ", LA)
    wk = cur.collect(D(2026, 11, 30), D(2026, 12, 7), True)
    assert wk["hour"].keys() == {"2026-11-30T20", "2026-12-06T23"}
    assert cur.collect(D(2026, 12, 7), D(2026, 12, 14), True)["hour"].keys() == {"2026-12-07T10", "2026-12-07T17", "2026-12-08T09"}
    monkeypatch.setenv("TZ", TOKYO)
    assert cur.collect(D(2026, 11, 30), D(2026, 12, 7), True)["hour"].keys() == {"2026-12-01T13"}
    assert cur.collect(D(2026, 12, 7), D(2026, 12, 14), True)["hour"].keys() == {
        "2026-12-07T16", "2026-12-08T03", "2026-12-08T10", "2026-12-08T09"}


def test_dst_days(tmp_path, monkeypatch):
    recs = [("2026-11-01", "2026-11-01T01:30:00-07:00", 1.0), ("2026-11-01", "2026-11-01T01:30:00-08:00", 2.0),  # fall back
            ("2027-03-14", "2027-03-14T01:30:00-08:00", 1.0), ("2027-03-14", "2027-03-14T03:30:00-07:00", 2.0)]  # spring forward
    _zone_world(tmp_path, monkeypatch, recs, LA)
    fall = cur.collect(D(2026, 10, 26), D(2026, 11, 2), True)
    assert fall["hour"]["2026-11-01T01"]["agent"] == {"a": 3.0}                    # the repeated hour is one bar, twice as tall
    assert len(cur.slot_keys("week", D(2026, 10, 26))[0]) == 168                  # a week is always 168 keys
    spring = cur.collect(D(2027, 3, 8), D(2027, 3, 15), True)
    assert spring["hour"].keys() == {"2027-03-14T01", "2027-03-14T03"} and "2027-03-14T02" not in spring["hour"]
    assert len(cur.slot_keys("week", D(2027, 3, 8))[0]) == 168
    assert round(sum(v["agent"]["a"] for v in spring["day"].values()), 2) == 3.0   # the 23-hour day loses nothing
    # the same instants seen from London (no DST change on these days apart from Europe's own)
    monkeypatch.setenv("TZ", LONDON)
    assert sum(v["agent"]["a"] for v in cur.collect(D(2026, 10, 31), D(2026, 11, 3))["day"].values()) == 3.0


def test_zone_resolution(monkeypatch):
    monkeypatch.setenv("TZ", TOKYO)
    assert cur.zone_name() == TOKYO and cur.today_local().isoformat() == datetime.datetime.now(cur.local_zone()).date().isoformat()
    monkeypatch.setenv("TZ", "Not/AZone")           # falls through to /etc/localtime or the system offset
    assert cur.zone_name()
    monkeypatch.setenv("TZ", ":" + LONDON)          # a leading colon is the POSIX spelling of "a file name"
    assert cur.zone_name() == LONDON


def test_zone_is_in_the_cache_key_and_the_payload(syn, monkeypatch):
    monkeypatch.setenv("TZ", LA)
    la, etag_la, _, _ = server.build_data("month", D(2026, 11, 1))
    assert la["tz"] == LA and la["total"] == synthetic_total("2026-11")
    ctx = server.Ctx(cur)
    fp_la = server.fingerprint(ctx, "month", D(2026, 11, 1))[0]
    monkeypatch.setenv("TZ", TOKYO)
    tk, etag_tk, _, _ = server.build_data("month", D(2026, 11, 1))
    assert tk["tz"] == TOKYO and tk["total"] != la["total"]                      # not the Pacific bucket served from the cache
    assert server.fingerprint(server.Ctx(cur), "month", D(2026, 11, 1))[0] != fp_la and etag_tk != etag_la
    monkeypatch.setenv("TZ", LA)
    again, etag_again, _, _ = server.build_data("month", D(2026, 11, 1))
    assert again["total"] == la["total"] and etag_again == etag_la
    whole = [server.build_data("year", D(2026, 1, 1))[0]["total"] for _ in (0,)]
    monkeypatch.setenv("TZ", TOKYO)
    assert server.build_data("year", D(2026, 1, 1))[0]["total"] == whole[0]      # a whole year does not move
