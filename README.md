# qemu-web

Boot thingino firmware for Ingenic cameras in your browser. The page runs the
thingino QEMU fork, compiled to WebAssembly, and shows the serial console (you can
type into it) and live GPIO activity: a pin table, the PWM and timer outputs
(level, frequency, duty) and a timeline of both. An optional ISP panel shows the
camera pipeline frame by frame.

Pick an image from a thingino release (the QEMU test images, any `firmware-*` or
`master-*` release) or load a `.bin` from your computer. Optionally attach an image
sensor model, or load a bootrom dump to boot through the real bootrom (choose SPI
flash, SD card or USB as the boot source).

## Traces

- Pins: the GPIO, timer unit (`ingenic-tcu.trace`) and PWM (`ingenic-pwm.trace`) traces
  always run (they are cheap). Pins and PWM channels share the timeline.
- ISP: tick "ISP trace" before Start to log the ISP, Apical, noise reducer and image
  sensor trace events (register reads left out). The panel lists each frame with its
  interrupts, channel buffers pushed, filled or dropped (and why), the registers the
  frame changed by name, and the sensor's exposure and gain. Tracing slows the guest, so
  it is off by default. The last 24 MB of the log and 300 frames are kept.
- Downloads: the pins and PWM as a VCD, the ISP registers as a VCD, and the raw logs
  (`ISP log`, `Pin log`), which the fork's `contrib/ingenic/isp-trace.py` (snapshot,
  diff, vcd) and `pin-trace.py` read.

## Browser support

Chrome, Edge or Firefox, current versions. The build uses 64-bit WebAssembly memory
and threads; Safari supports neither combination yet. Expect about 1.5 GB of memory
use in the tab.

## How it works

- `core/`: QEMU (`qemu-system-mipsel`) built with Emscripten for wasm64, with a
  WebAssembly TCG backend that compiles hot guest code to WebAssembly modules.
- `sw.js`: QEMU's threads need `SharedArrayBuffer`, which a browser only grants a
  cross-origin isolated page. GitHub Pages cannot send the headers for that, so this
  small service worker adds them; the first visit reloads once.
- Images: the newest `qemu-images-*` release is mirrored into the site by the Pages
  workflow. Firmware and master release images are fetched through the thingino web
  flasher's download proxy, because GitHub release downloads send no CORS header.
  Release lists come straight from the GitHub API.

## Source

The page code is MIT licensed (see `LICENSE`). xterm.js is MIT (`vendor/`).

QEMU is GPL-2.0-or-later. The binaries in `core/` are built from the thingino QEMU
fork, https://github.com/gtxaspec/qemu, at the release tag recorded in `core/VERSION`
(the page's footer links that tag's source). The build is described in the section
"Building for WebAssembly" of the fork's `contrib/ingenic/README.md`. The WebAssembly TCG
backend in it is Kohei Tokunaga's "wasm: Add Wasm TCG backend based on wasm64" series
(v4, qemu-devel, January 2026), ported to the fork.

## Keeping the core current

The fork's release workflow attaches `qemu-system-mipsel-wasm64.tar.gz` to each release.
`tools/update-core.py` (Python 3 and `gh`) fetches the newest release's, or the one named
by `--tag`, checks the sha256 of the files against the bundle's `SHA256SUMS`, puts the
`.js` and `.wasm` into `core/` and records the tag and both hashes in `core/VERSION`. It
changes nothing when the core is current, and exits 3 when the release has no bundle.

The `Update core` workflow runs it every day (or by hand, with an optional tag), boots
the old and the new core in headless Chrome (`tests/smoke/`: the page as served here, an
image to its login prompt, keys typed while the console is printing) and opens one pull request
with the numbers. Merging it deploys the site.

## Using a local QEMU

The page can drive a native QEMU on your own machine or LAN instead of the
WebAssembly build: pick "Local server" as the backend. You get native speed, your own
firmware images (listed by the server, or uploaded from the page), the Wi-Fi chip models,
sensors and pin drives, and everything the page shows (console, GPIO, ISP) works as it
does with the WebAssembly backend.

1. Get `qemu-system-mipsel` from the fork's releases,
   https://github.com/gtxaspec/qemu/releases (Linux, macOS and Windows builds).
2. Start the server from this repository (Python 3, nothing to install):

   ```
   python3 tools/serve.py --api-only --qemu ./qemu-system-mipsel --images ~/firmware
   ```

   `--qemu` defaults to `qemu-system-mipsel` on `PATH`; `--images` (repeatable) names
   directories of `.bin` images to offer in the page. To reach it from another machine,
   add `--bind 0.0.0.0` (or `::`), and set a token: `--token auto` makes one and prints
   it, `--token SECRET` uses yours. `--port` defaults to 8099.
