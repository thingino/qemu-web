// The Screen tab with two sensors on a real QEMU (the fork's qemu-system-mipsel) and a two-sensor image,
// in headless Chrome; the other smoke tests use a stand-in. Needs python3, Chrome, the fork's QEMU
// (ingenic-0.7.48 or later names the second sensor's pictures isp-1-<chan>) and the okam QC5 image
// (T23N, two OS02N10 on I2C0 and I2C1).
//   QEMU=/path/to/qemu-system-mipsel IMAGE=/path/to/thingino-okam_qc5_...k7.bin node two-sensors.mjs [--shots DIR]
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import puppeteer from 'puppeteer-core';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '../..');
const args = process.argv.slice(2);
const shots = args[0] === '--shots' ? args[1] : '';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
if (!process.env.QEMU || !process.env.IMAGE) { console.log('set QEMU and IMAGE'); process.exit(2); }
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'two-sensors-'));
fs.mkdirSync(path.join(tmp, 'images'));
fs.symlinkSync(path.resolve(process.env.IMAGE), path.join(tmp, 'images', path.basename(process.env.IMAGE)));
const port = 20000 + Math.floor(Math.random() * 20000);
const srv = spawn('python3', ['-I', path.join(root, 'tools/serve.py'), '--port', String(port), '--images', path.join(tmp, 'images'),
  '--token', 'tok', '--qemu', process.env.QEMU], { env: { ...process.env, XDG_RUNTIME_DIR: tmp }, stdio: ['ignore', 'inherit', 'inherit'] });

let failed = 0;
const ok = (cond, what) => { console.log(`${cond ? 'ok  ' : 'FAIL'} ${what}`); if (!cond) failed++; };
const until = async (fn, what, ms = 60000) => {
  const t0 = Date.now();
  for (;;) {
    try { const v = await fn(); if (v) return v; } catch { /* retry */ }
    if (Date.now() - t0 > ms) { ok(false, `timed out: ${what}`); return null; }
    await sleep(300);
  }
};

const browser = await puppeteer.launch({ executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome', headless: true,
  args: ['--no-sandbox', '--disable-gpu'] });
try {
  const page = await browser.newPage();
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  await page.setViewport({ width: 1400, height: 1000 });
  await page.goto(`http://localhost:${port}/`);
  await until(() => page.$eval('#backend', (e) => [...e.options].some((o) => o.value === 'native')), 'the native backend');
  await page.select('#backend', 'remote');
  await page.type('#srv-host', `localhost:${port}`);
  await page.type('#srv-token', 'tok');
  await page.click('#srv-connect');
  await until(() => page.$eval('#srv-state', (e) => /^connected/.test(e.textContent)), 'connected to the server');
  await until(() => page.$eval('#srvimg', (e) => e.options.length > 1), 'the server image list');
  await page.select('#srvimg', await page.$eval('#srvimg', (e) => e.options[1].value));
  await page.$eval('#srvimg', (e) => e.dispatchEvent(new Event('change')));
  ok((await page.$eval('#machine', (e) => e.value)) === 'ingenic-t23', 'machine picked from the image name: ' + await page.$eval('#machine', (e) => e.value));
  const sens = await page.evaluate(() => [document.getElementById('sensor').value, document.getElementById('sensor-bus').value,
    document.getElementById('sensor2').value, document.getElementById('sensor2-bus').value]);
  console.log('form after picking the image (sensor, bus, sensor 2, bus):', JSON.stringify(sens));
  await page.select('#sensor', 'os02n10');
  await page.select('#sensor-bus', 'i2c0');
  await page.select('#sensor2', 'os02n10');
  await page.select('#sensor2-bus', 'i2c1');
  await page.click('#scr-toggle');
  await page.click('#start');
  await until(() => page.$eval('#st-state', (e) => e.textContent === 'running'), 'running', 120000);
  // not the page's fetch: its six connections to one origin are the event streams and the picture
  const api = (p) => new Promise((res) => http.get({ port, host: '127.0.0.1', path: '/' + p, headers: { 'X-Auth-Token': 'tok' } }, (r) => {
    let b = '';
    r.on('data', (d) => { b += d; });
    r.on('end', () => { try { res(JSON.parse(b)); } catch (e) { res({ sources: [], error: String(e) }); } });
  }).on('error', (e) => res({ sources: [], error: String(e) })));
  // the guest boots and starts streaming: 60 to 300 s
  const list = await until(async () => {
    const j = await api('api/screen/sources');
    if (j.error) console.log('sources:', j.error);
    const s = j.sources.filter((x) => x.kind === 'isp');
    return s.length >= 4 && s.every((x) => x.picture) ? s : null;
  }, 'four ISP sources with a picture', 400000);
  console.log('sources:', JSON.stringify(await api('api/screen/sources')));
  console.log('select options:', JSON.stringify(await page.$eval('#scr-src', (e) => [...e.options].map((o) => [o.value, o.textContent]))));
  const names = await page.$eval('#scr-src', (e) => [...e.options].map((o) => o.textContent));
  ok(new Set(names).size === names.length, 'every source has its own name');
  ok(!!list && list.some((x) => x.id === 'isp-1-0'), 'the second sensor has its own main channel (isp-1-0)');
  // each source's picture: the second sensor's is the first's mirrored
  const strip = (id) => page.evaluate(async (sid) => {
    document.getElementById('scr-src').value = sid;
    document.getElementById('scr-src').dispatchEvent(new Event('change'));
    await new Promise((r) => setTimeout(r, 2500));
    const c = document.getElementById('scr-canvas');
    if (c.hidden || !c.width) return null;
    const g = c.getContext('2d');
    const row = [];
    for (let i = 0; i < 8; i++) { const d = g.getImageData(Math.floor((i + 0.5) * c.width / 8), Math.floor(c.height * 0.75), 1, 1).data; row.push(Math.round((d[0] + d[1] + d[2]) / 3)); }
    return { w: c.width, h: c.height, row };
  }, id);
  const a = await strip('isp-0-0');
  const b = await strip('isp-1-0');
  console.log('sensor 1 main:', JSON.stringify(a), ' sensor 2 main:', JSON.stringify(b));
  ok(!!a && !!b && a.row.every((v, i) => Math.abs(v - b.row[7 - i]) < 30) && a.row.some((v, i) => Math.abs(v - a.row[7 - i]) > 40), 'sensor 2 main is sensor 1 main mirrored');
  if (shots) {
    await page.select('#scr-src', 'isp-0-0'); await sleep(2500); await (await page.$('#screen')).screenshot({ path: path.join(shots, 'sensor1.png') });
    await page.select('#scr-src', 'isp-1-0'); await sleep(2500); await (await page.$('#screen')).screenshot({ path: path.join(shots, 'sensor2.png') });
  }
  ok(pageErrors.length === 0, 'no page errors' + (pageErrors.length ? ': ' + pageErrors[0] : ''));
  await page.click('#stop');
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
