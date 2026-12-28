"""Pictures of a running native QEMU for the page's Screen tab. Standard library only.

Two kinds of source:
  isp-<pipe>-<chan>   the ISP's picture, from the fork's frame tap (x-frame-tap). The tap is a
                      directory of FIFOs in the session's private directory; QEMU writes a
                      FIFO only while a reader has it open, and drops a frame the reader has
                      not taken, so nothing is read, copied or rendered while no one watches.
                      Each picture is fetched by opening the FIFO, taking one frame and
                      closing it again: the frame is always the next one the ISP makes, never
                      a queued one, and between pictures the tap costs the guest nothing.
  display-<name>      a graphic console of the machine (the A1's HDMI, an LCD), as a PPM
                      screendump over QMP into the private directory.

A viewer gets a stream of frames, each a 22-byte header and the pixels, scaled down by a
power of two on the server when the picture is much wider than asked for."""
import os, select, struct, threading, time

HDR = struct.Struct("<4sBBHHHHII")   # magic, kind, flags, w, h, source w, source h, seq, length
MAGIC = b"QSF1"
NONE, I420, RGB = 0, 1, 2            # kinds; NONE carries no pixels, flags says why
NO_PICTURE, STOPPED, NO_SOURCE = 1, 2, 3
PIPES, CHANS, RAWS = 4, 8, 4         # FIFOs made in the tap directory: every name QEMU can ask for
CHAN_NAMES = ("main", "sub", "third")
DISPLAY_NAMES = {"vde": "HDMI or LCD (VDE)", "vo": "BT output (VO)", "lcdc": "LCD", "dpu": "LCD (DPU)"}
SEEN_FOR = 8.0                       # a source whose last picture is older has none


def tap_args(machine, tap_dir):
    """-global options turning the tap on, for the ISP devices a machine has"""
    soc = machine.replace("ingenic-", "")
    devs = []
    if soc in ("t10", "t20", "t30"):
        devs.append("ingenic-t20-isp")
    if soc != "t10" and soc != "t20" and soc != "a1":
        devs.append("ingenic-isp")
    args = []
    for d in devs:
        args += ["-global", f"{d}.x-frame-tap={tap_dir}"]
    return args


def make_tap(tap_dir):
    """The FIFOs QEMU may open. Any name left out would become a file that grows with
    every frame, so the whole range is made."""
    os.makedirs(tap_dir, mode=0o700, exist_ok=True)
    names = [f"isp-{p}-{c}.y4m" for p in range(PIPES) for c in range(CHANS)] + [f"raw-{n}.raw" for n in range(RAWS)]
    for n in names:
        os.mkfifo(os.path.join(tap_dir, n), 0o600)


def remove_tap(tap_dir):
    try:
        for n in os.listdir(tap_dir):
            try:
                os.unlink(os.path.join(tap_dir, n))
            except OSError:
                pass
        os.rmdir(tap_dir)
    except OSError:
        pass


def leaked_files(tap_dir):
    """Regular files QEMU made in the tap directory (a name outside the FIFO range)"""
    try:
        return [n for n in os.listdir(tap_dir) if os.path.isfile(os.path.join(tap_dir, n))]
    except OSError:
        return []


# ---- scaling: halve a plane, 2x2 box filter, with big-integer arithmetic (no numpy) ----
_masks = {}


def _avg(a, b):
    """byte-wise (a + b) / 2, rounded down, of two equal-length byte strings"""
    n = len(a)
    m = _masks.get(n)
    if m is None:
        if len(_masks) > 8:
            _masks.clear()
        m = _masks[n] = int.from_bytes(b"\x7f" * n, "little")
    x, y = int.from_bytes(a, "little"), int.from_bytes(b, "little")
    return (((x ^ y) >> 1) & m) + (x & y)


def _half(plane, w, h):
    hw = w // 2
    n = hw * h
    horiz = _avg(plane[0::2], plane[1::2]).to_bytes(n, "little")
    mv = memoryview(horiz)
    even = b"".join([mv[r * hw:(r + 1) * hw] for r in range(0, h, 2)])
    odd = b"".join([mv[r * hw:(r + 1) * hw] for r in range(1, h, 2)])
    return _avg(even, odd).to_bytes(len(even), "little")


