#!/usr/bin/env python3
"""A stand-in for qemu-system-mipsel that serves tools/serve.py's Screen tab with known pictures,
so the page can be tested with no firmware image and no QEMU.

It takes the options serve.py gives QEMU that matter here (-qmp, -chardev socket, -global
...x-frame-tap=DIR) and does what the real one does with the frame tap: writes a FIFO of the
tap directory only while a reader has it open, header first, and keeps its end open until a
write fails. Channel 0 is 320x180 and channel 1 160x90: red on the left, green on the right,
a white bar that moves with the frame number. The display console is 128x72 RGB: blue on top
and yellow below."""
import errno, json, os, signal, socket, sys, threading, time


def parse(argv):
    o = {"uart": [], "tap": None, "qmp": None}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "-qmp":
            o["qmp"] = argv[i + 1].split(",")[0].split(":", 1)[1]
        elif a == "-chardev" and argv[i + 1].startswith("socket,"):
            kv = dict(p.split("=", 1) for p in argv[i + 1].split(",")[1:] if "=" in p)
            o["uart"].append(kv["path"])
        elif a == "-global" and "x-frame-tap=" in argv[i + 1]:
            o["tap"] = argv[i + 1].split("x-frame-tap=", 1)[1]
        i += 1
    return o


def i420(w, h, n):
    y = bytearray(w * h)
    u = bytearray((w // 2) * (h // 2))
    v = bytearray((w // 2) * (h // 2))
    bar = (n * 4) % w
    for r in range(h):
        for c in range(w):
            if bar <= c < bar + 4:
                y[r * w + c] = 235
            else:
                y[r * w + c] = 81 if c < w // 2 else 145
    for r in range(h // 2):
        for c in range(w // 2):
            red = c < w // 4
            bar_c = bar <= c * 2 < bar + 4
            u[r * (w // 2) + c] = 128 if bar_c else (90 if red else 54)
            v[r * (w // 2) + c] = 128 if bar_c else (240 if red else 34)
    return bytes(y + u + v)


written = [0]


class Sink:
    def __init__(self, path, w, h):
        self.path, self.w, self.h, self.fd, self.fresh = path, w, h, -1, True

    def put(self, n):
        if self.fd < 0:
            try:
                self.fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                return
            self.fresh = True
        data = b"FRAME\n" + i420(self.w, self.h, n)
        if self.fresh:
            data = f"YUV4MPEG2 W{self.w} H{self.h} F25:1 Ip A1:1 C420\n".encode() + data
            self.fresh = False
        try:
            off = 0
            while off < len(data):
                try:
                    off += os.write(self.fd, data[off:])
                except BlockingIOError:
                    time.sleep(0.002)
        except OSError as e:
            if e.errno == errno.EPIPE:
                os.close(self.fd)
                self.fd = -1
            return
        written[0] += 1
        if os.environ.get("FAKE_QEMU_COUNT"):
            with open(os.environ["FAKE_QEMU_COUNT"], "w") as f:
                f.write(str(written[0]))


def frames(tap, streaming):
    sinks = [Sink(os.path.join(tap, "isp-0-0.y4m"), 320, 180), Sink(os.path.join(tap, "isp-0-1.y4m"), 160, 90)]
    n = 0
    while True:
        time.sleep(0.04)
        if streaming.is_set():
            n += 1
            for s in sinks:
                s.put(n)


def ppm(path):
    w, h = 128, 72
    px = bytearray()
    for r in range(h):
        px += (bytes((0, 0, 255)) if r < h // 2 else bytes((255, 255, 0))) * w
    with open(path, "wb") as f:
        f.write(f"P6\n{w} {h}\n255\n".encode() + bytes(px))


def qmp(srv, streaming):
    while True:
        c, _ = srv.accept()
        f = c.makefile("rw", encoding="utf-8", newline="\n")
        f.write(json.dumps({"QMP": {"version": {}, "capabilities": []}}) + "\n")
        f.flush()
        for line in f:
            cmd = json.loads(line)
            name, args = cmd["execute"], cmd.get("arguments", {})
            ret = {}
            if name == "cont":
                threading.Timer(float(os.environ.get("FAKE_QEMU_DELAY", "0")), streaming.set).start()
            elif name == "qom-list":
                ret = [{"name": "console[0]", "type": "child<qemu-graphic-console>"}] if args["path"] == "/backend" else []
            elif name == "qom-get":
                ret = "/machine/soc/vde"
            elif name == "screendump":
                ppm(args["filename"])
            elif name == "quit":
                os._exit(0)
            f.write(json.dumps({"return": ret}) + "\n")
            f.flush()


def main():
    o = parse(sys.argv[1:])
    streaming = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    keep = []
    for p in o["uart"]:
        s = socket.socket(socket.AF_UNIX)
        s.bind(p)
        s.listen(1)
        keep.append(s)
    q = socket.socket(socket.AF_UNIX)
    q.bind(o["qmp"])
    q.listen(1)
    threading.Thread(target=qmp, args=(q, streaming), daemon=True).start()
    if o["tap"]:
        threading.Thread(target=frames, args=(o["tap"], streaming), daemon=True).start()
    while True:
        time.sleep(1)


if __name__ == "__main__":
    main()
