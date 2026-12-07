"""Merge per-volume corpora into one file per language, and verify it.

Both used to live as heredocs inside the workflow, which meant the only way to test
them was a 40-minute CI run. They are plain functions here so `tests/` can cover them
in milliseconds.

The merge has one subtlety that caused a real bug: a contentless FTS5 table stores no
column values, so `INSERT INTO fts(key,…) SELECT key,…` copies NULLs and search then
returns nothing. Rowids are the only link between `fts` and `articles`, so the terms are
rebuilt from `fts_stage` with their rowids preserved, and the stage is dropped.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
import subprocess
import sys

import zstandard as zstd

from .. import segments  # needs zstandard; imported here so a missing dependency
from ..build.markup import ZSTD_LEVEL
from ..errors import BuildError  # fails at startup rather than mid-merge
from ..schema import (
    ARTICLES_COLS,
    ARTICLES_SEL,
    DOCS_SEL,  # single source of truth
    check_version,
    stamp,
)


# sqlite internals and the FTS5 *shadow* tables (fts_data, fts_idx, ...). The virtual
# table itself must be kept — that is where the index is inserted into after the merge.
def _keep_schema(sql: str) -> bool:
    if sql.startswith("CREATE TABLE sqlite_") or sql.startswith("CREATE TABLE '"):
        return False
    return not sql.startswith("CREATE TABLE fts_")


def language_of(path: str) -> str:
    """corpus-part-<lang>-vol<NN>.db -> <lang>.

    The workflow names parts this way; anything else is a build mistake worth failing
    on rather than guessing.
    """
    m = re.match(r"corpus-part-([a-z]{2})-vol\d+(-s\d+)?\.db$", os.path.basename(path))
    if not m:
        raise BuildError(
            "bad part name %r: expected corpus-part-<lang>-vol<NN>[-s<NN>].db"
            % os.path.basename(path)
        )
    return m.group(1)


_VOL_RE = re.compile(r"corpus-part-[a-z]{2}-vol(\d+)(?:-s(\d+))?\.db$")


def _check_shard_set(files):
    """Every shard of every volume must be present.

    The build writes `shard:<vol>:<i>/<n>` into meta. A missing shard still merges into a
    file that passes `doc == articles`, so nothing else would notice that a slice of the
    corpus is absent — which is exactly the failure this guards.
    """
    seen: dict[str, dict[int, int]] = {}
    for f in files:
        m = _VOL_RE.search(os.path.basename(f))
        if not m:
            raise BuildError("unexpected part name %r" % os.path.basename(f))
        vol, idx = m.group(1), int(m.group(2) or 1)
        con = sqlite3.connect("file:%s?mode=ro" % f, uri=True)
        try:
            rows = con.execute(
                "SELECT name FROM meta WHERE name LIKE 'shard:%'").fetchall()
        finally:
            con.close()
        total = None
        for (name,) in rows:
            _tag, _vol, spec = name.split(":", 2)
            i, n = (int(x) for x in spec.split("/"))
            if i == idx:
                total = n
        if total is None:
            raise BuildError("%s: no shard marker in meta (built by an older pipeline?)"
                             % os.path.basename(f))
        seen.setdefault(vol, {})[idx] = total
    for vol, shards in sorted(seen.items()):
        totals = set(shards.values())
        if len(totals) != 1:
            raise BuildError("vol %s: shards disagree about the total: %s" % (vol, totals))
        total = totals.pop()
        missing = sorted(set(range(1, total + 1)) - set(shards))
        if missing:
            raise BuildError(
                "vol %s: shard(s) %s of %d missing — refusing to merge an incomplete "
                "corpus" % (vol, missing, total))


def _dictionary_bytes_of(path) -> bytes:
    """A part's raw dictionary (b"" when it has none) — read before merging, to decide policy."""
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    try:
        row = con.execute("SELECT data FROM dict WHERE name LIKE 'wiki:%' LIMIT 1").fetchone()
    except sqlite3.Error:
        return b""
    finally:
        con.close()
    return row[0] if row else b""


def _part_dictionary(con, schema: str):
    """A part's zstd dictionary (bytes), or None when it compressed without one."""
    try:
        row = con.execute("SELECT data FROM %s.dict WHERE name LIKE 'wiki:%%' LIMIT 1"
                          % schema).fetchone()
    except sqlite3.Error:
        return None
    return zstd.ZstdCompressionDict(row[0]) if row else None


