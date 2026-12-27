// The Screen tab, end to end in headless Chrome, with no firmware image and no QEMU: tools/serve.py
// runs a stand-in (fake-qemu.py) that makes the same FIFOs, QMP answers and screendumps, with
// known pictures. Needs python3 and Chrome; nothing is downloaded.
//   node screen.mjs [--shots DIR] [--wide 1400 --narrow 390]
import { spawn } from 'node:child_process';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import puppeteer from 'puppeteer-core';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '../..');
const args = process.argv.slice(2);
const opt = { shots: '', wide: 1400, narrow: 390 };
for (let i = 0; i < args.length; i++) {
  const k = args[i].replace(/^--/, '');
  opt[k] = k === 'shots' ? args[++i] : Number(args[++i]);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'screen-smoke-'));
fs.mkdirSync(path.join(tmp, 'images'));
fs.writeFileSync(path.join(tmp, 'images/thingino-test_t31x.bin'), Buffer.alloc(4096, 0xff));
const count = path.join(tmp, 'writes');
const port = 20000 + Math.floor(Math.random() * 20000);
const srv = spawn('python3', ['-I', path.join(root, 'tools/serve.py'), '--port', String(port), '--images', path.join(tmp, 'images'),
  '--token', 'smoke-token', '--qemu', path.join(here, 'fake-qemu.py')], { env: { ...process.env, XDG_RUNTIME_DIR: tmp, FAKE_QEMU_DELAY: '4', FAKE_QEMU_COUNT: count }, stdio: ['ignore', 'inherit', 'inherit'] });

let failed = 0;
const ok = (cond, what) => { console.log(`${cond ? 'ok  ' : 'FAIL'} ${what}`); if (!cond) failed++; };
const until = async (fn, what, ms = 15000) => {
  const t0 = Date.now();
  for (;;) {
    try { const v = await fn(); if (v) return v; } catch { /* retry */ }
    if (Date.now() - t0 > ms) { ok(false, `timed out: ${what}`); return null; }
    await sleep(150);
  }
};
const writes = () => { try { return Number(fs.readFileSync(count, 'utf8')); } catch { return 0; } };

const browser = await puppeteer.launch({ executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome', headless: true,
  args: ['--no-sandbox', '--disable-gpu'] });
