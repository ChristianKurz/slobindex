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

    t0 = time.time()
    results = []
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(one, row[3], width=width, distance=distance, effort=effort,
                        prefix_bytes=prefix_bytes, encoder=encoder, cap=cap,
                        work=tempfile.mkdtemp()): row
            for row in ranked
        }
        for n, fut in enumerate(cf.as_completed(futures), 1):
            row = futures[fut]
            key, payload, how = fut.result()
            if payload is not None:
                results.append((row[0], key, payload, how))
            if verbose and n % 200 == 0:
                print("  %d/%d fetched, %d kept (%.0fs)"
                      % (n, len(ranked), len(results), time.time() - t0), flush=True)

    # keep the ranking's order, which is what makes "the first N" meaningful
    order = {row[1]: i for i, row in enumerate(ranked)}
    results.sort(key=lambda r: order.get(r[1], 1 << 30))

    manifest = {"lang_images": len(results), "width": width, "distance": distance,
                "effort": effort, "prefix_bytes": prefix_bytes, "packs": []}
    for p in range(0, len(results), pack_size):
        chunk = results[p:p + pack_size]
        name = "images-%02d" % (p // pack_size)
        manifest["packs"].append(_write_pack(name, chunk, out_dir, prefix_bytes))
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    if verbose:
        total = sum(p["bytes"] for p in manifest["packs"])
        print("wrote %d pack(s), %.1f MB of payload, %d images (%.0fs)"
              % (len(manifest["packs"]), total / 1e6, len(results), time.time() - t0))
    return manifest


def _write_pack(name, rows, out_dir, prefix_bytes):
    """One pass: index, prefixes and payloads, all in the same order."""
    idx = os.path.join(out_dir, name + ".idx")
    pre = os.path.join(out_dir, name + ".prefix")
    pack = os.path.join(out_dir, name + ".pack")
    digest = hashlib.sha256()
    offset = 0
    with open(idx, "w") as fi, open(pre, "wb") as fp, open(pack, "wb") as fk:
        for _score, key, payload, _how in rows:
            head = payload[:prefix_bytes]
            fi.write("%s\t%d\t%d\t%d\n" % (key, offset, len(payload), len(head)))
            fp.write(head)
            fk.write(payload)
            digest.update(payload)
            offset += len(payload)
    return {"name": name, "images": len(rows), "bytes": offset,
            "prefix_bytes": os.path.getsize(pre), "sha256": digest.hexdigest()}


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
