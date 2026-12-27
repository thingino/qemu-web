// The Screen tab: the picture of a camera's ISP channel, or of a display output, from the
// Local server's /api/screen. Frames come over one fetch stream (22-byte header, then
// planar YUV 4:2:0 or RGB pixels); the stream is open only while the tab is open and the page
// visible, so a closed tab costs the server and the guest nothing.
const HDR = 22;
const KIND = { NONE: 0, I420: 1, RGB: 2 };
const FLAG = { NO_PICTURE: 1, STOPPED: 2, NO_SOURCE: 3 };

const fmtRate = (b) => (b >= 1e6 ? (b / 1e6).toFixed(1) + ' MB/s' : Math.round(b / 1e3) + ' kB/s');

export class ScreenPanel {
  // els: { card, toggle, body, src, fps, width, still, canvas, note, info }; store: get/set
  constructor(els, store) {
    this.els = els;
    this.store = store;
    this.backend = null;       // a NativeBackend of a server, or null (browser-run modes)
    this.mode = '';            // 'remote' | 'native' | other backend names
    this.state = 'idle';
    this.tap = true;
    this.open = store.get('screen.open') === '1';
    this.sources = [];
    this.chosen = store.get('screen.src') || '';
    this.userPicked = !!this.chosen;
    this.ac = null;            // the stream's abort controller
    this.watching = '';        // source id of the open stream
    this.pending = null;       // newest frame not drawn yet
    this.stats = [];           // [time, bytes] of recent frames
    this.pollTimer = null;
    this.ctx = els.canvas.getContext('2d');
    this.img = null;
    if (store.get('screen.fps')) els.fps.value = store.get('screen.fps');
    if (store.get('screen.w')) els.width.value = store.get('screen.w');
    els.toggle.onclick = () => this.setOpen(!this.open);
    els.src.onchange = () => { this.chosen = els.src.value; this.userPicked = true; this.store.set('screen.src', this.chosen); this.restart(); };
    els.fps.onchange = () => { this.store.set('screen.fps', els.fps.value); this.restart(); };
    els.width.onchange = () => { this.store.set('screen.w', els.width.value); this.restart(); };
    els.still.onclick = () => this.saveStill();
    document.addEventListener('visibilitychange', () => this.sync());
    this.render();
  }

  setOpen(v) {
    this.open = v;
    this.store.set('screen.open', v ? '1' : '0');
    this.sync();
  }

  // The app tells the panel which backend is chosen and what the machine is doing
  configure({ backend, mode, state, tap }) {
    const changed = backend !== this.backend || state !== this.state || mode !== this.mode || tap !== this.tap;
    this.backend = backend; this.mode = mode; this.state = state; this.tap = tap !== false;
    if (changed) this.sync();
  }

  get usable() { return !!this.backend && (this.mode === 'remote' || this.mode === 'native'); }
  get live() { return this.usable && (this.state === 'running' || this.state === 'starting'); }

  sync() {
    const want = this.open && this.live && !document.hidden;
    if (want) {
      if (!this.pollTimer) { this.poll(); this.pollTimer = setInterval(() => this.poll(), 2500); }
    } else {
      clearInterval(this.pollTimer); this.pollTimer = null;
      this.stop();
    }
    this.render();
  }

  async poll() {
    if (this.polling) return;
    this.polling = true;
    try {
      const j = await this.backend.screenSources();
      if (j === null) { this.sources = []; this.error = 'This server has no Screen support: update tools/serve.py.'; }
      else { this.sources = j.sources; this.error = ''; if (j.tap === false) this.tap = false; }
    } catch (e) { this.error = e.message; }
    this.polling = false;
    this.pick();
    this.fillSelect();
    this.render();
  }

  // Keep the chosen source; otherwise the first with a picture, so a tab opened early finds the video when it starts
  pick() {
    const have = (id) => this.sources.find((s) => s.id === id);
    if (this.userPicked && have(this.chosen)) return this.ensureStream();
    const first = this.sources.find((s) => s.picture) || (have(this.chosen) ? have(this.chosen) : this.sources[0]);
    if (first && first.id !== this.chosen) { this.chosen = first.id; }
    this.ensureStream();
  }

