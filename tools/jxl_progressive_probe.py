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
    ap.add_argument("--cache-bust", default="1",
                    help="appended to sheet URLs; raw.githubusercontent caches for minutes")
    ap.add_argument("--emit-dir", default=None,
                    help="save the decoded prefixes and a contact sheet per cell here")
    ap.add_argument("--summary-md", default=None,
                    help="write a markdown report (for a GitHub job summary)")
    ap.add_argument("--image-url-base", default=None,
                    help="public base URL for the sheets, e.g. "
                         "https://raw.githubusercontent.com/<repo>/jxl-visual — GitHub's job "
                         "summary renders images from URLs only, never local files")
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
            # The reference itself (the widest source, downscaled to 330) and the plan: the
            # 330px q30 rendition every comparison is priced against.
            if a.emit_dir:
                os.makedirs(a.emit_dir, exist_ok=True)
                ref330.save(os.path.join(a.emit_dir, "img%02d-orig.png" % n), "PNG")
                if width == DISPLAY:
                    ref330.save(os.path.join(a.emit_dir, "img%02d-plan-q%d.png"
                                             % (n, a.jpeg_quality)), "PNG")
            # The no-new-format option, at this width: JPEG q30 encoded from these pixels and
            # then downscaled, which is what a srcset-based store would ship.
            jq = os.path.join(work, "i%d-w%d-jpeg%d.png" % (n, width, a.jpeg_quality))
            Image.open(png).convert("RGB").save(
                jpg := jq + ".jpg", "JPEG", quality=a.jpeg_quality, optimize=True,
                progressive=True)
            jw = os.path.join(work, "i%d-w%d-jpeg%d-330.png" % (n, width, a.jpeg_quality))
            Image.open(jpg).convert("RGB").resize(ref330.size, Image.LANCZOS).save(jw, "PNG")
            jrow = table.setdefault((width, "jpeg%d" % a.jpeg_quality),
                                    {"decodes": 0, "scores": {}, "total": 0, "n": 0})
            jrow["n"] += 1
            jrow["total"] += os.path.getsize(jpg)
            jrow["scores"].setdefault(0, []).append(
                jxl_prefix.score_value(ref_png, jw))
            if a.emit_dir:
                Image.open(jw).save(os.path.join(
                    a.emit_dir, "img%02d-w%d-jpeg%d.png" % (n, width, a.jpeg_quality)), "PNG")
            if width == DISPLAY:
                baselines.append({"bytes": os.path.getsize(jpg),
                                  "score": jrow["scores"][0][-1]})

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
                    if a.emit_dir:
                        # 330px, i.e. exactly what a reader would see
                        Image.open(small).save(os.path.join(
                            a.emit_dir, "img%02d-w%d-%s-%05dB.png"
                            % (n, width, name, budget)), "PNG")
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

    if a.emit_dir:
        _contact_sheets(a.emit_dir, table, budgets, len(urls), a.jpeg_quality)
    if a.summary_md:
        _summary(a.summary_md, table, budgets, baselines, variants, a, len(urls),
                 image_base=a.image_url_base)

    json.dump({"baselines": baselines,
               "table": {"%d|%s" % k: {"decodes": v["decodes"], "n": v["n"],
                                       "total": v["total"],
                                       "scores": v["scores"]} for k, v in table.items()}},
              open(a.out, "w"), indent=1)
    print("\nwrote %s" % a.out)