def _dict_bytes(d) -> bytes:
    return d.as_bytes() if d is not None else b""


def merge(parts_dir: str, out_dir: str, verbose=True) -> dict:
    """Concatenate the volume corpora per language. Returns {lang: stats}."""
    os.makedirs(out_dir, exist_ok=True)
    groups: dict[str, list[str]] = {}
    for p in sorted(glob.glob(os.path.join(parts_dir, "corpus-part-*.db"))):
        groups.setdefault(language_of(p), []).append(p)
    if not groups:
        raise BuildError("no corpus-part-*.db in %s" % parts_dir)

    stats = {}
    for lang, files in sorted(groups.items()):
        _check_shard_set(files)
        expected_segments = 0
        # One dictionary or none. Measured on real text (level 12): a dictionary is worth 12%
        # at 50 KB segments, 0.2% at 1.24 MB — which is what these parts use — and costs 4.5%
        # at 4 MB. Applying one volume's dictionary to another volume's text costs 16%
        # (0.341 vs 0.295), which is exactly what merge #6 did: 14.4 GB instead of ~6.3 GB.
        # So: share it only when every part already does, otherwise compress without one.
        dicts = {_dictionary_bytes_of(f) for f in files}
        shared = len(dicts) == 1 and dicts != {b""}
        target_dict = zstd.ZstdCompressionDict(dicts.pop()) if shared else None
        differing = 0
        merge_threads = min(4, os.cpu_count() or 1)
        if not shared and verbose:
            print("%s: parts carry %d different dictionaries; merging without one (measured: "
                  "a dictionary is worth nothing at this segment size, a mismatched one costs "
                  "16%%)" % (lang, len(dicts)), flush=True)
        out = os.path.join(out_dir, "corpus-%s.db" % lang)
        con = sqlite3.connect(out)
        con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;")
        con.execute("CREATE TABLE IF NOT EXISTS edge_stage(src_key TEXT, dst_key TEXT)")
        con.execute("ATTACH DATABASE ? AS src", (files[0],))
        # Tables AND plain indexes: docs_key is a UNIQUE INDEX, not a table constraint,
        # so dropping it would let INSERT OR IGNORE INTO docs keep duplicate titles
        # while articles (PRIMARY KEY) collapsed them -> docs > articles after a merge.
        schema = [
            r[0]
            for r in con.execute(
                "SELECT sql FROM src.sqlite_master "
                "WHERE type IN ('table', 'index') AND sql IS NOT NULL"
            )
            if _keep_schema(r[0])
        ]
        con.execute("DETACH DATABASE src")
        for sql in schema:
            con.execute(sql)
        con.commit()

        for f in files:
            con.execute("ATTACH DATABASE ? AS w", (f,))
            # A part written by another schema version must not be merged: the column
            # sets would not line up and the result would look healthy but be wrong.
            try:
                check_version(con, os.path.basename(f), schema="w")
            except ValueError as e:
                con.execute("DETACH DATABASE w")
                raise BuildError("%s\n  (part: %s)" % (e, f)) from None
            # docs.id and edges(src,dst) are per-volume too: every part starts at 1.
            # Insert docs without their id, then rebuild edges by resolving the
            # endpoint keys, so nothing depends on a part's local numbering.
            con.execute(
                f"INSERT OR IGNORE INTO docs({DOCS_SEL})"
                f" SELECT {DOCS_SEL} FROM w.docs"
            )
            # Edges are resolved by *key* into a staging table and stored as ids only after
            # every part has been read. Resolving per part (the previous shape) meant an edge
            # pointing into a part that had not been merged yet simply did not join, and was
            # dropped — which is why a 12-part merge reported 32.1 M edges and a 5-part merge
            # of the same corpus 63.6 M.
            # edges hold titles in a part, so they need no local resolution here
            con.execute("INSERT INTO edge_stage(src_key, dst_key) SELECT src, dst FROM w.edges")
            # `seg` numbering is per part, like docs.id and edges were: every part starts
            # at segment 0. Copying md_seg as-is therefore made the second part's segments
            # collide with the first part's and be silently DROPPED, leaving its articles
            # pointing at another part's bytes at their own offset — wrong article bodies,
            # and an FTS built from them would index the wrong text. Shift this part's
            # segments past everything already merged, and shift the articles with them.
            shift = con.execute(
                "SELECT coalesce(max(seg), -1) + 1 FROM md_seg").fetchone()[0]
            # Each volume job trains its own zstd dictionary, so a part's segments can only
            # be decompressed with *that part's* dictionary. Copying the blobs and keeping
            # one dictionary in the merged file decodes garbage for every other volume
            # (measured: three parts, three different 112,640-byte dictionaries, one name) —
            # the merge would look healthy and the text would be silently wrong.
            part_dict = _part_dictionary(con, "w")
            if _dict_bytes(part_dict) != _dict_bytes(target_dict):
                differing += 1
            same_dict = _dict_bytes(part_dict) == _dict_bytes(target_dict)
            src = zstd.ZstdDecompressor(dict_data=part_dict) if part_dict \
                else zstd.ZstdDecompressor()
            dst = zstd.ZstdCompressor(level=ZSTD_LEVEL, dict_data=target_dict,
                                      threads=merge_threads) if target_dict \
                else zstd.ZstdCompressor(level=ZSTD_LEVEL, threads=merge_threads)

            # Rebuild the part's segments around the articles that survive deduplication.
            # A title can appear in two parts (the merged corpus keeps one row), and leaving
            # the dropped copy's bytes in place punches a hole no article owns — which the
            # tiling check catches, rightly: 'Max Immelmann' started 12,737 bytes late in
            # merge run #5. Compacting here also drops text that used to be shipped twice.
            plain = {}
            for seg, blob in con.execute("SELECT seg, data FROM w.md_seg"):
                plain[seg] = src.decompress(blob, max_output_size=64 << 20)
            per_seg: dict[int, list] = {}
            for row in con.execute(
                    "SELECT key, slug, lang, vol, bin, item, seg, off, len,"
                    " html_bytes, md_bytes, pop FROM w.articles ORDER BY seg, off"):
                per_seg.setdefault(row[6], []).append(row)
            kept_segments = 0
            dropped = 0
            verbatim = 0
            for seg in sorted(per_seg):
                blob = plain.get(seg)
                if blob is None:
                    continue
                buf = bytearray()          # not `out`: that is the output path
                rows = []
                kept_here = 0
                for (key, slug, lg, vol, binx, item, _seg, off, ln, hb, mb_, pop) in per_seg[seg]:
                    if con.execute("SELECT 1 FROM articles WHERE key=?", (key,)).fetchone():
                        dropped += 1        # a title that already came from an earlier part
                        continue
                    rows.append((key, slug, lg, vol, binx, item, shift + kept_segments,
                                 len(buf), ln, hb, mb_, pop))
                    buf += blob[off:off + ln]
                    kept_here += 1
                if not rows:
                    continue
                if same_dict and kept_here == len(per_seg[seg]):
                    # the bytes are already in the merged file's dictionary and nothing was
                    # dropped from this segment: copy it, do not decompress and compress again
                    con.execute("INSERT INTO md_seg(seg, data) SELECT ?, data FROM w.md_seg"
                                " WHERE seg=?", (shift + kept_segments, seg))
                    verbatim += 1
                else:
                    con.execute("INSERT INTO md_seg(seg, data) VALUES (?, ?)",
                                (shift + kept_segments, dst.compress(bytes(buf))))
                con.executemany(
                    "INSERT INTO articles(%s) VALUES (%s)"
                    % (ARTICLES_SEL, ",".join("?" * len(ARTICLES_COLS))), rows)
                kept_segments += 1
            expected_segments += kept_segments
            if verbose:
                print("%s: %d segment(s), %d duplicate article row(s) dropped"
                      % (os.path.basename(f), kept_segments, dropped), flush=True)
            for t in ("refs", "aliases", "dict", "meta"):
                con.execute("INSERT OR IGNORE INTO %s SELECT * FROM w.%s" % (t, t))

            con.commit()
            con.execute("DETACH DATABASE w")
            # free the part as soon as it is in: 12 parts + the merged file + a temp
            # copy would not fit on a 92 GB runner disk; parts-so-far + output does.
            try:
                os.unlink(f)
            except OSError:
                pass

        # No popularity reorder. It existed so that (a) `articles.rowid` followed pageviews
        # for a partial-download design that is dropped, and (b) the FTS rowid link could be
        # built after it — the FTS is keyed by `docs.id` now, so the order is irrelevant.
        # Nothing reads `pop` at query time, and reading an article costs the same at any
        # offset, so rewriting 5 M rows bought nothing and left dead pages to reclaim.
        stamp(con)
        # Every doc is known now, so an edge can be resolved in one pass and deduplicated.
        if verbose:
            staged = con.execute("SELECT count(*) FROM edge_stage").fetchone()[0]
            print("%s: resolving %d staged edge(s)" % (lang, staged), flush=True)
        con.execute(
            "INSERT INTO edges(src, dst)"
            " SELECT DISTINCT s.id, d.id FROM edge_stage e"
            " JOIN docs s ON s.key = e.src_key"
            " JOIN docs d ON d.key = e.dst_key"
            " WHERE s.id != d.id")
        con.execute("DROP TABLE edge_stage")
        con.commit()

        if not shared:
            # nothing was compressed with it, so shipping a dictionary row would only invite a
            # reader to use the wrong one
            con.execute("DELETE FROM dict")
            con.commit()
        # A title that appears in two parts keeps one article row, which can leave the
        # other part's segment with no articles at all. Drop those rather than ship bytes
        # nothing points at (and so that every segment tiles exactly).
        orphans = con.execute(
            "DELETE FROM md_seg WHERE seg NOT IN (SELECT DISTINCT seg FROM articles)"
        ).rowcount
        expected_segments -= orphans    # these were never going to survive
        if verbose and orphans:
            print("%s: dropped %d segment(s) with no surviving article" % (lang, orphans),
                  flush=True)
        # The index is built HERE and nowhere else. Parts used to ship the first 1500
        # characters of every article as plain text so the merge could index it; that was
        # 35 % of every part (measured) and left 10 GB of dead pages to VACUUM away.
        # Reading it back out of md_seg costs one decompression per segment.
        built = _build_fts(con)
        con.commit()
        # Provenance, so a reader can say "this index is from November, that text from
        # February" instead of quietly mixing two vintages. Both files carry it.
        _stamp_provenance(con)
        stats[lang] = verify_one(con, os.path.basename(out), expected_segments)
        stats[lang]["fts_rows"] = built
        # Hand the markdown to its own file. The index is 81 % of the corpus and cannot be
        # partially downloaded; the text is the small half and already zstd, so it can be
        # re-fetched every month while the index stays put. See PLAN.md step 2.
        #
        # Only ONE vacuum, inside _split_text. There used to be a second one here to
        # reclaim the dropped `fts_stage`; parts stopped shipping that, so it rewrote a
        # multi-GB file to free nothing, and the split's vacuum reclaims whatever the
        # reorder left behind anyway.
        before = os.path.getsize(out)
        text_path = _split_text(con, out, lang)
        stats[lang]["vacuum_saved_mb"] = round((before - os.path.getsize(out)) / 1e6, 1)
        stats[lang]["text_mb"] = round(os.path.getsize(text_path) / 1e6, 1)
        stats[lang]["index_mb"] = round(os.path.getsize(out) / 1e6, 1)
        tcon = sqlite3.connect("file:%s?mode=ro" % text_path, uri=True)
        try:
            verify_one(con, os.path.basename(out), expected_segments, text_con=tcon)
        finally:
            tcon.close()
        if verbose:
            st = stats[lang]
            print("%s: %d articles, %d docs, %d edges, %.1f MB zstd (%d parts, %0.f B/article), "
                  "index %.1f MB + text %.1f MB, vacuum reclaimed %.1f MB"
                  % (lang, st["articles"], st["docs"], st["edges"],
                     st["zst_bytes"] / 1e6, len(files), st["zst_bytes"] / max(st["articles"], 1),
                     st["index_mb"], st["text_mb"],
                     st["vacuum_saved_mb"]), flush=True)
        con.close()
    return stats


