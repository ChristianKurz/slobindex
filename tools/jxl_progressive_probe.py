#!/usr/bin/env python3
"""Which progressive settings, at which image size, make a small truncated prefix usable?

The first probe answered the wrong question: it cut a 500 px file at 8 KB, which is the
low-frequency pass of a picture the reader never receives, and it lost to a complete 330 px
JPEG. Two levers were not tried.

**More progression.** libjxl can order the codestream for progressive rendering in several ways,
and `-p` alone is the mildest:
    -p/--progressive        more progressive/responsive decoding
    --progressive_ac        progressive AC passes (the DC→AC refinement, i.e. detail early)
    --progressive_dc N      separate DC frames (a very fast, very coarse first image)
    --responsive N          encode at reduced resolutions so a small preview decodes early
Whichever of these the installed cjxl offers is detected from its help text and tried.

**Smaller images.** A prefix of a 330 px file is a much larger fraction of that file than the
same bytes of a 960 px one, so the truncation may land past the first pass.

Measured per (width, settings, byte budget): does it decode, and how does it score against a
330 px q30 JPEG of the same bytes — the plan being replaced.

    python3 tools/jxl_progressive_probe.py --limit 6 --out probe.json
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
BUDGETS = (2000, 4000, 8000, 16000)
WIDTHS = (330, 500, 960)
# Tried in order; anything the installed cjxl does not advertise is skipped, because asking for
# an unknown flag makes cjxl fail rather than fall back.
VARIANTS = (
    ("p", ("-p",)),
    ("p+ac", ("-p", "--progressive_ac")),
    ("p+dc1", ("-p", "--progressive_dc", "1")),
    ("p+dc2", ("-p", "--progressive_dc", "2")),
    ("p+resp", ("-p", "--responsive", "1")),
    ("all", ("-p", "--progressive_ac", "--progressive_dc", "2", "--responsive", "1")),
)


def fetch(url, cache):
    dest = os.path.join(cache, "probe-" + str(abs(hash(url))))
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


def cjxl_help():
    out = subprocess.run(["cjxl", "--help", "-v", "-v"], capture_output=True, text=True)
    return (out.stdout or "") + (out.stderr or "")


def supported(help_text, flags):
    """Every long flag must appear in cjxl's help; asking for an unknown one makes cjxl fail."""
    return all(not (f.startswith("--") and f not in help_text) for f in flags)


