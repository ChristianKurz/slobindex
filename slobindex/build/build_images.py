#!/usr/bin/env python3
"""Turn a ranked image list into shipped packs: full files, prefixes, and an index.

The store is a flat, ordered sequence — rank 1 first — cut into packs, so that "the first 200k
images" is a download and "improve this one" is a range request. Each pack is written in three
pieces:

    images-de-00.idx      key <TAB> offset <TAB> length <TAB> prefix_length   (one line each)
    images-de-00.prefix   the first `--prefix-bytes` of every image, concatenated
    images-de-00.pack     the complete files, concatenated

`offset` is into the `.pack`; the prefix of the same image sits at `offset` in `.prefix` minus
everything before it, so the two files are written in one pass and stay in step. Improving an
image is then `Range: bytes=offset+prefix_length .. offset+length` against the pack — no object
store and no second copy.

SVGs are copied when they cost no more than a typical rendition (measured: a flag is 193 B as
SVG against 713 B rasterised, a map with embedded bitmaps 38.5 KB against 0.5 KB), and rasterised
otherwise.

    python3 -m slobindex.build.build_images --corpus corpus-de.db --views views-de.tsv \\
        --out out --limit 200000 --width 700 --distance 10
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from ..fetch_images import MAX_PX, SVG_CAP_BYTES, key_of, shrink_url, source_width

UA = "slobindex/1.0 (+https://github.com/ChristianKurz/slobindex)"
# reason -> count for images that produced no payload, so a silent skip cannot look like an
# empty corpus (500 ranked, 14 written, was the first sign of this)
DROPPED: dict = {}
THUMB = re.compile(r"(https?://[^/]+)(/wikipedia/[^/]+/thumb/[0-9a-f]/[0-9a-f]{2}/[^/]+)/[^/]+$")


def original_url(url):
    """The SVG (or other original) behind a thumbnail URL."""
    m = THUMB.match(url.split("?")[0])
    if not m:
        return None
    return "https://upload.wikimedia.org" + m.group(2)


def fetch(url, timeout=60, tries=4, gap=1.2):
    """One GET, polite: Wikimedia throttles bursts with 429, so back off."""
    delay = 6.0
    for _ in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}),
                                        timeout=timeout) as r:
                data = r.read()
            time.sleep(gap)
            return data, r.headers.get("content-type", "").split(";")[0]
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(delay)
                delay *= 2
                continue
            if e.code in (400, 403, 404):
                return None, None
            time.sleep(2)
        except Exception:
            time.sleep(2)
    return None, None


def encode_jxl(src_bytes, work, distance, effort, width):
    """cjxl with the store's settings: progressive, centre-first, one distance."""
    src = os.path.join(work, "in.png")
    dst = os.path.join(work, "out.jxl")
    with open(src, "wb") as f:
        f.write(src_bytes)
    done = subprocess.run(
        ["cjxl", "-d", str(distance), "-e", str(effort), "-p", "--group_order=1", src, dst],
        capture_output=True, timeout=300)
    if done.returncode != 0 or not os.path.exists(dst):
        return None
    with open(dst, "rb") as f:
        return f.read()


def one(url, *, width, distance, effort, prefix_bytes, encoder, cap=SVG_CAP_BYTES, work=None):
    """(key, payload bytes, mime) for one image, or (key, None, reason)."""
    key = key_of(url)
    work = work or tempfile.mkdtemp()
    is_svg = key.lower().endswith(".svg")
    if is_svg:
        # copy the SVG when it is cheap; a map with embedded bitmaps can be 80x its raster
        raw, _mime = fetch(original_url(url) or url)
        if raw and len(raw) <= cap:
            return key, raw, "image/svg+xml"
        if raw is None:
            return key, None, "svg fetch failed"
    # the ladder only serves fixed widths; source_width() picks the step to fetch so the
    # requested width can be produced by downscaling ourselves
    src, mime = fetch(shrink_url(url, source_width(width)))
    if src is None and width <= MAX_PX:
        src, mime = fetch(shrink_url(url, MAX_PX))
    if src is None:
        return key, None, "raster fetch failed"
    payload = encoder(src, work, distance, effort, width)
    if payload is None:
        return key, None, "encode failed"
    return key, payload, "image/jxl"