  ensureStream() {
    const s = this.sources.find((x) => x.id === this.chosen);
    if (!s) { this.stop(); return; }
    // a source with no picture yet is also attached: its first frame turns the note into the picture
    if (this.watching !== this.chosen || !this.ac) this.start();
  }

  fillSelect() {
    const sel = this.els.src;
    const sig = this.sources.map((s) => `${s.id}|${s.name}|${s.w}x${s.h}|${s.picture}`).join(';') + '|' + this.chosen;
    if (sig === this.lastSig) return;
    this.lastSig = sig;
    sel.textContent = '';
    for (const s of this.sources) {
      const o = document.createElement('option');
      o.value = s.id;
      const size = s.w ? ` ${s.w}x${s.h}` : '';
      o.textContent = `${s.name}${size}${s.picture ? '' : ' (no video yet)'}`;
      sel.add(o);
    }
    sel.value = this.chosen;
    sel.disabled = !this.sources.length;
  }

  restart() { this.stop(); this.ensureStream(); this.render(); }

  stop() {
    if (this.ac) this.ac.abort();
    this.ac = null; this.watching = ''; this.pending = null; this.stats = [];
  }

  async start() {
    this.stop();
    if (!this.chosen) return;
    const ac = this.ac = new AbortController();
    this.watching = this.chosen;
    this.note = ''; this.hasPicture = false;
    const width = this.els.width.value, fps = this.els.fps.value;
    try {
      const rd = await this.backend.screenStream(this.chosen, width, fps, ac.signal);
      const src = new Taker(rd);
      for (;;) {
        const hb = await src.take(HDR);
        if (!hb) break;
        const hdr = parseHeader(hb);
        if (!hdr) throw new Error('not a Screen stream');
        const px = hdr.len ? await src.take(hdr.len) : new Uint8Array(0);
        if (!px) break;
        this.onFrame(hdr, px);
      }
    } catch (e) {
      if (ac.signal.aborted) return;
      this.error = e.message;
    }
    if (this.ac === ac) { this.ac = null; this.watching = ''; this.note = this.live ? 'The picture stopped; reconnecting' : ''; this.render(); setTimeout(() => { if (!this.ac && this.open && this.live) this.ensureStream(); }, 1500); }
  }

  onFrame(h, px) {
    if (h.kind === KIND.NONE) {
      this.note = h.flags === FLAG.STOPPED ? 'QEMU stopped.' : h.flags === FLAG.NO_SOURCE ? 'The server has no such source.' : 'No video yet on this source.';
      this.hasPicture = false;
      this.render();
      return;
    }
    this.pending = { h, px };
    this.stats.push([performance.now(), HDR + h.len]);
    if (!this.raf) this.raf = requestAnimationFrame(() => this.paint());
  }

  paint() {
    this.raf = 0;
    const f = this.pending;
    if (!f) return;
    this.pending = null;
    const { h, px } = f, c = this.els.canvas;
    if (c.width !== h.w || c.height !== h.h) { c.width = h.w; c.height = h.h; this.img = null; }
    if (!this.img) this.img = this.ctx.createImageData(h.w, h.h);
    if (h.kind === KIND.I420) drawI420(this.img, px, h.w, h.h); else drawRGB(this.img, px, h.w, h.h);
    this.ctx.putImageData(this.img, 0, 0);
    this.hasPicture = true; this.note = ''; this.frame = h;
    const now = performance.now();
    while (this.stats.length > 1 && now - this.stats[0][0] > 2500) this.stats.shift();
    this.render();
  }

  saveStill() {
    if (!this.hasPicture) return;
    this.els.canvas.toBlob((b) => {
      if (!b) return;
      const a = document.createElement('a');
      a.href = URL.createObjectURL(b);
      a.download = `thingino-${this.chosen}-${new Date().toISOString().replace(/[:.]/g, '-')}.png`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    }, 'image/png');
  }

  // what the person should read right now
  message() {
    if (!this.usable) return this.mode === 'wasm' || this.mode === 'replay'
      ? 'The Screen tab needs the Local server: pick "Local server" as the backend and run QEMU on your own machine. The browser-run QEMU has no picture to show.'
      : 'The Screen tab needs the Local server.';
    if (this.state === 'idle') return 'Start a machine to see its picture.';
    if (this.state === 'stopped') return 'QEMU stopped.';
    if (this.state === 'error') return 'QEMU stopped with an error.';
    if (this.error) return this.error;
    if (!this.tap && !this.sources.some((s) => s.kind === 'display')) return 'This session was started without the screen tap. Tick "Screen" in the start form and Start again.';
    if (!this.sources.length) return 'No video yet: the guest has not started its video streamer.';
    const s = this.sources.find((x) => x.id === this.chosen);
    if (s && !this.hasPicture) return this.note || (s.picture ? 'Waiting for the next frame.' : `No video yet on ${s.name}.`);
    return this.note;
  }

