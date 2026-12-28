"""One native QEMU session for the page's "Live (native)" and "Local server" backends.
Stdlib only. Runs qemu-system-mipsel with the fork's Ingenic machines; one session at a
time, started from an image the page uploads or one found in the image directories."""
import atexit, base64, json, os, re, shutil, signal, socket, subprocess, tempfile, threading, time
import screen

# set by serve.py from --qemu and --images
QEMU = "qemu-system-mipsel"
IMAGE_DIRS = []
SCENE_DIRS = []
RAM_MB = {"ingenic-t10": 64, "ingenic-t20": 128, "ingenic-t21": 64, "ingenic-t23": 64,
          "ingenic-t30": 128, "ingenic-t31": 128, "ingenic-t32": 256, "ingenic-t33": 256,
          "ingenic-t40": 256, "ingenic-t41": 256, "ingenic-a1": 256}
NAND_ID, NAND_SIZE = 0xc851, 128 << 20
UART_CAP = 8 << 20
ISP_CAP = 24 << 20
# ISP and sensor trace events; the reads are most of a log and say little the writes do not
ISP_TRACE = ["-msg", "timestamp=on", "-trace", "ingenic_isp_*", "-trace", "ingenic_t20_isp_*",
             "-trace", "ingenic_t30_ncu_*", "-trace", "image_sensor_*", "-trace", "-ingenic_isp_read",
             "-trace", "-ingenic_t20_isp_read", "-trace", "-ingenic_t30_ncu_read", "-trace", "-image_sensor_read"]


def list_images():
    """Each *.bin in the image directories; the id is "<directory name>/<file>"."""
    out = []
    for d in IMAGE_DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            path = os.path.join(d, n)
            if n.endswith(".bin") and os.path.isfile(path):
                out.append({"id": f"{os.path.basename(os.path.normpath(d))}/{n}", "size": os.path.getsize(path), "path": path})
    return out


def image_path(image_id):
    for img in list_images():
        if img["id"] == image_id:
            return img["path"]
    return None


def list_scenes():
    """Each *.y4m in the scene directories (--scenes); the id is "<directory name>/<file>"."""
    out = []
    for d in SCENE_DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            path = os.path.join(d, n)
            if n.endswith(".y4m") and os.path.isfile(path):
                out.append({"id": f"{os.path.basename(os.path.normpath(d))}/{n}", "size": os.path.getsize(path), "path": path})
    return out


def scene_path(scene_id):
    for s in list_scenes():
        if s["id"] == scene_id:
            return s["path"]
    return None


def soc_device(machine):
    return {"ingenic-t40": "ingenic-t40", "ingenic-t41": "ingenic-t40", "ingenic-a1": "ingenic-a1"}.get(machine, "ingenic-t31")


def sfc_device(machine):
    return "ingenic-a1-sfc" if machine in ("ingenic-t40", "ingenic-t41", "ingenic-a1") else "ingenic-t31-sfc"


def screen_dumps(d):
    try:
        return [n for n in os.listdir(d) if n.startswith("screen-")]
    except OSError:
        return []


class Stream:
    """Append-only byte log that readers follow by offset."""
    def __init__(self, cap=UART_CAP):
        self.buf = bytearray()
        self.base = 0          # offset of buf[0]
        self.cap = cap
        self.cv = threading.Condition()
        self.closed = False

    def push(self, data):
        with self.cv:
            self.buf += data
            if len(self.buf) > self.cap:
                cut = len(self.buf) - self.cap
                del self.buf[:cut]
                self.base += cut
            self.cv.notify_all()

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()

    def read(self, off, timeout):
        """(data, new_offset, closed); waits up to timeout for news."""
        with self.cv:
            if off + 0 >= self.base + len(self.buf) and not self.closed:
                self.cv.wait(timeout)
            off = max(off, self.base)
            data = bytes(self.buf[off - self.base:])
            return data, off + len(data), self.closed and not data