def _stamp_provenance(con):
    """Record the dump and build time in `meta`, for both files."""
    import time
    dump = ""
    row = con.execute("SELECT vol FROM refs LIMIT 1").fetchone()
    if row and row[0]:
        m = re.search(r"(\d{8})", row[0])
        dump = m.group(1) if m else ""
    con.execute("INSERT OR REPLACE INTO meta VALUES('dump', ?)", (dump,))
    con.execute("INSERT OR REPLACE INTO meta VALUES('built', ?)",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),))
    con.commit()


def compress_index(out, threads=4, level=19):
    """Replace `out` with `<out>.zst` and return that path.

    The markdown file is left alone: it is already zstd inside, so a second pass buys
    1.18x for minutes of CPU. The index is uncompressed pages and whole-file zstd gets
    4.59x on it — the one place the extra pass pays.
    """
    import zstandard as zstd
    src = out[:-3] if out.endswith(".db") else out
    dst = src + ".db.zst"
    cctx = zstd.ZstdCompressor(level=level, threads=threads)
    with open(out, "rb") as fin, open(dst, "wb") as fout:
        cctx.copy_stream(fin, fout)
    os.unlink(out)
    return dst


def _split_text(con, out, lang):
    """Move `articles`' pointer table and `md_seg` into `<out stem>-text.db`.

    The index keeps `refs`, `aliases`, `docs`, `edges`, `fts`, `meta`, `dict`. The text
    file keeps `articles(key, seg, off, len)` (the pointer table, whose offsets only mean
    something next to the segments), `md_seg`, and its own copy of the dictionary so it can
    be decompressed without the index.

    `pop`, `html_bytes` and `md_bytes` are not carried: they are build-time inputs and
    diagnostics, and none is read at query time. `pop` decides the shard layout and which
    articles the smoke corpus takes; it does *not* order the shipped file (there is no
    reorder any more — ordering by popularity is something a reader could compute from the
    pageviews file, not something worth rewriting 5 M rows for). Returns the text path.
    """
    stem = out[:-3] if out.endswith(".db") else out
    text_path = stem + "-text.db"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(text_path + suffix)
        except OSError:
            pass
    con.execute("ATTACH DATABASE ? AS t", (text_path,))
    con.executescript("""
        CREATE TABLE t.articles(
          key TEXT PRIMARY KEY, seg INTEGER NOT NULL, off INTEGER NOT NULL, len INTEGER NOT NULL);
        CREATE TABLE t.md_seg(seg INTEGER PRIMARY KEY, data BLOB NOT NULL);
        CREATE TABLE t.meta(name TEXT PRIMARY KEY, value TEXT);
    """)
    con.execute("INSERT INTO t.articles SELECT key, seg, off, len FROM articles")
    con.execute("INSERT INTO t.md_seg SELECT seg, data FROM md_seg")
    # the dictionary travels with the segments it decompresses
    con.execute("CREATE TABLE t.dict(name TEXT PRIMARY KEY, lang TEXT, data BLOB)")
    con.execute("INSERT INTO t.dict SELECT * FROM dict")
    con.execute("INSERT INTO t.meta SELECT name, value FROM meta")
    con.commit()
    con.execute("DETACH DATABASE t")
    # now drop them from the index and give its pages back
    con.execute("DROP TABLE articles")
    con.execute("DROP TABLE md_seg")
    con.execute("DROP TABLE dict")
    con.execute("VACUUM")
    con.commit()
    return text_path


