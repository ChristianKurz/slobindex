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
import glob
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))     # the repo, so `slobindex` imports resolve

import jxl_prefix  # noqa: E402  (same directory)

UA = {"User-Agent": "slobindex/1.0 (offline wikipedia research)"}
DISPLAY = 330
BUDGETS = (2000, 4000, 8000, 16000)
WIDTHS = (330, 500, 960)
# Tried in order; anything the installed cjxl does not advertise is skipped, because asking for
# an unknown flag makes cjxl fail rather than fall back.
# The axis that matters is the quality target, not the flag combination: a higher distance
# spends fewer bytes per pass, so the first useful preview arrives sooner. What a store needs is
# a distance whose *final* file is still good for a screen. `--progressive_ac` and
# `--progressive_dc` were tried and dropped: the first is byte-identical at lossy distances,
# the second makes partial flushes worse.
def variant_name(distance):
    return "d%s" % distance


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


def encode(src, dst, flags):
    """cjxl with the flags exactly as given: distance, effort and every experiment knob."""
    args = ["cjxl", *flags, src, dst]
    done = subprocess.run(args, capture_output=True, timeout=300)
    return done.returncode == 0 and os.path.exists(dst)


def match_jpeg(png_path, target_bytes, out_png, quality_range=(1, 95)):
    """Encode a JPEG whose size lands on `target_bytes`, by bisecting quality.

    The plan's q30 was a guess; the question is what the *same bytes* buy in each format. JPEG
    size is monotonic in quality, so a bisection over q finds the setting, and the closest of
    the sampled qualities wins.
    """
    from PIL import Image

    im = Image.open(png_path).convert("RGB")
    lo, hi = quality_range
    best = None
    while lo <= hi:
        q = (lo + hi) // 2
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
        size = len(buf.getvalue())
        if best is None or abs(size - target_bytes) < abs(best[1] - target_bytes):
            best = (q, size, buf.getvalue())
        if size == target_bytes:
            break
        if size < target_bytes:
            lo = q + 1
        else:
            hi = q - 1
    q, size, data = best
    with open(out_png, "wb") as f:
        f.write(data)
    return q, size


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sample", default="tests/data/jxl-sample.json")
    ap.add_argument("--keep-svg", action="store_true",
                    help="include SVG-sourced images (default: skipped — line art is a "
                         "different decision, see PLAN: keep the SVG when it is not much bigger)")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--distances", default="4",
                    help="cjxl -d targets to compare, comma separated (higher = smaller)")
    ap.add_argument("--efforts", default="7",
                    help="cjxl -e values, comma separated (7 is the default)")
    ap.add_argument("--variants", default=None,
                    help="explicit variants as name=flags, semicolon separated, e.g. "
                         "'d10e7=-d 10 -e 7 -p; res2=-d 10 -e 7 -p --resampling=2'. "
                         "Overrides --distances/--efforts.")
    ap.add_argument("--out", default="jxl-progressive.json")
    ap.add_argument("--cache", default="jxl-sample")
    ap.add_argument("--widths", default=",".join(map(str, WIDTHS)))
    ap.add_argument("--budgets", default=",".join(map(str, BUDGETS)))
    ap.add_argument("--emit-dir", default=None,
                    help="save every rendition and a paired contact sheet here")
    ap.add_argument("--summary-md", default=None, help="markdown report for a job summary")
    ap.add_argument("--image-url-base", default=None,
                    help="public base URL for the sheets (GitHub summaries need URLs)")
    ap.add_argument("--cache-bust", default="1", help="query string for the sheet URLs")
    a = ap.parse_args()

    from PIL import Image

    widths = [int(x) for x in a.widths.split(",") if x.strip()]
    budgets = [int(x) for x in a.budgets.split(",") if x.strip()]
    help_text = cjxl_help()
    if "--progressive" not in help_text:
        raise SystemExit("this cjxl has no --progressive: a prefix cannot decode at all")
    if a.variants:
        variants = []
        for chunk in a.variants.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            name, _, flags = chunk.partition("=")
            variants.append((name.strip(), tuple(flags.split())))
    else:
        distances = [d.strip() for d in a.distances.split(",") if d.strip()]
        efforts = [e.strip() for e in a.efforts.split(",") if e.strip()]
        variants = []
        for d in distances:
            for e in efforts:
                name = "d%s" % d + ("" if e == "7" else "e%s" % e)
                variants.append((name, ("-d", d, "-e", e, "-p")))
    print("progressive flags offered: %s"
          % ", ".join(f for f in ("--progressive", "--progressive_dc", "-g") if f in help_text))
    print("cjxl flags offered: %s"
          % ", ".join(f for f in ("--progressive", "--progressive_ac", "--progressive_dc",
                                  "--responsive") if f in help_text))
    print("variants tried: %s\n" % ", ".join(v[0] for v in variants))
    if a.emit_dir:
        os.makedirs(a.emit_dir, exist_ok=True)

    urls = json.load(open(a.sample))
    if not a.keep_svg:
        import re as _re

        before = len(urls)
        urls = [u for u in urls if not _re.search(r"\.svg", u, _re.I)]
        print("skipped %d SVG-sourced image(s); %d remain" % (before - len(urls), len(urls)))
    urls = urls[: a.limit]
    os.makedirs(a.cache, exist_ok=True)
    work = tempfile.mkdtemp()
    lib = jxl_prefix.load_library(None)
    jxl_prefix.bind(lib)

    # (width, name) -> {"n", "total", "scores": {budget: [...]}, "jpeg_q": {budget: [...]}}
    table: dict = {}
    rows_done = 0
    for n, url in enumerate(urls, 1):
        for width in widths:
            # 640/720/800 are not served (HTTP 400), so a target between ladder steps is fetched
            # one step up and downscaled — which is what the store would do anyway
            from slobindex.fetch_images import source_width

            fetch_w = source_width(width)
            src_file = fetch(jxl_prefix_at(url, fetch_w), a.cache)
            if src_file is None:
                continue
            try:
                im = Image.open(src_file).convert("RGB")
            except Exception:
                continue
            if im.width < width:
                continue                      # the host would not give us that many pixels
            if im.width > width:
                im = im.resize((width, max(1, round(width * im.height / im.width))),
                               Image.LANCZOS)
            png = os.path.join(work, "i%d-w%d.png" % (n, width))
            im.save(png, "PNG")
            ref330 = (im if im.width == DISPLAY
                      else im.resize((DISPLAY, max(1, round(DISPLAY * im.height / im.width))),
                                     Image.LANCZOS))
            ref_png = os.path.join(work, "i%d-w%d-ref.png" % (n, width))
            ref330.save(ref_png, "PNG")
            if a.emit_dir:
                ref330.save(os.path.join(a.emit_dir, "img%02d-w%d-orig.png" % (n, width)),
                            "PNG")

            # the same bytes, in JPEG: one per budget, downscaled to display size for scoring
            for budget in budgets:
                # Bisect at the display size, not the source size. At 1920px even q1 is ~20 KB,
                # so a "matched" JPEG there is clamped and every quality scores alike — the table
                # would claim like-for-like while comparing 20 KB with 2 KB.
                jpy = os.path.join(work, "i%d-w%d-jpeg%d.jpg" % (n, width, budget))
                q, size = match_jpeg(ref_png, budget, jpy)
                # encoded from the 330px reference, so it already *is* what a reader sees
                disp = jpy
                jc = table.setdefault((width, "jpeg"), {"images": set(), "total": 0,
                                                        "scores": {}, "jpeg_q": {}})
                jc["images"].add(n)
                jc["total"] += size
                jc["scores"].setdefault(str(budget), {})[str(n)] = \
                    jxl_prefix.score_value(ref_png, jpy)
                jc["jpeg_q"].setdefault(str(budget), {})[str(n)] = q
                jc.setdefault("jpeg_kb", {}).setdefault(str(budget), {})[str(n)] = size / 1024
                if a.emit_dir:
                    with Image.open(disp) as _im:
                        _im.save(os.path.join(
                            a.emit_dir, "img%02d-w%d-jpeg-%05dB-q%d.png"
                            % (n, width, budget, q)), "PNG")

            for name, flags in variants:
                jxl_file = os.path.join(work, "i%d-w%d-%s.jxl" % (n, width, name))
                if not encode(png, jxl_file, flags):
                    continue
                data = open(jxl_file, "rb").read()
                cell = table.setdefault((width, name), {"images": set(), "total": 0,
                                                        "scores": {}, "jpeg_q": {}})
                cell["images"].add(n)
                cell["total"] += len(data)
                for budget in [*budgets, len(data)]:
                    if budget > len(data):
                        continue
                    raw, size_img, note = jxl_prefix.decode_prefix(lib, data[:budget])
                    if not raw:
                        continue
                    out = os.path.join(work, "i%d-w%d-%s-%d.png" % (n, width, name, budget))
                    small = out + "-330.png"
                    jxl_prefix.to_png(raw, size_img, out)
                    Image.open(out).convert("RGB").resize(ref330.size, Image.LANCZOS).save(
                        small, "PNG")
                    key = "full" if budget == len(data) else str(budget)
                    if key == "full":
                        # the store question, priced against the same bytes in JPEG: a complete
                        # JXL file versus a complete JPEG bisected to the same size
                        fj = os.path.join(work, "i%d-w%d-%s-full-q.jpg" % (n, width, name))
                        fq, fsize = match_jpeg(ref_png, len(data), fj)
                        fdisp = fj
                        cell.setdefault("full_jpeg_q", {})[str(n)] = fq
                        cell.setdefault("full_jpeg_kb", {})[str(n)] = fsize / 1024
                        cell.setdefault("full_jpeg_score", {})[str(n)] = \
                            jxl_prefix.score_value(ref_png, fdisp)
                    cell["scores"].setdefault(key, {})[str(n)] = \
                        jxl_prefix.score_value(ref_png, small)
                    if key == "full":
                        cell.setdefault("full_kb", {})[str(n)] = len(data) / 1024
                    if a.emit_dir:
                        Image.open(small).save(os.path.join(
                            a.emit_dir, "img%02d-w%d-%s-%05dB.png"
                            % (n, width, name, budget)), "PNG")
        rows_done += 1
        print("  %d/%d images" % (n, len(urls)), flush=True)

    print("\nmetric: %s" % jxl_prefix.metric_name())
    print("=== matched bytes: JPEG (quality bisected to the budget) vs JXL prefix ===")
    print("  paired: only images where both decoded, so a JXL that happened to decode the")
    print("  easiest picture cannot look better than it is\n")
    for width in sorted({w for (w, _n) in table}):
        jcell = table.get((width, "jpeg"))
        if not jcell:
            continue
        for budget in budgets:
            j = jcell["scores"].get(str(budget), {})
            q = jcell["jpeg_q"].get(str(budget), {})
            if not j:
                continue
            line = "  %4dpx %6d B  JPEG q%-3s %6.1f" % (
                width, budget, "%.0f" % (sum(q.values()) / len(q)), _mean(j))
            for name, _flags in variants:
                x = table.get((width, name), {}).get("scores", {}).get(str(budget), {})
                paired = [j[k] - x[k] for k in x if k in j]
                if paired:
                    line += "  | %-6s %6.1f (n=%d, JPEG-JXL %+.0f)" % (
                        name, _mean(x), len(x), sum(paired) / len(paired))
            for name, _flags in variants:
                cell = table.get((width, name), {})
                full = cell.get("scores", {}).get("full", {})
                if full:
                    line += "   full(%s): %.0f KB %.0f" % (
                        name, _mean(cell.get("full_kb", {})), _mean(full))
            print(line)

    if a.emit_dir:
        _contact_sheets(a.emit_dir, table, budgets, len(urls), widths)
    if a.summary_md:
        _summary(a.summary_md, table, budgets, variants, widths, a, image_base=a.image_url_base,
                 emit_dir=a.emit_dir, count=len(urls))

    # `images` is a set; json has no set type and the report is read by people
    safe = {}
    for (width, name), cell in table.items():
        safe["%d|%s" % (width, name)] = {
            "images": sorted(cell.get("images", [])),
            "total": cell.get("total", 0),
            "scores": cell.get("scores", {}),
            "jpeg_q": dict(cell.get("jpeg_q", {}).items()),
            "full_kb": cell.get("full_kb", {}),
        }
    json.dump({"table": safe}, open(a.out, "w"), indent=1)
    print("\nwrote %s" % a.out)


