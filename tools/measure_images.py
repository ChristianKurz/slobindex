#!/usr/bin/env python3
"""Decide how the offline image store should encode one rendition.

Everything is judged the way a phone shows it: a 330 px slot, scored with **SSIMULACRA2** (the
metric the JPEG XL authors use — 0-100, ~90 reads as visually indistinguishable, ~50 as clearly
damaged) against the widest rendition Wikimedia will serve.

    uv run --with pillow --with numpy --with ssimulacra2 \\
        python tools/measure_images.py --limit 30

Three questions, which the first attempt conflated into one:

* **codec**  — same 330 px source, JPEG q30/q60 against JXL -d2/4/6
* **width**  — sources of 330/960/1920 px, all downscaled to 330 before scoring: does spending
  bytes on *more pixels* beat spending them on finer pixels?
* **budget** — at a fixed byte budget, which combination scores best

Constraints found by probing the host, not assumed: the width ladder is
40/60/120/250/330/500/960/1920 and anything else is HTTP 400, and it throttles bursts (429), so
downloads are spaced and backed off. The sample (tests/data/jxl-sample.json) is committed and
its bytes cached, so runs are comparable.
"""
import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

# Imported lazily inside the functions that need them: the pure helpers here (width rewriting,
# score interpolation) are unit tested without Pillow, ssimulacra2 or libjxl installed.

DISPLAY = 330                      # what a phone renders
WIDTHS = (330, 960, 1920)          # candidate sources, all judged at DISPLAY
REF_WIDTH = 1920                   # ground truth: the widest rendition that exists
DISTS = ("2", "4", "6")            # JXL distances
JPEG_Q = (30, 60)                  # JPEG qualities, for the no-new-format comparison
EFFORT = 3                         # cjxl -e; effort barely moves quality but scales runtime
API_GAP = 1.2                      # seconds between downloads; the host throttles bursts
UA = {"User-Agent": "slobindex/1.0 (offline wikipedia research)"}


def at_width(url, width):
    """The same thumbnail at another ladder width — the width is a path segment."""
    return re.sub(r"/\d+px-", "/%dpx-" % width, url)


class Cache:
    """Sample bytes on disk, so a repeat run never touches the network."""

    def __init__(self, directory="jxl-sample"):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)

    def fetch(self, url):
        dest = os.path.join(self.dir, hashlib.sha1(url.encode()).hexdigest())
        if os.path.exists(dest):
            return dest
        for attempt in range(6):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                            timeout=90) as r:
                    data = r.read()
                with open(dest, "wb") as f:
                    f.write(data)
                time.sleep(API_GAP)
                return dest
            except urllib.error.HTTPError as e:
                if e.code == 400:      # off-ladder width: an answer, not a transient fault
                    return None
                if e.code not in (429, 500, 502, 503, 504):
                    return None
                time.sleep(8 * (attempt + 1))
            except Exception:
                time.sleep(2)
        return None

    def image(self, url):
        from PIL import Image

        path = self.fetch(url)
        if path is None:
            return None
        try:
            return Image.open(path).convert("RGB")
        except Exception:
            return None


def largest_source(cache, url):
    """The widest rendition that loads; Wikimedia refuses to upscale."""
    for width in (REF_WIDTH, 960, 500):
        im = cache.image(at_width(url, width))
        if im is not None and im.width >= 640:
            return im
    return cache.image(url)


def at_display(im, size):
    from PIL import Image

    return im if im.size == size else im.resize(size, Image.LANCZOS)


def score(reference_png, candidate_png):
    from ssimulacra2 import compute_ssimulacra2

    return float(compute_ssimulacra2(reference_png, candidate_png))


def encode_jxl(src, distance, tag, work, size, progressive=True, effort=EFFORT):  # noqa: D401
    """cjxl from a local file, decode, then downscale the way a compositor would.

    Progressive output is what makes a truncated file meaningful (LF first, then passes), so
    ask for it — but the flag is not in every cjxl build, so fall back rather than fail.
    """
    from PIL import Image

    jp = os.path.join(work, tag + ".jxl")
    flags = ["cjxl", "-d", distance, "-e", str(effort), src, jp]
    if progressive:
        done = subprocess.run(["cjxl", "-d", distance, "-e", str(effort), "--progressive", src, jp],
                              capture_output=True, timeout=240)
        if done.returncode != 0 or not os.path.exists(jp):
            done = subprocess.run(flags, capture_output=True, timeout=240)
    else:
        done = subprocess.run(flags, capture_output=True, timeout=240)
    if not os.path.exists(jp):
        return None
    raw = jp + ".png"
    if subprocess.run(["djxl", jp, raw], capture_output=True, timeout=180).returncode != 0:
        return None
    decoded = Image.open(raw)
    mode = decoded.mode            # a 16-bit decode silently poisons the score
    png = os.path.join(work, tag + "_d.png")
    at_display(decoded.convert("RGB"), size).save(png, "PNG")
    return {"bytes": os.path.getsize(jp), "png": png, "mode": mode}