def build(corpus_db, views_tsv, out_dir, limit, *, width=700, distance=10, effort=7,
          prefix_bytes=2048, pack_size=200_000, workers=8, encoder=encode_jxl,
          cap=SVG_CAP_BYTES, verbose=True):
    """Rank, fetch, encode, and write packs. Returns a manifest dict."""
    from .rank_images import load_views, rank

    os.makedirs(out_dir, exist_ok=True)
    ranked = rank(corpus_db, load_views(views_tsv))[:limit]
    if not ranked:
        raise SystemExit("nothing ranked: no image with views in %s" % corpus_db)
    if verbose:
        print("%d images ranked, building %d at %d px d%s"
              % (len(ranked), len(ranked), width, distance), flush=True)

    # Payloads are written as they arrive, in slices of `chunk` images, so memory stays bounded
    # by the slice (200k images x 8 KB would be 1.6 GB held at once, and the first attempt was
    # killed for it at 16 GB of RAM).
    t0 = time.time()
    chunk = max(64, min(pack_size, 2000))
    manifest = {"lang_images": 0, "width": width, "distance": distance, "effort": effort,
                "prefix_bytes": prefix_bytes, "packs": []}
    writer = None
    kept_in_pack = 0
    pack_no = 0
    written = 0
    dropped = DROPPED
    for start in range(0, len(ranked), chunk):
        part = ranked[start:start + chunk]
        got = _fetch_part(part, width=width, distance=distance, effort=effort,
                          prefix_bytes=prefix_bytes, encoder=encoder, cap=cap, workers=workers)
        for key, payload in got:                    # already in rank order within the slice
            if writer is None or kept_in_pack >= pack_size:
                if writer is not None:
                    manifest["packs"].append(writer.close())
                    pack_no += 1
                writer = PackWriter(os.path.join(out_dir, "images-%02d" % pack_no), prefix_bytes)
                kept_in_pack = 0
            writer.add(key, payload)
            kept_in_pack += 1
            written += 1
        if verbose:
            print("  %d/%d fetched, %d written (%.0fs)"
                  % (min(start + len(part), len(ranked)), len(ranked), written,
                     time.time() - t0), flush=True)
    if writer is not None:
        manifest["packs"].append(writer.close())
    manifest["lang_images"] = written
    manifest["dropped"] = dict(dropped)
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    if verbose:
        total = sum(p["bytes"] for p in manifest["packs"])
        print("wrote %d pack(s), %.1f MB of payload, %d images (%.0fs)"
              % (len(manifest["packs"]), total / 1e6, written, time.time() - t0))
        if dropped:
            print("dropped: %s" % ", ".join("%s=%d" % kv for kv in sorted(dropped.items())))
    return manifest


def _fetch_part(part, *, width, distance, effort, prefix_bytes, encoder, cap, workers):
    """Fetch one slice in parallel, returned in the slice's rank order."""
    out = {}
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(one, row[3], width=width, distance=distance, effort=effort,
                        prefix_bytes=prefix_bytes, encoder=encoder, cap=cap,
                        work=tempfile.mkdtemp()): i
            for i, row in enumerate(part)
        }
        for fut in cf.as_completed(futures):
            key, payload, how = fut.result()
            if payload is not None:
                out[futures[fut]] = (key, payload)
            else:
                DROPPED[how] = DROPPED.get(how, 0) + 1
    return [out[i] for i in sorted(out)]


class PackWriter:
    """Append-only pack: index, prefixes and payloads in one order, hashed as it goes."""

    def __init__(self, stem, prefix_bytes):
        self.stem = stem
        self.prefix_bytes = prefix_bytes
        self.offset = 0
        self.images = 0
        self.digest = hashlib.sha256()
        self.fi = open(stem + ".idx", "w")
        self.fp = open(stem + ".prefix", "wb")
        self.fk = open(stem + ".pack", "wb")

    def add(self, key, payload):
        head = payload[:self.prefix_bytes]
        self.fi.write("%s\t%d\t%d\t%d\n" % (key, self.offset, len(payload), len(head)))
        self.fp.write(head)
        self.fk.write(payload)
        self.digest.update(payload)
        self.offset += len(payload)
        self.images += 1

    def close(self):
        for f in (self.fi, self.fp, self.fk):
            f.close()
        return {"name": os.path.basename(self.stem), "images": self.images,
                "bytes": self.offset, "prefix_bytes": os.path.getsize(self.stem + ".prefix"),
                "sha256": self.digest.hexdigest()}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex-build-images", description=__doc__.splitlines()[0])
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--views", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--limit", type=int, default=200_000)
    ap.add_argument("--width", type=int, default=700)
    ap.add_argument("--distance", default="10")
    ap.add_argument("--effort", type=int, default=7)
    ap.add_argument("--prefix-bytes", type=int, default=2048)
    ap.add_argument("--pack-size", type=int, default=200_000)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)
    m = build(a.corpus, a.views, a.out, a.limit, width=a.width, distance=a.distance,
              effort=a.effort, prefix_bytes=a.prefix_bytes, pack_size=a.pack_size,
              workers=a.workers)
    print(json.dumps(m["packs"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
