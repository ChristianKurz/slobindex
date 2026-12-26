"""Build a standalone full-text FTS5 sidecar over one or more .slob volumes.

The .slob stays the text store; this adds a compact searchable index that the
title-only slob reader can consult next to its ref table:

  docs(id INTEGER PRIMARY KEY, key TEXT, bin INT, item INT)
  fts(text) contentless FTS5, rowid = docs.id

One database per volume (or per canary subset) so a download can be partial and
small. Nothing from the article body is stored twice: the contentless FTS5 table
keeps terms only, and the caller reads the article text from the .slob by
(key? no) docs.bin/item.

Size matters on a metered phone: the artifact is optionally zstd-compressed
(`--zst`), with a long window, and `--max-chars` lets an experiment trade recall
for bytes (0 = the full article text).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time

from .. import slobread
from ..errors import BuildError
from ..text import fold, html_to_text, human

CHUNK_SIZE = 200
REPORT_EVERY = 10.0


def _is_android():
    return "android" in sys.platform or os.environ.get("ANDROID_ROOT") is not None


W: dict = {}


def _init_worker(slob_path):
    W.clear()
    W["slob"] = slobread.Slob(slob_path)


def _extract_chunk(chunk):
    """Extract plain text for a slice of [(key, bin, item)] refs."""
    slob = W["slob"]
    out = []
    for key, b, i in chunk:
        try:
            ctype, markup = slob.get(b, i)
        except Exception:
            continue
        if not markup or "html" not in (ctype or "html"):
            continue
        try:
            text = html_to_text(markup)
        except Exception:
            continue
        if text:
            out.append((key, b, i, text))
    return out


def _refs_for(slob_path, include_titles=()):
    """One ref per distinct article blob, in file order.

    Aard2 stores redirects as extra refs pointing at the canonical blob. In
    enwiki20261101-vol-03 the 3.0 M refs map to only 1.15 M blobs, so indexing by
    title would store the same body 2.6x. Dedup by (bin, item) instead, and keep
    an alias title lookup for `include_titles` so a redirect name still selects
    its blob.

    Returns (refs, found_titles) where found_titles maps the requested title to
    the blob's (key, bin, item).
    """
    wanted = {fold(t): t for t in include_titles}
    found = {}
    sl = slobread.Slob(slob_path)
    seen = set()
    refs = []
    try:
        for key, b, i, frag in sl.iter_refs():
            if frag or key.startswith("~/"):
                continue
            alias = wanted.get(fold(key))
            if alias is not None and alias not in found:
                found[alias] = (key, b, i)
            if (b, i) in seen:
                continue
            seen.add((b, i))
            refs.append((key, b, i))
    finally:
        sl.close()
    return refs, found


def select_refs(refs, limit=None, sample=None, include=()):
    """Pick the subset to index.

    `limit` keeps the first N refs; `sample` then takes N evenly spaced refs across
    the (limited) list, so a canary sees the same size mix as a full volume instead
    of its alphabetically-first edge. `include` is a list of forced (key, bin, item)
    refs (blobs matched by `include_titles`, even if the requested name was a redirect).
    """
    picked = refs[:limit] if limit else list(refs)
    if sample and sample > 0 and sample < len(picked):
        n = len(picked)
        if sample == 1:
            idx = [0]
        else:
            idx = sorted({(i * (n - 1)) // (sample - 1) for i in range(sample)})
        picked = [picked[j] for j in idx]
    if include:
        have = {(b, i) for _k, b, i in picked}
        picked.extend([r for r in include if (r[1], r[2]) not in have])
    return picked


def _iter_chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def build(out_path, slob_paths, lang, jobs=0, limit=None, sample=None,
          include_titles=(), max_chars=0, detail="full", zst_path=None,
          zst_level=19, chunk_size=CHUNK_SIZE, verbose=True):
    """Build one standalone FTS index over the given slobs.

    Returns a stats dict. `detail` is an FTS5 knob: `full` keeps term frequency
    (needed for bm25 ranking), `none` drops the body by ~3x but before a query with
    bm25 can rank it (scores become 0). The default is `full`.
    """
    if len(slob_paths) != 1:
        # One DB per volume is what makes a partial download cheap and keeps the job
        # under the CI limit; silently merging volumes would hide which volume an
        # article came from.
        raise BuildError("build_fts takes exactly one slob volume per database")
    slob_path = slob_paths[0]
    if not os.path.exists(slob_path):
        raise BuildError("no such slob: %s" % slob_path)
    if detail not in ("full", "column", "none"):
        raise BuildError("detail must be full, column or none")
    if zst_level < 1 or zst_level > 22:
        raise BuildError("zst_level must be 1..22")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    for p in (out_path, zst_path):
        if p and os.path.exists(p):
            os.remove(p)

    t0 = time.time()
    all_refs, found = _refs_for(slob_path, include_titles)
    refs = select_refs(all_refs, limit, sample, include=list(found.values()))
    vol = os.path.basename(slob_path).replace(".slob", "")
    if verbose:
        print("  %s: %d distinct article blobs, indexing %d%s"
              % (vol, len(all_refs), len(refs),
                 " (ratio %.3f)" % (len(refs) / len(all_refs)) if all_refs else ""),
              flush=True)
    missing = [t for t in include_titles if t not in found and fold(t) not in
               {fold(k) for k in found}]
    if missing and verbose:
        print("  warning: title(s) not in this volume: %s" % ", ".join(missing), flush=True)

    con = sqlite3.connect(out_path)
    con.executescript(
        "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;PRAGMA cache_size=-65536;\n"
        "CREATE TABLE meta(name TEXT PRIMARY KEY, value TEXT);\n"
        "CREATE TABLE docs(id INTEGER PRIMARY KEY, key TEXT NOT NULL,"
        " bin INTEGER NOT NULL, item INTEGER NOT NULL);\n"
        "CREATE VIRTUAL TABLE fts USING fts5(text, content='', detail=%s,"
        " tokenize=\"unicode61 remove_diacritics 2\");\n" % detail)
    for k, v in (("format", "slob-fts-1"), ("lang", lang), ("volume", vol),
                 ("detail", detail), ("tokenize", "unicode61 remove_diacritics 2"),
                 ("source", os.path.basename(slob_path))):
        con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, v))
    con.commit()

    if jobs and jobs > 1:
        import multiprocessing as mp

        pool = mp.Pool(jobs, _init_worker, (slob_path,), maxtasksperchild=4000)
        try:
            it = pool.imap(_extract_chunk, _iter_chunks(refs, chunk_size), chunksize=1)
            stats = _consume(con, it, len(refs), max_chars, t0, verbose)
        finally:
            pool.close()
            pool.join()
    else:
        _init_worker(slob_path)
        try:
            it = (_extract_chunk(c) for c in _iter_chunks(refs, chunk_size))
            stats = _consume(con, it, len(refs), max_chars, t0, verbose)
        finally:
            W["slob"].close()

    con.commit()
    stats.update({
        "lang": lang, "volume": vol, "selected_articles": len(refs),
        "total_articles": len(all_refs),
        "db_bytes": os.path.getsize(out_path),
    })
    con.close()
    elapsed = time.time() - t0
    stats["seconds"] = round(elapsed, 1)
    stats["articles_per_s"] = round(stats["articles"] / elapsed, 1) if elapsed else 0.0

    if zst_path:
        # Long-window zstd with LDM: the FTS b-tree pages repeat vocabulary across
        # megabytes, so the default 8 MB window leaves a few percent on the table.
        tz = time.time()
        stats["zst_bytes"] = compress_file(out_path, zst_path, zst_level)
        stats["zst_seconds"] = round(time.time() - tz, 1)
        if stats["zst_bytes"]:
            stats["zst_ratio"] = round(stats["db_bytes"] / stats["zst_bytes"], 2)

    if verbose:
        n = stats["articles"] or 1
        print("  built %d articles, %s text -> db %s, zst %s"
              % (stats["articles"], human(stats["chars"]), human(stats["db_bytes"]),
                 human(stats.get("zst_bytes", 0))), flush=True)
        print("  per article: db %.0f B%s | %.1f art/s in %.1fs"
              % (stats["db_bytes"] / n,
                 ", zst %.0f B" % (stats.get("zst_bytes", 0) / n)
                 if stats.get("zst_bytes") else "",
                 stats["articles_per_s"], elapsed), flush=True)
        if stats["total_articles"] and stats["articles"]:
            scale = stats["total_articles"] / stats["articles"]
            print("  projected full volume: %d articles -> db %s, zst %s"
                  % (stats["total_articles"], human(stats["db_bytes"] * scale),
                     human(stats.get("zst_bytes", 0) * scale)), flush=True)
        print("  stats=" + json.dumps(stats, ensure_ascii=False), flush=True)
    return stats


def _consume(con, results, expected, max_chars, t0, verbose):
    n = 0
    chars = 0
    last = 0.0
    pending_docs = []
    pending_fts = []
    batch = 2000

    def flush():
        nonlocal pending_docs, pending_fts
        if pending_docs:
            con.executemany("INSERT INTO docs(key,bin,item) VALUES(?,?,?)", pending_docs)
            con.executemany("INSERT INTO fts(rowid,text) VALUES(?,?)", pending_fts)
            pending_docs = []
            pending_fts = []

    for rows in results:
        for key, b, i, text in rows:
            if max_chars:
                text = text[:max_chars]
            if not text:
                continue
            n += 1
            chars += len(text)
            pending_docs.append((key, b, i))
            pending_fts.append((n, text))
            if len(pending_docs) >= batch:
                flush()
                con.commit()
        now = time.time()
        if verbose and now - last >= REPORT_EVERY:
            last = now
            rate = n / max(now - t0, 1e-9)
            print("  indexed %d/%d articles, %.1f art/s, %.1f MB text"
                  % (n, expected, rate, chars / 1e6), flush=True)
    flush()
    con.commit()
    # Missing pages are normal (dangling refs); an empty index is not.
    if expected and n == 0:
        raise BuildError("no article text extracted from the slob")
    return {"articles": n, "chars": chars}


def compress_file(src, dst, level=19):
    import zstandard as zstd

    params = zstd.ZstdCompressionParameters.from_level(level, window_log=26, enable_ldm=True)
    cctx = zstd.ZstdCompressor(compression_params=params)
    with open(src, "rb") as fi, open(dst, "wb") as fo, cctx.stream_writer(fo, closefd=False) as w:
        shutil.copyfileobj(fi, w, 1 << 20)
    return os.path.getsize(dst)


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="output SQLite index")
    ap.add_argument("--lang", required=True)
    ap.add_argument("--jobs", type=int, default=0, help="worker processes")
    ap.add_argument("--limit", type=int, default=None, help="first N refs only")
    ap.add_argument("--sample", type=int, default=None,
                    help="N evenly spaced refs (canary; 0/all = full)")
    ap.add_argument("--include-title", action="append", default=[], metavar="TITLE",
                    help="always index this exact title (repeatable)")
    ap.add_argument("--max-chars", type=int, default=0,
                    help="index at most N chars per article (0 = full text)")
    ap.add_argument("--detail", default="full", choices=["full", "column", "none"],
                    help="FTS5 detail (full keeps bm25 term frequency)")
    ap.add_argument("--chunk-size", type=int, default=CHUNK_SIZE)
    ap.add_argument("--zst", default=None, metavar="OUT",
                    help="also write a long-window zstd-compressed copy")
    ap.add_argument("--zst-level", type=int, default=19)
    ap.add_argument("slob", nargs="+")
    a = ap.parse_args(argv)
    try:
        jobs = a.jobs or (1 if _is_android() else max(1, os.cpu_count() or 2))
        build(a.out, a.slob, a.lang, jobs=jobs, limit=a.limit, sample=a.sample,
              include_titles=a.include_title, max_chars=a.max_chars, detail=a.detail,
              zst_path=a.zst, zst_level=a.zst_level, chunk_size=a.chunk_size)
    except BuildError as e:
        ap.error(str(e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