def _find(pattern):
    hits = sorted(glob.glob(pattern))
    return hits[0] if hits else None


def _contact_sheets(emit_dir, table, budgets, count, widths):
    """One sheet per (width, settings): the original, then JPEG and JXL at matched bytes.

    The comparison is per budget, side by side: the JPEG column is bisected to *that* size, so
    each pair answers "at 2 KB, which is better" rather than comparing a guess (q30) against an
    arbitrary prefix.
    """
    from PIL import Image, ImageDraw

    cell_w, cell_h, label_h = 330, 260, 18
    made = 0
    for width in widths:
        jcell = table.get((width, "jpeg"))
        if not jcell:
            continue
        for (w, name), cell in sorted(table.items()):
            if w != width or name == "jpeg":
                continue
            def img_path(n, kind, budget=None, _w=width, _name=name):
                if kind == "orig":
                    return _find(os.path.join(emit_dir, "img%02d-w%d-orig.png" % (n, _w)))
                if kind == "jpeg":
                    return _find(os.path.join(emit_dir, "img%02d-w%d-jpeg-%05dB-q*.png"
                                              % (n, _w, budget)))
                return _find(os.path.join(emit_dir, "img%02d-w%d-%s-%05dB.png"
                                          % (n, _w, _name, budget)))

            usable = [b for b in budgets
                      if any(img_path(n, "jpeg", b) or img_path(n, "jxl", b)
                             for n in range(1, count + 1))]
            if not usable:
                continue
            rows = [n for n in range(1, count + 1)
                    if any(img_path(n, "orig") or img_path(n, "jpeg", b) or img_path(n, "jxl", b)
                           for b in usable)]
            if not rows:
                continue
            columns = [("orig", None, "original")]
            for b in usable:
                jq = _mean(jcell["jpeg_q"].get(str(b)))
                jscore = _mean(jcell["scores"].get(str(b)))
                columns.append(("jpeg", b, "JPEG ~%dK%s%s"
                                % (b // 1024, " q%.0f" % jq if jq is not None else "",
                                   " · %.0f" % jscore if jscore is not None else "")))
                xs = cell["scores"].get(str(b)) or {}
                columns.append(("jxl", b, "JXL %dK%s%s"
                                % (b // 1024,
                                   " · %.0f" % _mean(xs) if xs else "",
                                   " (n=%d)" % len(xs) if xs else "")))
            sheet = Image.new("RGB", (cell_w * len(columns),
                                      (cell_h + label_h) * len(rows)), "white")
            draw = ImageDraw.Draw(sheet)
            for r, n in enumerate(rows):
                for c, (kind, budget, label) in enumerate(columns):
                    path = img_path(n, kind, budget)
                    x, y = c * cell_w, r * (cell_h + label_h)
                    if path:
                        with Image.open(path) as im:
                            sheet.paste(im.convert("RGB").resize((cell_w, cell_h),
                                                                 Image.LANCZOS), (x, y))
                    else:
                        # a gap means this image did not decode at this budget — not a
                        # missing file — and the column mean is over the images that did
                        draw.text((x + 8, y + cell_h // 2), "did not decode at %s" % label,
                                  fill="#999")
                    draw.text((x + 8, y + cell_h + 3), label, fill="black")
            sheet.save(os.path.join(emit_dir, "sheet-%dpx-%s.png" % (width, name)), "PNG")
            made += 1
    print("\n%d contact sheet(s) in %s" % (made, emit_dir))


def _mean(values):
    """Mean of a {image: score} map (or a list, for older callers)."""
    values = list(values.values()) if isinstance(values, dict) else (values or [])
    return sum(values) / len(values) if values else None


def _hero(emit_dir, width, variants, budgets, count):
    """The first image that has the original and every cell, for the picture table."""
    for n in range(1, count + 1):
        need = [os.path.join(emit_dir, "img%02d-w%d-orig.png" % (n, width))]
        need += [_find(os.path.join(emit_dir, "img%02d-w%d-jpeg-%05dB-q*.png" % (n, width, b)))
                 for b in budgets]
        for v in variants:
            need += [_find(os.path.join(emit_dir, "img%02d-w%d-%s-%05dB.png"
                                        % (n, width, v[0], b))) for b in budgets]
        if all(need):
            return n
    return None


def _picture_table(emit_dir, table, budgets, variants, width, count, image_base):
    """Rows are byte budgets, columns are the original, JPEG and each distance, one image.

    Embedding the pictures in the table is what makes the numbers checkable at a glance: the
    same subject at every setting, with its score underneath.
    """
    if not image_base:
        return []
    n = _hero(emit_dir, width, variants, budgets, count)
    if n is None:
        return []
    base = image_base.rstrip("/")

    def cell(path, score):
        if not path:
            return "—"
        name = os.path.basename(path)
        return "![%s](%s/%s)<br>%s" % (name, base, name,
                                       ("%.0f" % score) if score is not None else "—")

    jcell = table.get((width, "jpeg"), {})
    lines = ["", "#### %d px, image %d, same subject at every setting" % (width, n), ""]
    lines.append("| budget | original | JPEG at that size | "
                 + " | ".join("JXL `%s`" % v[0] for v in variants) + " |")
    lines.append("|" + "---|" * (3 + len(variants)))
    for b in budgets:
        cells = [cell(os.path.join(emit_dir, "img%02d-w%d-orig.png" % (n, width)), None),
                 cell(_find(os.path.join(emit_dir,
                                         "img%02d-w%d-jpeg-%05dB-q*.png" % (n, width, b))),
                      (jcell.get("scores", {}).get(str(b)) or {}).get(str(n)))]
        for v in variants:
            name = v[0]
            cells.append(cell(_find(os.path.join(emit_dir, "img%02d-w%d-%s-%05dB.png"
                                                 % (n, width, name, b))),
                              (table.get((width, name), {}).get("scores", {})
                               .get(str(b)) or {}).get(str(n))))
        lines.append("| **%d B** | %s |" % (b, " | ".join(cells)))
    return lines


def _summary(path, table, budgets, variants, widths, args, image_base=None, emit_dir=None,
             count=0):
    """Markdown for $GITHUB_STEP_SUMMARY: matched-size numbers, then the pictures."""
    lines = ["## Same bytes, different formats", "",
             "Each row is one byte budget. The JPEG column is **bisected to that exact size** "
             "(quality chosen per image), so the comparison is like-for-like; the JXL column is "
             "a prefix of a progressive file cut at the same budget. Mean %s, higher is better "
             "(~90 reads as visually indistinguishable)." % jxl_prefix.metric_name(), ""]
    lines += ["| width | budget | JPEG (quality) | JPEG score | "
              + " | ".join("JXL `%s`" % v[0] for v in variants)
              + " | paired Δ |", "|" + "---|" * (5 + len(variants))]
    for width in widths:
        jcell = table.get((width, "jpeg"))
        if not jcell:
            continue
        for b in budgets:
            j = jcell["scores"].get(str(b), {})
            if not j:
                continue
            q = _mean(jcell["jpeg_q"].get(str(b)))
            cells, deltas = [], []
            for v in variants:
                name = v[0]
                x = table.get((width, name), {}).get("scores", {}).get(str(b), {})
                cells.append("%.0f (n=%d)" % (_mean(x), len(x)) if x else "no decode")
                deltas += [j[k] - x[k] for k in x if k in j]
            lines.append("| %d px | %d B | q%s | %.0f | %s | %s |" % (
                width, b, ("%.0f" % q) if q is not None else "-", _mean(j),
                " | ".join(cells),
                ("%+.0f (n=%d)" % (sum(deltas) / len(deltas), len(deltas))) if deltas else "-"))

    # The store decision: one complete file, priced against a JPEG of the same size. This is
    # what matters if we ship one rendition rather than a growing prefix.
    lines += ["", "### One complete file, against a JPEG of the same size", "",
              "This is the store question, not the prefix question: a finished JXL versus a "
              "finished JPEG bisected to the same bytes. Positive Δ means JXL is better.", "",
              "| width | distance | JXL size | JXL | JPEG | Δ | n |", "|---|---|---|---|---|---|---|"]
    for width in widths:
        for v in variants:
            name = v[0]
            cell = table.get((width, name), {})
            full = cell.get("scores", {}).get("full", {})
            if not full:
                continue
            jpg = cell.get("full_jpeg_score", {})
            paired = [full[k] - jpg[k] for k in full if k in jpg]
            def num(v):
                return "%.0f" % v if v is not None else "-"

            lines.append("| %d px | `%s` | %s KB | %s | %s | %s | %d |" % (
                width, name, num(_mean(cell.get("full_kb", {}))), num(_mean(full)),
                num(_mean(jpg)),
                ("%+.0f" % (sum(paired) / len(paired))) if paired else "-", len(paired)))

    if emit_dir and image_base:
        for width in widths:
            lines += _picture_table(emit_dir, table, budgets, variants, width, count,
                                    image_base)

    if image_base:
        lines += ["", "### Full contact sheets", "",
                  "Pairs at matched bytes: original, then JPEG and JXL at 2/4/8 KB. Every cell "
                  "is shown at 330 px, the size a reader sees."]
        for width in widths:
            for v in variants:
                name = v[0]
                if not table.get((width, name)):
                    continue
                lines += ["", "**%d px, `%s`**" % (width, name), "",
                          "![sheet](%s/sheet-%dpx-%s.png?%s)"
                          % (image_base.rstrip("/"), width, name, args.cache_bust or "1")]
    else:
        lines += ["", "The artifact `jxl-visual` holds the sheets."]
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("wrote %s" % path)


def jxl_prefix_at(url, width):
    """The same thumbnail at another width (the width is a path segment)."""
    import re
    return re.sub(r"/\d+px-", "/%dpx-" % width, url)


if __name__ == "__main__":
    sys.exit(main())
