#!/usr/bin/env python3
"""Does a prefix of a *progressive* JXL render, and how good is it at equal bytes?

`jxl_prefix.py` decodes one file. This runs the experiment over a sample and answers the store
question directly: for each image, cut the progressive file at a set of byte budgets, decode
what is there, downscale to 330 px, and score it against a 330 px q30 JPEG of the same size —
the current plan.

The distinction that matters: a *non-progressive* varDCT file has no early DC to flush, so a
prefix decodes to nothing (measured: libjxl returns JXL_DEC_ERROR from FlushImage). Progressive
encoding, which Ubuntu's libjxl-tools 0.7 cannot even ask for, is the whole precondition.

    python3 tools/jxl_progressive_probe.py --limit 6 --out probe.json

Needs: libjxl.so (ctypes decoder), cjxl on PATH, Pillow, and ideally ssimulacra2.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import jxl_prefix  # noqa: E402  (same directory)

UA = {"User-Agent": "slobindex/1.0 (offline wikipedia research)"}
DISPLAY = 330
REF_WIDTH = 1920
BUDGETS = (4000, 8000, 16000, 32000)


def fetch(url, cache):
    dest = os.path.join(cache, jxl_prefix.__name__ + "-" + str(abs(hash(url))))
    if os.path.exists(dest):
        return dest
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90) as r:
                data = r.read()
            with open(dest, "wb") as f:
                f.write(data)
            time.sleep(1.2)
            return dest
        except urllib.error.HTTPError as e:
            if e.code == 400:
                return None
            time.sleep(5 * (attempt + 1))
        except Exception:
            time.sleep(2)
    return None


def have_progressive_flag():
    """cjxl --progressive exists only in newer libjxl; Ubuntu 24.04 (0.7) has no such flag."""
    out = subprocess.run(["cjxl", "--help", "-v", "-v"], capture_output=True, text=True)
    return "progressive" in (out.stdout + out.stderr).lower()


def encode(src, dst, distance, progressive):
    args = ["cjxl", "-d", str(distance), "-e", "4"]
    if progressive:
        args.append("--progressive")
    args += [src, dst]
    done = subprocess.run(args, capture_output=True, timeout=300)
    return done.returncode == 0 and os.path.exists(dst)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sample", default="tests/data/jxl-sample.json")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--distance", default="4")
    ap.add_argument("--out", default="jxl-progressive.json")
    ap.add_argument("--cache", default="jxl-sample")
    ap.add_argument("--jpeg-quality", type=int, default=30)
    a = ap.parse_args()

    from PIL import Image

    urls = json.load(open(a.sample))[: a.limit]
    os.makedirs(a.cache, exist_ok=True)
    work = tempfile.mkdtemp()
    lib = jxl_prefix.load_library(None)
    jxl_prefix.bind(lib)

    progressive = have_progressive_flag()
    print("cjxl with progressive support: %s" % progressive)
    if not progressive:
        print("  (this libjxl build cannot ask for progressive encoding — prefixes cannot "
              "decode, which is the finding, not a bug)")

    rows = []
    for n, url in enumerate(urls, 1):
        big = fetch(url, a.cache)
        if big is None:
            print("  %d: skipped (fetch)" % n)
            continue
        try:
            im = Image.open(big).convert("RGB")
        except Exception:
            print("  %d: skipped (decode)" % n)
            continue
        ref = im if im.width <= REF_WIDTH else im.resize(
            (REF_WIDTH, round(REF_WIDTH * im.height / im.width)), Image.LANCZOS)
        ref330 = ref.resize((DISPLAY, max(1, round(DISPLAY * ref.height / ref.width))),
                            Image.LANCZOS)
        ref_png = os.path.join(work, "i%d-ref.png" % n)
        ref330.save(ref_png, "PNG")
        src = os.path.join(work, "i%d.png" % n)
        im.save(src, "PNG")

        jxl = os.path.join(work, "i%d.jxl" % n)
        if not encode(src, jxl, a.distance, progressive):
            print("  %d: skipped (encode)" % n)
            continue
        data = open(jxl, "rb").read()

        # the plan: a 330px q30 JPEG
        base_jpg = os.path.join(work, "i%d-q%d.jpg" % (n, a.jpeg_quality))
        base_png = os.path.join(work, "i%d-q330.png" % n)
        ref330.save(base_jpg, "JPEG", quality=a.jpeg_quality, optimize=True, progressive=True)
        Image.open(base_jpg).convert("RGB").save(base_png, "PNG")
        base_bytes = os.path.getsize(base_jpg)
        base_score = jxl_prefix.score_like(ref_png, base_png)

        row = {"source": list(im.size), "jxl": len(data), "baseline": base_bytes,
               "baseline_score": base_score, "prefix": {}}
        for budget in sorted({min(b, len(data)) for b in BUDGETS + (base_bytes, len(data))}):
            raw, size, note = jxl_prefix.decode_prefix(lib, data[:budget])
            if not raw:
                row["prefix"][budget] = {"note": note}
                print("  %d/%d %6d B  %-38s" % (n, len(urls), budget, note))
                continue
            png = os.path.join(work, "i%d-%d.png" % (n, budget))
            out = os.path.join(work, "i%d-%d-330.png" % (n, budget))
            jxl_prefix.to_png(raw, size, png)
            Image.open(png).convert("RGB").resize(ref330.size, Image.LANCZOS).save(out, "PNG")
            row["prefix"][budget] = {"score": jxl_prefix.score_like(ref_png, out)}
            print("  %d/%d %6d B  %-38s %s" % (n, len(urls), budget, note,
                                               row["prefix"][budget]["score"]))
        rows.append(row)

    print("\n=== %d images, progressive=%s, plan = 330px JPEG q%d ==="
          % (len(rows), progressive, a.jpeg_quality))
    plan_bytes = sum(r["baseline"] for r in rows) / max(len(rows), 1)
    print("plan: %.1f KB per image" % (plan_bytes / 1024))
    for budget in BUDGETS:
        got = [r["prefix"].get(budget, {}) for r in rows]
        scores = [g["score"] for g in got if "score" in g]
        decoded = len(scores)
        print("  prefix %5.0f KB: %d of %d decoded, mean %s"
              % (budget / 1024, decoded, len(rows),
                 ", ".join(scores[:2]) if scores else "nothing"))
    json.dump({"progressive_flag": progressive, "rows": rows}, open(a.out, "w"), indent=1)
    print("wrote %s" % a.out)


if __name__ == "__main__":
    sys.exit(main())
