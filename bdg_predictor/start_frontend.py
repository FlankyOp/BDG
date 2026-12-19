#!/usr/bin/env python3
"""Static server for the dashboard (loopback by default).

Only an explicit allowlist is served -- ``/``, ``/dashboard.html`` and
``/dashboard.css`` (the only asset dashboard.html references). Everything
else, including ``.py``/``.json``/``.env`` files and directory listings,
is a 404. The ``Host`` header must be a loopback name or the configured
bind host (DNS-rebinding defence), and binding a non-loopback host is
refused unless ``--allow-non-loopback`` is given explicitly.

Importing this module has no side effects; use :func:`create_server` /
:func:`make_handler` in tests.
"""
import argparse
import http.server
import ipaddress
import os
import sys
import webbrowser
from pathlib import Path
from urllib.parse import unquote, urlsplit

DIRECTORY = Path(__file__).resolve().parent

# Exact request path -> file served. Nothing else is ever served.
ALLOWED_PATHS = {
    "/": "dashboard.html",
    "/dashboard.html": "dashboard.html",
    "/dashboard.css": "dashboard.css",
}
CONTENT_TYPES = {
    "dashboard.html": "text/html; charset=utf-8",
    "dashboard.css": "text/css; charset=utf-8",
}
LOOPBACK_NAMES = {"localhost"}


def is_loopback_host(host):
    """True for loopback IPs and loopback hostnames (localhost/*.localhost)."""
    if not host or not isinstance(host, str):
        return False
    name = host.strip().strip("[]").lower().rstrip(".")
    if name in LOOPBACK_NAMES or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def validate_bind_host(host, allow_non_loopback=False):
    """Return ``host`` or raise ValueError for a non-loopback bind."""
    if not host or not isinstance(host, str) or not host.strip():
        raise ValueError("--host must be a non-empty hostname or IP address")
    host = host.strip()
    if not is_loopback_host(host) and not allow_non_loopback:
        raise ValueError(
            f"refusing to bind non-loopback host {host!r}; "
            "pass --allow-non-loopback to override (this exposes the "
            "dashboard beyond this machine)"
        )
    return host


def _host_header_name(value):
    """Extract the hostname from a Host header value, or None if unusable."""
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ch.isspace() for ch in value) or "/" in value:
        return None
    port = None
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return None
        rest = value[end + 1:]
        if rest:
            if not rest.startswith(":"):
                return None
            port = rest[1:]
        value = value[1:end]
    elif value.count(":") == 1:
        value, port = value.split(":", 1)
    elif value.count(":") > 1:
        try:
            ipaddress.ip_address(value)
        except ValueError:
            return None
    if port is not None:
        # ASCII digits only, length-bounded before int(): str.isdigit()
        # accepts unicode digits int() rejects (e.g. superscript two),
        # and int() on a huge digit string raises ValueError.
        if not 1 <= len(port) <= 5 or not all("0" <= ch <= "9" for ch in port):
            return None
        if not 1 <= int(port) <= 65535:
            return None
    return value.lower().rstrip(".") or None


def host_header_allowed(value, configured_host):
    """Allow loopback Host names plus the exact configured bind host."""
    name = _host_header_name(value)
    if name is None:
        return False
    if is_loopback_host(name):
        return True
    configured = (configured_host or "").strip().strip("[]").lower().rstrip(".")
    return bool(configured) and name == configured


def make_handler(configured_host="127.0.0.1", directory=None):
    """Build a request-handler class bound to a host/directory (no I/O)."""
    root = Path(directory) if directory is not None else DIRECTORY

    class FrontendHandler(http.server.BaseHTTPRequestHandler):
        server_version = "BDGFrontend/2.0"
        configured_host_value = configured_host
        root_directory = root

        def _send(self, code, body=b"", content_type="text/plain; charset=utf-8",
                  head_only=False):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; connect-src http: https:; "
                "img-src 'self' data:; base-uri 'none'; "
                "frame-ancestors 'none'")
            self.end_headers()
            if body and not head_only:
                self.wfile.write(body)

        def _handle(self, head_only=False):
            if not host_header_allowed(self.headers.get("Host"), configured_host):
                self._send(403, b"Forbidden: unrecognised Host header\n",
                           head_only=head_only)
                return
            try:
                parsed = urlsplit(self.path)
                if parsed.scheme or parsed.netloc:
                    # Absolute-form / protocol-relative targets are not
                    # allowlisted paths (e.g. //dashboard.html).
                    self._send(404, b"Not Found\n", head_only=head_only)
                    return
                path = unquote(parsed.path)
            except ValueError:
                self._send(400, b"Bad Request\n", head_only=head_only)
                return
            filename = ALLOWED_PATHS.get(path)
            if filename is None:
                # No directory listing, no source/config files, ever.
                self._send(404, b"Not Found\n", head_only=head_only)
                return
            try:
                # Resolve symlinks and require the real file to stay
                # inside the dashboard directory.
                target = (root / filename).resolve()
                if target.parent != root.resolve() or target.name != filename:
                    self._send(404, b"Not Found\n", head_only=head_only)
                    return
                body = target.read_bytes()
            except OSError:
                self._send(404, b"Not Found\n", head_only=head_only)
                return
            self._send(200, body, CONTENT_TYPES[filename], head_only=head_only)

        def do_GET(self):
            self._handle()

        def do_HEAD(self):
            self._handle(head_only=True)

        def _method_not_allowed(self):
            self._send(405, b"Method Not Allowed\n")

        do_POST = _method_not_allowed
        do_PUT = _method_not_allowed
        do_DELETE = _method_not_allowed
        do_PATCH = _method_not_allowed

        def log_message(self, fmt, *args):  # keep test/terminal output clean
            pass

    return FrontendHandler


# Backwards-compatible default handler (loopback-configured).
FrontendHandler = make_handler()


class FrontendServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FrontendServerV6(FrontendServer):
    import socket as _socket
    address_family = _socket.AF_INET6


def create_server(host="127.0.0.1", port=8000, allow_non_loopback=False,
                  directory=None):
    """Create (but do not serve) a frontend server; validates the bind host.

    Port 0 is allowed so tests can use an ephemeral port.
    """
    host = validate_bind_host(host, allow_non_loopback=allow_non_loopback)
    if not isinstance(port, int) or isinstance(port, bool) \
            or not 0 <= port <= 65535:
        raise ValueError("port must be an integer between 0 and 65535")
    handler = make_handler(configured_host=host, directory=directory)
    server_cls = FrontendServerV6 if ":" in host else FrontendServer
    return server_cls((host, port), handler)


def _display_host(host):
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("FRONTEND_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=None,
                        help="default: $FRONTEND_PORT or 8000")
    parser.add_argument("--allow-non-loopback", action="store_true",
                        help="allow binding a non-loopback --host "
                             "(exposes the dashboard beyond this machine; "
                             "bind a specific host so the Host-header "
                             "check can match it)")
    parser.add_argument("--no-open", action="store_true",
                        help="do not open a browser")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = (os.getenv("FRONTEND_PORT") or "").strip()
        if not raw_port:
            args.port = 8000
        elif len(raw_port) <= 5 and all("0" <= ch <= "9" for ch in raw_port) \
                and 1 <= int(raw_port) <= 65535:
            args.port = int(raw_port)
        else:
            parser.error(
                "FRONTEND_PORT must be an integer between 1 and 65535")
    try:
        httpd = create_server(args.host, args.port,
                              allow_non_loopback=args.allow_non_loopback)
    except ValueError as exc:
        parser.error(str(exc))
    if not is_loopback_host(args.host):
        print(f"WARNING: binding non-loopback host {args.host!r}; the "
              "dashboard will be reachable beyond this machine. Only "
              "loopback Host headers and the configured host are accepted.",
              file=sys.stderr)
    with httpd:
        url = f"http://{_display_host(args.host)}:{args.port}/dashboard.html"
        print(f"Frontend dashboard: {url}")
        if not args.no_open and os.getenv("BDG_NO_BROWSER") != "1":
            webbrowser.open(url)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nFrontend server stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
