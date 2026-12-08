"""Refuse requests that a web page in the browser could send to the local servers.

Why (security review 2026-11-08): the router (:4000), the NorthCUA tool server (:8933) and LM Studio accepted requests
sent by any website ("Origin: https://evil.example" got a 200), and the router accepted any Host name (DNS rebinding:
a malicious site can make the browser treat it as 127.0.0.1 and then also read the answers). A page could have started
browser tasks, spent web-search credits or kept the GPU busy.

Rule: the Host must be this machine (127.0.0.1 / localhost, plus names a server explicitly allows, such as the tailnet
name behind `tailscale serve`); a request that carries an Origin header (i.e. sent by a web page) must come from Open
WebUI's own addresses (or server-approved `extra_origins`). When no Origin header is sent, `Sec-Fetch-Site: cross-site`
requests are also refused by default (blocking cross-site simple GET/no-cors probes), with optional opt-in allowance for
top-level document navigations (`allow_cross_site_nav=True`) or cross-origin asset serving (`block_cross_site=False`).
Server-side clients (Open WebUI's backend, Open Code, Claude Code, the NorthCUA harness, the router's own tools) send
neither Origin nor cross-site Fetch metadata and keep working.
"""
import select
import socket
from http.server import ThreadingHTTPServer

LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]"}
ALLOWED_ORIGINS = {
    "http://127.0.0.1:8282",               # Open WebUI on the PC
    "http://localhost:8282",
    "https://<pc-name>.<tailnet>.ts.net",   # Open WebUI through Tailscale (phone)
}


def _hostname(host):
    host = (host or "").strip().lower()
    if host.startswith("["):                  # [::1]:4000
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def refuse_reason(
    headers,
    extra_hostnames=(),
    *,
    extra_origins=(),
    block_cross_site=True,
    allow_cross_site_nav=False,
):
    """None when the request may proceed, else a short reason. `headers` is an http.server message object."""
    host = headers.get("Host")
    allowed_hosts = LOCAL_HOSTNAMES | {h.strip().lower() for h in extra_hostnames if h}
    if _hostname(host) not in allowed_hosts:
        return f"host {host!r} is not this machine"

    origin = headers.get("Origin")
    if origin is not None:
        norm_origin = origin.strip().lower().rstrip("/")
        allowed_origins = {o.strip().lower().rstrip("/") for o in ALLOWED_ORIGINS}
        if extra_origins:
            allowed_origins |= {o.strip().lower().rstrip("/") for o in extra_origins if o}
        if norm_origin not in allowed_origins:
            return f"requests from web pages ({origin!r}) are not accepted"
        return None

    # Enforce Sec-Fetch-Site == "cross-site" ONLY when Origin is absent (when Origin is present,
    # ALLOWED_ORIGINS above already validated it — otherwise Tailscale Open WebUI cross-site calls break).
    if block_cross_site:
        fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site == "cross-site":
            if allow_cross_site_nav:
                fetch_mode = (headers.get("Sec-Fetch-Mode") or "").strip().lower()
                fetch_dest = (headers.get("Sec-Fetch-Dest") or "").strip().lower()
                if fetch_mode == "navigate" and fetch_dest == "document":
                    return None
            return "Refused cross-site request"
    return None


class ExclusiveServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound exclusively so a second process cannot share the port on Windows."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def socket_disconnected(sock):
    """True when the peer of a non-reading HTTP socket has closed or reset the connection."""
    if sock is None:
        return False
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False
    except (OSError, ValueError):
        return True
    except Exception:
        return False
