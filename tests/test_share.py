"""Tests for the Tailscale share listener (backend/share.py). The listener binds 127.0.0.1 here."""
import http.client
import json
import os
import time

import pytest

from test_nodes import REQ, port, store  # noqa: F401 - fixtures
from test_ranges import GET, server, syn  # noqa: F401 - fixtures
import share  # noqa: E402


def tget(url, path, token=None):
    host, p = url[len("http://"):].split(":")
    c = http.client.HTTPConnection(host, int(p), timeout=30)
    c.request("GET", path, headers={"Authorization": "Bearer " + token} if token else {})
    r = c.getresponse()
    return r.status, r.read()


def listening(url):
    try:
        tget(url, "/nope")
        return True
    except OSError:
        return False


def wait_closed(url, secs=5):
    end = time.time() + secs
    while time.time() < end:
        if not listening(url):
            return True
        time.sleep(0.05)
    return False


def test_ip_detection_only_accepts_the_tailnet(monkeypatch):
    assert share._is_tailnet("100.101.102.103") and not share._is_tailnet("10.0.0.1")
    assert not share._is_tailnet("100.128.0.1") and not share._is_tailnet("junk")

    class S:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def connect(self, a): pass
        def getsockname(self): return ("192.168.1.5", 1)
    monkeypatch.setattr(share.socket, "socket", S)
    monkeypatch.setattr(share, "_CLI_PATHS", ())
    monkeypatch.setattr(share.shutil, "which", lambda n: None)
    ip, why = share.tailscale_ip()
    assert ip is None and "Tailscale" in why


def test_open_close_without_a_peer_stops(port, store):
    st = REQ(port, "GET", "/api/share")[1]["tailnet"]
    url = st["url"]
    assert st["listening"] and not st["persistent"] and listening(url)
    assert REQ(port, "POST", "/api/share/close")[1]["tailnet"]["listening"] is False
    assert wait_closed(url)


def test_only_instance_with_token_is_served(port, store):
    url = REQ(port, "GET", "/api/share")[1]["tailnet"]["url"]
    q = "/api/instance?range=month&start=2026-11"
    assert tget(url, q)[0] == 401
    assert tget(url, q, "wrong")[0] == 401
    for path in ("/api/data?range=month", "/api/nodes", "/api/share", "/health"):
        assert tget(url, path, store.share_token())[0] == 404
    assert server.SHARE.status()["persistent"] is False      # failed attempts do not count
    s, body = tget(url, q, store.share_token())
    assert s == 200 and json.loads(body)["v"] == 1
    st = server.SHARE.status()
    assert st["persistent"] and st["peers"][0]["addr"] == "127.0.0.1"
    # the panel closing now keeps it
    assert REQ(port, "POST", "/api/share/close")[1]["tailnet"]["listening"] is True
    assert listening(url)
    # the gateway-prefixed path works too, and a bad period is a 400
    assert tget(url, "/apps/credit-usage-app" + q, store.share_token())[0] == 200
    assert tget(url, "/api/instance?range=month&start=2026-01", store.share_token())[0] == 400
    REQ(port, "POST", "/api/share/stop")


def test_persistent_listener_resumes_on_the_same_port(port, store):
    url = REQ(port, "GET", "/api/share")[1]["tailnet"]["url"]
    tget(url, "/api/instance?range=month&start=2026-11", store.share_token())
    server.SHARE._stop()
    assert wait_closed(url)
    again = share.ShareListener(store.dir, store.share_token, server.serve_instance, find_ip=lambda: ("127.0.0.1", None))
    again.resume()
    try:
        st = again.status()
        assert st["listening"] and st["url"] == url and st["persistent"]
        assert oct(os.stat(again.path).st_mode & 0o777) == "0o600"
    finally:
        again.stop_sharing()
    assert wait_closed(url)
    third = share.ShareListener(store.dir, store.share_token, server.serve_instance, find_ip=lambda: ("127.0.0.1", None))
    third.resume()
    assert third.status()["listening"] is False and third.status()["persistent"] is False


def test_stop_sharing_turns_persistence_off(port, store):
    url = REQ(port, "GET", "/api/share")[1]["tailnet"]["url"]
    tget(url, "/api/instance?range=month&start=2026-11", store.share_token())
    st = REQ(port, "POST", "/api/share/stop")[1]["tailnet"]
    assert st["listening"] is False and st["persistent"] is False
    assert wait_closed(url)


def test_missed_heartbeats_stop_an_ephemeral_listener(port, store, monkeypatch):
    monkeypatch.setattr(share, "HEARTBEAT_TIMEOUT", 0.4)
    url = REQ(port, "GET", "/api/share")[1]["tailnet"]["url"]
    for _ in range(4):                     # heartbeats keep it up
        time.sleep(0.15)
        REQ(port, "GET", "/api/share/status")
    assert listening(url)
    assert wait_closed(url, secs=3)        # then the panel vanishes without a close


def test_no_tailscale_is_reported(port, store, monkeypatch):
    monkeypatch.setattr(server.SHARE, "find_ip", lambda: (None, "no Tailscale address found"))
    st = REQ(port, "GET", "/api/share")[1]["tailnet"]
    assert st["listening"] is False and st["url"] is None and "Tailscale" in st["error"]


def test_status_and_close_need_the_gateway_signature(port, store):
    assert REQ(port, "GET", "/api/share/status", sign=False)[0] == 401
    assert REQ(port, "POST", "/api/share/close", sign=False)[0] == 401
    assert REQ(port, "POST", "/api/share/stop", sign=False)[0] == 401