class Qmp:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(path)
        self.f = self.sock.makefile("rw", encoding="utf-8", newline="\n")
        self.lock = threading.Lock()
        self.f.readline()
        self.cmd("qmp_capabilities")

    def cmd(self, name, **args):
        with self.lock:
            self.f.write(json.dumps({"execute": name, "arguments": args}) + "\n")
            self.f.flush()
            while True:
                line = self.f.readline()
                if not line:
                    raise RuntimeError("QMP closed")
                obj = json.loads(line)
                if "return" in obj:
                    return obj["return"]
                if "error" in obj:
                    raise RuntimeError(obj["error"].get("desc", "QMP error"))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def spi_nand(data):
    return len(data) > 8 and data[:4] == b"\x06\x05\x04\x03" and data[8] == 0


USB_WIFI = {"aic8800", "aic8800d80", "aic8800dc", "aic8800dw", "atbm6012b", "atbm6012bx", "atbm6032",
            "atbm6132u", "atbm6062u", "atbm6062cu", "atbm6132cu", "mt7601u", "rtl8188fu", "rtl8188eu",
            "rtl8733bu", "ssv6155p", "ssv6355", "swt6621s", "txw901u", "wq9001", "ws73v100"}


class Session:
    def __init__(self):
        self.lock = threading.RLock()
        self.proc = None
        self.state = "idle"
        self.error = ""
        self.uart = Stream()
        self.gpio = Stream(cap=4 << 20)
        self.tcu = Stream(cap=4 << 20)
        self.pwm = Stream(cap=4 << 20)
        self.isp = Stream(cap=ISP_CAP)
        self.gen = 0
        self.bootrom = b""
        self.dir = None
        self.qmp = None
        self.active = None
        self.t_cont = 0.0
        self.info = {}
        self.log = None
        self.socks = None
        self.screen = None
        self.tap_dir = None
        atexit.register(self.stop)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._on_signal)

    def _on_signal(self, signum, _frame):
        self.stop()
        raise SystemExit(0)

    def start(self, data, machine, variant, name, sensor="", bus="", bootpins="", wifi="", ssid="", psk="", isp=False,
              tap=False, scene="", info=False, sensor2="", bus2=""):
        with self.lock:
            self.stop()
            if not shutil.which(QEMU):
                raise RuntimeError(f"{QEMU} not found; start the server with --qemu PATH")
            if machine not in RAM_MB:
                raise ValueError(f"unknown machine {machine!r}")
            if variant and not re.fullmatch(r"[a-z0-9]+", variant):
                raise ValueError("bad variant")
            if sensor and not (re.fullmatch(r"[a-z0-9]+", sensor) and re.fullmatch(r"i2c[0-3]", bus)):
                raise ValueError("bad sensor or bus")
            if bootpins and not re.fullmatch(r"0x[0-9a-f]{8}", bootpins):
                raise ValueError("bad boot pins")
            if sensor2 and not (re.fullmatch(r"[a-z0-9]+", sensor2) and re.fullmatch(r"i2c[0-3]", bus2) and sensor):
                raise ValueError("bad second sensor or bus")
            scene_file = ""
            if scene:
                scene_file = scene_path(scene)
                if not scene_file:
                    raise ValueError("unknown scene")
                if not sensor:
                    raise ValueError("a scene needs a sensor")
            if wifi and not (re.fullmatch(r"[a-z0-9-]{3,24}", wifi) and 0 < len(ssid) <= 32
                             and (not psk or 8 <= len(psk) <= 63) and (ssid + psk).isprintable()):
                raise ValueError("bad Wi-Fi chip, SSID or password")
            self.uart, self.gpio = Stream(), Stream(cap=4 << 20)
            self.tcu, self.pwm = Stream(cap=4 << 20), Stream(cap=4 << 20)
            self.isp = Stream(cap=ISP_CAP)
            self.gen += 1
            self.state, self.error, self.active = "starting", "", None
            self.info = {"machine": machine, "variant": variant, "image": name, "tap": bool(tap)}
            base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
            self.dir = tempfile.mkdtemp(prefix="qemu-web-", dir=base)
            p = lambda leaf: os.path.join(self.dir, leaf)
            flash = p("flash.bin")
            nand = spi_nand(data)
            with open(flash, "wb") as f:
                f.write(data)
                if nand:
                    if len(data) > NAND_SIZE:
                        raise ValueError("image larger than the emulated SPI NAND")
                    f.write(b"\xff" * (NAND_SIZE - len(data)))
            argv = [QEMU, "-M", machine, "-display", "none", "-S",
                    "-qmp", f"unix:{p('qmp')},server=on,wait=off",
                    "-drive", f"file={flash},format=raw,if=none,id=flash0"]
            for n in (0, 1):
                argv += ["-chardev", f"socket,id=uart{n},path={p(f'uart{n}.sock')},server=on,wait=off",
                         "-serial", f"chardev:uart{n}"]
            argv += ["-m", f"{RAM_MB[machine]}M"]
            for model, sbus, inp in ((sensor, bus, 0), (sensor2, bus2, 1)):
                if model:
                    dev = f"image-sensor,model={model},bus={sbus},stamp=on"
                    if inp:
                        dev += f",input={inp}"
                    if scene_file:
                        dev += ",scene=" + scene_file.replace(",", ",,")
                    argv += ["-device", dev + (",info=on" if info else "")]
            tap_dir = None
            if tap:
                # FIFOs in the private directory: QEMU writes one only while a reader has it open
                tap_dir = p("tap")
                screen.make_tap(tap_dir)
                argv += screen.tap_args(machine, tap_dir)
            if self.bootrom:
                with open(p("bootrom.bin"), "wb") as f:
                    f.write(self.bootrom)
                # the bootrom reads its boot source from PC[1:0]; all high (the default) is USB
                argv += ["-bios", p("bootrom.bin"), "-global", f"ingenic-gpio.in-pc={bootpins or '0xfffffffd'}"]
            if variant:
                argv += ["-global", f"{soc_device(machine)}.soc-variant={variant}"]
            if nand:
                argv += ["-global", f"{sfc_device(machine)}.nand-id={NAND_ID:#x}"]
            argv += ["-chardev", f"file,id=gpiotrace,path={p('gpio.jsonl')}",
                     "-global", "ingenic-gpio.trace=gpiotrace",
                     "-chardev", f"file,id=tcutrace,path={p('tcu.jsonl')}",
                     "-global", "ingenic-tcu.trace=tcutrace",
                     "-chardev", f"file,id=pwmtrace,path={p('pwm.jsonl')}",
                     "-global", "ingenic-pwm.trace=pwmtrace",
                     # user-mode networking: the Ethernet MAC takes n0, a Wi-Fi access point w0
                     "-netdev", "user,id=n0"]
            if wifi:
                q = lambda v: v.replace(",", ",,")
                usb = wifi in USB_WIFI
                dev = f"{wifi},bus={'usb-bus.0,port=1' if usb else 'msc1'},netdev=w0,ssid={q(ssid)}"
                argv += ["-netdev", "user,id=w0", "-device", dev + (f",psk={q(psk)}" if psk else "")]
            if isp:
                argv += ISP_TRACE + ["-D", p("isp.log")]
            self.log = open(p("qemu.log"), "wb")
            try:
                self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=self.log,
                                             stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                self.state, self.error = "error", str(e)
                raise RuntimeError(f"could not run {QEMU}: {e}") from e
            self.info["pid"] = self.proc.pid
            self.tap_dir = tap_dir
            self.screen = screen.Screen(self, tap_dir, self.dir, [m for m in (sensor, sensor2) if m], machine)
            gen = self.gen
            threading.Thread(target=self._run, args=(gen, self.proc, self.uart, [("gpio.jsonl", self.gpio), ("tcu.jsonl", self.tcu), ("pwm.jsonl", self.pwm), ("isp.log", self.isp)], self.dir), daemon=True).start()

    def _fail(self, gen, msg):
        with self.lock:
            if gen == self.gen:
                self.state, self.error = "error", msg

    def _run(self, gen, proc, uart, files, d):
        p = lambda leaf: os.path.join(d, leaf)
        try:
            t0 = time.time()
            while not os.path.exists(p("qmp")):
                if proc.poll() is not None:
                    log = self._qemu_log(d)
                    if "x-frame-tap" in log:
                        return self._fail(gen, "this QEMU has no frame tap (ingenic-0.7.44 or later has it): untick Screen tap and Start again. " + log[-200:])
                    return self._fail(gen, "QEMU exited: " + log)
                if time.time() - t0 > 20:
                    return self._fail(gen, "QEMU did not start")
                time.sleep(0.05)
            qmp = Qmp(p("qmp"))
            with self.lock:
                if gen != self.gen:
                    return
                self.qmp = qmp
            socks = []
            for n in (0, 1):
                while not os.path.exists(p(f"uart{n}.sock")):
                    time.sleep(0.05)
                s = socket.socket(socket.AF_UNIX)
                s.connect(p(f"uart{n}.sock"))
                socks.append(s)
                threading.Thread(target=self._read_uart, args=(gen, n, s, uart), daemon=True).start()
            self.socks = socks
            for leaf, stream in files:
                threading.Thread(target=self._read_lines, args=(gen, p(leaf), stream, proc), daemon=True).start()
            qmp.cmd("cont")
            with self.lock:
                if gen == self.gen:
                    self.t_cont = time.monotonic()
                    self.state = "running"
            proc.wait()
            with self.lock:
                if gen == self.gen and self.state == "running":
                    self.state = "stopped"
            uart.close()
            for _, stream in files:
                stream.close()
        except Exception as e:  # noqa: BLE001 - reported to the page
            # QEMU's own words, if it is the one that went away: a refused QMP socket says nothing
            log = self._qemu_log(d) if proc.poll() is not None else ""
            self._fail(gen, "QEMU exited: " + log if log else str(e))

    @staticmethod
    def _qemu_log(d):
        try:
            return open(os.path.join(d, "qemu.log"), errors="replace").read()[-600:]
        except OSError:
            return ""

    def _read_uart(self, gen, n, sock, uart):
        try:
            while True:
                data = sock.recv(4096)
                if not data:
                    return
                with self.lock:
                    if gen != self.gen:
                        return
                    if self.active is None:
                        self.active = n
                    if self.active != n:
                        continue
                uart.push(data)
        except OSError:
            pass

    def _read_lines(self, gen, path, stream, proc):
        pos, tail = 0, b""
        while gen == self.gen:
            try:
                with open(path, "rb") as f:
                    f.seek(pos)
                    data = f.read()
            except OSError:
                data = b""
            if data:
                pos += len(data)
                tail += data
                *lines, tail = tail.split(b"\n")
                for l in lines:
                    if l:
                        stream.push(l + b"\n")
            elif proc.poll() is not None:
                return
            time.sleep(0.03)

    def write_uart(self, data):
        with self.lock:
            n = 1 if self.active is None else self.active
            socks = getattr(self, "socks", None)
        if socks and self.state == "running":
            socks[n].sendall(data)

    def reset(self):
        if not self.qmp:
            raise RuntimeError("no session")
        self.qmp.cmd("system_reset")
        self.t_cont = time.monotonic()

    def drive(self, pin, level):
        m = re.fullmatch(r"P([A-F])(\d+)", pin)
        if not m or not self.qmp or int(m[2]) > 31 or level not in (0, 1):
            raise ValueError("bad pin")
        prop = f"in-p{m[1].lower()}"
        path = "/machine/soc/gpio"
        cur = self.qmp.cmd("qom-get", path=path, property=prop)
        bit = 1 << int(m[2])
        self.qmp.cmd("qom-set", path=path, property=prop, value=(cur & ~bit) | (bit if level else 0))

    def status(self):
        with self.lock:
            st = {"state": self.state, "error": self.error, **self.info}
            if self.state == "running":
                st["guestNs"] = int((time.monotonic() - self.t_cont) * 1e9)
            return st

    def stop(self):
        with self.lock:
            self.gen += 1
            proc, d, qmp = self.proc, self.dir, self.qmp
            self.proc = self.dir = self.qmp = None
            self.socks = None
            tap_dir, self.tap_dir, self.screen = self.tap_dir, None, None
            if self.state not in ("idle",):
                self.state = "stopped" if self.state != "error" else "error"
        if qmp:
            qmp.close()
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc:
            for stream in (self.uart, self.gpio, self.tcu, self.pwm, self.isp):
                stream.close()
            with self.lock:
                if self.log:
                    self.log.close()
                    self.log = None
        if tap_dir:
            screen.remove_tap(tap_dir)
        if d:
            for leaf in ("flash.bin", "qmp", "uart0.sock", "uart1.sock", "gpio.jsonl", "tcu.jsonl", "pwm.jsonl", "isp.log", "bootrom.bin", "qemu.log", *screen_dumps(d)):
                try:
                    os.unlink(os.path.join(d, leaf))
                except OSError:
                    pass
            try:
                os.rmdir(d)
            except OSError:
                pass