def encode_jpeg(src, quality, tag, work, size):
    """Encoded at the source resolution, then downscaled — the srcset arrangement."""

    from PIL import Image

    im = Image.open(src).convert("RGB")
    png = os.path.join(work, tag + "_d.png")
    with open(os.path.join(work, tag + ".jpg"), "wb") as f:
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
        f.write(buf.getvalue())
    at_display(Image.open(io.BytesIO(buf.getvalue())).convert("RGB"), size).save(png, "PNG")
    return {"bytes": len(buf.getvalue()), "png": png}


def measure_one(cache, url, n, work, emit_dir=None):
    """Every pipeline for one image, all scored against the same 330 px reference."""
    big = largest_source(cache, url)
    if big is None:
        return None
    ref = at_display(big, (DISPLAY, max(1, round(DISPLAY * big.height / big.width))))
    ref_png = os.path.join(work, "i%d_ref.png" % n)
    ref.save(ref_png, "PNG")

    row = {"source": list(big.size), "widths": {}}
    for width in WIDTHS:
        im = cache.image(at_width(url, width))
        # a narrow thumb means Wikimedia refused to upscale; a wider one would be judged
        # against a blurrier truth than itself
        if im is None or im.width < width * 0.9 or im.width > big.width * 1.02:
            row["widths"][str(width)] = None
            continue
        src = os.path.join(work, "i%d_w%d.png" % (n, width))
        im.save(src, "PNG")
        cell = {"size": list(im.size), "jxl": {}, "jpeg": {}}
        for d in DISTS:
            tag = "i%d_w%d_d%s" % (n, width, d)
            r = encode_jxl(src, d, tag, work, ref.size)
            if r:
                cell["jxl"][d] = {"bytes": r["bytes"], "score": score(ref_png, r["png"]),
                                  "mode": r["mode"]}
                # keep a few real files so the prefix decoder can be tested where cjxl
                # does not exist (Termux has libjxl and no tools)
                if emit_dir and width == WIDTHS[-1] and d == DISTS[1]:
                    os.makedirs(emit_dir, exist_ok=True)
                    with open(os.path.join(work, tag + ".jxl"), "rb") as f:
                        data = f.read()
                    with open(os.path.join(emit_dir, "sample-%02d-%dpx.jxl" % (n, width)),
                              "wb") as f:
                        f.write(data)
                    ref.save(os.path.join(emit_dir, "sample-%02d-ref.png" % n), "PNG")
        for q in JPEG_Q:
            r = encode_jpeg(src, q, "i%d_w%d_q%d" % (n, width, q), work, ref.size)
            cell["jpeg"][str(q)] = {"bytes": r["bytes"], "score": score(ref_png, r["png"])}
        row["widths"][str(width)] = cell
    return row


def collect(rows, kind, width, key):
    out = []
    for row in rows:
        cell = row["widths"].get(str(width))
        if cell and key in cell[kind]:
            out.append(cell[kind][key])
    return out


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else float("nan")


def bytes_at_score(points, target):
    """Bytes at which a series reaches `target`, by linear interpolation."""
    s = sorted((p["score"], p["bytes"]) for p in points)
    for (s1, b1), (s2, b2) in zip(s, s[1:], strict=False):
        if s1 <= target <= s2 and s2 > s1:
            return b1 + (target - s1) / (s2 - s1) * (b2 - b1)
    return None


