"""Build one SQLite file per language, in one pass over the .slob.

One row per article carries everything the runtime needs:

  articles  key, slug, lang, vol, bin, item, md BLOB    the only copy of the text (zstd)
  fts       contentless FTS5, terms only               search, no stored values
  refs      title -> (vol, bin, item)                  lookup
  docs      id, key, norm, vol, bin, item, lat, lon    link-graph nodes
  edges     src, dst                                   wikilinks
  aliases   norm, doc, key                             redirects / surface forms

Workers convert CHUNK_SIZE-article slices of the deduped refs table in parallel, each
into its own scratch db; ids and edges are resolved by the parent, which merges them in.
See slobindex/schema.py for the table definitions.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time

import zstandard as zstd

from .. import slobread
from ..schema import ARTICLES, DOCS, SCHEMA, stamp
from ..segments import SegmentWriter
from ..text import fold
from . import links
from . import markup as bm


def _snippet_for_fts(markdown, limit=1500):
    """The text FTS5 indexes. Kept short: terms beyond the lead add nothing."""
    return markdown[:limit]


# Articles per worker task. 200 averages out the 8 KB..567 KB spread while staying
# small enough that a 4-worker pool never waits on one long task.
CHUNK_SIZE = 200
# Progress cadence: frequent enough to catch a stall early (a chunk takes ~10 s), cheap
# enough not to flood the CI log over a multi-hour job.
REPORT_EVERY = 60.0


def _is_android():
    """multiprocessing workers die with SIGSYS under Android's seccomp filter."""
    return "android" in sys.platform or os.environ.get("ANDROID_ROOT") is not None


# One process per worker, each converting a slice of bins into its own scratch DB;
# the main process merges them. A bin is 6..58 articles (mean 28) and costs ~2 s of
# conversion, so bins are the natural work unit and chunksize must stay at 1.
W = {}


def _init_worker(slob_path, scratch, vol, lang, dict_bytes, limit, popularity=None):
    W.clear()
    W.update(
        slob=slobread.Slob(slob_path),
        scratch=scratch,
        vol=vol,
        lang=lang,
        limit=limit,
        out=None,
        n=0,
        titles=None,
        dict_bytes=dict_bytes,
        popularity=popularity or {},
        seg_base=0,
        seg=SegmentWriter(level=bm.ZSTD_LEVEL, dict_data=dict_bytes),
    )


# (bin, item) -> title for the volume the current worker holds. Cleared in _init_worker:
# keying it by (bin, item) alone would collide between volumes in one process.


def _worker_db():
    if W["out"] is None:
        import multiprocessing as mp

        wid = mp.current_process()._identity[0] if mp.current_process()._identity else 0
        path = os.path.join(W["scratch"], "%s.w%d.db" % (W["vol"], wid))
        con = sqlite3.connect(path)
        con.executescript(
            "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;PRAGMA cache_size=-65536;"
            "CREATE TABLE IF NOT EXISTS articles(key TEXT PRIMARY KEY, slug TEXT, lang TEXT,"
            " vol TEXT, bin INT, item INT, seg INT, off INT, len INT, html_bytes INT,"
            " md_bytes INT, pop INT);"
            "CREATE TABLE IF NOT EXISTS md_seg(seg INTEGER PRIMARY KEY, data BLOB NOT NULL);"
            "CREATE TABLE IF NOT EXISTS docs(key TEXT PRIMARY KEY, norm TEXT, vol TEXT,"
            " bin INT, item INT, lat REAL, lon REAL, slug TEXT);"
            "CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT);"
            "CREATE TABLE IF NOT EXISTS aliases(norm TEXT, key TEXT, src_key TEXT);"
        )
        W["out"] = con
    return W["out"]


