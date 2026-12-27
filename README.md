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

## Running it locally

Any static server works, for example `python3 -m http.server`, then open
http://localhost:8000/. A service worker needs `localhost` or HTTPS.