def report(rows):
    plan_bytes = mean(p["bytes"] for p in collect(rows, "jpeg", 330, "30"))
    plan_score = mean(p["score"] for p in collect(rows, "jpeg", 330, "30"))
    print("\n=== %d images, all scored at %d px against a %dpx reference ==="
          % (len(rows), DISPLAY, REF_WIDTH))
    print("baseline (the plan): JPEG 330px q30 = %.1f KB, score %.1f\n"
          % (plan_bytes / 1024, plan_score))

    print("  source   codec     bytes    score   vs plan")
    for width in WIDTHS:
        for q in JPEG_Q:
            got = collect(rows, "jpeg", width, str(q))
            if got:
                b, s = mean(x["bytes"] for x in got), mean(x["score"] for x in got)
                print("  %4dpx   JPEG q%-2d %6.1f KB  %5.1f   %+.0f%% bytes, %+.1f"
                      % (width, q, b / 1024, s, 100 * (b / plan_bytes - 1), s - plan_score))
        for d in DISTS:
            got = collect(rows, "jxl", width, d)
            if got:
                b, s = mean(x["bytes"] for x in got), mean(x["score"] for x in got)
                print("  %4dpx   JXL  -d%s %6.1f KB  %5.1f   %+.0f%% bytes, %+.1f"
                      % (width, d, b / 1024, s, 100 * (b / plan_bytes - 1), s - plan_score))

    print("\n  bytes needed to match the plan's score of %.1f:" % plan_score)
    for width in WIDTHS:
        for kind, keys, name in (("jpeg", [str(q) for q in JPEG_Q], "JPEG"),
                                 ("jxl", list(DISTS), "JXL")):
            points = [p for k in keys for p in collect(rows, kind, width, k)]
            b = bytes_at_score(points, plan_score)
            if b:
                print("    %4dpx %-4s %6.1f KB  (%.2fx plan)" % (width, name, b / 1024,
                                                                 b / plan_bytes))

    for multiplier in (1.0, 1.5, 2.0):
        budget = plan_bytes * multiplier
        print("\n  best at %.0f KB (%.1fx plan):" % (budget / 1024, multiplier))
        candidates = []
        for width in WIDTHS:
            for kind, keys, name in (("jpeg", [str(q) for q in JPEG_Q], "JPEG"),
                                     ("jxl", list(DISTS), "JXL")):
                for k in keys:
                    got = collect(rows, kind, width, k)
                    if not got:
                        continue
                    b, s = mean(x["bytes"] for x in got), mean(x["score"] for x in got)
                    if s != s:                       # nan from a fully skipped width
                        continue
                    candidates.append((abs(b - budget) / budget,
                                       "%s %dpx %s" % (name, width, k), b, s))
        for _, label, b, s in sorted(candidates)[:4]:
            print("    %-22s %6.1f KB  score %5.1f" % (label, b / 1024, s))


def main():
    global WIDTHS, DISTS, JPEG_Q, EFFORT

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sample", default="tests/data/jxl-sample.json")
    ap.add_argument("--out", default="jxl-truncation.json")
    ap.add_argument("--limit", type=int, default=30, help="images to measure")
    ap.add_argument("--widths", default=",".join(map(str, WIDTHS)),
                    help="candidate source widths, comma separated")
    ap.add_argument("--dists", default=",".join(DISTS), help="JXL distances, comma separated")
    ap.add_argument("--qualities", default=",".join(map(str, JPEG_Q)),
                    help="JPEG qualities, comma separated")
    ap.add_argument("--effort", type=int, default=EFFORT, help="cjxl -e (3 is fast, 7 slow)")
    ap.add_argument("--cache", default="jxl-sample")
    ap.add_argument("--emit-dir", default=None,
                    help="write the 960px progressive JXLs here for offline prefix testing")
    a = ap.parse_args()

    WIDTHS = tuple(int(x) for x in a.widths.split(",") if x.strip())
    DISTS = tuple(x.strip() for x in a.dists.split(",") if x.strip())
    JPEG_Q = tuple(int(x) for x in a.qualities.split(",") if x.strip())
    EFFORT = a.effort
    urls = json.load(open(a.sample))[: a.limit]
    cache, work = Cache(a.cache), tempfile.mkdtemp()
    rows = []
    for n, url in enumerate(urls, 1):
        row = measure_one(cache, url, n, work, a.emit_dir)
        if row is None:
            print("  %2d/%d skipped (no source)" % (n, len(urls)))
            continue
        rows.append(row)
        shown = []
        for width in WIDTHS:
            cell = row["widths"].get(str(width))
            got = cell["jxl"]["6"]["score"] if cell and "6" in cell["jxl"] else None
            shown.append("%5.1f" % got if got is not None else "  n/a")
        print("  %2d/%d ref %dx%d  JXL -d6 at %s: %s"
              % (n, len(urls), row["source"][0], row["source"][1],
                 "/".join(map(str, WIDTHS)), " ".join(shown)))

    report(rows)
    with open(a.out, "w") as f:
        json.dump({"rows": rows}, f, indent=1)
    print("\nwrote %s" % a.out)


if __name__ == "__main__":
    main()
