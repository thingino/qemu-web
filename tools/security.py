"""Who may drive the server: browser-origin allowlist, DNS-rebinding Host check and
an optional token. Standard library only.

A web page the operator visits is a client of this server, so an Origin that is present
is checked against a list and the answer names that origin, never "*". An absent Origin
is allowed: browsers attach one to every cross-origin request, non-browser clients send
none."""
import hashlib, hmac, ipaddress, secrets, sys, threading, time
from urllib.parse import urlsplit

OFFICIAL = ("https://thingino.github.io", "https://qemu.thingino.com")
LOOPBACK = ("localhost", "127.0.0.1", "[::1]")
FIRST_PAUSE, MAX_PAUSE, TRACKED = 0.2, 2.0, 1024


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def normalise_origin(value):
    v = value.strip().lower()
    u = urlsplit(v)
    if u.scheme not in ("http", "https") or not u.netloc or v != f"{u.scheme}://{u.netloc}":
        raise ValueError(f"{value!r} is not an origin; write https://host or http://host:port")
    return v


def is_loopback_origin(folded):
    u = urlsplit(folded)
    if u.scheme not in ("http", "https"):
        return False
    try:
        u.port
    except ValueError:
        return False
    host = f"[{u.hostname}]" if ":" in (u.hostname or "") else u.hostname
    return host in LOOPBACK


class Origins:
    def __init__(self, extra=()):
        self.extra = [normalise_origin(o) for o in extra]

    def decide(self, header):
        """("absent"|"allowed"|"refused", origin as sent)"""
        origin = (header or "").strip()
        if not origin:
            return "absent", ""
        folded = origin.lower()
        if folded != "null" and (folded in OFFICIAL or folded in self.extra or is_loopback_origin(folded)):
            return "allowed", origin
        return "refused", origin

    def describe(self):
        return ", ".join(list(OFFICIAL) + self.extra + ["http(s) on localhost, 127.0.0.1 or [::1], any port"])


class Hosts:
    """Host header check against DNS rebinding: a rebound page is same-origin and sends no
    Origin on a GET. IP literals, localhost, single-label and .local names pass."""
    def __init__(self, extra=()):
        self.extra = {h.lower() for h in extra}

    def ok(self, header):
        h = (header or "").strip().lower()
        if h.startswith("["):
            return "]" in h
        name = h.rpartition(":")[0] if h.count(":") == 1 else h
        if name in self.extra or h in self.extra:
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
        return bool(name) and (name == "localhost" or "." not in name or name.endswith(".local"))


class Auth:
    def __init__(self, token=None):
        self.token = token
        self.digest = hashlib.sha256(token.encode()).digest() if token else None
        self.failures = {}
        self.lock = threading.Lock()

    @property
    def required(self):
        return self.digest is not None

    def check(self, presented, peer):
        """True when the request may proceed; every rejection is logged."""
        if not self.required:
            return True
        # digests have equal length, so the compare leaks neither content nor length
        ok = presented is not None and hmac.compare_digest(hashlib.sha256(presented.encode()).digest(), self.digest)
        with self.lock:
            if ok:
                self.failures.pop(peer, None)
                return True
            if len(self.failures) >= TRACKED and peer not in self.failures:
                self.failures.clear()
            n = self.failures[peer] = self.failures.get(peer, 0) + 1
        log(f"auth rejected: {peer}: " + ("no token was presented" if presented is None else "the token did not match"))
        time.sleep(pause_of(n))
        return False


def pause_of(consecutive):
    return min(FIRST_PAUSE * (1 << min(max(consecutive - 1, 0), 16)), MAX_PAUSE)


def make_token():
    return secrets.token_urlsafe(16)
