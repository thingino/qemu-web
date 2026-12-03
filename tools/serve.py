#!/usr/bin/env python3
"""Native QEMU server for the qemu-web page. Python standard library only.

  serve.py [--api-only] [--port 8099] [--bind 127.0.0.1] [--qemu PATH] [--images DIR]...

Without --api-only it serves the page from this checkout as well, so the page and /api/
share one origin ("Live (native)"). With --api-only only /api/ is served, for the public
page's "Local server" backend."""
import argparse, base64, http.server, json, os, shutil, socket, ssl, sys
from urllib.parse import parse_qs, urlparse

here = os.path.dirname(os.path.abspath(__file__))
site = os.path.dirname(here)
sys.path.insert(0, here)
import native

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
    ap.add_argument("--cert", help="TLS certificate (PEM)")
    ap.add_argument("--key", help="TLS private key (PEM)")
    return ap.parse_args(argv)


class Handler(http.server.SimpleHTTPRequestHandler):
    session = None
    api_only = False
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
                              bool(req.get("isp")))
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

    def page_hidden(self):
        path = urlparse(self.path).path
        return self.api_only or any(path == p or path.startswith(p + "/") for p in PAGE_HIDDEN)

    def do_GET(self):
        if self.is_api():
            return self.api("GET")
        if self.page_hidden():
            return self.send_error(404)
        super().do_GET()

    def do_HEAD(self):
        if self.is_api():
            self.send_response(200)
            return self.end_headers()
        if self.page_hidden():
            return self.send_error(404)
        super().do_HEAD()

    def do_POST(self):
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


def main():
    args = parse_args()
    native.QEMU = args.qemu
    native.IMAGE_DIRS = args.images or ([os.path.join(site, "images")] if os.path.isdir(os.path.join(site, "images")) else [])
    if not shutil.which(args.qemu):
        print(f"warning: {args.qemu} not found; Start will fail until --qemu points at a qemu-system-mipsel", file=sys.stderr)

    session = native.Session()
    handler = type("Bound", (Handler,), {"session": session, "api_only": args.api_only})
    srv = make_server(args.bind, args.port, handler)
    scheme = "http"
    if args.cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.cert, args.key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    print(f"{'API' if args.api_only else 'page and API'} on {scheme}://{args.bind}:{args.port}/", flush=True)
    try:
        srv.serve_forever()
    finally:
        session.stop()


if __name__ == "__main__":
    main()
