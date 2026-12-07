#!/usr/bin/env python3
"""Rank the images a corpus references, so a byte budget buys the pictures people look at.

The store cannot hold every image (8 GB of renditions is ~19 % of the articles but ~94 % of
read demand), so selection is the whole game. Two signals are free — both already in hand:

  * **article popularity** — pageviews per title (fetch_pageviews writes them);
  * **position in the article** — the lead image is worth far more than the twelfth, and the
    order in the markdown is already the editor's ranking.

    score = views(title) * decay(position)

`decay` defaults to 1/(1+position) in spirit: 1.0, 0.5, 0.33, 0.25 … An image used by several
articles keeps its best score: reuse is what makes a picture worth storing (the key is
wiki-agnostic, so de and en share one copy).

    python3 rank_images.py --corpus corpus-de.db --views views-de.tsv --budget-mb 8000

Prints the ranked list with a running byte estimate. Sizes are estimates until the fetch pass
measures them (`--sizes-from images.db` uses measured sizes from an earlier run instead, which
is what a second pass should do).

    python3 rank_images.py ... --sizes-from images.db --tsv ranked.tsv

The output is the fetch order: take from the top until the budget is spent.
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

# Fallback sizes when nothing has been measured yet. These are the *policy* sizes: a 330 px
# JPEG recompressed at q30, and a PNG kept as a palette image (diagrams, maps). Measured on a
# 79-image sample, see PLAN.md.
DEFAULT_BYTES = {"jpeg": 9216, "png": 6144}
MD_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")


def decay(position: int, curve: str = "lead") -> float:
    """How much an image at `position` (0 = first in the article) is worth.

    `lead` is deliberately gentle: nobody scrolls to the twelfth image, and 1/(1+k) still gives
    it 8 %. `depth` is the pessimistic read-depth shape — the lead is seen by every reader, the
    next few by most, the rest by a fraction — and exists so the difference can be measured
    rather than argued. Both are guesses; the ordering they produce is what must be compared.
    """
    if curve == "flat":
        return 1.0
    if curve == "lead-only":
        return 1.0 if position == 0 else 0.0
    if curve == "depth":
        if position == 0:
            return 1.0
        return 0.6 * (1.0 / position) ** 0.8
    return 1.0 / (1.0 + position)      # lead 1.0, second 0.5, third 0.33 …


def load_views(path) -> dict:
    """title (normalised) -> pageviews. The file is `title<TAB>views`, one per line."""
    views = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 2:
                continue
            try:
                views[parts[0].strip().lower()] = int(parts[1])
            except ValueError:
                continue
    return views


def estimate_bytes(url: str, sizes: dict | None) -> int:
    from ..fetch_images import key_of

    key = key_of(url)
    if sizes and key in sizes:
        return sizes[key]
    return DEFAULT_BYTES["png" if url.lower().split("?")[0].endswith(".png") else "jpeg"]


def article_images(corpus_db):
    """Yield (title, [url, …]) per article, images in document order.

    Works on both layouts: a split corpus (index + `-text.db`) keeps the markdown in the
    attached text file, an older single-file corpus keeps it inline. `core.open_corpus` and
    `core.md_source` are the shared way to ask, so this does not grow a second opinion about
    where the text lives.
    """
    from ..core import md_source, open_corpus
    from ..segments import decompressor_for

    con = open_corpus(corpus_db)
    try:
        arts, segs = md_source(con)
        if not arts:
            raise SystemExit("%s has no markdown (no articles/md_seg)" % corpus_db)
        ctx = decompressor_for(con)
        # Rows arrive ordered by segment, so one decompressed segment is all that is needed at a
        # time. Caching them all held ~6 GB on the real corpus, and the image build was killed
        # for it (exit 137) before writing a single pack.
        seg_now, stream = None, None
        for seg, off, ln, title in con.execute(
                "SELECT seg, off, len, key FROM %s ORDER BY seg, rowid" % arts):
            if seg != seg_now:
                row = con.execute("SELECT data FROM %s WHERE seg=?" % segs, (seg,)).fetchone()
                if not row:
                    seg_now, stream = seg, None
                    continue
                seg_now, stream = seg, ctx.decompress(row[0], max_output_size=64 << 20)
            if stream is None:
                continue
            yield title, MD_IMAGE.findall(stream[off:off + ln].decode("utf-8", "replace"))
    finally:
        con.close()


def rank(corpus_db, views, curve="lead", sizes=None, limit=None, aggregate="max",
         strategy="score"):
    """Order the images to ship.

    `aggregate`: `max` scores an image by the most-viewed article it appears in (a flag used by
    10,000 articles is worth one of them), `sum` by the demand it actually serves (all of them).
    For shared pictures — flags, portraits, icons — sum is the honest number; max is what the
    first version did.

    `strategy`: `score` sorts by score, which fills the budget with whatever scores highest.
    `lead-first` walks articles in view order and takes each one's *first* image before any
    article's second, so that every article anyone reads gets its lead illustration before a
    popular article gets its fifth. That is the "most articles get their first image" objective,
    and it is not the same ordering as `score`.
    """
    from ..fetch_images import key_of

    best: dict = {}
    seen = 0
    for title, urls in article_images(corpus_db):
        seen += 1
        v = views.get((title or "").strip().lower(), 0)
        if not v:
            continue
        first: dict = {}
        for pos, url in enumerate(urls):
            if not url.startswith("http"):
                continue
            key = key_of(url)
            if key in first:                       # count an image once, at its first position
                continue
            first[key] = pos
            score = v * decay(pos, curve)
            if key not in best:
                best[key] = (score, v, pos, url, key, {title})
            elif aggregate == "sum":
                old = best[key]
                best[key] = (old[0] + score, v, min(old[2], pos), old[3], key, old[5] | {title})
            elif score > best[key][0]:
                best[key] = (score, v, pos, url, key, {title})
        if limit and seen >= limit:
            break
    # score first, then the key: a total order, so two runs over the same corpus agree
    # exactly and a published tranche never has to be rewritten.
    rows = sorted(best.values(), key=lambda r: (-r[0], r[4]))
    if strategy == "lead-first":
        # every article's first image before any article's second one, in view order
        leads = [r for r in rows if r[2] == 0]
        leads.sort(key=lambda r: (-r[1], r[4]))
        taken = {r[4] for r in leads}
        rest = [r for r in rows if r[4] not in taken]
        rows = leads + rest
    return rows


def coverage(rows, views, budget_bytes, per_image=8192):
    """(image demand covered, article views whose lead image is shipped) for the first N rows."""
    n = max(0, budget_bytes // per_image)
    chosen = rows[:n]
    total = sum(r[0] for r in rows) or 1.0
    demand = sum(r[0] for r in chosen) / total
    lead_articles = {t for r in chosen if r[2] == 0 for t in r[5]}
    all_views = sum(views.values()) or 1
    lead_share = sum(views.get(t.lower(), 0) for t in lead_articles) / all_views
    return demand, lead_share


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rank-images", description=__doc__.splitlines()[0])
    ap.add_argument("--corpus", required=True, help="corpus db (index or merged, with md_seg)")
    ap.add_argument("--views", required=True, help="title<TAB>views file")
    ap.add_argument("--budget-mb", type=float, default=8000.0)
    ap.add_argument("--curve", default="lead", choices=("lead", "flat", "lead-only", "depth"))
    ap.add_argument("--aggregate", default="max", choices=("max", "sum"),
                    help="score a shared image by its best article (max) or by all of them (sum)")
    ap.add_argument("--strategy", default="score", choices=("score", "lead-first"),
                    help="lead-first takes every article's first image before any article's "
                         "second, in view order")
    ap.add_argument("--limit", type=int, default=None, help="stop after N articles (try it out)")
    ap.add_argument("--sizes-from", default=None, help="images.db with measured sizes")
    ap.add_argument("--tsv", default=None, help="write the full ranking here")
    ap.add_argument("--show", type=int, default=10, help="how many rows to print")
    a = ap.parse_args(argv)

    sizes = {}
    if a.sizes_from and os.path.exists(a.sizes_from):
        con = sqlite3.connect("file:%s?mode=ro" % a.sizes_from, uri=True)
        try:
            sizes = dict(con.execute("SELECT url_key, length(bytes) FROM images"))
        finally:
            con.close()

    views = load_views(a.views)
    ranked = rank(a.corpus, views, a.curve, sizes, a.limit,
                  aggregate=a.aggregate, strategy=a.strategy)
    budget = int(a.budget_mb * 1024 * 1024)

    total, chosen, total_all = 0, 0, 0
    for score, v, pos, url, _key, _titles in ranked:
        total_all += estimate_bytes(url, sizes)
        if total < budget:
            total += estimate_bytes(url, sizes)
            chosen += 1
    from ..text import human

    print("%d distinct images ranked (articles that have a view count)" % len(ranked))
    print("budget %s -> %d images, %.1f KB each on average, %s in total"
          % (human(budget), chosen, total / max(chosen, 1) / 1024, human(total)))
    print("every ranked image would cost %s" % human(total_all))
    for budget in (2 << 30, 8 << 30, 40 << 30):
        demand, leads = coverage(ranked, views, budget)
        print("  at %-6s image demand %.1f%%, articles with their lead %.1f%%"
              % (human(budget), 100 * demand, 100 * leads))
    print()
    print("  rank  score        views  pos  est    image")
    for i, (score, v, pos, url, _key, _titles) in enumerate(ranked[: a.show], 1):
        print("  %4d  %10.0f %8d  %3d  %5.1fK  %s"
              % (i, score, v, pos, estimate_bytes(url, sizes) / 1024, url[-64:]))

    if a.tsv:
        with open(a.tsv, "w", encoding="utf-8") as f:
            f.write("rank\tscore\tviews\tposition\test_bytes\turl\n")
            for i, (score, v, pos, url, _key, _titles) in enumerate(ranked, 1):
                f.write("%d\t%.1f\t%d\t%d\t%d\t%s\n"
                        % (i, score, v, pos, estimate_bytes(url, sizes), url))
        print("\nwrote %s" % a.tsv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