def reduce_factor(kind, w, h, want_w):
    """The smallest power of two (up to 8) that brings the width to want_w or under, as far as
    the planes divide"""
    k = 1
    while k < 8 and w / k > want_w:
        k *= 2
    while k > 1:
        cw, ch = (w // 2, h // 2) if kind == I420 else (w, h)
        if w % k == 0 and h % k == 0 and cw % k == 0 and ch % k == 0:
            break
        k //= 2
    return k


def shrink(kind, data, w, h, k):
    """pixels scaled down by k (a power of two); returns (data, w, h)"""
    while k > 1:
        if kind == I420:
            cw, ch = w // 2, h // 2
            y = _half(data[:w * h], w, h)
            u = _half(data[w * h:w * h + cw * ch], cw, ch)
            v = _half(data[w * h + cw * ch:], cw, ch)
            data = y + u + v
        else:
            planes = [_half(data[c::3], w, h) for c in range(3)]
            out = bytearray(3 * len(planes[0]))
            for c in range(3):
                out[c::3] = planes[c]
            data = bytes(out)
        w, h, k = w // 2, h // 2, k // 2
    return data, w, h


class Frame:
    def __init__(self, kind, w, h, data, fps=0):
        self.kind, self.w, self.h, self.data, self.fps = kind, w, h, data, fps
        self.t = time.monotonic()
        self._blank = None

    @property
    def blank(self):
        """every pixel the same: nothing drawn yet"""
        if self._blank is None:
            px = 3 if self.kind == RGB else 1
            d = self.data[:self.w * self.h * px]
            self._blank = len(d) == 0 or d == d[:px] * (len(d) // px)
        return self._blank


class Pipe:
    """A FIFO opened for reading without a writer yet: reads return nothing until QEMU opens it
    (a read then says end of file at once, which only means no writer so far)"""
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self.seen = False

    def close(self):
        os.close(self.fd)

    def read(self, n, deadline):
        """up to n bytes; b"" at the deadline or at the end of the stream"""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return b""
            if self.seen:
                r, _, _ = select.select([self.fd], [], [], left)
                if not r:
                    return b""
            try:
                b = os.read(self.fd, n)
            except BlockingIOError:
                b = None
            if b:
                self.seen = True
                return b
            if b == b"" and self.seen:
                return b""
            time.sleep(min(0.002, left))

    def exact(self, n, deadline):
        parts, got = [], 0
        while got < n:
            b = self.read(n - got, deadline)
            if not b:
                return None
            parts.append(b)
            got += len(b)
        return b"".join(parts)

    def line(self, deadline, limit=4096):
        line = bytearray()
        while len(line) < limit:
            c = self.exact(1, deadline)
            if c is None:
                return None
            if c == b"\n":
                return bytes(line)
            line += c
        return None


def parse_y4m_header(line):
    """(w, h, fps) of a YUV4MPEG2 4:2:0 stream header, None if it is another format"""
    w = h = 0
    fps = 0.0
    for tok in line.split()[1:]:
        t = tok.decode("latin1")
        if t[0] == "W":
            w = int(t[1:])
        elif t[0] == "H":
            h = int(t[1:])
        elif t[0] == "F":
            a, _, b = t[1:].partition(":")
            fps = int(a) / (int(b) or 1)
        elif t[0] == "C" and not t.startswith("C420"):
            return None
    return (w, h, fps) if w > 0 and h > 0 else None


class TapSource:
    """One ISP channel's FIFO"""
    def __init__(self, tap_dir, pipe, chan):
        self.id = f"isp-{pipe}-{chan}"
        self.kind = "isp"
        self.pipe, self.chan = pipe, chan
        self.path = os.path.join(tap_dir, self.id + ".y4m")
        self.lock = threading.Lock()
        self.last = None          # the newest Frame
        self.size = None          # (w, h, fps) last seen
        self.seen = 0.0           # when a picture last came

    def picture(self):
        return time.monotonic() - self.seen < SEEN_FOR

    def note(self, w, h, fps):
        self.size = (w, h, fps)
        self.seen = time.monotonic()

    def grab(self, max_age=0.0, timeout=1.5):
        """The next frame the ISP makes on this channel, or a recent one a second viewer took."""
        with self.lock:
            fr = self.last
            if fr and time.monotonic() - fr.t < max_age:
                return fr
            deadline = time.monotonic() + timeout
            try:
                pipe = Pipe(self.path)
            except OSError:
                return None
            try:
                line = pipe.line(deadline)
                if line and line.startswith(b"FRAME"):
                    # QEMU kept its end open since the last reader left: no header this time
                    hdr = self.size
                else:
                    hdr = parse_y4m_header(line) if line else None
                    if hdr and not pipe.line(deadline):      # the FRAME line
                        return None
                if not hdr:
                    return None
                w, h, fps = hdr
                data = pipe.exact(w * h * 3 // 2, deadline)
                if data is None:
                    return None
            finally:
                pipe.close()
            self.note(w, h, fps)
            self.last = Frame(I420, w & ~1, h & ~1, data, fps)
            return self.last


def probe(sources, wait=0.4):
    """Which of the idle sources have a picture, and its size: each FIFO is opened, its header
    read, and closed again; the ISP makes one extra picture for each one that answers."""
    pipes = []
    for s in sources:
        if s.lock.acquire(blocking=False):
            try:
                pipes.append((s, Pipe(s.path), bytearray()))
            except OSError:
                s.lock.release()
    try:
        deadline = time.monotonic() + wait
        pending = list(pipes)
        while pending and time.monotonic() < deadline:
            for item in list(pending):
                s, pipe, buf = item
                try:
                    b = os.read(pipe.fd, 256)
                except BlockingIOError:
                    continue
                if b == b"":
                    if pipe.seen:
                        pending.remove(item)
                    continue
                pipe.seen = True
                buf += b
                if b"\n" in buf:
                    first = bytes(buf).split(b"\n")[0]
                    hdr = s.size if first.startswith(b"FRAME") else parse_y4m_header(first)
                    if hdr:
                        s.note(*hdr)
                    pending.remove(item)
            time.sleep(0.003)
    finally:
        for s, pipe, _ in pipes:
            pipe.close()
            s.lock.release()


class DisplaySource:
    """A graphic console, by screendump"""
    def __init__(self, screen, label, device):
        self.id = "display-" + label
        self.kind = "display"
        self.label, self.device = label, device
        self.screen = screen
        self.lock = threading.Lock()
        self.last = None
        self.path = os.path.join(screen.session_dir, f"screen-{label}.ppm")

    def picture(self):
        return bool(self.last and not self.last.blank and time.monotonic() - self.last.t < SEEN_FOR)

    @property
    def size(self):
        return (self.last.w, self.last.h, 0) if self.last else None

    def grab(self, max_age=0.0, timeout=3.0):
        with self.lock:
            fr = self.last
            if fr and time.monotonic() - fr.t < max_age:
                return fr
            try:
                args = {"filename": self.path}
                if self.device:
                    args["device"], args["head"] = self.device, 0
                self.screen.qmp().cmd("screendump", **args)
                with open(self.path, "rb") as f:
                    raw = f.read()
            except (OSError, RuntimeError):
                return None
            # P6\n<w> <h>\n255\n
            parts = raw.split(b"\n", 3)
            try:
                if parts[0] != b"P6":
                    return None
                w, h = (int(x) for x in parts[1].split())
                data = parts[3]
            except (IndexError, ValueError):
                return None
            if len(data) < w * h * 3:
                return None
            self.last = Frame(RGB, w, h, data[:w * h * 3])
            return self.last


class Screen:
    """The sources of one session"""
    def __init__(self, session, tap_dir, session_dir, sensors, machine):
        self.session = session
        self.gen = session.gen
        self.tap_dir = tap_dir
        self.session_dir = session_dir
        self.sensors = sensors
        self.machine = machine
        self.isp = {}
        self.displays = None
        self.lock = threading.Lock()
        self.probed = 0.0
        if tap_dir:
            for p in range(PIPES):
                for c in range(CHANS):
                    self.isp[f"isp-{p}-{c}"] = TapSource(tap_dir, p, c)

    def qmp(self):
        q = self.session.qmp
        if not q:
            raise RuntimeError("no QMP")
        return q

    def _consoles(self):
        if self.displays is not None:
            return self.displays
        try:
            q = self.qmp()
            out = {}
            for e in q.cmd("qom-list", path="/backend"):
                if not e["type"].endswith("<qemu-graphic-console>"):
                    continue
                path = "/backend/" + e["name"]
                try:
                    dev = q.cmd("qom-get", path=path, property="device")
                except RuntimeError:
                    dev = ""
                label = os.path.basename(str(dev)) or e["name"].replace("[", "").replace("]", "")
                out[label] = DisplaySource(self, label, os.path.basename(str(dev)) if dev else "")
            self.displays = out
        except (RuntimeError, OSError):
            return {}
        return self.displays

    def source(self, sid):
        if sid in self.isp:
            return self.isp[sid]
        return self._consoles().get(sid[len("display-"):]) if sid.startswith("display-") else None

    def _isp_name(self, s):
        multi = len(self.sensors) > 1
        sensor = self.sensors[s.pipe] if s.pipe < len(self.sensors) else ""
        chan = f"channel {s.chan}" + (f" ({CHAN_NAMES[s.chan]})" if s.chan < len(CHAN_NAMES) else "")
        if multi and sensor:
            # two sensors can be the same model (the QC5's two OS02N10): tell them by number
            who = f"sensor {s.pipe + 1} ({sensor}): "
        else:
            who = f"{sensor or 'pipe ' + str(s.pipe)}: " if multi or s.pipe else ""
        return f"ISP {who}{chan}"

    def sources(self, refresh=True):
        """What the machine has, and which of it shows a picture now"""
        out = []
        running = self.session.state == "running"
        if self.tap_dir and running:
            if refresh and time.monotonic() - self.probed > 2.0:
                self.probed = time.monotonic()
                probe(list(self.isp.values()))
        # the main and sub channels of each sensor always show; others only once they have made a picture
        want = {f"isp-{p}-{c}" for p in range(max(1, len(self.sensors))) for c in (0, 1)} if self.machine != "ingenic-a1" else set()
        for s in self.isp.values():
            if s.id in want or s.size:
                sz = s.size
                out.append({"id": s.id, "kind": "isp", "name": self._isp_name(s), "w": sz[0] if sz else 0, "h": sz[1] if sz else 0,
                            "fps": round(sz[2], 2) if sz else 0, "picture": s.picture()})
        if running:
            for d in self._consoles().values():
                if refresh:
                    d.grab(max_age=2.5)
                sz = d.size
                out.append({"id": d.id, "kind": "display", "name": "Display: " + DISPLAY_NAMES.get(d.label, d.label),
                            "w": sz[0] if sz else 0, "h": sz[1] if sz else 0, "fps": 0, "picture": d.picture()})
        return {"state": self.session.state, "tap": bool(self.tap_dir), "sources": out}


def header(kind, flags, w, h, sw, sh, seq, n):
    return HDR.pack(MAGIC, kind, flags, w, h, sw, sh, seq & 0xffffffff, n)


def frames(session, screen, sid, width, fps, write, alive=lambda: True):
    """Send frames of one source to write() until the session ends or write() fails"""
    interval = 1.0 / fps
    seq = 0
    nxt = time.monotonic()
    while alive():
        if session.gen != screen.gen or session.state not in ("running", "starting"):
            write(header(NONE, STOPPED, 0, 0, 0, 0, seq, 0))
            return
        src = screen.source(sid)
        if src is None:
            write(header(NONE, NO_SOURCE, 0, 0, 0, 0, seq, 0))
            return
        fr = src.grab(max_age=interval * 0.6) if session.state == "running" else None
        if fr is None:
            if time.monotonic() - getattr(src, "seen", 0.0) < 2.0 and src.kind == "isp":
                continue                      # a missed frame on a running channel: ask again
            write(header(NONE, NO_PICTURE, 0, 0, 0, 0, seq, 0))
            time.sleep(1.0)
            continue
        k = reduce_factor(fr.kind, fr.w, fr.h, width)
        data, w, h = shrink(fr.kind, fr.data, fr.w, fr.h, k) if k > 1 else (fr.data, fr.w, fr.h)
        seq += 1
        write(header(fr.kind, 0, w, h, fr.w, fr.h, seq, len(data)) + data)
        nxt = max(nxt + interval, time.monotonic())
        time.sleep(max(0.0, nxt - time.monotonic()))
