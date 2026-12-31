"""The Tailscale share listener: a second, token-only listener on this host's Tailscale address.

Crew's proxy reaches the app backend on 127.0.0.1:<PORT>, so that listener stays on loopback. Another
instance cannot reach loopback, so while the user has the Share panel open this module also listens on
the host's Tailscale IPv4 address (100.64.0.0/10) and serves ONLY GET /api/instance there, behind the
share token. Its lifecycle:

- opening the panel starts it (ephemeral);
- the panel heartbeats while open; closing the panel, or no heartbeat for HEARTBEAT_TIMEOUT seconds,
  stops it again, unless a peer connected meanwhile;
- the first request carrying a valid share token makes it persistent: the address, port and the peer
  are written to share-listener.json and the listener is restarted whenever the backend starts;
- "Stop sharing" turns persistence off and stops it.

The port is chosen once and kept, so a peer's saved URL keeps working across restarts.
"""
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TAILNET = ipaddress.ip_network("100.64.0.0/10")
QUAD100 = "100.100.100.100"          # Tailscale's own service address; routed only over the tailnet
HEARTBEAT_TIMEOUT = 60               # seconds without a panel heartbeat before an ephemeral listener stops
RETRY_EVERY = 60                     # seconds between rebind attempts for a persistent listener that is down
_CLI_PATHS = ("/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/opt/homebrew/bin/tailscale",
              "/usr/local/bin/tailscale", "/usr/bin/tailscale", "/usr/sbin/tailscale")


def _is_tailnet(ip):
    try:
        return ipaddress.ip_address(ip) in TAILNET
    except ValueError:
        return False