try {
  const page = await browser.newPage();
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  await page.setViewport({ width: opt.wide, height: 1000 });
  await page.goto(`http://localhost:${port}/`);
  await until(() => page.$eval('#backend', (e) => [...e.options].some((o) => o.value === 'native')), 'the native backend');
  const dl = path.join(tmp, 'dl');
  fs.mkdirSync(dl);
  await (await page.createCDPSession()).send('Page.setDownloadBehavior', { behavior: 'allow', downloadPath: dl });

  // browser-run backends: a hint, no stream
  await page.select('#backend', 'wasm');
  await page.click('#scr-toggle');
  ok(/needs the Local server/.test(await page.$eval('#scr-note', (e) => e.textContent)), 'WebAssembly backend: hint that the tab needs the Local server');
  await page.click('#scr-toggle');

  // the Local server backend, with its token
  await page.select('#backend', 'remote');
  await page.type('#srv-host', `localhost:${port}`);
  await page.type('#srv-token', 'smoke-token');
  await page.click('#srv-connect');
  await until(() => page.$eval('#srv-state', (e) => /^connected/.test(e.textContent)), 'connected to the server');
  await until(() => page.$eval('#srvimg', (e) => e.options.length > 1), 'the server image list');
  await page.select('#srvimg', await page.$eval('#srvimg', (e) => e.options[1].value));
  await page.$eval('#srvimg', (e) => e.dispatchEvent(new Event('change')));
  ok((await page.$eval('#machine', (e) => e.value)) === 'ingenic-t31', 'machine picked from the image name');
  await page.click('#scr-toggle');
  await page.$eval('#scr-note', (e) => e.scrollIntoView());
  ok(/Start a machine/.test(await page.$eval('#scr-note', (e) => e.textContent)), 'idle: "Start a machine"');

  const w0 = writes();
  await page.click('#start');
  await until(() => page.$eval('#st-state', (e) => e.textContent === 'running'), 'running');
  ok(!!(await until(() => page.$eval('#scr-note', (e) => /No video yet/.test(e.textContent)), 'the no-video note', 8000)), 'before the guest streams: "No video yet"');
  const canvas = async () => page.evaluate(() => {
    const c = document.getElementById('scr-canvas');
    if (c.hidden || !c.width) return null;
    const g = c.getContext('2d');
    const px = (x, y) => [...g.getImageData(x, y, 1, 1).data];
    return { w: c.width, h: c.height, left: px(3, c.height - 3), right: px(c.width - 3, c.height - 3), top: px(c.width >> 1, 1), bottom: px(c.width >> 1, c.height - 2) };
  });
  const near = (a, b) => a.every((v, i) => Math.abs(v - b[i]) < 40);
  const pic = await until(async () => { const c = await canvas(); return c && c.w === 320 ? c : null; }, 'the main channel', 20000);
  ok(!!pic && near(pic.left.slice(0, 3), [255, 0, 0]) && near(pic.right.slice(0, 3), [0, 255, 0]), `ISP main 320x180 drawn: red left, green right (${pic && JSON.stringify([pic.left, pic.right])})`);
  const names = async () => page.$eval('#scr-src', (e) => [...e.options].map((o) => o.textContent));
  await until(async () => !(await names()).some((n) => /no video yet/.test(n)) && (await names()).length === 3, 'the sources list settles');
  const list = await names();
  ok(list.length === 3 && /channel 0 \(main\) 320x180/.test(list[0]) && /channel 1 \(sub\) 160x90/.test(list[1]) && /Display: HDMI or LCD/.test(list[2]), `source list: ${JSON.stringify(list)}`);
  await until(() => page.$eval('#scr-info', (e) => /frames\/s/.test(e.textContent)), 'the rate shows');
  ok(/frames\/s/.test(await page.$eval('#scr-info', (e) => e.textContent)), 'size and rate shown: ' + await page.$eval('#scr-info', (e) => e.textContent));
  if (opt.shots) await (await page.$('#screen')).screenshot({ path: path.join(opt.shots, 'screen-wide-isp.png') });

  // switching while the guest runs
  await page.select('#scr-src', 'isp-0-1');
  ok(!!(await until(async () => (await canvas())?.w === 160, 'the sub channel')), 'switched to the sub channel (160x90)');
  await page.select('#scr-src', 'display-vde');
  const disp = await until(async () => { const c = await canvas(); return c && c.w === 128 ? c : null; }, 'the display');
  ok(!!disp && near(disp.top.slice(0, 3), [0, 0, 255]) && near(disp.bottom.slice(0, 3), [255, 255, 0]), 'display: blue over yellow');
  if (opt.shots) await (await page.$('#screen')).screenshot({ path: path.join(opt.shots, 'screen-wide-display.png') });

  // the still button saves a PNG
  await page.click('#scr-still');
  const png = await until(() => fs.readdirSync(dl).find((n) => n.endsWith('.png')), 'the saved still');
  ok(!!png && fs.readFileSync(path.join(dl, png)).subarray(1, 4).toString() === 'PNG', `still saved: ${png}`);

  // phone width: the picture fits and the page does not scroll sideways
  await page.setViewport({ width: opt.narrow, height: 800 });
  await sleep(500);
  const fit = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth, cvw: document.getElementById('scr-canvas').getBoundingClientRect().width }));
  ok(fit.sw <= fit.cw + 1 && fit.cvw <= fit.cw, `phone width: no sideways scroll (${JSON.stringify(fit)})`);
  if (opt.shots) await (await page.$('#screen')).screenshot({ path: path.join(opt.shots, 'screen-phone-display.png') });
  await page.select('#scr-src', 'isp-0-0');
  await until(async () => (await canvas())?.w === 320, 'main again');
  if (opt.shots) await (await page.$('#screen')).screenshot({ path: path.join(opt.shots, 'screen-phone-isp.png') });
  await page.setViewport({ width: opt.wide, height: 1000 });

  // closing the tab: nothing reads the FIFOs and the server's QEMU is not asked for pictures
  await page.click('#scr-toggle');
  await sleep(1500);
  const tapState = await page.evaluate(async () => (await fetch('api/screen/sources', { headers: { 'X-Auth-Token': 'smoke-token' } })).json());
  const a = writes();
  await sleep(2000);
  ok(writes() === a, `tab closed: the fake QEMU wrote no frame in 2 s (${a} written while open)`);
  ok(tapState.tap === true, 'the session has the tap');
  await page.click('#scr-toggle');

  // the same rules as the other endpoints: token, origin
  const get = (p, headers) => new Promise((res) => http.get({ port, host: '127.0.0.1', path: p, headers }, (r) => { r.resume(); res(r.statusCode); }));
  for (const p of ['/api/screen/sources', '/api/screen/stream?src=isp-0-0']) {
    ok((await get(p, {})) === 401, `${p} without the token: 401`);
    ok((await get(p, { 'X-Auth-Token': 'wrong' })) === 401, `${p} with a wrong token: 401`);
    ok((await get(p, { 'X-Auth-Token': 'smoke-token', Origin: 'https://evil.example' })) === 403, `${p} from a foreign origin: 403`);
    ok((await get(p, { 'X-Auth-Token': 'smoke-token', Host: 'rebound.example.com' })) === 421, `${p} with a foreign Host: 421`);
  }
  const leaked = fs.readdirSync(tmp).filter((n) => n.startsWith('qemu-web-')).flatMap((n) => {
    const t = path.join(tmp, n, 'tap');
    return fs.existsSync(t) ? fs.readdirSync(t).filter((f) => fs.statSync(path.join(t, f)).isFile()) : [];
  });
  ok(leaked.length === 0, 'the tap directory holds only FIFOs (no file grew)');

  // QEMU stopped
  await page.click('#stop');
  ok(!!(await until(() => page.$eval('#scr-note', (e) => /stopped/i.test(e.textContent)), 'the stopped note', 8000)), 'after Stop: "QEMU stopped"');
  ok(await page.$eval('#scr-canvas', (e) => e.hidden), 'after Stop: no picture');
  ok(pageErrors.length === 0, 'no page errors' + (pageErrors.length ? ': ' + pageErrors[0] : ''));
  ok(w0 === 0 && writes() > 0, 'the fake QEMU wrote frames only after a reader came');
} catch (e) {
  console.log('FAIL ' + (e.stack || e));
  failed++;
} finally {
  await browser.close();
  srv.kill('SIGTERM');
  await sleep(500);
  fs.rmSync(tmp, { recursive: true, force: true });
}
console.log(failed ? `${failed} FAILED` : 'all ok');
process.exit(failed ? 1 : 0);
