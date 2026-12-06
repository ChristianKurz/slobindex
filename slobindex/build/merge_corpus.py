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

from ..errors import BuildError
from ..schema import (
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
        out = os.path.join(out_dir, "corpus-%s.db" % lang)
        con = sqlite3.connect(out)
        con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;")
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
            con.execute(
                "INSERT OR IGNORE INTO edges(src,dst)"
                " SELECT s2.id, d2.id FROM w.edges e"
                " JOIN w.docs s ON s.id = e.src"
                " JOIN docs s2 ON s2.key = s.key"
                " JOIN w.docs d ON d.id = e.dst"
                " JOIN docs d2 ON d2.key = d.key"
            )
            # `seg` numbering is per part, like docs.id and edges were: every part starts
            # at segment 0. Copying md_seg as-is therefore made the second part's segments
            # collide with the first part's and be silently DROPPED, leaving its articles
            # pointing at another part's bytes at their own offset — wrong article bodies,
            # and an FTS built from them would index the wrong text. Shift this part's
            # segments past everything already merged, and shift the articles with them.
            expected_segments += con.execute(
                "SELECT count(*) FROM w.md_seg").fetchone()[0]
            shift = con.execute(
                "SELECT coalesce(max(seg), -1) + 1 FROM md_seg").fetchone()[0]
            con.execute("INSERT INTO md_seg(seg, data) SELECT seg+?, data FROM w.md_seg",
                        (shift,))
            con.execute(
                "INSERT OR IGNORE INTO articles(%s)"
                " SELECT key,slug,lang,vol,bin,item,seg+?,off,len,html_bytes,md_bytes,pop"
                " FROM w.articles" % ARTICLES_SEL, (shift,))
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

        # Popularity order first: rewriting articles in `pop DESC` order reassigns
        # every rowid, so the FTS rowid link must be built AFTER this, from fts_stage,
        # or search silently joins to the wrong articles.
        _reorder_by_popularity(con)
        stamp(con)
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
        before = os.path.getsize(out)
        # VACUUM, because dropping fts_stage now leaves a LOT to reclaim: the staged text
        # (first 1500 chars of markdown per article) is the largest table in a part, and
        # without this the shipped file keeps those pages as freelist. Measured on the
        # dewiki merge: 17.35 GB file, 2444466 free pages (10.01 GB) — 58 % of the file
        # was dead. The old comment claimed there was "little to reclaim"; that was true
        # before fts_stage was introduced. Peak disk is file + compacted copy
        # (~17 + 7 GB), well inside a runner's 92 GB.
        con.execute("VACUUM")
        con.commit()
        after = os.path.getsize(out)
        stats[lang] = verify_one(con, os.path.basename(out), expected_segments)
        stats[lang]["fts_rows"] = built
        stats[lang]["vacuum_saved_mb"] = round((before - after) / 1e6, 1)
        if verbose:
            st = stats[lang]
            print("%s: %d articles, %d docs, %d edges, %.1f MB zstd (%d parts), "
                  "vacuum reclaimed %.1f MB"
                  % (lang, st["articles"], st["docs"], st["edges"],
                     st["zst_bytes"] / 1e6, len(files), st["vacuum_saved_mb"]), flush=True)
        con.close()
    return stats


def _build_fts(con, indexed=1500, batch=20_000):
    """Build the contentless FTS from `md_seg`, one decompression per segment.

    `fts.rowid` stays equal to `articles.rowid`; that is the only handle a contentless
    FTS5 table gives, and it is why this runs *after* `_reorder_by_popularity`.
    """
    from .. import segments

    cache = {}
    inserted = 0
    pending = []
    for seg, data in con.execute("SELECT seg, data FROM md_seg ORDER BY seg"):
        plain = segments.decompressor_for(con, None, cache).decompress(
            data, max_output_size=64 << 20)
        covered = 0
        for key, off, ln, vol, b, i, rowid in con.execute(
                "SELECT key, off, len, vol, bin, item, rowid FROM articles"
                " WHERE seg=? ORDER BY off", (seg,)):
            # the article ranges must tile the segment: no gaps, no overlap, nothing past
            # the end. That is the exact statement of "these offsets belong to this
            # segment", and it costs nothing here because the bytes are already in hand.
            if off != covered:
                raise BuildError(
                    "seg %d: %r starts at %d, expected %d" % (seg, key, off, covered))
            covered += ln
            text = plain[off:off + ln].decode("utf-8", "replace")[:indexed]
            pending.append((key, vol, b, i, text, rowid))
            if len(pending) >= batch:
                con.executemany(
                    "INSERT INTO fts(key,vol,bin,item,text,rowid) VALUES(?,?,?,?,?,?)", pending)
                inserted += len(pending)
                pending = []
        if covered != len(plain):
            raise BuildError("seg %d: articles cover %d of %d bytes"
                             % (seg, covered, len(plain)))
    if pending:
        con.executemany(
            "INSERT INTO fts(key,vol,bin,item,text,rowid) VALUES(?,?,?,?,?,?)", pending)
        inserted += len(pending)
    return inserted


def _reorder_by_popularity(con):
    """Rewrite articles in pop DESC order so rowids follow popularity.

    Only `articles` order matters for the shipped file: `docs` is keyed by title, and
    the segment ids are already independent of row order. Rebuilding the table is a
    single ordered INSERT, which also leaves the pages densely packed.
    """
    con.executescript(
        "CREATE TABLE articles_ordered AS SELECT * FROM articles ORDER BY pop DESC, key;"
        "DROP TABLE articles;"
        "ALTER TABLE articles_ordered RENAME TO articles;"
        "CREATE INDEX IF NOT EXISTS articles_slug ON articles(slug);"
        "CREATE INDEX IF NOT EXISTS articles_seg ON articles(seg);"
    )
    con.commit()


def verify_one(con: sqlite3.Connection, name="corpus", expected_segments=None) -> dict:
    """Structural invariants a merged corpus must satisfy."""
    n = con.execute("SELECT count(*) FROM articles").fetchone()[0]
    d = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    f = con.execute("SELECT count(*) FROM fts").fetchone()[0]
    e = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    zb = con.execute("SELECT coalesce(sum(length(data)),0) FROM md_seg").fetchone()[0]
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
        got = con.execute("SELECT count(*) FROM md_seg").fetchone()[0]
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
    a = ap.parse_args(argv)
    try:
        stats = merge(a.parts, a.out)
        split = split_large(a.out)
    except BuildError as e:
        sys.exit("merge: %s" % e)
    if split:
        print("split (over 9 GB): %s" % ", ".join(os.path.basename(p) for p in split))
    print(json.dumps(stats) if a.json else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