def _contact_sheets(emit_dir, table, budgets, count, jpeg_quality=30):
    """One sheet per (width, settings): rows are test images, columns are what to compare.

    Column 1 is the plan being replaced (330 px q30). Column 2 is the no-new-format option at
    this width — a JPEG q30 encoded from the same pixels and whole, not truncated — and the rest
    are prefix budgets. Without that second column the sheets would only compare JXL to itself.
    """
    from PIL import Image, ImageDraw

    cell_w, cell_h, label_h = 330, 260, 18
    columns = [("orig", "original"), ("jpeg", "JPEG q%d" % jpeg_quality)]
    columns += [(str(b), "%d B prefix" % b) for b in budgets]

    def cell_path(n, width, name, key):
        if key == "orig":
            return os.path.join(emit_dir, "img%02d-orig.png" % n)
        if key == "jpeg":
            # named for the JPEG cell, not for the JXL settings of the sheet being drawn
            return os.path.join(emit_dir, "img%02d-w%d-jpeg%d.png"
                                % (n, width, jpeg_quality))
        return os.path.join(emit_dir, "img%02d-w%d-%s-%05dB.png" % (n, width, name, int(key)))

    made = 0
    for (width, name), cell in sorted(table.items()):
        if name.startswith("jpeg"):
            continue                      # the JPEG rendition is a column, not a sheet
        rows = [n for n in range(1, count + 1)
                if any(os.path.exists(cell_path(n, width, name, str(b))) for b in budgets)]
        if not rows:
            continue
        # a budget larger than every encoded file leaves an "no image" column, which reads like
        # a failure; keep only the budgets that at least one image actually reached
        usable = [b for b in budgets
                  if any(os.path.exists(cell_path(n, width, name, str(b))) for n in rows)]
        # label every cell with its own score as well as its budget, so the sheet explains
        # itself without a separate table
        jpeg_score = cell_score(table, width, jpeg_quality)
        columns = [("orig", "original"),
                   ("jpeg", "%dpx JPEG q%d%s" % (width, jpeg_quality,
                                                 " · %.0f" % jpeg_score if jpeg_score else ""))]
        columns += [(str(b), _budget_label(b, cell)) for b in usable]
        sheet = Image.new("RGB", (cell_w * len(columns), (cell_h + label_h) * len(rows)),
                          "white")
        draw = ImageDraw.Draw(sheet)
        for r, n in enumerate(rows):
            for c, (key, label) in enumerate(columns):
                path = cell_path(n, width, name, key)
                x, y = c * cell_w, r * (cell_h + label_h)
                if os.path.exists(path):
                    with Image.open(path) as im:
                        sheet.paste(im.convert("RGB").resize((cell_w, cell_h), Image.LANCZOS),
                                    (x, y))
                else:
                    draw.text((x + 8, y + cell_h // 2), "no image", fill="#999")
                draw.text((x + 8, y + cell_h + 3), label, fill="black")
        sheet.save(os.path.join(emit_dir, "sheet-w%d-%s.png" % (width, name)), "PNG")
        made += 1
    print("\n%d contact sheet(s) in %s" % (made, emit_dir))


def _budget_label(budget, cell):
    got = cell["scores"].get(budget) or []
    mean = sum(got) / len(got) if got else None
    return "%d B · %.0f" % (budget, mean) if mean is not None else "%d B" % budget


def cell_score(table, width, jpeg_quality):
    """Mean score of the JPEG cell at this width, for labelling."""
    cell = table.get((width, "jpeg%d" % jpeg_quality))
    got = (cell["scores"].get(0) or []) if cell else []
    return sum(got) / len(got) if got else None


def table_width(table):
    """The width the first non-JPEG cell was measured at (all of a run's widths are the same)."""
    for (width, name) in sorted(table):
        if not name.startswith("jpeg"):
            return width
    return DISPLAY


def _summary(path, table, budgets, baselines, variants, args, count, image_base=None):
    """Markdown for $GITHUB_STEP_SUMMARY: the numbers, then the pictures themselves."""
    lines = ["## JPEG XL prefixes: quality at a byte budget", ""]
    base = (sum(b["bytes"] for b in baselines) / len(baselines)) if baselines else 0
    lines += ["Plan being replaced: **330 px JPEG q%d**, %.1f KB per image." % (
        args.jpeg_quality, base / 1024), ""]
    lines += ["Cells are `decoded/total` images, then the mean %s (higher is better; ~90 reads "
              "as visually indistinguishable). JPEG rows are whole files, not prefixes."
              % jxl_prefix.metric_name(), ""]
    lines += ["| width | encoding | file | " + " | ".join("%d B" % b for b in budgets) + " |",
              "|" + "---|" * (3 + len(budgets))]

    for width in sorted({w for (w, _n) in table}):
        for name in sorted(n for (w, n) in table if w == width):
            cell = table[(width, name)]
            size_kb = cell["total"] / max(cell["n"], 1) / 1024
            if name.startswith("jpeg"):
                got = cell["scores"].get(0, [])
                mean = sum(got) / max(len(got), 1)
                lines.append("| %d px | JPEG q%d | %.1f KB, score %.0f | %s |"
                             % (width, args.jpeg_quality, size_kb, mean,
                                " | ".join("" for _ in budgets)))
                continue
            shown = []
            for b in budgets:
                got = cell["scores"].get(b, [])
                shown.append("%d/%d%s" % (len(got), cell["n"],
                                          ("=%.0f" % (sum(got) / len(got))) if got else ""))
            lines.append("| %d px | JXL `%s` | %.0f KB | %s |"
                         % (width, name, size_kb, " | ".join(shown)))

    if image_base:
        lines += ["", "### What it looks like", "",
                  "Rows are the test images. Columns are the original (the widest source, "
                  "downscaled to 330 px), a JPEG q30 of the same width, and each prefix budget "
                  "— all shown at the size a reader sees."]
        for (width, name) in sorted(table):
            if name.startswith("jpeg") or not table[(width, name)]["scores"]:
                continue
            lines += ["", "**%d px, `%s`**" % (width, name), "",
                      "![sheet](%s/sheet-w%d-%s.png?%s)"
                      % (image_base.rstrip("/"), width, name, args.cache_bust or "1")]
    else:
        lines += ["", "### Looking at it yourself", "",
                  "The artifact `jxl-visual` holds one contact sheet per width/settings cell."]
    lines += ["", "Individual frames are kept too, named "
                  "`img<NN>-w<width>-<flags>-<bytes>B.png` (or `-jpeg<Q>.png`)."]
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("wrote %s" % path)


def jxl_prefix_at(url, width):
    """The same thumbnail at another width (the width is a path segment)."""
    import re
    return re.sub(r"/\d+px-", "/%dpx-" % width, url)


if __name__ == "__main__":
    sys.exit(main())