def _convert_chunk(chunk):
    """Convert one fixed-size slice of refs: [(title, bin, item), ...].

    A task is a *count of articles*, not a bin: bins hold 6..58 articles, so bin-sized
    tasks made the pool ragged. Article size varies 8 KB..567 KB, but 200 articles
    average that out, which is what makes fixed-count chunks good enough here — no
    broker is needed, `imap_unordered` already hands the next chunk to a free worker.

    Everything is keyed by title in the worker: doc ids are assigned by the parent,
    the only place that can know them.
    """
    import re as _re

    slob = W["slob"]
    con = _worker_db()
    batch = {"articles": [], "docs": [], "edges": [], "aliases": []}

    def flush():
        for t, rows in batch.items():
            if rows:
                con.executemany(
                    "INSERT OR REPLACE INTO %s VALUES(%s)" % (t, ",".join("?" * len(rows[0]))),
                    rows)
        for t in batch:
            batch[t] = []

    for key, bin_index, item in chunk:
        if W["limit"] and W["n"] >= W["limit"]:
            break
        try:
            ctype, markup = slob.get(bin_index, item)
        except Exception:
            continue
        if not markup or "html" not in (ctype or "html"):
            continue
        header_title = bm.markup_key(markup)
        if not key or key.startswith("~/"):
            continue
        try:
            md = bm.html_to_markdown(markup)
        except Exception:
            continue
        if not md:
            continue
        loc = links.article_location(markup)
        lat, lon = loc if loc else (None, None)
        slug = bm.slug_of(bm._bs(markup[:4000]), key)
        W["seg"].add(key, md)
        batch["articles"].append((key, slug, W["lang"], W["vol"], bin_index, item,
                                  0, 0, len(md.encode()), len(markup.encode()),
                                  len(md.encode()), W["popularity"].get(key, 0)))
        batch["docs"].append((key, fold(key), W["vol"], bin_index, item, lat, lon, slug))
        for t in links.link_targets(markup):
            if t != key:
                batch["edges"].append((key, t))
        header = _re.sub(r"\s+", " ", header_title or key)
        if header != key:
            batch["aliases"].append((fold(header), header, key))
        W["n"] += 1
        if len(batch["articles"]) >= 200:
            flush()
    flush()
    _write_segments(con)
    con.commit()
    return W["n"]


def _write_segments(con):
    """Flush this worker's solid segments and point each article at its byte range."""
    segments, offsets = W["seg"].close()
    if not segments:
        return
    base = W["seg_base"]
    con.executemany("INSERT OR REPLACE INTO md_seg VALUES(?,?)",
                    [(base + s0, data) for s0, data in segments])
    con.executemany("UPDATE articles SET seg=?, off=?, len=? WHERE key=?",
                    [(base + s0, off, ln, key) for key, s0, off, ln in offsets])
    W["seg_base"] = base + len(segments)
    W["seg"] = SegmentWriter(level=bm.ZSTD_LEVEL, dict_data=W.get("dict_bytes"))


