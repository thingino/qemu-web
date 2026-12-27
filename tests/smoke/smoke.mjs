// Boots an image in the page with each core given, in headless Chrome, and compares them.
//   node smoke.mjs --image FILE --core baseline=DIR --core candidate=DIR [--json F] [--md F]
// The page is served by a plain static server with no isolation headers, as GitHub
// Pages does: sw.js adds them. The last --core is judged against the first.
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import puppeteer from 'puppeteer-core';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const opt = { core: [], max: 1200, factor: 1.5, slack: 60, hang: 300, boottype: 1, nudge: 0 };
const argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) {
  const k = argv[i].replace(/^--/, '');
  if (k === 'core') opt.core.push(argv[++i]);
  else opt[k] = ['image', 'json', 'md', 'shots'].includes(k) ? argv[++i] : Number(argv[++i]);
}
if (!opt.image || opt.core.length < 1) {
  console.error('usage: smoke.mjs --image FILE --core label=DIR [--core label=DIR ...] [--max SEC] [--factor X] [--slack SEC] [--json F] [--md F]');
  process.exit(2);
}

const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.wasm': 'application/wasm', '.json': 'application/json' };
const SITE = ['index.html', 'sw.js', 'sw-register.js', 'css', 'js', 'vendor'];
const ANSI = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][A-Za-z0-9]|\x1b[=>78]/g;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function serve(dir) {
  const srv = http.createServer((req, res) => {
    const p = path.join(dir, decodeURIComponent(new URL(req.url, 'http://x').pathname));
    if (!p.startsWith(dir + path.sep) && p !== dir) { res.writeHead(403).end(); return; }
    const f = fs.existsSync(p) && fs.statSync(p).isDirectory() ? path.join(p, 'index.html') : p;
    if (!fs.existsSync(f)) { res.writeHead(404).end(); return; }
    res.writeHead(200, { 'content-type': MIME[path.extname(f)] || 'application/octet-stream', 'content-length': fs.statSync(f).size });
    fs.createReadStream(f).pipe(res);
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  return srv;
}

async function run(label, coreDir) {
  const t = fs.mkdtempSync(path.join(os.tmpdir(), 'smoke-site-'));
  for (const n of SITE) fs.cpSync(path.join(root, n), path.join(t, n), { recursive: true });
  fs.cpSync(coreDir, path.join(t, 'core'), { recursive: true });
  // the deployed site has an image list; this one lists none
  fs.mkdirSync(path.join(t, 'images'));
  fs.writeFileSync(path.join(t, 'images/index.json'), '{"release":"test","images":[]}');
  // as pages.yml marks the deployed page, so it does not probe for a server
  const ix = path.join(t, 'index.html');
  fs.writeFileSync(ix, fs.readFileSync(ix, 'utf8').replace('<html lang="en">', '<html lang="en" data-static>'));
  const srv = await serve(t);
  const url = `http://localhost:${srv.address().port}/`;
  const res = { label, ok: false, fail: '', wasmBytes: fs.statSync(path.join(coreDir, 'qemu-system-mipsel.wasm')).size,
    stages: {}, errors: [], pageErrors: [], badResponses: [], tShell: null, tType: null, floodAtType: null };
  const t0 = Date.now();
  const now = () => (Date.now() - t0) / 1000;
  const browser = await puppeteer.launch({ executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome', headless: true,
    args: ['--no-sandbox', '--disable-gpu', '--disable-background-timer-throttling', '--disable-renderer-backgrounding', '--disable-backgrounding-occluded-windows'] });
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1400, height: 1200 });
    await page.bringToFront();
    // what the page writes to its terminal, whole: the screen only holds the last rows
    await page.evaluateOnNewDocument(() => {
      window.__out = '';
      const dec = new TextDecoder('latin1');
      let T;
      Object.defineProperty(window, 'Terminal', { configurable: true, get: () => T, set(v) {
        T = v;
        const w = v.prototype.write;
        v.prototype.write = function (d, cb) { window.__out = (window.__out + (typeof d === 'string' ? d : dec.decode(d))).slice(-4000000); return w.call(this, d, cb); };
      } });
    });
    page.on('console', (m) => {
      if (m.type() !== 'error') return;
      const loc = m.location()?.url || '';
      // the page asks api.github.com for release lists: a rate limit there is not the core's doing
      if (loc && !loc.startsWith(url)) return;
      res.errors.push(m.text().slice(0, 300));
    });
    page.on('pageerror', (e) => res.pageErrors.push(String(e.stack || e).slice(0, 600)));
    page.on('response', (r) => { if (r.url().startsWith(url) && r.status() >= 400) res.badResponses.push(`${r.status()} ${r.url().slice(url.length)}`); });

    await page.goto(url);
    await page.waitForFunction(() => self.crossOriginIsolated && document.querySelector('#backend'), { timeout: 60000 });
    await page.waitForFunction(() => { const o = [...document.querySelector('#backend').options].find((x) => x.value === 'wasm'); return o && !o.disabled; }, { timeout: 30000 });
    await page.select('#backend', 'wasm');
    const input = await page.$('#file');
    await input.uploadFile(opt.image);
    await page.waitForFunction(() => document.querySelector('#machine')?.value, { timeout: 30000 });
    res.machine = await page.$eval('#machine', (e) => e.value);

    const text = () => page.evaluate(() => window.__out).then((s) => s.replace(ANSI, '').replace(/\r(?!\n)/g, ''));
    const stage = () => page.$eval('#stages li.now', (e) => e.textContent).catch(() => '');
    const state = () => page.$eval('#st-state', (e) => e.textContent + ' ' + document.querySelector('#st-msg')?.textContent).catch(() => '');
    const type = async (s) => { await page.click('#term'); await page.keyboard.type(s + '\n', { delay: 25 }); };
    // wait for re on the console; gives up at the deadline, when the page reports an error, or when
    // the guest has been silent for opt.hang seconds
    const waitFor = async (re, what, limit, from = 0) => {
      let last = Date.now(), len = 0, st = '', enter = 0, lastLog = 0, prev = 0;
      for (;;) {
        const s = await text();
        const m = re.exec(s.slice(from));
        if (m) return m;
        const sig = s.replace(/\s/g, '').length;   // blank lines (our Enter keys) are not output
        const rate = sig - prev; prev = sig;
        if (sig !== len) { len = sig; last = Date.now(); }
        // the init scripts are printing: type a few letters now (the old deadlock) and wait for the guest's echo
        if (what === 'the shell' && opt.boottype && st === 'Init' && !res.bootType && rate >= 100) {
          res.bootType = { at: +now().toFixed(1), rate, echo: null, from: s.length };
          await page.click('#term'); await page.keyboard.type('smoke', { delay: 25 });
        }
        if (res.bootType && res.bootType.echo === null && /smoke/.test(s.slice(res.bootType.from))) {
          res.bootType.echo = +(now() - res.bootType.at).toFixed(1);
          for (let i = 0; i < 5; i++) await page.keyboard.press('Backspace');
        }
        if (Date.now() - lastLog > 60000) {
          lastLog = Date.now();
          console.log(`${label} ${now().toFixed(0)} s: ${sig} chars, ${await page.evaluate(() => document.querySelector('#st-time')?.textContent + ' ' + document.querySelector('#st-speed')?.textContent)}`);
        }
        const g = await stage();
        if (g && g !== st) { st = g; if (!(g in res.stages)) { res.stages[g] = +now().toFixed(1); console.log(`${label} ${now().toFixed(0)} s: stage ${g}`); } }
        const p = await state();
        if (/^error/i.test(p)) throw new Error(`page error: ${p.slice(0, 200)}`);
        if (now() > limit) throw new Error(`timeout waiting for ${what} (${limit} s)`);
        if (Date.now() - last > opt.hang * 1000) throw new Error(`console silent for ${opt.hang} s waiting for ${what}`);
        // the first prompt can wait for a key; Enter is safe once the kernel is up (it would stop U-Boot before)
        if (opt.nudge && what === 'the shell' && (st === 'Init' || st === 'Shell') && Date.now() - enter > opt.nudge * 1000) { enter = Date.now(); await page.click('#term'); await page.keyboard.press('Enter'); }
        await sleep(1000);
      }
    };

    await page.click('#start');
    const tStart = now();
    // the console is ready at the login prompt (a camera image) or at a shell (the qemu test images)
    const m = await waitFor(/[\w.-]+ login: |\w+@[\w.-]+ [^\n]*?[#$] /, 'the shell', opt.max);
    res.tShell = +(now() - tStart).toFixed(1);
    if (res.bootType && res.bootType.echo === null) throw new Error('keys typed while the console was printing were never echoed');
    if (/login: $/.test(m[0])) {
      // a wrong login: the typed keys must be echoed and answered while the guest
      // is still printing its own lines (the case that used to deadlock)
      await sleep(2000);
      const before = (await text()).length;
      const tTyped = now();
      await type('smoke');
      await waitFor(/Password: ?/, 'the password prompt', now() + 120, before);
      await type('x');
      await waitFor(/Login incorrect[\s\S]*login: /, 'the answer to a wrong login', now() + 120, before);
      res.tType = +(now() - tTyped).toFixed(1);
      res.floodAtType = (await text()).length - before;
    } else {
      // console output keeps flowing while a command is typed: the case that used to deadlock
      await type('n=0; while :; do echo FLOOD_$n; n=$((n+1)); done & P=$!');
      await waitFor(/FLOOD_30\b/, 'the flood', now() + 240);
      const before = Number((await text()).match(/FLOOD_(\d+)/g).pop().slice(6));
      const tTyped = now();
      await type('echo TYPED_$((6*7))');
      await waitFor(/\nTYPED_42\b/, 'the typed answer', now() + 240);
      res.tType = +(now() - tTyped).toFixed(1);
      const all = await text();
      res.floodAtType = Number(all.match(/FLOOD_(\d+)/g).pop().slice(6)) - before;
      if (res.floodAtType < 1) throw new Error('the output did not flow while the command was typed');
      await type('kill $P; echo DONE_$((1+1))');
      await waitFor(/\nDONE_2\b/, 'the shell after the flood', now() + 240);
    }
    res.ok = true;
  } catch (e) {
    res.fail = String(e.message || e);
    try { res.tail = (await (await browser.pages())[1].evaluate(() => window.__out)).replace(ANSI, '').slice(-800); } catch {}
  } finally {
    try { res.finalStage = await (await browser.pages())[1]?.$eval('#stages li.now', (e) => e.textContent); } catch {}
    try { if (opt.shots) await (await browser.pages())[1]?.screenshot({ path: path.join(opt.shots, label + '.png') }); } catch {}
    await browser.close();
    srv.close();
    fs.rmSync(t, { recursive: true, force: true });
  }
  if (res.pageErrors.length) { res.ok = false; res.fail ||= 'uncaught page error'; }
  return res;
}

const results = [];
for (const spec of opt.core) {
  const [label, dir] = spec.split('=');
  console.log(`== ${label}: ${dir}`);
  const r = await run(label, path.resolve(dir));
  console.log(JSON.stringify(r));
  results.push(r);
}

// verdict on the last core: it must pass by itself, stay under the bound and not
// be much slower than the first (both ran in this job, on the same runner)
const base = results[0], cand = results[results.length - 1];
const problems = [];
for (const r of results) if (!r.ok) problems.push(`${r.label}: ${r.fail}`);
if (cand.ok && cand.tShell > opt.max) problems.push(`${cand.label}: ${cand.tShell} s to the shell is over the bound of ${opt.max} s`);
if (results.length > 1 && cand.ok && base.ok && cand.tShell > base.tShell * opt.factor + opt.slack)
  problems.push(`${cand.label}: ${cand.tShell} s to the shell against ${base.tShell} s for ${base.label} (limit ${(base.tShell * opt.factor + opt.slack).toFixed(0)} s)`);
if (results.length > 1) {
  const seen = new Set(base.errors);
  for (const e of cand.errors) if (!seen.has(e)) problems.push(`${cand.label}: new console error: ${e}`);
  for (const b of cand.badResponses) if (!base.badResponses.includes(b)) problems.push(`${cand.label}: new failed request: ${b}`);
} else for (const e of cand.errors) problems.push(`${cand.label}: console error: ${e}`);

const mb = (n) => (n / 1048576).toFixed(1) + ' MB';
const md = [
  `| core | wasm | to login/shell | typed during boot output | wrong login, typed answer | console errors |`,
  `|---|---|---|---|---|---|`,
  ...results.map((r) => `| ${r.label} | ${mb(r.wasmBytes)} | ${r.tShell ?? 'n/a'} s | ${r.bootType ? `echoed in ${r.bootType.echo ?? 'never'} s (${r.bootType.rate} chars/s flowing)` : 'not tried'} | ${r.tType ?? 'n/a'} s (${r.floodAtType ?? '-'} chars of output meanwhile) | ${r.errors.length + r.pageErrors.length} |`),
  '',
  `Image: ${path.basename(opt.image)} (${results[0].machine || '?'}), headless Chrome, bound ${opt.max} s, limit ${opt.factor}x the first core + ${opt.slack} s.`,
  ...(problems.length ? ['', 'Problems:', ...problems.map((p) => `- ${p}`)] : []),
].join('\n');
console.log(md);
if (opt.json) fs.writeFileSync(opt.json, JSON.stringify({ results, problems }, null, 1));
if (opt.md) fs.writeFileSync(opt.md, md + '\n');
process.exit(problems.length ? 1 : 0);