  render() {
    const e = this.els;
    e.toggle.textContent = this.open ? 'Hide' : 'Show';
    e.toggle.setAttribute('aria-expanded', String(this.open));
    e.body.hidden = !this.open;
    const showPic = this.open && this.live && this.hasPicture && !(this.note && /stopped/.test(this.note));
    e.canvas.hidden = !showPic;
    const msg = this.open ? this.message() : '';
    e.note.textContent = showPic && !msg ? '' : msg;
    e.note.hidden = !e.note.textContent;
    e.still.disabled = !showPic;
    e.src.disabled = !this.sources.length || !this.live;
    if (showPic && this.frame) {
      const h = this.frame, span = this.stats.length > 1 ? (this.stats.at(-1)[0] - this.stats[0][0]) / 1000 : 0;
      const n = this.stats.length - 1;
      const bytes = this.stats.slice(1).reduce((a, x) => a + x[1], 0);
      const shown = h.sw !== h.w ? `${h.sw}x${h.sh} scaled to ${h.w}x${h.h}` : `${h.w}x${h.h}`;
      e.info.textContent = `${shown}` + (span > 0.3 ? `, ${(n / span).toFixed(1)} frames/s, ${fmtRate(bytes / span)}` : '');
    } else e.info.textContent = '';
  }
}

// Whole byte counts out of a fetch body's chunks
class Taker {
  constructor(rd) { this.rd = rd; this.chunks = []; this.len = 0; }
  async take(n) {
    while (this.len < n) {
      const { done, value } = await this.rd.read();
      if (done) return null;
      this.chunks.push(value); this.len += value.length;
    }
    const out = new Uint8Array(n);
    let o = 0;
    while (o < n) {
      const c = this.chunks[0], k = Math.min(c.length, n - o);
      out.set(c.subarray(0, k), o); o += k;
      if (k === c.length) this.chunks.shift(); else this.chunks[0] = c.subarray(k);
    }
    this.len -= n;
    return out;
  }
}

function parseHeader(b) {
  if (b[0] !== 0x51 || b[1] !== 0x53 || b[2] !== 0x46 || b[3] !== 0x31) return null;
  const v = new DataView(b.buffer, b.byteOffset, HDR);
  return { kind: b[4], flags: b[5], w: v.getUint16(6, true), h: v.getUint16(8, true), sw: v.getUint16(10, true), sh: v.getUint16(12, true), seq: v.getUint32(14, true), len: v.getUint32(18, true) };
}

// BT.601 limited range: what the ISP's NV12 and a camera's stream mean by YUV
function drawI420(img, d, w, h) {
  const out = new Uint32Array(img.data.buffer);
  const us = w * h, cw = w >> 1, vs = us + cw * (h >> 1);
  for (let y = 0; y < h; y++) {
    const yr = y * w, cr = (y >> 1) * cw;
    for (let x = 0; x < w; x++) {
      const c = (d[yr + x] - 16) * 298 + 128;
      const u = d[us + cr + (x >> 1)] - 128, v = d[vs + cr + (x >> 1)] - 128;
      let r = (c + 409 * v) >> 8, g = (c - 100 * u - 208 * v) >> 8, b = (c + 516 * u) >> 8;
      r = r < 0 ? 0 : r > 255 ? 255 : r; g = g < 0 ? 0 : g > 255 ? 255 : g; b = b < 0 ? 0 : b > 255 ? 255 : b;
      out[yr + x] = 0xff000000 | (b << 16) | (g << 8) | r;
    }
  }
}

function drawRGB(img, d, w, h) {
  const out = new Uint32Array(img.data.buffer);
  for (let i = 0, j = 0, n = w * h; i < n; i++, j += 3) out[i] = 0xff000000 | (d[j + 2] << 16) | (d[j + 1] << 8) | d[j];
}