def _build_fts(con, indexed=1500, batch=20_000):
    """Build the contentless FTS from `md_seg`, one decompression per segment.

    `fts.rowid` is `docs.id`: a stable per-article identity from the index file, not a
    storage position. Keying it to `articles.rowid` would couple the index to the text
    layout, so rebuilding the text would silently break search — the failure mode that has
    already bitten the viewer and `hints` twice.
    """
    cache = {}
    inserted = 0
    pending = []
    for seg, data in con.execute("SELECT seg, data FROM md_seg ORDER BY seg"):
        plain = segments.decompressor_for(con, None, cache).decompress(
            data, max_output_size=64 << 20)
        covered = 0
        for key, off, ln, rowid in con.execute(
                "SELECT a.key, a.off, a.len, d.id FROM articles a"
                " JOIN docs d ON d.key = a.key WHERE a.seg=? ORDER BY a.off", (seg,)):
            # the article ranges must tile the segment: no gaps, no overlap, nothing past
            # the end. That is the exact statement of "these offsets belong to this
            # segment", and it costs nothing here because the bytes are already in hand.
            if off != covered:
                raise BuildError(
                    "seg %d: %r starts at %d, expected %d" % (seg, key, off, covered))
            covered += ln
            text = plain[off:off + ln].decode("utf-8", "replace")[:indexed]
            pending.append((key, text, rowid))
            if len(pending) >= batch:
                con.executemany("INSERT INTO fts(key,text,rowid) VALUES(?,?,?)", pending)
                inserted += len(pending)
                pending = []
        if covered != len(plain):
            raise BuildError("seg %d: articles cover %d of %d bytes"
                             % (seg, covered, len(plain)))
    if pending:
        con.executemany("INSERT INTO fts(key,text,rowid) VALUES(?,?,?)", pending)
        inserted += len(pending)
    return inserted