def load_popularity(path):
    """Read a pageviews file (title<TAB>count) into {title: int}."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.rsplit("\t", 1)
            if len(parts) != 2:
                continue
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return out


def ref_chunks(slob_path, chunk_size=CHUNK_SIZE, popularity=None):
    """[(title, bin, item)] deduped by title, sliced into fixed-count chunks.

    Deduping here is what stops Aard2's historical revisions (12.9 % of vol-03's refs)
    from reaching a worker at all: the dict is built from the cheap refs table, before
    any page is read.

    `popularity` maps title -> pageviews (or any higher-is-more-used number). When
    given, refs are sorted most-popular first, so chunk 0 holds the long tail of real
    use and a user who downloads only the first few chunks keeps ~90 % of queries
    locality. Titles not in the map sort last, stably, so a missing map is deterministic.
    """
    slob = slobread.Slob(slob_path)
    seen = {}
    try:
        for key, b, i, frag in slob.iter_refs():
            if frag or key.startswith("~/"):
                continue
            seen.setdefault(key, (b, i))
    finally:
        slob.close()
    refs = [(k, b, i) for k, (b, i) in seen.items()]
    if popularity:
        # Most-requested first; unknown titles sink to the tail in stable title order.
        refs.sort(key=lambda r: popularity.get(r[0], -1), reverse=True)
    return [refs[i:i + chunk_size] for i in range(0, len(refs), chunk_size)], len(refs)


def build(db_path, slob_paths, lang, jobs=0, limit=None, verbose=True,
          chunk_size=CHUNK_SIZE, shard=None, popularity=None, dict_file=None):
    """One pass over every volume: articles, refs, fts and the link graph."""
    con = sqlite3.connect(db_path)
    con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;" + SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("format", "unified-1"))
    stamp(con)
    con.commit()

    t0 = time.time()

    # ---- dictionary ----
    # A part must carry the dictionary its own segments were compressed with, and every part
    # of a language should carry the *same* one: a per-job dictionary means the merge has to
    # decompress and recompress the whole corpus into one of them, which measured 2.3x worse
    # (0.456 vs 0.200). `dict_file` is how the build shares one dictionary across jobs.
    dic = _load_dict(con, lang)
    if dic is None and dict_file:
        with open(dict_file, "rb") as f:
            raw = f.read()
        dic = zstd.ZstdCompressionDict(raw)
        con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)",
                    ("wiki:%s" % lang, lang, raw))
        con.commit()
        if verbose:
            print("dictionary: %d bytes from %s" % (len(raw), dict_file), flush=True)
    if dic is None:
        samples = sample_markdown(slob_paths[0])
        dic = bm.train_dict(samples)
        if dic is not None:
            con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)",
                        ("wiki:%s" % lang, lang, dic.as_bytes()))
            con.commit()
        if verbose:
            print("dictionary: %d bytes (%.0fs)"
                  % (len(dic.as_bytes()) if dic else 0, time.time() - t0), flush=True)
    cctx = zstd.ZstdCompressor(level=bm.ZSTD_LEVEL, dict_data=dic) if dic else \
        zstd.ZstdCompressor(level=bm.ZSTD_LEVEL)

    next_id = 1
    scratch = os.path.join(os.path.dirname(os.path.abspath(db_path)), "scratch_corpus")
    for path in slob_paths:
        next_id = _build_volume(con, cctx, path, lang, next_id, limit, verbose, scratch,
                                jobs, chunk_size, shard, popularity)

    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    n, hb, mb = con.execute(
        "SELECT count(*), coalesce(sum(html_bytes),0), coalesce(sum(md_bytes),0)"
        " FROM articles").fetchone()
    zb = con.execute("SELECT coalesce(sum(length(data)),0) FROM md_seg").fetchone()[0]
    ne = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    nd = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.commit()
    con.close()
    if verbose:
        print("unified %s: %d articles, %d docs, %d edges, %.1f MB html -> %.1f MB zstd"
              % (lang, n, nd, ne, hb / 1e6, zb / 1e6), flush=True)
    return {"articles": n, "docs": nd, "edges": ne, "zst_bytes": zb}


def sample_markdown(slob_path, count=None):
    """A few hundred article bodies from one slob, for training a dictionary.

    Shared by the build and by the job that trains the one dictionary a language uses, so
    both see the same kind of text.
    """
    count = count or bm.DICT_TRAIN_SAMPLE
    samples = []
    first = slobread.Slob(slob_path)
    try:
        for _key, b, i, frag in first.iter_refs():
            if frag:
                continue
            try:
                md = bm.html_to_markdown(first.get(b, i)[1])
            except Exception:
                continue
            if md:
                samples.append(md.encode())
            if len(samples) >= count:
                break
    finally:
        first.close()
    return samples


def _load_dict(con, lang):
    row = con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
    return zstd.ZstdCompressionDict(row[0]) if row else None


def _build_volume(con, cctx, slob_path, lang, next_id, limit, verbose, scratch,
                  jobs=0, chunk_size=CHUNK_SIZE, shard=None, popularity=None):
    vol = os.path.basename(slob_path).replace(".slob", "")
    if con.execute("SELECT 1 FROM meta WHERE name=?", ("complete:" + vol,)).fetchone():
        if verbose:
            print("already complete:", vol, flush=True)
        return next_id

    t0 = time.time()
    os.makedirs(scratch, exist_ok=True)

    chunks, n_refs = ref_chunks(slob_path, chunk_size, popularity)
    if shard:
        i, n = shard
        # CONTIGUOUS, not strided: with popularity-ordered refs, shard 0 must hold the
        # most-viewed block so a user who downloads the first k shards keeps the head of
        # real query locality. `chunks[i::n]` would scatter the popular chunks across
        # every shard, destroying exactly that property.
        step = -(-len(chunks) // n)
        chunks = chunks[i * step : (i + 1) * step]
    if verbose:
        print("  %s: %d distinct articles in %d chunks%s"
              % (vol, n_refs, len(chunks),
                 " (shard %d/%d)" % (shard[0] + 1, shard[1]) if shard else ""), flush=True)
    if not jobs:
        jobs = 1 if _is_android() else max(1, (os.cpu_count() or 2))

    n = 0
    if jobs > 1:
        import multiprocessing as mp

        dict_bytes = None
        row = con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
        if row:
            dict_bytes = row[0]
        pool = mp.Pool(jobs, _init_worker, (slob_path, scratch, vol, lang, dict_bytes, limit, popularity),
                       maxtasksperchild=4000)
        try:
            done = 0
            last_report = 0.0
            last_pct = [-10]   # per-volume, so annotations restart for each volume
            total = len(chunks) * chunk_size
            # With --limit the pool stops early, so an ETA against the whole volume is a
            # lie: a 2000-article smoke build of the *most-viewed* articles reported
            # "ETA 1595 min" while it needed ten. Target what the run will actually do.
            target = min(total, limit * jobs) if limit else total
            for done, _ in enumerate(pool.imap_unordered(_convert_chunk, chunks, chunksize=1), 1):
                # Time-based reporting: a stalled pool must be visible within a minute,
                # not after the next count milestone. CI logs are the only window we
                # have into a 6-hour job.
                now = time.time()
                if verbose and (now - last_report >= REPORT_EVERY or done == len(chunks)):
                    last_report = now
                    arts = done * chunk_size
                    elapsed = now - t0
                    rate = arts / elapsed if elapsed else 0
                    eta = (target - arts) / rate / 60 if rate else 0
                    suffix = " of %d in volume" % total if target != total else ""
                    print("  %s: %d/%d chunks, ~%d/%d articles%s, %.1f art/s, ETA %.0f min"
                          % (vol, done, len(chunks), arts, target, suffix, rate, eta),
                          flush=True)
                    # ::notice:: annotations appear on the run page and survive the
                    # log truncation GitHub applies to long steps.
                    if os.environ.get("GITHUB_ACTIONS") and target:
                        pct = 100 * arts // target
                        if pct >= last_pct[0] + 10:
                            last_pct[0] = pct
                            print("::notice::%s %d%% (%d articles, %.1f art/s, ETA %.0f min)"
                                  % (vol, pct, arts, rate, eta), flush=True)
        finally:
            pool.close()
            pool.join()
        n = _merge_workers(con, scratch, vol, next_id, verbose)
    else:
        _init_worker(slob_path, scratch, vol, lang,
                     (con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone() or [None])[0],
                     limit, popularity)
        last_report = 0.0
        total = len(chunks) * chunk_size
        for i, chunk in enumerate(chunks, 1):
            _convert_chunk(chunk)
            now = time.time()
            if verbose and (now - last_report >= REPORT_EVERY or i == len(chunks)):
                last_report = now
                arts = i * chunk_size
                rate = arts / max(now - t0, 1)
                print("  %s: %d/%d chunks, ~%d/%d articles, %.1f art/s, ETA %.0f min"
                      % (vol, i, len(chunks), arts, min(total, limit or total), rate,
                         (min(total, limit or total) - arts) / max(rate, 0.1) / 60),
                      flush=True)
        n = _merge_workers(con, scratch, vol, next_id, verbose)

    if shard:
        # A shard may only speak for itself. `complete:<vol>` used to be written by every
        # shard with its own count, so it held whichever shard finished last — summing the
        # keys undercounted the corpus by 4.5x and looked authoritative. The `shard:` key
        # is the truth, and the merger requires the whole set of them.
        i, ns = shard
        con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                    ("shard:%s:%d/%d" % (vol, i + 1, ns), str(n)))
    else:
        con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("complete:" + vol, str(n)))
        con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("shard:%s:1/1" % vol, str(n)))
    con.commit()
    if verbose:
        print("volume %s: %d articles in %.0fs" % (vol, n, time.time() - t0), flush=True)
    return next_id + n


def _merge_workers(con, scratch, vol, next_id, verbose):
    """Fold the worker DBs into the main file, assigning doc ids and resolving edges.

    Workers key everything by *title*; ids are assigned here once, so they are dense and
    independent of which worker handled which bin. Articles keep their key as the link to
    the fts row (a contentless fts stores no values, so rowid is the only handle).
    """
    import glob

    parts = sorted(glob.glob(os.path.join(scratch, "%s.w*.db" % vol)))
    if verbose:
        print("  merging %d worker database(s)" % len(parts), flush=True)
    key2id = {}
    edges = []
    seg_base = 0
    for p in parts:
        con.execute("ATTACH DATABASE ? AS w", (p,))
        # segment ids are per-worker; shift them so they stay unique across workers
        wmax = con.execute("SELECT coalesce(max(seg), -1) FROM w.md_seg").fetchone()[0]
        con.execute(
            f"INSERT OR REPLACE INTO {ARTICLES}"
            f" SELECT key,slug,lang,vol,bin,item,seg+{seg_base},off,len,html_bytes,md_bytes,pop"
            f" FROM w.articles")
        con.execute("INSERT OR REPLACE INTO md_seg SELECT seg+?, data FROM w.md_seg",
                    (seg_base,))
        seg_base += wmax + 1
        for key, slug, norm, b, i, lat, lon in con.execute(
                "SELECT key,slug,norm,bin,item,lat,lon FROM w.docs").fetchall():
            did = key2id.get(key)
            if did is None:
                did = key2id[key] = next_id + len(key2id)
                con.execute(
                    f"INSERT INTO {DOCS}"
                    " VALUES(?,?,?,?,?,?,?,?,?)", (did, key, norm, vol, b, i, lat, lon, slug))
        con.execute("INSERT OR REPLACE INTO refs(norm,key,vol,bin,item)"
                    " SELECT norm,key,vol,bin,item FROM w.docs")
        edges.extend(con.execute("SELECT src,dst FROM w.edges").fetchall())
        # worker rows are (folded surface form, surface form, article key)
        for norm, surface, src_key in con.execute(
                "SELECT norm,key,src_key FROM w.aliases").fetchall():
            did = key2id.get(src_key)
            if did is not None:
                con.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?)", (norm, did, surface))
        con.commit()
        con.execute("DETACH DATABASE w")
        for suf in ("", "-wal", "-shm"):
            try:
                os.unlink(p + suf)
            except OSError:
                pass

    # Edges are stored as *titles*, not as this part's local doc ids. Resolving them here meant
    # a link to an article in another part did not resolve and was dropped — measured at 3 % of
    # the links surviving in a 1,000-article part (48 of 1,515), and a full-corpus graph that was
    # in reality almost empty. The merge resolves them once every part is in.
    pairs = {(a, b) for a, b in edges if a != b}
    con.executemany("INSERT OR IGNORE INTO edges(src,dst) VALUES(?,?)", sorted(pairs))

    # No FTS and no staged text in a part: the index is built once, in the merge, from
    # md_seg. Carrying the text here cost 35 % of every part and 10 GB of dead pages.
    con.commit()
    return len(key2id)


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--lang", required=True)
    ap.add_argument("--limit", type=int, default=None,
                    help="articles PER WORKER (debug): with --jobs 1 the first N refs, "
                         "i.e. the N most-viewed when --popularity is given")
    ap.add_argument("--jobs", type=int, default=0, help="worker processes")
    ap.add_argument("--chunk-size", type=int, default=CHUNK_SIZE,
                    help="articles per worker task (default %d)" % CHUNK_SIZE)
    ap.add_argument("--shard", default=None, metavar="I/N",
                    help="take every N-th chunk, 1-based (split one volume across jobs)")
    ap.add_argument("--popularity", default=None, metavar="FILE",
                    help="pageviews file (title<TAB>views); most-viewed articles land in early chunks")
    ap.add_argument("--dict", dest="dict_file", default=None, metavar="FILE",
                    help="zstd dictionary to compress this part with, so every job of a "
                         "language shares one (see --train-dict)")
    ap.add_argument("--train-dict", dest="train_dict", default=None, metavar="OUT",
                    help="train a dictionary from these slobs into OUT and exit; the merge can "
                         "then copy segments verbatim instead of recompressing them")
    ap.add_argument("slob", nargs="+")
    a = ap.parse_args()
    if a.train_dict:
        samples = sample_markdown(a.slob[0])
        dic = bm.train_dict(samples)
        if dic is None:
            ap.error("could not train a dictionary from %s (too little text?)" % a.slob[0])
        with open(a.train_dict, "wb") as f:
            f.write(dic.as_bytes())
        print("dictionary: %d bytes from %d samples -> %s"
              % (len(dic.as_bytes()), len(samples), a.train_dict), flush=True)
        return
    os.makedirs(os.path.dirname(os.path.abspath(a.db)) or ".", exist_ok=True)
    shard = None
    if a.shard:
        i, n = (int(x) for x in a.shard.replace("/", " ").split())
        if not (1 <= i <= n):
            ap.error("--shard I/N needs 1 <= I <= N")
        shard = (i - 1, n)
    popularity = load_popularity(a.popularity) if a.popularity else None
    build(a.db, a.slob, a.lang, a.jobs, a.limit, chunk_size=a.chunk_size, shard=shard,
          popularity=popularity, dict_file=a.dict_file)


if __name__ == "__main__":
    main()
