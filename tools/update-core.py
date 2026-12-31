#!/usr/bin/env python3
"""update-core.py [--tag TAG] [--bundle FILE]: put a release of the QEMU fork's WebAssembly core into core/.

Takes the newest release of thingino/qemu (or TAG), downloads its
qemu-system-mipsel-wasm64.tar.gz, checks the SHA256SUMS inside it against the files,
writes qemu-system-mipsel.js and .wasm to core/ and records the tag and both
hashes in core/VERSION. Needs gh, unless --bundle names a local tar.gz.

Exit: 0 done or already current, 3 the release has no such asset (nothing
changed), 1 any other failure. With GITHUB_OUTPUT set, writes changed, tag, old.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile

ASSET = "qemu-system-mipsel-wasm64.tar.gz"
FILES = ("qemu-system-mipsel.js", "qemu-system-mipsel.wasm")


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def gh(*args):
    try:
        return subprocess.run(("gh",) + args, check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        die("gh %s failed: %s" % (" ".join(args[:2]), getattr(e, "stderr", None) or e))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read_version(path):
    v = {}
    try:
        with open(path) as f:
            for line in f:
                k, _, val = line.strip().partition(" ")
                if k:
                    v[k] = val
    except FileNotFoundError:
        pass
    return v


def newest_tag(repo):
    rels = json.loads(gh("release", "list", "-R", repo, "-L", "50",
                         "--json", "tagName,isDraft,isPrerelease,publishedAt"))
    rels = [r for r in rels if r["tagName"].startswith(("ingenic-", "thingino-")) and not r["isDraft"] and not r["isPrerelease"]]
    if not rels:
        die("no ingenic-* or thingino-* release in " + repo)
    return max(rels, key=lambda r: r["publishedAt"])["tagName"]


def unpack(bundle, dest):
    """Extract the wanted regular files by name, whatever the archive's paths say."""
    want = FILES + ("SHA256SUMS",)
    with tarfile.open(bundle) as t:
        for m in t:
            name = os.path.basename(m.name)
            if m.isreg() and name in want:
                with t.extractfile(m) as src, open(os.path.join(dest, name), "wb") as out:
                    out.write(src.read())
    missing = [n for n in want if not os.path.exists(os.path.join(dest, n))]
    if missing:
        die("the bundle lacks " + ", ".join(missing))


def check(dest):
    sums = {}
    with open(os.path.join(dest, "SHA256SUMS")) as f:
        for line in f:
            h, _, n = line.strip().partition("  ")
            sums[n.lstrip("*")] = h
    for n in FILES:
        if sums.get(n) != sha256(os.path.join(dest, n)):
            die("sha256 of %s does not match SHA256SUMS in the bundle" % n)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tag", help="release tag (default: the newest)")
    ap.add_argument("--repo", default="thingino/qemu")
    ap.add_argument("--core", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "core"))
    ap.add_argument("--bundle", help="use this local %s instead of downloading (needs --tag)" % ASSET)
    a = ap.parse_args()
    if a.bundle and not a.tag:
        die("--bundle needs --tag")

    tag = a.tag or newest_tag(a.repo)
    vfile = os.path.join(a.core, "VERSION")
    cur = read_version(vfile)
    old = cur.get("tag", "")

    def out(changed):
        print(("updated %s -> %s" % (old or "(none)", tag)) if changed else "core is already %s" % tag)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("changed=%s\ntag=%s\nold=%s\n" % (str(changed).lower(), tag, old))

    paths = [os.path.join(a.core, n) for n in FILES]
    if old == tag and all(os.path.exists(p) for p in paths) \
            and [cur.get("js"), cur.get("wasm")] == [sha256(p) for p in paths]:
        out(False)
        return

    with tempfile.TemporaryDirectory(dir=a.core) as tmp:
        bundle = a.bundle
        if not bundle:
            names = [x["name"] for x in json.loads(gh("release", "view", tag, "-R", a.repo, "--json", "assets"))["assets"]]
            if ASSET not in names:
                die("release %s of %s has no %s: the WebAssembly job did not attach it; core/ is unchanged" % (tag, a.repo, ASSET), 3)
            gh("release", "download", tag, "-R", a.repo, "-p", ASSET, "-D", tmp)
            bundle = os.path.join(tmp, ASSET)
        try:
            unpack(bundle, tmp)
        except tarfile.TarError as e:
            die("cannot read the bundle: %s" % e)
        check(tmp)
        for n in FILES:
            os.replace(os.path.join(tmp, n), os.path.join(a.core, n))
        with open(vfile + ".new", "w") as f:
            f.write("tag %s\njs %s\nwasm %s\n" % (tag, sha256(os.path.join(a.core, FILES[0])), sha256(os.path.join(a.core, FILES[1]))))
        os.replace(vfile + ".new", vfile)
    out(True)


if __name__ == "__main__":
    main()