def verify_one(con: sqlite3.Connection, name="corpus", expected_segments=None,
               text_con=None) -> dict:
    """Structural invariants a merged corpus must satisfy.

    `text_con` is the markdown half when the corpus has been split; without it the
    articles and segments are expected in the same file.
    """
    t = text_con if text_con is not None else con
    n = t.execute("SELECT count(*) FROM articles").fetchone()[0]
    d = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    f = con.execute("SELECT count(*) FROM fts").fetchone()[0]
    e = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    zb = t.execute("SELECT coalesce(sum(length(data)),0) FROM md_seg").fetchone()[0]
    problems = []
    if n == 0:
        problems.append("no articles")
    if f != n:
        problems.append("fts rows %d != articles %d" % (f, n))
    if d != n:
        problems.append("docs %d != articles %d" % (d, n))
    orphans = con.execute(
        "SELECT count(*) FROM edges e LEFT JOIN docs s ON s.id=e.src"
        " LEFT JOIN docs t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL"
    ).fetchone()[0]
    if orphans:
        problems.append("%d orphan edges" % orphans)
    # Segment count. `seg` is per part, so a merge that forgets to shift it lets two
    # parts' segments collide, `INSERT OR IGNORE` drops the duplicate, and the second
    # part's articles then decode the first part's bytes at their own offset: bodies that
    # look fine until you read them. Counting is the exact check — the offsets themselves
    # are into the decompressed stream, which SQL cannot measure.
    if expected_segments is not None:
        got = t.execute("SELECT count(*) FROM md_seg").fetchone()[0]
        if got != expected_segments:
            problems.append("%d segments, but the parts brought %d"
                            % (got, expected_segments))
    if problems:
        raise BuildError("%s: %s" % (name, "; ".join(problems)))
    return {"articles": n, "docs": d, "edges": e, "zst_bytes": zb}


