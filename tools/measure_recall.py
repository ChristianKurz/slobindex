#!/usr/bin/env python3
"""How much search quality does the indexed-character limit cost?

FTS5 stores the first `indexed` characters of every article — 1500 today, ~1,073 bytes per
article at de's sizes, 65 % of the whole corpus. On English that is plausibly 6 GB, so
"800 instead of 1500" deserves a measurement rather than an opinion.

The query set is built from the corpus itself: take words from the *body* of an article, past
character 900, and use them as a query. That offset is deliberately beyond an 800-character
index window, so the query is exactly the evidence a shorter index would lose — and the article
is still findable if the text was indexed.

    python3 tools/measure_recall.py --corpus corpus-de.db --queries 500
    python3 tools/measure_recall.py --corpus idx1500.db --corpus idx800.db --queries 500

Reported per corpus: recall@1, recall@10, MRR.
"""
from __future__ import annotations

import argparse
import random
import re
import sqlite3
import sys

WORD = re.compile(r"[^\W\d_][\wÄÖÜäöüß-]{4,}", re.UNICODE)


def articles(con):
    """[(key, text)] — one decompression per solid segment, every article sliced out of it."""
    from slobindex.core import md_source
    from slobindex.segments import decompressor_for

    arts, segs = md_source(con)
    ctx = decompressor_for(con)
    cache: dict = {}
    out = []
    for seg, key, off, ln in con.execute("SELECT seg, key, off, len FROM %s" % arts):
        if seg not in cache:
            row = con.execute("SELECT data FROM %s WHERE seg=?" % segs, (seg,)).fetchone()
            if not row:
                continue
            cache[seg] = ctx.decompress(row[0], max_output_size=64 << 20)
        out.append((key, cache[seg][off:off + ln].decode("utf-8", "replace")))
    return out


def build_queries(con, count, seed=0, offset=900):
    """[(key, query)] with the query's words taken from beyond `offset` characters."""
    rng = random.Random(seed)
    rows = articles(con)
    rng.shuffle(rows)
    queries = []
    for key, text in rows:
        if len(queries) >= count:
            break
        words = WORD.findall(text[offset:offset + 600])
        if len(words) < 3:
            continue
        queries.append((key, " ".join(words[:3])))
    return queries


def rank_of(con, key, query, limit=10):
    """1-based rank of `key` among the first `limit` FTS hits, or None."""
    try:
        ids = [r[0] for r in con.execute(
            "SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT ?",
            (query, limit)).fetchall()]
    except sqlite3.Error:
        return None
    if not ids:
        return None
    keys = dict(con.execute(
        "SELECT id, key FROM docs WHERE id IN (%s)" % ",".join("?" * len(ids)), ids))
    ordered = [keys.get(i) for i in ids]
    return ordered.index(key) + 1 if key in ordered else None


def rebuild_index(corpus, chars):
    """Rebuild the FTS of `corpus` from its text file, indexing only `chars` per article.

    This is the experiment: the same articles, the same queries, two index widths. It uses the
    merge's own builder so the index under test is the index the build produces.
    """
    from slobindex.build.merge_corpus import _build_fts
    from slobindex.core import open_corpus

    con = open_corpus(corpus)
    try:
        for t in ("fts", "fts_data", "fts_idx", "fts_docsize", "fts_config"):
            try:
                con.execute("DROP TABLE IF EXISTS %s" % t)
            except sqlite3.Error:
                pass
        con.execute("CREATE VIRTUAL TABLE fts USING fts5(key, vol, bin, item, text,"
                    " content='', tokenize='unicode61')")
        _build_fts(con, indexed=chars)
        con.commit()
    finally:
        con.close()


def measure(corpus, count, seed=0, offset=900):
    con = sqlite3.connect("file:%s?mode=ro" % corpus, uri=True)
    try:
        queries = build_queries(con, count, seed, offset)
        if not queries:
            return {"queries": 0, "recall@1": 0.0, "recall@10": 0.0, "mrr": 0.0}
        hits1 = hits10 = 0
        rr = 0.0
        for key, q in queries:
            r = rank_of(con, key, q)
            if r == 1:
                hits1 += 1
            if r:
                hits10 += 1
                rr += 1.0 / r
        n = len(queries)
        return {"queries": n, "recall@1": hits1 / n, "recall@10": hits10 / n, "mrr": rr / n}
    finally:
        con.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="measure-recall", description=__doc__.splitlines()[0])
    ap.add_argument("--corpus", action="append", required=True)
    ap.add_argument("--queries", type=int, default=500)
    ap.add_argument("--offset", type=int, default=900,
                    help="take query words from this character offset onward")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--rebuild", type=int, default=None, metavar="CHARS",
                    help="rebuild this corpus' FTS with only CHARS characters per article")
    a = ap.parse_args(argv)

    print("queries taken from text past character %d — what an 800-char index would not hold\n"
          % a.offset)
    results = {}
    for corpus in a.corpus:
        if a.rebuild:
            rebuild_index(corpus, a.rebuild)
        r = measure(corpus, a.queries, a.seed, a.offset)
        results[corpus] = r
        print("  %-34s %4d queries  recall@1 %.3f  recall@10 %.3f  MRR %.3f"
              % (corpus.split("/")[-1], r["queries"], r["recall@1"], r["recall@10"], r["mrr"]))
    if len(a.corpus) == 2:
        x, y = results[a.corpus[0]], results[a.corpus[1]]
        print("\n  delta recall@10 %+.3f   delta MRR %+.3f"
              % (y["recall@10"] - x["recall@10"], y["mrr"] - x["mrr"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