def tailscale_ip():
    """This host's Tailscale IPv4 address -> (ip, None) or (None, reason).

    First the route to 100.100.100.100: a UDP connect sends nothing, and the kernel picks the source
    address it would use, which is the tailnet address when Tailscale is up. Then `tailscale ip -4`
    (Crew starts backends with a minimal PATH, so the usual install paths are tried too)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((QUAD100, 53))
            ip = s.getsockname()[0]
        if _is_tailnet(ip):
            return ip, None
    except OSError:
        pass
    for exe in [shutil.which("tailscale")] + list(_CLI_PATHS):
        if not exe or not os.path.exists(exe):
            continue
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for line in out.split():
            if _is_tailnet(line.strip()):
                return line.strip(), None
    return None, "no Tailscale address found on this host (is Tailscale running and logged in?)"


class ShareListener:
    """Owns the tailnet listener. `serve_instance(handler, url)` answers GET /api/instance for it;
    `token()` returns the current share token."""

    def __init__(self, data_dir, token, serve_instance, find_ip=None):
        self.path = os.path.join(data_dir, "share-listener.json")
        self.dir = data_dir
        self.token = token
        self.serve_instance = serve_instance
        self.find_ip = find_ip or tailscale_ip
        self._lock = threading.RLock()
        self._srv = None
        self._host = None
        self._error = None
        self._beat = 0.0
        self._timer = None
        self._saved_at = 0.0
        self._state = self._load()

    # -- state file
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                st = json.load(fh)
            if isinstance(st, dict):
                port = st.get("port")
                return {"persistent": st.get("persistent") is True,
                        "port": port if isinstance(port, int) and 1024 <= port <= 65535 else None,
                        "peers": [p for p in st.get("peers", []) if isinstance(p, dict)][-10:]}
        except (OSError, ValueError):
            pass
        return {"persistent": False, "port": None, "peers": []}

    def _save(self):
        self._saved_at = time.monotonic()
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            tmp = None
        except OSError:
            pass
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    # -- lifecycle
    def _start(self):
        """Bind on the tailnet address (lock held). Keeps the saved port; picks one the first time."""
        if self._srv is not None:
            return True
        ip, why = self.find_ip()
        if not ip:
            self._error = why
            return False
        owner = self

        class H(_TailnetHandler):
            listener = owner

        port = self._state["port"] or 0
        try:
            srv = _Server((ip, port), H)
        except OSError as e:
            if port:  # the saved port is taken: say so rather than silently moving the peer's URL
                self._error = f"cannot listen on {ip}:{port}: {e.strerror or e}"
                return False
            self._error = f"cannot listen on {ip}: {e.strerror or e}"
            return False
        self._srv, self._host, self._error = srv, ip, None
        if self._state["port"] != srv.server_address[1]:
            self._state["port"] = srv.server_address[1]
            self._save()
        threading.Thread(target=srv.serve_forever, name="share-listener", daemon=True).start()
        return True

    def _stop(self):
        srv, self._srv, self._host = self._srv, None, None
        if srv is not None:
            threading.Thread(target=lambda: (srv.shutdown(), srv.server_close()), daemon=True).start()

    def _arm_watchdog(self):
        if self._timer is None:
            self._timer = threading.Thread(target=self._watch, name="share-watchdog", daemon=True)
            self._timer.start()

    def _watch(self):
        """Stops an ephemeral listener whose panel went away; rebinds a persistent one that is down."""
        last_try = 0.0
        while True:
            time.sleep(min(5, HEARTBEAT_TIMEOUT / 4))
            with self._lock:
                now = time.monotonic()
                if self._state["persistent"]:
                    if self._srv is None and now - last_try >= RETRY_EVERY:
                        last_try = now
                        self._start()
                elif self._srv is not None and now - self._beat > HEARTBEAT_TIMEOUT:
                    self._stop()

    def resume(self):
        """At backend start: bring a persistent listener back (and keep retrying if Tailscale is not up yet)."""
        with self._lock:
            if self._state["persistent"]:
                self._start()
                self._arm_watchdog()

    def open(self):
        """The Share panel opened (or heartbeated): make sure it listens. -> status()."""
        with self._lock:
            self._beat = time.monotonic()
            self._start()
            self._arm_watchdog()
            return self.status()

    def close(self):
        """The Share panel closed: stop unless a peer connected while it was open."""
        with self._lock:
            if not self._state["persistent"]:
                self._stop()
            return self.status()

    def stop_sharing(self):
        with self._lock:
            self._state["persistent"] = False
            self._save()
            self._stop()
            return self.status()

    def connected(self, addr):
        """A request with a valid share token arrived on the tailnet listener."""
        with self._lock:
            now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            peers = [p for p in self._state["peers"] if p.get("addr") != addr]
            first = next((p.get("first") for p in self._state["peers"] if p.get("addr") == addr), now)
            peers.append({"addr": addr, "first": first, "last": now})
            changed = not self._state["persistent"] or len(peers) != len(self._state["peers"])
            self._state["peers"] = peers[-10:]
            self._state["persistent"] = True
            if changed or time.monotonic() - self._saved_at > 60:  # not on every request
                self._save()

    def status(self):
        with self._lock:
            listening = self._srv is not None
            port = self._srv.server_address[1] if listening else self._state["port"]
            return {"listening": listening, "host": self._host, "port": port,
                    "url": f"http://{self._host}:{port}" if listening else None,
                    "persistent": self._state["persistent"], "peers": list(self._state["peers"]),
                    "error": None if listening else self._error}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _TailnetHandler(BaseHTTPRequestHandler):
    """GET /api/instance with the share token, and nothing else."""
    listener = None
    timeout = 10

    def do_GET(self):
        import hmac
        from urllib.parse import urlparse
        url = urlparse(self.path)
        if url.path.rstrip("/") not in ("/api/instance", "/apps/credit-usage-app/api/instance"):
            return self._send(404, {"error": "not found"})
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not hmac.compare_digest(
                auth[7:].strip().encode(), self.listener.token().encode()):
            return self._send(401, {"error": "unauthorized"})
        self.listener.connected(self.client_address[0])
        return self.listener.serve_instance(self, url)

    def do_POST(self):
        self._send(405, {"error": "method not allowed"})

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass
