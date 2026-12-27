#!/usr/bin/env python3
"""Native QEMU server for the qemu-web page. Python standard library only.

  serve.py [--api-only] [--port 8099] [--bind 127.0.0.1] [--qemu PATH] [--images DIR]... [--scenes DIR]...

Without --api-only it serves the page from this checkout as well, so the page and /api/
share one origin ("Live (native)"). With --api-only only /api/ is served, for the public
page's "Local server" backend."""
import argparse, base64, http.server, json, os, shutil, socket, ssl, sys
from urllib.parse import parse_qs, urlparse

here = os.path.dirname(os.path.abspath(__file__))
site = os.path.dirname(here)
sys.path.insert(0, here)
import native
import screen
import security

MAX_UPLOAD = 512 << 20
PAGE_HIDDEN = ("/tools", "/.git", "/.github")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--bind", default="127.0.0.1", help="address to listen on; 0.0.0.0 or :: for the LAN")
    ap.add_argument("--api-only", action="store_true", help="serve /api/ only, not the page")
    ap.add_argument("--qemu", default="qemu-system-mipsel", help="qemu-system-mipsel binary (default: from PATH)")
    ap.add_argument("--images", action="append", metavar="DIR", default=[],
                    help="directory of firmware .bin images to offer in the page (repeatable; default: images/ in the checkout)")
    ap.add_argument("--scenes", action="append", metavar="DIR", default=[],
                    help="directory of .y4m videos the page may offer as the sensor's picture (repeatable)")
    ap.add_argument("--allow-origin", action="append", metavar="ORIGIN", default=[],
                    help="also accept this page origin, e.g. https://qemu.example.org (repeatable)")
    ap.add_argument("--allow-host", action="append", metavar="NAME", default=[],
                    help="also accept this Host name (repeatable; IPs, localhost, single-label and .local names always pass)")
    ap.add_argument("--token", metavar="TOKEN|auto", help="require this token (header X-Auth-Token) on every /api request; auto makes one")
    ap.add_argument("--cert", help="TLS certificate (PEM)")
    ap.add_argument("--key", help="TLS private key (PEM)")
    return ap.parse_args(argv)


def flag(v):
    return v is True or str(v).lower() in ("1", "true", "on")


class Handler(http.server.SimpleHTTPRequestHandler):
    session = None
    api_only = False
    origins = security.Origins()
    hosts = security.Hosts()
    auth = security.Auth()
    cors = ()
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      ".wasm": "application/wasm", ".js": "text/javascript",
                      ".mjs": "text/javascript", ".json": "application/json"}

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=site, **kw)

    def api(self, method):
        session = self.session
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        route = u.path
        body = b""
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= MAX_UPLOAD:
                return self.json({"error": "body too big"}, 413)
            body = self.rfile.read(n)
        try:
            if method == "GET" and route == "/api/images":
                return self.json([{"id": i["id"], "size": i["size"]} for i in native.list_images()])
            if method == "GET" and route == "/api/image":
                path = native.image_path(q.get("id", ""))
                if not path:
                    return self.json({"error": "unknown image"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(os.path.getsize(path)))
                self.end_headers()
                with open(path, "rb") as f:
                    while chunk := f.read(1 << 20):
                        self.wfile.write(chunk)
                return
            if method == "GET" and route == "/api/status":
                return self.json(session.status())
            if method == "GET" and route == "/api/scenes":
                return self.json([{"id": i["id"], "size": i["size"]} for i in native.list_scenes()])
            if method == "GET" and route == "/api/screen/sources":
                scr = session.screen
                if not scr:
                    return self.json({"state": session.state, "tap": False, "sources": []})
                return self.json(scr.sources())
            if method == "GET" and route == "/api/screen/stream":
                return self.screen_stream(session, q)
            if method == "GET" and route in ("/api/uart", "/api/gpio", "/api/tcu", "/api/pwm", "/api/isp"):
                return self.sse(getattr(session, route[5:]), route == "/api/uart")
            if method == "POST" and route == "/api/bootrom":
                if len(body) > 4 << 20:
                    return self.json({"error": "bootrom too big"}, 400)
                session.bootrom = body
                return self.json({})
            if method == "POST" and route == "/api/start":
                if "json" in (self.headers.get("Content-Type") or ""):
                    req = json.loads(body)
                    path = native.image_path(req.get("image", ""))
                    if not path:
                        return self.json({"error": "unknown image"}, 400)
                    with open(path, "rb") as f:
                        data = f.read()
                    name = req["image"]
                else:
                    req, data, name = q, body, q.get("name", "upload.bin")
                    if not data:
                        return self.json({"error": "empty image"}, 400)
                session.start(data, req.get("machine", ""), req.get("variant") or "", name,
                              req.get("sensor") or "", req.get("bus") or "", req.get("bootpins") or "",
                              req.get("wifi") or "", req.get("ssid") or "", req.get("psk") or "",
                              flag(req.get("isp")), tap=flag(req.get("tap")), scene=req.get("scene") or "",
                              info=flag(req.get("info")), sensor2=req.get("sensor2") or "", bus2=req.get("bus2") or "")
                return self.json(session.status())
            if method == "POST" and route == "/api/uart":
                session.write_uart(body)
                return self.json({})
            if method == "POST" and route == "/api/stop":
                session.stop()
                return self.json(session.status())
            if method == "POST" and route == "/api/reset":
                session.reset()
                return self.json({})
            if method == "POST" and route == "/api/drive":
                req = json.loads(body)
                session.drive(req["pin"], int(req["level"]))
                return self.json({})
        except (ValueError, RuntimeError, KeyError) as e:
            return self.json({"error": str(e)}, 400)
        self.json({"error": "not found"}, 404)

    def json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def screen_stream(self, session, q):
        scr = session.screen
        if not scr:
            return self.json({"error": "no session"}, 409)
        try:
            width = min(max(int(q.get("w", 1280)), 160), 3840)
            fps = min(max(float(q.get("fps", 12)), 1), 30)
        except ValueError:
            return self.json({"error": "bad w or fps"}, 400)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.connection.settimeout(15)    # a viewer that stops reading is dropped, not waited for

        def write(b):
            self.wfile.write(b)
            self.wfile.flush()
        try:
            screen.frames(session, scr, q.get("src", ""), width, fps, write)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass

    def sse(self, stream, binary):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        off = 0
        try:
            while True:
                data, off, closed = stream.read(off, 10)
                if closed:
                    self.wfile.write(b"event: end\ndata: \n\n")
                    break
                if not data:
                    self.wfile.write(b": keepalive\n\n")
                elif binary:
                    self.wfile.write(b"data: " + base64.b64encode(data) + b"\n\n")
                else:
                    # one event per few thousand lines: the ISP log runs to tens of thousands a second
                    lines = data.decode("utf-8", "replace").splitlines()
                    for i in range(0, len(lines), 2000):
                        self.wfile.write(b"".join(b"data: " + l.encode() + b"\n" for l in lines[i:i + 2000]) + b"\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def is_api(self):
        return self.path.startswith("/api/")

    def peer(self):
        return self.client_address[0]

    def guard(self, method):
        """Host, Origin and token checks for one request; False once it has been answered."""
        self.cors = ()
        host = self.headers.get("Host")
        if not self.hosts.ok(host):
            security.log(f"refused {self.peer()}: Host {host!r} is not allowed; --allow-host adds one")
            self.json({"error": "host not allowed"}, 421)
            return False
        if not self.is_api():
            return True
        verdict, origin = self.origins.decide(self.headers.get("Origin"))
        if verdict == "absent":
            self.cors = (("Access-Control-Allow-Origin", "*"),)
        else:
            # a refused origin gets its name echoed too, so the page can read the 403
            # and say so; the request itself is still refused below
            self.cors = (("Access-Control-Allow-Origin", origin), ("Vary", "Origin"))
        self.cors += (("Access-Control-Allow-Private-Network", "true"),)
        if method == "OPTIONS":
            if verdict == "refused":
                security.log(f"refused {self.peer()}: Origin {origin!r} is not allowed (preflight); --allow-origin adds one")
            self.cors += (("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                          ("Access-Control-Allow-Headers", "Content-Type, X-Auth-Token"),
                          ("Access-Control-Max-Age", "600"))
            self.send_response(204)
            self.end_headers()
            return False
        if verdict == "refused":
            security.log(f"refused {self.peer()}: Origin {origin!r} is not allowed; --allow-origin adds one")
            self.json({"error": f"origin {origin} is not allowed by this server"}, 403)
            return False
        if not self.auth.check(self.headers.get("X-Auth-Token"), self.peer()):
            self.json({"error": "invalid or missing token"}, 401)
            return False
        return True

    def page_hidden(self):
        path = urlparse(self.path).path
        return self.api_only or any(path == p or path.startswith(p + "/") for p in PAGE_HIDDEN)

    def do_OPTIONS(self):
        self.guard("OPTIONS")

    def do_GET(self):
        if not self.guard("GET"):
            return
        if self.is_api():
            return self.api("GET")
        if self.page_hidden():
            return self.send_error(404)
        super().do_GET()

    def do_HEAD(self):
        if not self.guard("HEAD"):
            return
        if self.is_api():
            self.send_response(200)
            return self.end_headers()
        if self.page_hidden():
            return self.send_error(404)
        super().do_HEAD()

    def do_POST(self):
        if not self.guard("POST"):
            return
        if self.is_api():
            return self.api("POST")
        self.send_error(405)

    def log_message(self, fmt, *a):
        if "/api/status" not in str(a[0] if a else ""):
            super().log_message(fmt, *a)

    def end_headers(self):
        if not self.api_only:
            # the WebAssembly backend's threads need a cross-origin isolated page
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        for k, v in self.cors:
            self.send_header(k, v)
        super().end_headers()


def make_server(bind, port, handler):
    class Server(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        daemon_threads = True

        def server_bind(self):
            if self.address_family == socket.AF_INET6:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    return Server((bind, port), handler)


def lan_addresses(bind):
    if bind not in ("0.0.0.0", "::"):
        return [bind]
    found = []
    for fam, probe in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(fam, socket.SOCK_DGRAM) as s:
                s.connect((probe, 9))  # no packet is sent; the kernel picks the source address
                found.append(s.getsockname()[0])
        except OSError:
            pass
    return found or [bind]


def announce(args, scheme, token, origins):
    what = "API only" if args.api_only else "page and API"
    print(f"qemu-web server ({what}), listening on {args.bind} port {args.port}")
    print("Server address to enter in the page's \"Local server\" field:")
    for a in lan_addresses(args.bind):
        host = f"[{a}]" if ":" in a else a
        print(f"  {host}:{args.port}")
    if not args.api_only:
        print(f"Page: {scheme}://localhost:{args.port}/")
    if token:
        print(f"Token: {token}" if args.token == "auto" else "Token: required (as given)")
    elif args.bind not in ("127.0.0.1", "::1", "localhost"):
        print("warning: listening beyond this machine with no token; anyone on the network can run QEMU here (--token auto)")
    print(f"Allowed page origins: {origins.describe()}", flush=True)


def main():
    args = parse_args()
    native.QEMU = args.qemu
    native.SCENE_DIRS = args.scenes
    native.IMAGE_DIRS = args.images or ([os.path.join(site, "images")] if os.path.isdir(os.path.join(site, "images")) else [])
    if not shutil.which(args.qemu):
        print(f"warning: {args.qemu} not found; Start will fail until --qemu points at a qemu-system-mipsel", file=sys.stderr)

    session = native.Session()
    token = security.make_token() if args.token == "auto" else args.token
    handler = type("Bound", (Handler,), {"session": session, "api_only": args.api_only,
                                         "origins": security.Origins(args.allow_origin),
                                         "hosts": security.Hosts(args.allow_host),
                                         "auth": security.Auth(token)})
    srv = make_server(args.bind, args.port, handler)
    scheme = "http"
    if args.cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.cert, args.key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    announce(args, scheme, token, handler.origins)
    try:
        srv.serve_forever()
    finally:
        session.stop()


if __name__ == "__main__":
    main()
