"""Tests for multi-instance summaries: the peer registry, GET /api/instance, and merging peers into /api/data.

Run from the repo root:  python3 -m pytest tests -q
A "peer" here is a second HTTP server of this same backend in the same process, reading the same synthetic
ledger, so a merged total is exactly twice the local one.
"""
import hashlib
import hmac
import http.client
import json
import os
import threading
import time

import pytest

from test_ranges import D, GET, cur, server, syn  # noqa: F401 - `syn` is a fixture; importing it puts backend/ on sys.path
import nodes  # noqa: E402
import share  # noqa: E402


@pytest.fixture()
def store(tmp_path, monkeypatch):
    st = nodes.PeerStore(str(tmp_path / "appdata"))
    monkeypatch.setattr(server, "STORE", st)
    # the tailnet listener binds loopback in tests (no Tailscale needed)
    sh = share.ShareListener(st.dir, st.share_token, server.serve_instance, find_ip=lambda: ("127.0.0.1", None))
    monkeypatch.setattr(server, "SHARE", sh)
    nodes._peer_cache.clear()
    yield st
    nodes._peer_cache.clear()


@pytest.fixture()
def port(syn, store):
    srv = server.Server(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def REQ(port, method, path, body=None, headers=None, sign=True):
    raw = json.dumps(body).encode() if body is not None else b""
    h = dict(headers or {})
    if raw:
        h["Content-Type"] = "application/json"
    if sign:
        ts = str(time.time())
        mac = hmac.new(os.environ["KIROCREW_PROXY_SECRET"].encode(),
                       f"{ts}:{method}:{path}:{hashlib.sha256(raw).hexdigest()}".encode(), hashlib.sha256).hexdigest()
        h["X-KiroCrew-Proxy"] = f"{ts}:{mac}"
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request(method, path, body=raw or None, headers=h)
    r = c.getresponse()
    data = r.read()
    return r.status, (json.loads(data) if data else None)


def add_self_as_peer(port, store, name="box2", token=None):
    return store.add(name, f"http://127.0.0.1:{port}", token or store.share_token())["id"]


# --- registry -------------------------------------------------------------------------------------
def test_clean_url_and_fields():
    assert nodes.clean_url(" http://127.0.0.1:9101/ ") == "http://127.0.0.1:9101"
    assert nodes.clean_url("https://h.example/apps/x/") == "https://h.example/apps/x"
    for bad in ("ftp://h", "http://", "http://u:p@h", "http://h?x=1", "http://h#f", "http://h:99999", "h", 5):
        with pytest.raises(ValueError):
            nodes.clean_url(bad)
    with pytest.raises(ValueError):
        nodes.clean_name("")
    with pytest.raises(ValueError):
        nodes.clean_token("   ")


def test_store_roundtrip_modes_and_limits(store):
    p = store.add("dev box", "http://127.0.0.1:9", "s3cr3t-value")
    assert set(p) == {"id", "name", "url", "has_token"} and p["has_token"] is True
    assert "s3cr3t" not in json.dumps(store.public())
    assert oct(os.stat(store.path).st_mode & 0o777) == "0o600"
    with pytest.raises(ValueError):
        store.add("DEV BOX", "http://127.0.0.1:9", "tok")          # names are unique, case-insensitive
    with pytest.raises(ValueError):
        store.add("local", "http://127.0.0.1:9", "tok")
    assert store.remove(p["id"]) and not store.remove(p["id"])
    t = store.share_token()
    assert len(t) >= 32 and store.share_token() == t
    assert oct(os.stat(store.token_path).st_mode & 0o777) == "0o600"
    for i in range(nodes.MAX_PEERS):
        store.add(f"n{i}", "http://127.0.0.1:9", "t")
    with pytest.raises(ValueError):
        store.add("one-too-many", "http://127.0.0.1:9", "t")


def test_store_ignores_a_corrupt_file(store):
    os.makedirs(store.dir, exist_ok=True)
    open(store.path, "w").write('[{"id": "../../x", "name": 1}, "junk"]')
    assert store.list() == []
    open(store.path, "w").write("not json")
    assert store.list() == []


# --- merge ----------------------------------------------------------------------------------------
def test_merge_nodes_sums_days_and_keeps_sessions_apart(syn):
    agg = cur.collect(D(2026, 11, 1), D(2026, 12, 1))
    both = nodes.merge_nodes([(nodes.LOCAL_ID, "me", agg), ("p-00000001", "far", agg)])
    assert nodes.agg_total(both) == pytest.approx(2 * nodes.agg_total(agg), abs=0.02)
    titled = [k for k, s in agg["sessions"].items() if s["titled"]]
    assert titled
    for k in titled:
        assert k in both["sessions"] and f"p-00000001:{k}" in both["sessions"]
        assert both["sessions"][f"p-00000001:{k}"]["label"].endswith(" (far)")
        assert both["sessions"][k]["label"] == agg["sessions"][k]["label"]
    for k in (k for k, s in agg["sessions"].items() if not s["titled"]):      # fixed buckets combine
        assert both["sessions"][k]["total"] == pytest.approx(2 * agg["sessions"][k]["total"])
    for child, (kind, parent) in agg["links"].items():
        assert both["links"][f"p-00000001:{child}"] == [kind, f"p-00000001:{parent}"]
    assert both["sessions"][titled[0]]["chat_slot"] == titled[0]
    # the input aggregates are not changed
    assert nodes.agg_total(agg) == pytest.approx(nodes.agg_total(cur.collect(D(2026, 11, 1), D(2026, 12, 1))))


def _with_users(agg, mapping, labels):
    """A copy of `agg` whose user keys are renamed by `mapping`, with `labels` as user_labels."""
    out = json.loads(json.dumps(agg))
    for store in ("day", "hour"):
        for d in out[store].values():
            u = {}
            for k, v in d["user"].items():
                u[mapping.get(k, k)] = u.get(mapping.get(k, k), 0.0) + v
            d["user"] = u
    out["user_rows"] = {mapping.get(k, k): v for k, v in out["user_rows"].items()}
    out["user_labels"] = labels
    return out


def test_merge_nodes_joins_the_same_email_under_different_keys(syn):
    agg = cur.collect(D(2026, 11, 1), D(2026, 12, 1))
    users = sorted({u for d in agg["day"].values() for u in d["user"]})
    assert users
    a = _with_users(agg, {u: "U025512J8" for u in users}, {"U025512J8": "Cabbey@SmugMug.com (U025512J8)"})
    b = _with_users(agg, {u: "local-app" for u in users}, {"local-app": "cabbey@smugmug.com (local-app)"})
    c = _with_users(agg, {u: "bot-1" for u in users}, {"bot-1": "a robot (bot-1)"})
    m = nodes.merge_nodes([(nodes.LOCAL_ID, "me", a), ("p-00000001", "far", b), ("p-00000002", "x", c)])
    us = {u for d in m["day"].values() for u in d["user"]}
    assert us == {"U025512J8", "bot-1"}
    assert m["user_labels"]["U025512J8"] == "Cabbey@SmugMug.com"
    assert m["user_labels"]["bot-1"] == "a robot (bot-1)"                 # no email: stays as it was
    tot = sum(d["user"]["U025512J8"] for d in m["day"].values())
    assert tot == pytest.approx(2 * nodes.agg_total(agg), abs=0.05)
    assert "local-app" not in m["user_rows"] and set(m["user_rows"]) == {"U025512J8", "bot-1"}
    # a single instance's labels are untouched
    solo = nodes.merge_nodes([(nodes.LOCAL_ID, "me", a), ("p-00000002", "x", c)])
    assert solo["user_labels"]["U025512J8"] == "Cabbey@SmugMug.com (U025512J8)"
    assert nodes.person_of("U1", "x@y.z (U1)") == "x@y.z" and nodes.person_of("U1", "scheduled (cron)") is None


def test_rank_agents_uses_the_merged_totals(syn):
    agg = cur.collect(D(2026, 11, 1), D(2026, 12, 1))
    ranked = nodes.rank_agents(agg, 3)
    assert len(ranked) == 3 and "other" not in ranked
    totals = {}
    for d in agg["day"].values():
        for a, v in d["agent"].items():
            totals[a] = totals.get(a, 0) + v
    assert ranked == sorted(totals, key=lambda a: -totals[a])[:3]


# --- HTTP -----------------------------------------------------------------------------------------
def test_instance_blob_auth_and_shape(port, store):
    path = "/api/instance?range=month&start=2026-11"
    assert GET(port, path, sign=False)[0] == 401
    assert GET(port, path, sign=False, headers={"Authorization": "Bearer wrong"})[0] == 401
    s, _, body = GET(port, path, sign=False, headers={"Authorization": "Bearer " + store.share_token()})
    blob = json.loads(body)
    assert s == 200 and blob["v"] == 1 and blob["range"] == "month" and blob["start"] == "2026-11-01"
    assert blob["instance"]["name"] and server._valid_agg(blob["agg"])
    assert nodes.agg_total(blob["agg"]) == pytest.approx(server.build_data("month", D(2026, 11, 1))[0]["total"], abs=0.02)
    # the gateway signature works too, and out-of-range periods are still a 400
    assert GET(port, path)[0] == 200
    assert GET(port, "/api/instance?range=month&start=2026-01")[0] == 400


def test_share_token_opens_nothing_else(port, store):
    h = {"Authorization": "Bearer " + store.share_token()}
    for path in ("/api/data?range=month&start=2026-11", "/api/nodes", "/api/share"):
        assert GET(port, path, sign=False, headers=h)[0] == 401


def test_peers_post_delete_nodes_share(port, store):
    assert REQ(port, "POST", "/api/peers", {"name": "b", "url": "http://127.0.0.1:9", "token": "t"}, sign=False)[0] == 401
    s, p = REQ(port, "POST", "/api/peers", {"name": "b", "url": "http://127.0.0.1:9", "token": "t"})
    assert s == 200 and p["has_token"] and "token" not in p
    s, n = REQ(port, "GET", "/api/nodes")
    assert s == 200 and n["local"]["id"] == "local" and [x["name"] for x in n["peers"]] == ["b"]
    assert "secret" not in json.dumps(n) and all("token" not in p for p in n["peers"])
    assert REQ(port, "POST", "/api/peers", {"name": "b", "url": "http://127.0.0.1:9", "token": "t"})[0] == 400
    assert REQ(port, "POST", "/api/peers", {"name": "c", "url": "file:///etc/passwd", "token": "t"})[0] == 400
    assert REQ(port, "POST", "/api/peers", [1])[0] == 400
    assert REQ(port, "DELETE", "/api/peers/" + p["id"], sign=False)[0] == 401
    assert REQ(port, "DELETE", "/api/peers/" + p["id"])[0] == 200
    assert REQ(port, "DELETE", "/api/peers/" + p["id"])[0] == 404
    s, sh = REQ(port, "GET", "/api/share")
    assert s == 200 and sh["port"] == server.PORT and sh["token"] == store.share_token()
    assert sh["tailnet"]["listening"] and sh["tailnet"]["url"].startswith("http://127.0.0.1:")
    REQ(port, "POST", "/api/share/close")


def test_oversized_post_is_refused(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", "/api/peers", body=b"x" * 10, headers={"Content-Length": str(server.MAX_POST + 1)})
    assert c.getresponse().status == 413


def test_merged_data_is_local_plus_peer(port, store):
    q = "/api/data?range=month&start=2026-11"
    local = json.loads(GET(port, q)[2])
    assert "nodes" not in local                                             # the default path is unchanged
    pid = add_self_as_peer(port, store)
    s, h, body = GET(port, q + f"&nodes=local,{pid}")
    m = json.loads(body)
    assert s == 200 and m["merged"] is True
    assert m["total"] == pytest.approx(2 * local["total"], abs=0.05)
    assert [n["id"] for n in m["nodes"]] == ["local", pid] and all(n["ok"] for n in m["nodes"])
    assert m["nodes"][1]["total"] == pytest.approx(local["total"], abs=0.02)
    assert m["earliest"] == local["earliest"] and m["keys"] == local["keys"]
    assert sum(c["total"] for c in m["charts"][0]["categories"]) == pytest.approx(m["total"], abs=0.1)
    assert any(r["label"].endswith(" (box2)") for r in m["sessions"])
    assert h["etag"]
    assert json.loads(GET(port, q + f"&nodes={pid}")[2])["total"] == m["total"]   # 'local' is implied


def test_merged_week_and_year(port, store):
    pid = add_self_as_peer(port, store)
    for q in ("range=week&start=2026-11-30", "range=year&start=2026"):
        local = json.loads(GET(port, f"/api/data?{q}")[2])
        m = json.loads(GET(port, f"/api/data?{q}&nodes={pid}")[2])
        assert m["total"] == pytest.approx(2 * local["total"], abs=0.1), (q, m["nodes"])
        assert m["keys"] == local["keys"]


def test_merged_paging(port, store):
    pid = add_self_as_peer(port, store)
    q = f"/api/data?range=month&start=2026-11&nodes={pid}"
    first = json.loads(GET(port, q + "&sessions_limit=20")[2])
    assert first["sessions_next"] is not None and first["sessions_total"] > 20
    second = json.loads(GET(port, q + f"&sessions_limit=20&sessions_offset={first['sessions_next']}")[2])
    assert {r["key"] for r in first["sessions"]}.isdisjoint(r["key"] for r in second["sessions"])


def test_a_bad_peer_is_reported_and_left_out(port, store):
    q = "/api/data?range=month&start=2026-11"
    local = json.loads(GET(port, q)[2])
    bad_token = add_self_as_peer(port, store, "badtok", token="x" * 40)
    dead = store.add("dead", "http://127.0.0.1:1", "t")["id"]
    m = json.loads(GET(port, f"{q}&nodes={bad_token},{dead}")[2])
    by_id = {n["id"]: n for n in m["nodes"]}
    assert by_id[bad_token]["ok"] is False and "bad token" in by_id[bad_token]["error"]
    assert by_id[dead]["ok"] is False and by_id[dead]["error"].startswith("unreachable")
    assert m["merged"] is False and m["total"] == pytest.approx(local["total"], abs=0.02)


def test_unknown_node_is_a_400(port, store):
    assert GET(port, "/api/data?range=month&start=2026-11&nodes=p-deadbeef")[0] == 400
    assert GET(port, "/api/data?range=month&start=2026-11&nodes=local")[0] == 200


def test_peer_reply_must_be_an_instance_blob(port, store):
    # a peer that answers with a plain /api/data payload (wrong shape) is rejected, not merged
    class Odd(server.Handler):
        def do_GET(self):
            return self._json(200, {"v": 1, "instance": {}, "agg": {"day": 1}})
    srv = server.Server(("127.0.0.1", 0), Odd)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        pid = store.add("odd", f"http://127.0.0.1:{srv.server_address[1]}", store.share_token())["id"]
        m = json.loads(GET(port, f"/api/data?range=month&start=2026-11&nodes={pid}")[2])
        assert m["nodes"][1]["ok"] is False and "instance blob" in m["nodes"][1]["error"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_peer_redirect_is_not_followed(port, store):
    # the share token must not follow a redirect to another host

    class Redir(server.Handler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()
    srv = server.Server(("127.0.0.1", 0), Redir)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        pid = store.add("redir", f"http://127.0.0.1:{srv.server_address[1]}", "t")["id"]
        m = json.loads(GET(port, f"/api/data?range=month&start=2026-11&nodes={pid}")[2])
        assert m["nodes"][1]["ok"] is False and "302" in m["nodes"][1]["error"]
    finally:
        srv.shutdown()
        srv.server_close()