def encode(src, dst, distance, flags):
    args = ["cjxl", "-d", str(distance), "-e", "3", *flags, src, dst]
    done = subprocess.run(args, capture_output=True, timeout=300)
    return done.returncode == 0 and os.path.exists(dst)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sample", default="tests/data/jxl-sample.json")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--distance", default="4")
    ap.add_argument("--out", default="jxl-progressive.json")
    ap.add_argument("--cache", default="jxl-sample")
    ap.add_argument("--widths", default=",".join(map(str, WIDTHS)))
    ap.add_argument("--budgets", default=",".join(map(str, BUDGETS)))
    ap.add_argument("--jpeg-quality", type=int, default=30)
    a = ap.parse_args()

    from PIL import Image

    widths = [int(x) for x in a.widths.split(",") if x.strip()]
    budgets = [int(x) for x in a.budgets.split(",") if x.strip()]
    help_text = cjxl_help()
    variants = [(n, f) for n, f in VARIANTS if supported(help_text, f)]
    print("cjxl flags offered: %s"
          % ", ".join(f for f in ("--progressive", "--progressive_ac", "--progressive_dc",
                                  "--responsive") if f in help_text))
    print("variants tried: %s\n" % ", ".join(n for n, _ in variants))
    if not variants:
        print("no progressive flags in this cjxl: a prefix cannot decode at all")

    urls = json.load(open(a.sample))[: a.limit]
    os.makedirs(a.cache, exist_ok=True)
    work = tempfile.mkdtemp()
    lib = jxl_prefix.load_library(None)
    jxl_prefix.bind(lib)

    # rows: (width, variant) -> {budget: score|None}, plus the plan's baseline for comparison
    table = {}
    baselines = []
    for n, url in enumerate(urls, 1):
        for width in widths:
            src_file = fetch(jxl_prefix_at(url, width), a.cache)
            if src_file is None:
                continue
            try:
                im = Image.open(src_file).convert("RGB")
            except Exception:
                continue
            if im.width < width * 0.9:
                continue
            png = os.path.join(work, "i%d-w%d.png" % (n, width))
            im.save(png, "PNG")

            ref330 = im.resize((DISPLAY, max(1, round(DISPLAY * im.height / im.width))),
                               Image.LANCZOS) if im.width != DISPLAY else im
            ref_png = os.path.join(work, "i%d-w%d-ref.png" % (n, width))
            ref330.save(ref_png, "PNG")

            jpg = os.path.join(work, "i%d-w%d-q%d.jpg" % (n, width, a.jpeg_quality))
            ref330.save(jpg, "JPEG", quality=a.jpeg_quality, optimize=True, progressive=True)
            base_png = jpg + ".png"
            Image.open(jpg).convert("RGB").save(base_png, "PNG")
            base_bytes = os.path.getsize(jpg)
            if width == DISPLAY:
                baselines.append({"bytes": base_bytes,
                                  "score": jxl_prefix.score_value(ref_png, base_png)})

            for name, flags in variants:
                jxl_file = os.path.join(work, "i%d-w%d-%s.jxl" % (n, width, name))
                if not encode(png, jxl_file, a.distance, flags):
                    continue
                data = open(jxl_file, "rb").read()
                cell = table.setdefault((width, name), {"decodes": 0, "scores": {},
                                                        "total": 0, "n": 0})
                cell["n"] += 1
                cell["total"] += len(data)
                hit = False
                for budget in budgets:
                    if budget > len(data):
                        continue
                    raw, size, note = jxl_prefix.decode_prefix(lib, data[:budget])
                    if not raw:
                        continue
                    hit = True
                    out = os.path.join(work, "i%d-w%d-%s-%d.png" % (n, width, name, budget))
                    small = out + "-330.png"
                    jxl_prefix.to_png(raw, size, out)
                    Image.open(out).convert("RGB").resize(ref330.size, Image.LANCZOS) \
                        .save(small, "PNG")
                    cell["scores"].setdefault(budget, []).append(
                        jxl_prefix.score_value(ref_png, small))
                if hit:
                    cell["decodes"] += 1
        print("  %d/%d images" % (n, len(urls)), flush=True)

    print("\nmetric: %s" % jxl_prefix.metric_name())
    print("=== how often a prefix decodes, by width and settings ===")
    head = "  %-6s %-8s %-7s" % ("width", "flags", "size") + "".join("%9s" % b for b in budgets)
    print(head)
    for (width, name), cell in sorted(table.items()):
        if not cell["n"]:
            continue
        print("  %-6d %-8s %5.0fKB " % (width, name, cell["total"] / max(cell["n"], 1) / 1024)
              + "".join("%9s" % ("%d/%d" % (len(cell["scores"].get(b, [])), cell["n"]))
                        for b in budgets))

    if baselines:
        base = sum(b["bytes"] for b in baselines) / len(baselines)
        print("\n  plan (330px q%d): %.1f KB per image, scores %s"
              % (a.jpeg_quality, base / 1024,
                 ", ".join("%.1f" % b["score"] for b in baselines[:5])))
    # The comparison the decision needs: at the plan's own byte count, best score available.
    print("\n  best score at ~%.1f KB (the plan's size):" % (
        sum(b["bytes"] for b in baselines) / max(len(baselines), 1) / 1024))
    rows = []
    for (width, name), cell in table.items():
        for budget in budgets:
            scores = cell["scores"].get(budget, [])
            if scores:
                rows.append((budget, width, name, sum(scores) / len(scores), len(scores)))
    for budget, width, name, mean, k in sorted(rows)[:12]:
        print("    %5d B  %4dpx %-8s mean score %6.2f  (%d of %d decoded)"
              % (budget, width, name, mean, k, table[(width, name)]["n"]))

    json.dump({"baselines": baselines,
               "table": {"%d|%s" % k: {"decodes": v["decodes"], "n": v["n"],
                                       "total": v["total"],
                                       "scores": v["scores"]} for k, v in table.items()}},
              open(a.out, "w"), indent=1)
    print("\nwrote %s" % a.out)


def jxl_prefix_at(url, width):
    """The same thumbnail at another width (the width is a path segment)."""
    import re
    return re.sub(r"/\d+px-", "/%dpx-" % width, url)


if __name__ == "__main__":
    sys.exit(main())