3. Open https://thingino.github.io/qemu-web/, choose "Local server", enter the address
   the server printed (`host[:port]`, an IPv6 literal works too) and the token, and press
   Connect. The address and token are remembered in that browser;
   `?server=host:port` preselects the server.

Without `--api-only` the server serves this page as well, at http://localhost:8099/,
and the page then offers "Live (native)" on its own origin.

Browsers: the public page is https and the server is plain http, which a browser only
allows with the user's say-so. Chrome and Edge ask once for "local network access"
for the site when you press Connect; allow it (it can be changed later under the lock icon,
Site settings). Firefox and Safari do not offer that, so there the page only reaches
`http://localhost` on the same machine; to use a LAN server from them, open the page
from the same server (without `--api-only`) or from a copy of it over http.
Headless Chrome needed no flag or policy for this.

Security: the server runs QEMU for whoever may call it.

- It listens on 127.0.0.1 unless told otherwise, and warns when it listens wider with
  no token.
- A request from a browser page is accepted only from an allowed origin:
  https://thingino.github.io, https://qemu.thingino.com, any page on localhost, 127.0.0.1
  or [::1], and what `--allow-origin ORIGIN` adds (repeatable). The answer names that
  origin, never `*`. Requests with no `Origin` (curl, scripts) are accepted.
- The `Host` header must be an IP address, `localhost`, a single-label or `.local` name,
  or one given with `--allow-host`, which defeats DNS rebinding.
- With a token, every `/api` request must carry it (header `X-Auth-Token`); it is
  compared in constant time, each rejection is logged, and repeated failures from one
  address are slowed from 200 ms up to 2 s.
- There is one QEMU session, shared by everyone who connects. The token travels in
  clear text over http; on an untrusted network use `--cert` and `--key` for https
  (then the page needs the certificate trusted).

## Screen

With the Local server (and "Live (native)", which is the same server) the Screen card shows
what the machine would put on a screen: the picture of an ISP channel (the camera's main
and sub streams, one pair for each sensor) or a display output (the A1's HDMI, the LCD of
a part that has one). Pick a source while the guest runs, a rate (5 to 20 a second) and
the width the server scales to; Still saves the picture shown as a PNG. The list shows
only what the machine has and marks a source "(no video yet)" until it has made a picture.
Input (mouse, keyboard) is not part of it. The card is closed by default and costs
nothing closed: nothing reads the guest's pictures until it is opened.

- ISP: the fork's frame tap (`x-frame-tap`, ingenic-0.7.44 or later). It can only be set
  when QEMU starts, so the start form has a "Screen tap" box (on by default; it takes
  effect at the next Start). The server makes a directory of FIFOs in the session's private
  directory (mode 0700, under `$XDG_RUNTIME_DIR`); QEMU writes a FIFO only while something
  has it open and drops a frame nobody has taken, so with the card closed the tap renders
  and copies nothing, and the guest never waits. A picture is taken by opening the FIFO,
  reading the next frame and closing it, so it is always the newest and never a queue.
  The server shrinks a picture much wider than the chosen width by a power of two (2x2
  averaging, no library) and sends planar YUV; the page converts and draws it on a canvas.
- Display: a QMP `screendump` of the graphic console into the same private directory, sent
  as RGB. Only the Local server's own QEMU is asked, over the socket it already has.
- Transport: one `fetch` stream per viewer, `/api/screen/stream`, with the same origin
  rules, `Host` check and token as the other endpoints; `/api/screen/sources` lists the
  sources. No new port, no WebSocket, no VNC socket, no library. There is no scene or
  display data in the browser-run modes: the card says so.
- Scene and extras in the start form (Local server only): "Scene" makes the sensor see a
  `.y4m` video (YUV4MPEG2, 4:2:0) instead of the test bars; the server offers only
  the `.y4m` files in directories it was given with `--scenes DIR`, so the page never
  names a path. "Info text" writes the SoC, sensor, size, rates and exposure over the
  sensor's picture. "Sensor 2" adds a second image sensor as video input 1; the camera takes both (QEMU ingenic-0.7.48 or later
  gives each sensor's pictures its own sources, "sensor 1" and "sensor 2"; earlier ones mix them in one).
  Make a scene with `ffmpeg -i clip.mp4 -vf fps=25,scale=1920:1080 -pix_fmt yuv420p clip.y4m`.

The smoke test `tests/smoke/screen.mjs` runs the whole card in headless Chrome against
`tools/serve.py` with a stand-in for QEMU (`fake-qemu.py`) that serves known pictures through
the same FIFOs, QMP answers and screendumps: `cd tests/smoke && npm ci && node screen.mjs`.
`two-sensors.mjs` runs the same card with the fork's real QEMU and the okam QC5 image (two OS02N10):
`QEMU=... IMAGE=... node two-sensors.mjs`.

## Running it locally

Any static server works, for example `python3 -m http.server`, then open
http://localhost:8000/. A service worker needs `localhost` or HTTPS.