def split_large(out_dir: str, limit=9_000_000_000, part_bytes="1800M") -> list[str]:
    """Split corpus files past `limit` into `part_bytes` chunks.

    Returns the part files produced (not the originals). `subprocess.run` with an argument
    list, not `os.system` with an interpolated path: a quote in the path used to become
    shell syntax, and the exit status was never checked.
    """
    made = []
    for path in sorted(glob.glob(os.path.join(out_dir, "corpus-*.db"))):
        if os.path.getsize(path) <= limit:
            continue
        prefix = path + ".part"
        proc = subprocess.run(
            ["split", "-b", part_bytes, "-d", "-a", "2", path, prefix],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise BuildError("split %s failed: %s" % (path, (proc.stderr or "").strip()))
        parts = sorted(glob.glob(prefix + "*"))
        if sum(os.path.getsize(p) for p in parts) != os.path.getsize(path):
            raise BuildError("split %s produced %d bytes, expected %d"
                             % (path, sum(os.path.getsize(p) for p in parts),
                                os.path.getsize(path)))
        # The parts ARE the file now. Keeping both made the CI artifact twice the size
        # (34.7 GB uploaded for a 17.3 GB corpus), because the upload path globs
        # `corpus-*.db` AND `corpus-*.db.part*`.
        os.unlink(path)
        made.extend(parts)
    return made


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(prog="slobindex-merge")
    ap.add_argument("--parts", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--compress", action="store_true",
                    help="ship the index as .db.zst (the text is already compressed)")
    a = ap.parse_args(argv)
    try:
        stats = merge(a.parts, a.out)
        if a.compress:
            for name in sorted(glob.glob(os.path.join(a.out, "corpus-*.db"))):
                if name.endswith("-text.db"):
                    continue
                z = compress_index(name)
                print("compressed %s -> %s (%.1f MB)"
                      % (os.path.basename(name), os.path.basename(z),
                         os.path.getsize(z) / 1e6))
        split = split_large(a.out)
    except BuildError as e:
        sys.exit("merge: %s" % e)
    if split:
        print("split (over 9 GB): %s" % ", ".join(os.path.basename(p) for p in split))
    print(json.dumps(stats) if a.json else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
