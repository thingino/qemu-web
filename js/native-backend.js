import { Backend } from './backend.js';

export const DEFAULT_PORT = 8099;

// Accept host, host:port, an IPv6 literal, or http(s)://host[:port]; returns the
// api/ base URL. A bare host gets DEFAULT_PORT.
export function normalizeServer(input) {
  let v = (input || '').trim().replace(/^ws(s?):\/\//, 'http$1://').replace(/\/+$/, '').replace(/\/api$/, '');
  if (!v) return '';
  if (!/^https?:\/\//.test(v)) {
    // two or more colons is an unbracketed IPv6 literal (a port needs [addr]:port)
    if (v.indexOf(':') !== v.lastIndexOf(':') && v[0] !== '[') v = '[' + v + ']';
    v = 'http://' + v;
    const u = new URL(v);
    if (!u.port) u.port = DEFAULT_PORT;
    return u.origin + '/api/';
  }
  return new URL(v).origin + '/api/';
}

const isLoopback = (h) => h === 'localhost' || h === '[::1]' || /^127\./.test(h);

// What went wrong reaching a server, in words that say what to do
export class ServerError extends Error {
  constructor(kind, message) { super(message); this.kind = kind; }
}

function failure(r, hadToken, err) {
  if (!r) {
    const https = location.protocol === 'https:';
    return new ServerError('network', 'Could not reach the server (' + (err?.message || 'network error') + '). Check that it is running'
      + ' and, for another machine, started with --bind 0.0.0.0 and not blocked by a firewall.'
      + (https ? ' This page is https, so the browser must allow it to reach a plain http server: Chrome and Edge ask once for "local network access" (allow it; it can be changed under the lock icon, Site settings); Firefox and Safari only allow http://localhost on this same machine.' : '')
      + ' If the server is up, it may refuse this page\'s origin (' + location.origin + '): start it with --allow-origin ' + location.origin + '.');
  }
  if (r.status === 403) return new ServerError('origin', 'The server refuses this page\'s origin (' + location.origin + '). Start it with --allow-origin ' + location.origin + '.');
  if (r.status === 401) return new ServerError('token', hadToken ? 'The server refused the token.' : 'The server needs a token: enter the one it printed at start.');
  if (r.status === 421) return new ServerError('host', 'The server refuses that host name; use its IP address or start it with --allow-host NAME.');
  return new ServerError('http', 'The server answered HTTP ' + r.status + '.');
}

// Talks to tools/serve.py's /api (a native QEMU): fetch streams for the UART, pin (GPIO,
// timer unit, PWM) and ISP trace output, POSTs for keystrokes, reset and pin drives.
// base is a relative path on the page's own origin ('api/') or the absolute URL of a
// server elsewhere. fetch() rather than EventSource or WebSocket: it can carry the
// token header, and with targetAddressSpace Chrome lets an https page reach a plain
// http LAN server after a one-time permission.
export class NativeBackend extends Backend {
  constructor(base = 'api/', token = '') {
    super();
    this.base = base;
    this.token = token;
    const u = new URL(base, location.href);
    this.cross = u.origin !== location.origin;
    // 'local' is the LAN; loopback needs no declaration (it is a secure context already)
    this.space = this.cross && !isLoopback(u.hostname) ? 'local' : '';
    this.aborts = [];
    this.poll = null;
    this.misses = 0;
    this.q = Promise.resolve();
  }

  static request(base, token, path, init = {}) {
    return new NativeBackend(base, token).req(path, init);
  }

  req(path, init = {}) {
    const o = { ...init, headers: { ...init.headers }, cache: 'no-store' };
    if (this.token) o.headers['X-Auth-Token'] = this.token;
    if (this.space) o.targetAddressSpace = this.space;
    return fetch(this.base + path, o);
  }

  // The server's status, or a ServerError saying why not
  static async probe(base, token = '') {
    let r;
    try { r = await NativeBackend.request(base, token, 'status'); } catch (e) { throw failure(null, !!token, e); }
    if (!r.ok) throw failure(r, !!token);
    return r.json();
  }

  static async available(base = 'api/') {
    try { return (await fetch(base + 'status')).ok; } catch { return false; }
  }

  async images() {
    const r = await this.req('images');
    if (!r.ok) throw failure(r, !!this.token);
    return r.json();
  }

  async scenes() {
    const r = await this.req('scenes');
    return r.ok ? r.json() : [];
  }

  // What the Screen tab can show now; null when the server does not know the Screen API
  async screenSources(signal) {
    const r = await this.req('screen/sources', { signal });
    if (r.status === 404) return null;
    if (!r.ok) throw failure(r, !!this.token);
    return r.json();
  }

  // A stream of frames (see tools/screen.py for the 22-byte frame header)
  async screenStream(src, width, fps, signal) {
    const r = await this.req('screen/stream?' + new URLSearchParams({ src, w: width, fps }), { signal });
    if (!r.ok) throw failure(r, !!this.token);
    return r.body.getReader();
  }

  async post(path, body, type = 'application/octet-stream') {
    let r;
    try { r = await this.req(path, { method: 'POST', body, headers: { 'Content-Type': type } }); } catch (e) { throw failure(null, !!this.token, e); }
    let j = {};
    try { j = await r.json(); } catch { /* no JSON body */ }
    if (!r.ok) throw r.status === 401 || r.status === 403 || r.status === 421 ? failure(r, !!this.token) : new Error(j.error || 'HTTP ' + r.status);
    return j;
  }

  // options.serverImage names an image the server lists; otherwise the bytes are uploaded
  async start(image, machine, options = {}) {
    this.closeAll();
    this.status('starting', { message: 'starting QEMU on the server' });
    this.misses = 0;
    const sensor = options.sensor ? { sensor: options.sensor.model, bus: options.sensor.bus } : {};
    if (options.bootPins) sensor.bootpins = options.bootPins;
    if (options.isp) sensor.isp = '1';
    sensor.tap = options.tap ? '1' : '0';
    if (options.scene) sensor.scene = options.scene;
    if (options.info) sensor.info = '1';
    if (options.sensor2) Object.assign(sensor, { sensor2: options.sensor2.model, bus2: options.sensor2.bus });
    if (options.wifi) Object.assign(sensor, { wifi: options.wifi.chip, ssid: options.wifi.ssid, psk: options.wifi.psk });
    await this.post('bootrom', options.bootrom || new Uint8Array(0));
    const qs = new URLSearchParams({ machine, variant: options.variant || '', name: options.name || 'upload.bin', ...sensor });
    let st;
    if (options.serverImage) {
      st = await this.post('start', JSON.stringify({ image: options.serverImage, machine, variant: options.variant || '', ...sensor }), 'application/json');
    } else {
      if (!image) throw new Error('load an image or pick a server image');
      st = await this.post('start?' + qs, image);
    }
    this.open('uart', (d) => this.emit('uart', Uint8Array.from(atob(d), (c) => c.charCodeAt(0))));
    // a stream event may carry several lines
    const lines = (kind) => (d) => { for (const l of d.split('\n')) if (l) this.emit(kind, l); };
    for (const n of ['gpio', 'tcu', 'pwm']) this.open(n, lines('gpio'));
    if (options.isp) this.open('isp', (d) => this.emit('isp', d));
    this.poll = setInterval(() => this.refresh(), 500);
    this.refresh(st);
  }

  // Follows one server-sent-events stream with fetch: data lines of an event are joined
  // with newlines, and the event "end" closes it.
  async open(name, onData) {
    const ac = new AbortController();
    this.aborts.push(ac);
    try {
      const r = await this.req(name, { signal: ac.signal });
      if (!r.ok) return;
      const rd = r.body.getReader();
      const dec = new TextDecoder();
      let buf = '', ev = '', data = [];
      for (;;) {
        const { done, value } = await rd.read();
        if (done) return;
        buf += dec.decode(value, { stream: true });
        let nl;
        while ((nl = buf.indexOf('\n')) >= 0) {
          const line = buf.slice(0, nl).replace(/\r$/, '');
          buf = buf.slice(nl + 1);
          if (line === '') {
            if (ev === 'end') { ac.abort(); return; }
            if (data.length) onData(data.join('\n'));
            ev = ''; data = [];
          } else if (line.startsWith('data:')) data.push(line.slice(line[5] === ' ' ? 6 : 5));
          else if (line.startsWith('event:')) ev = line.slice(line[6] === ' ' ? 7 : 6);
        }
      }
    } catch { /* aborted or the connection dropped */ }
  }

  async refresh(st) {
    try {
      if (!st) {
        const r = await this.req('status');
        if (!r.ok) throw failure(r, !!this.token);
        st = await r.json();
      }
      this.misses = 0;
    } catch (e) {
      if (++this.misses === 4) this.status('error', { message: 'lost the server: ' + e.message });
      return;
    }
    if (st.state === 'error') this.status('error', { message: st.error });
    else this.status(st.state, { tap: !!st.tap, guestNs: st.guestNs, message: st.state === 'running' ? 'native QEMU, pid ' + st.pid + ' (guest time is wall time since start)' : st.state });
    if (st.state === 'error' || st.state === 'stopped') this.closeStreams();
  }

  closeStreams() {
    clearInterval(this.poll); this.poll = null;
    const old = this.aborts;
    this.aborts = [];
    setTimeout(() => { for (const a of old) a.abort(); }, 1000);
  }

  closeAll() {
    clearInterval(this.poll); this.poll = null;
    for (const a of this.aborts) a.abort();
    this.aborts = [];
  }

  stop(quiet) {
    this.closeAll();
    this.post('stop', '').catch(() => {});
    if (!quiet) this.status('stopped', { message: 'stopped' });
  }

  reset() { this.post('reset', '').catch((e) => this.status('error', { message: e.message })); }

  uartWrite(bytes) {
    this.q = this.q.then(() => this.post('uart', bytes)).catch(() => {});
  }

  gpioDrive(pin, level) {
    this.post('drive', JSON.stringify({ pin, level }), 'application/json').catch((e) => this.status('running', { message: 'drive failed: ' + e.message }));
    return true;
  }
}
