"""Merging per-volume corpora, with the failure that actually happened.

Fast: two tiny parts built with the real builder against a fake slob, then merged.
"""

from __future__ import annotations

import sqlite3

import pytest

from slobindex import core
from slobindex.build import build_corpus as bc
from slobindex.build import merge_corpus as mc
from slobindex.errors import BuildError


def open_out(out):
    """The reader's own way in: the index, with the text file attached."""
    return core.open_corpus(str(out / "corpus-de.db"))


class FakeSlob:
    def __init__(self, pages):
        self.pages = list(pages.items())
        self.store_count = 1

    def iter_refs(self):
        for i, (key, _markup) in enumerate(self.pages):
            yield key, 0, i, None

    def get_bin(self, bin_index):
        return {"items": list(range(len(self.pages))) if bin_index == 0 else []}

    def get(self, b, i):
        return "text/html;charset=utf-8", self.pages[i][1]

    def close(self):
        pass


def page(title, body):
    return (
        '<a id="view-online-link" href="http://de.wikipedia.org/wiki/%s">%s</a>'
        "<p>%s</p>" % (title.replace(" ", "%20"), title, body)
    )


@pytest.fixture
def two_parts(tmp_path, monkeypatch):
    """Two corpora that look like two volumes of the same language."""
    made = []
    for part, titles in (("01", {"Katze": "Die Hauskatze jagt."}),
                         ("02", {"Tiger": "Der Tiger brüllt."})):
        monkeypatch.setattr(bc.slobread, "Slob", lambda p, t=titles: FakeSlob(
            {k: page(k, v) for k, v in t.items()}))
        db = tmp_path / ("corpus-part-de-vol%s.db" % part)
        bc.build(str(db), ["fake.slob"], "de", verbose=False, jobs=1)
        made.append(str(db))
    return made


def test_merge_keeps_every_article(two_parts, tmp_path):
    out = tmp_path / "out"
    stats = mc.merge(str(tmp_path), str(out), verbose=False)
    assert stats["de"]["articles"] == 2
    con = open_out(out)
    keys = {r[0] for r in con.execute("SELECT key FROM articles")}
    con.close()
    assert keys == {"Katze", "Tiger"}


def test_search_works_after_merge(two_parts, tmp_path):
    """The bug: a contentless fts stores no values, so a naive copy made it unsearchable."""
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = open_out(out)
    hits = con.execute(
        "SELECT d.key FROM fts JOIN docs d ON d.id=fts.rowid WHERE fts MATCH 'hauskatze'"
    ).fetchall()
    con.close()
    assert hits == [("Katze",)]


def test_verbose_merge_does_not_crash(two_parts, tmp_path, capsys):
    """The summary line once mixed %-style named and positional placeholders."""
    mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=True)
    out = capsys.readouterr().out
    assert "articles" in out and "edges" in out


def test_merge_drops_the_stage_table(two_parts, tmp_path):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = open_out(out)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "fts_stage" not in names, "the stage is a build aid, not part of the corpus"
    assert "fts" in names and "docs" in names
    # the markdown moved to its own file: pointers and segments are not in the index
    assert "articles" not in names and "md_seg" not in names
    assert (out / "corpus-de-text.db").exists()


def test_no_parts_is_an_error(tmp_path):
    with pytest.raises(BuildError):
        mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)


def test_language_is_parsed_from_the_part_name():
    assert mc.language_of("/x/corpus-part-de-vol03.db") == "de"
    assert mc.language_of("corpus-part-en-vol07.db") == "en"
    # sharded volumes carry the shard index; the language is still readable
    assert mc.language_of("corpus-part-de-vol01-s2.db") == "de"


def test_a_misnamed_part_fails_loudly():
    """The merge must not guess: a wrong name would file the volume under the wrong language."""
    with pytest.raises(BuildError, match="bad part name"):
        mc.language_of("corpus-part-01.db")


def test_schema_filter_keeps_fts_but_skips_its_shadow_tables():
    # the virtual table must be kept: it is where the index is inserted after the merge
    assert mc._keep_schema("CREATE VIRTUAL TABLE fts USING fts5(key, vol, bin, item, text, content='')")
    assert mc._keep_schema("CREATE TABLE articles(key TEXT PRIMARY KEY)")
    assert not mc._keep_schema("CREATE TABLE fts_data(id INTEGER PRIMARY KEY, block BLOB)")
    assert not mc._keep_schema("CREATE TABLE 'fts_idx'(segid, term, pgno)")
    assert not mc._keep_schema("CREATE TABLE sqlite_sequence(name,seq)")
    assert mc._keep_schema("CREATE TABLE articles(key TEXT PRIMARY KEY)")


def test_a_corpus_with_orphan_edges_fails_verification(two_parts, tmp_path):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = sqlite3.connect(str(out / "corpus-de.db"))
    tcon = sqlite3.connect(str(out / "corpus-de-text.db"))
    try:
        con.execute("INSERT INTO edges VALUES(999, 1000)")
        con.commit()
        with pytest.raises(BuildError, match="orphan edges"):
            mc.verify_one(con, "corpus-de.db", text_con=tcon)
    finally:
        con.close()
        tcon.close()


def test_docs_and_articles_counts_stay_equal_across_shards(tmp_path, monkeypatch):
    """The de CI failure: after merging volume parts, docs(5,185,297) > articles(5,147,202).

    Two parts can each carry the same canonical title; the merge must collapse both
    tables identically or the runtime's docs!=articles invariant breaks.
    """
    from slobindex.build import build_corpus as bc

    # The real failure: the page HEADER says "Kreis" (follows the redirect) while the
    # refs title is "Kreis (Geometrie)". markup_key() returns "Kreis", but the worker
    # files the article under the refs key. When two shards both carry this redirect,
    # the merge must still collapse articles and docs identically.
    pages = {
        "Kreis (Geometrie)": page("Kreis", "Ein Kreis."),   # header != refs title
        "Tiger": page("Tiger", "Ein Tiger."),
        "Katze": page("Katze", "Eine Katze."),
    }
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))

    part1 = tmp_path / "corpus-part-de-vol01-s1.db"
    part2 = tmp_path / "corpus-part-de-vol02-s1.db"
    # Two DIFFERENT volumes that both carry the same canonical title. This is the real
    # de case: a title duplicated across parts makes articles (PRIMARY KEY) collapse it
    # while docs keeps both if the merge forgets the unique index on docs.key.
    bc.build(str(part1), ["fake.slob"], "de", verbose=False, chunk_size=10, jobs=1)
    bc.build(str(part2), ["fake.slob"], "de", verbose=False, chunk_size=10, jobs=1)

    out = tmp_path / "out"
    stats = mc.merge(str(tmp_path), str(out), verbose=False)
    assert stats["de"]["articles"] == stats["de"]["docs"], stats["de"]


def test_merge_keeps_one_coherent_doc_per_title(tmp_path, monkeypatch):
    """The unique index must make docs collapse to one row per title, not just equal counts."""
    from slobindex.build import build_corpus as bc

    pages = {"Katze": page("Katze", "Eine Katze."), "Tiger": page("Tiger", "Ein Tiger.")}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    for vol in ("01", "02"):
        bc.build(str(tmp_path / ("corpus-part-de-vol%s-s1.db" % vol)), ["fake.slob"], "de", verbose=False, jobs=1)

    mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)
    con = sqlite3.connect(str(tmp_path / "out" / "corpus-de.db"))
    rows = con.execute("SELECT key, count(*) FROM docs GROUP BY key HAVING count(*) > 1").fetchall()
    total = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    keys = con.execute("SELECT count(DISTINCT key) FROM docs").fetchone()[0]
    con.close()
    assert rows == [], "no title may have more than one docs row: %r" % rows
    assert total == keys == 2


def test_solid_segments_survive_the_merge(two_parts, tmp_path):
    """md_seg must be merged with shifted ids, and every article must still read."""
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = open_out(out)
    n_seg = con.execute("SELECT count(*) FROM md_seg").fetchone()[0]
    dangling = con.execute(
        "SELECT count(*) FROM articles a LEFT JOIN md_seg s ON s.seg=a.seg WHERE s.seg IS NULL"
    ).fetchone()[0]
    con.close()
    assert n_seg >= 1
    assert dangling == 0, "an article points at a segment that was not merged"


def test_article_text_reads_from_a_solid_segment(two_parts, tmp_path):
    """The reader must reconstruct an article from its segment byte range."""
    from slobindex import core

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    # dbs() looks for <data_dir>/index/<lang>.db
    (out / "index").mkdir(exist_ok=True)
    (out / "index" / "de.db").write_bytes((out / "corpus-de.db").read_bytes())
    (out / "index" / "de-text.db").write_bytes((out / "corpus-de-text.db").read_bytes())
    idx = core.Index(data_dir=str(out), links_db=str(out / "links.db"))
    idx.vi = False
    r = core.get("Katze", "de", 2000, index=idx)
    assert r and "Hauskatze" in r["text"]


def test_merged_articles_are_not_reordered_and_carry_no_build_inputs(tmp_path, monkeypatch):
    """`pop` is a build-time input, not an ordering and not shipped.

    This used to assert "the most-viewed article comes first" — and passed without testing
    the merge at all, because each *part* already sorted by popularity, so the merged order
    was right either way. Parts are built without `--popularity` here, so only a merge-time
    reorder could change the order; there is none, and the values are still carried.
    """
    from slobindex import core
    from slobindex.build import build_corpus as bc

    pages = {"Katze": page("Katze", "Eine Katze."), "Tiger": page("Tiger", "Ein Tiger.")}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    for vol in ("01", "02"):
        bc.build(str(tmp_path / ("corpus-part-de-vol%s-s1.db" % vol)), ["fake.slob"],
                 "de", verbose=False, jobs=1)
    mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)
    con = open_out(tmp_path / "out")
    arts, _segs = core.md_source(con)
    rows = con.execute("SELECT key FROM %s ORDER BY rowid" % arts).fetchall()
    # md_source() returns a schema-qualified name, which PRAGMA cannot take
    cols = [d[0] for d in con.execute("SELECT * FROM %s LIMIT 0" % arts).description]
    con.close()
    assert [r[0] for r in rows] == ["Katze", "Tiger"], "insertion order, not popularity order"
    # the build-time inputs are not shipped: the pointer table is key + byte range only
    assert cols == ["key", "seg", "off", "len"], cols


def test_search_finds_the_right_article_when_order_and_popularity_disagree(tmp_path, monkeypatch):
    """`fts.rowid` is `docs.id`, not a storage position.

    It used to be `articles.rowid`, which a popularity reorder reassigned afterwards, so
    every fts rowid pointed at the wrong article and search returned wrong titles. The link
    is now an identity that cannot move; this keeps it honest under a deliberately
    different popularity order.
    """
    from slobindex import core
    from slobindex.build import build_corpus as bc

    pages = {
        "Katze": page("Katze", "Die Hauskatze ist ein Raubtier."),
        "Tiger": page("Tiger", "Der Tiger ist eine Grosskatze."),
        "Maus": page("Maus", "Die Maus ist ein Nagetier."),
    }
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    # deliberately make popularity order differ from title/key order
    pop = {"Tiger": 9000, "Maus": 500, "Katze": 1}
    for vol in ("01", "02"):
        # a realistic volume name: lang_of_vol() derives the language from it
        src = tmp_path / ("dewiki-vol-%s.slob" % vol)
        bc.build(str(tmp_path / ("corpus-part-de-vol%s-s1.db" % vol)), [str(src)],
                 "de", verbose=False, popularity=pop, jobs=1)

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    (out / "index").mkdir(exist_ok=True)
    (out / "index" / "de.db").write_bytes((out / "corpus-de.db").read_bytes())
    (out / "index" / "de-text.db").write_bytes((out / "corpus-de-text.db").read_bytes())

    idx = core.Index(data_dir=str(out), links_db=str(out / "links.db"))
    idx.vi = False
    for word, expect in (("Grosskatze", "Tiger"), ("Hauskatze", "Katze"), ("Nagetier", "Maus")):
        hits = core.search(word, "de", 3, index=idx)
        titles = [h["title"] for h in hits]
        assert expect in titles, "%r should find %s, got %r" % (word, expect, titles)


# --------------------------------------------------- decompressor cache identity
# Caches must not be keyed on id(con): Python reuses ids after a connection is collected,
# so a German decompressor can be handed an English connection and return silent garbage.

def test_decompressor_cache_is_keyed_per_database_file(tmp_path):
    import sqlite3

    from slobindex import segments

    a = str(tmp_path / "de.db")
    b = str(tmp_path / "en.db")
    for p in (a, b):
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE dict(name TEXT, lang TEXT, data BLOB)")
        c.execute("INSERT INTO dict VALUES('wiki:x', NULL, NULL)")
        c.commit()
        c.close()

    assert segments.db_id(sqlite3.connect(a)) != segments.db_id(sqlite3.connect(b))

    cache = {}
    ca = sqlite3.connect(a)
    cb = sqlite3.connect(b)
    segments.decompressor_for(ca, None, cache)
    segments.decompressor_for(cb, None, cache)
    assert len(cache) == 2, "two corpora must not share one cached decompressor"


def test_decompressor_cache_still_uses_language_when_known(tmp_path):
    import sqlite3

    from slobindex import segments

    p = str(tmp_path / "corpus.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE dict(name TEXT, lang TEXT, data BLOB)")
    c.execute("INSERT INTO dict VALUES('wiki:de','de',NULL)")
    c.commit()
    cache = {}
    segments.decompressor_for(c, "de", cache)
    assert list(cache) == ["de"], cache
    c.close()


# --------------------------------------------------- an incomplete shard set is refused
# A missing shard merges into a file that still satisfies "docs == articles", so this is
# the only check that notices a slice of the corpus is absent.

def test_a_missing_shard_is_refused(tmp_path, monkeypatch):
    pages = {"Katze": page("Katze", "Eine Katze."), "Tiger": page("Tiger", "Ein Tiger.")}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    # volume 01 is sharded 3 ways, but only shards 1 and 3 are delivered
    for s in (1, 3):
        bc.build(str(tmp_path / ("corpus-part-de-vol01-s%d.db" % s)), ["fake.slob"], "de",
                 verbose=False, shard=(s - 1, 3), jobs=1)
    with pytest.raises(BuildError, match="vol 01: shard.*2.*missing"):
        mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)


def test_a_complete_shard_set_merges(tmp_path, monkeypatch):
    pages = {"Katze": page("Katze", "Eine Katze."), "Tiger": page("Tiger", "Ein Tiger.")}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    for s in (1, 2):
        bc.build(str(tmp_path / ("corpus-part-de-vol01-s%d.db" % s)), ["fake.slob"], "de",
                 verbose=False, shard=(s - 1, 2), jobs=1)
    stats = mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)
    assert stats["de"]["articles"] == stats["de"]["docs"]


def test_every_merged_article_still_reads_its_own_text(two_parts, tmp_path):
    """Regression: `seg` is per part, so an unshifted merge silently mixed the bodies.

    Both parts start at segment 0, `INSERT OR IGNORE INTO md_seg` dropped the collision,
    and the second part's articles then decoded the *first* part's bytes at their own
    offset. The old test only checked `n_seg >= 1`, so it passed throughout.
    """
    from slobindex import segments

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = open_out(out)
    try:
        rows = con.execute("SELECT key, seg, off, len FROM articles").fetchall()
        assert len(rows) == 2
        assert con.execute("SELECT count(*) FROM md_seg").fetchone()[0] == 2, \
            "each part brought a segment; an unshifted merge collapses them"
        for key, seg, off, ln in rows:
            text = segments.read_article(con, seg, off, ln, cache={})
            assert text.strip(), key
            # the body of the article must mention its own subject
            assert key.split()[0] in text or key in text, (key, text[:60])
    finally:
        con.close()


def test_verification_rejects_a_lost_segment(two_parts, tmp_path):
    """The exact symptom of an unshifted merge: parts brought more segments than survived."""
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = open_out(out)
    try:
        mc.verify_one(con, "test", expected_segments=2)      # what the parts brought
        with pytest.raises(BuildError, match="segments, but the parts brought 3"):
            mc.verify_one(con, "test", expected_segments=3)
    finally:
        con.close()


# --------------------------------------------- the index/text split (schema version 4)
# The index is 81 % of the corpus and cannot be partially downloaded; the markdown is the
# small half and already zstd, so it ships separately and can be refreshed on its own.

def test_the_merge_splits_the_corpus_into_index_and_text(two_parts, tmp_path):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    index = out / "corpus-de.db"
    text = out / "corpus-de-text.db"
    assert index.exists() and text.exists()

    con = sqlite3.connect(index)
    idx_tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    dump, built = con.execute("SELECT value FROM meta WHERE name='dump'").fetchone()[0], \
        con.execute("SELECT value FROM meta WHERE name='built'").fetchone()[0]
    con.close()
    assert "docs" in idx_tables and "fts" in idx_tables and "refs" in idx_tables
    assert "articles" not in idx_tables and "md_seg" not in idx_tables
    # the fixture's volume is called "fake", so there is no dump date to record; a real
    # volume name (dewiki20261101-vol-03) yields one, checked in _stamp_provenance
    assert dump == "" or (len(dump) == 8 and dump.isdigit()), dump
    assert built.endswith("Z"), built

    tcon = sqlite3.connect(text)
    text_tables = {r[0] for r in tcon.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # the pointer table travels with the segments whose offsets it holds, dictionary too
    text_dump = tcon.execute("SELECT value FROM meta WHERE name='dump'").fetchone()[0]
    tcon.close()
    assert {"articles", "md_seg", "dict", "meta"} <= text_tables
    assert text_dump == dump, "both files must record the same dump"


def test_reading_needs_both_files_and_search_needs_only_the_index(two_parts, tmp_path):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    # search touches docs + refs + fts, all in the index
    con = sqlite3.connect(str(out / "corpus-de.db"))
    try:
        hits = con.execute(
            "SELECT d.key FROM fts JOIN docs d ON d.id = fts.rowid WHERE fts MATCH 'hauskatze'"
        ).fetchall()
        assert hits == [("Katze",)]
    finally:
        con.close()
    # reading an article needs the markdown, which is the other file
    r = core.get("Katze", "de", 2000, index=core.Index(data_dir=str(out), links_db=""))
    assert r is None or "Hauskatze" not in r["text"]     # no index/ dir yet -> not found


def test_compress_ships_the_index_only(tmp_path, two_parts):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    index = out / "corpus-de.db"
    text = out / "corpus-de-text.db"
    index_before = index.stat().st_size
    z = mc.compress_index(str(index))
    assert z.endswith("corpus-de.db.zst")
    assert not index.exists(), "the plain index is replaced, so a corpus ships in one form"
    assert text.exists(), "the markdown is already compressed inside; it is left alone"
    import zstandard as zstd
    # copy_stream keeps memory flat for a multi-GB index, so the frame carries no content
    # size; decompress by streaming, which is what `zstd -d` does too.
    d = zstd.ZstdDecompressor()
    with open(z, "rb") as f, d.stream_reader(f) as r:
        assert len(r.read()) == index_before


def _replace_dictionary(path, seed):
    """Recompress a part's segments with a *different* dictionary and store that one.

    This is what really happens between volume jobs: each trains its own zstd dictionary from
    its own first slob, so parts of one language do not share a dictionary even though they
    carry the same `wiki:<lang>` row. A tiny fixture part trains no dictionary at all, which is
    why the helper has to be able to introduce one.
    """
    import zstandard as zstd

    con = sqlite3.connect(path)
    try:
        row = con.execute("SELECT data FROM dict WHERE name LIKE 'wiki:%'").fetchone()
        old = zstd.ZstdCompressionDict(row[0]) if row else None
        dec = zstd.ZstdDecompressor(dict_data=old) if old else zstd.ZstdDecompressor()
        new = zstd.train_dictionary(16 * 1024, [("seed %d sample %d " % (seed, i)).encode()
                                                * 40 for i in range(200)])
        enc = zstd.ZstdCompressor(level=12, dict_data=new)
        rows = con.execute("SELECT seg, data FROM md_seg").fetchall()
        con.execute("DELETE FROM md_seg")
        for seg, data in rows:
            con.execute("INSERT INTO md_seg(seg, data) VALUES (?, ?)",
                        (seg, enc.compress(dec.decompress(data, max_output_size=1 << 24))))
        con.execute("CREATE TABLE IF NOT EXISTS dict(name TEXT PRIMARY KEY, lang TEXT,"
                    " data BLOB)")
        con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)",
                    ("wiki:de", "de", new.as_bytes()))
        con.commit()
    finally:
        con.close()


def test_parts_with_different_dictionaries_still_merge_into_readable_text(two_parts, tmp_path):
    """Merge #4 died on `ZstdError: Dictionary mismatch` after 40 minutes of copying.

    Three volume jobs had produced three different 112,640-byte dictionaries under one name,
    so a single dictionary in the merged file could only decode one volume's segments. The
    others would have been silently unreadable, and the merge would have looked healthy.
    """
    from slobindex import segments

    # part 1 needs a dictionary too: the merged schema is taken from the first part, and a
    # real part always carries one
    _replace_dictionary(two_parts[0], seed=1)
    _replace_dictionary(two_parts[1], seed=7)      # vol02 now speaks a different dictionary
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)

    con = core.open_corpus(str(out / "corpus-de.db"))
    try:
        text = {k: segments.read_by_key(con, k) for k in ("Katze", "Tiger")}
    finally:
        con.close()
    assert "Hauskatze" in text["Katze"], "the first part's text must survive"
    assert "Tiger" in text["Tiger"], "the recompressed part's text must survive too"


def test_differing_dictionaries_produce_a_corpus_without_one(two_parts, tmp_path):
    """A dictionary is worth nothing at these segment sizes, and a mismatched one costs 16%.

    Measured on real text: at 1.24 MB segments (what parts use) dict and no-dict compress
    within 0.2%; a *wrong* dictionary costs 16%. Merge #6 shipped 14.4 GB of text where ~6.3 GB
    was achievable, by recompressing two volumes with the third volume's dictionary. So when
    parts disagree, merge now compresses without a dictionary and ships none — carrying a row
    nothing was compressed with would only invite a reader to use the wrong one.
    """
    _replace_dictionary(two_parts[0], seed=1)
    _replace_dictionary(two_parts[1], seed=9)
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = sqlite3.connect(str(out / "corpus-de-text.db"))
    try:
        names = [r[0] for r in con.execute("SELECT name FROM dict")]
    finally:
        con.close()
    assert names == [], names


def test_a_shared_dictionary_is_copied_verbatim(two_parts, tmp_path):
    """When every part already speaks the same dictionary, merge must not decompress anything.

    That is both the fastest path and the one that keeps the parts' own compression ratio: the
    merged blobs are byte-identical to the part's.
    """
    _replace_dictionary(two_parts[0], seed=4)
    _replace_dictionary(two_parts[1], seed=4)          # same dictionary in both parts
    before = {}
    for f in two_parts:
        con = sqlite3.connect(f)
        before[f] = [d for (_s, d) in con.execute("SELECT seg, data FROM md_seg ORDER BY seg")]
        con.close()

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)

    con = sqlite3.connect(str(out / "corpus-de-text.db"))
    try:
        merged = [d for (_s, d) in con.execute("SELECT seg, data FROM md_seg ORDER BY seg")]
        names = [r[0] for r in con.execute("SELECT name FROM dict")]
    finally:
        con.close()
    assert names == ["wiki:de"]
    assert sorted(merged) == sorted(d for f in two_parts for d in before[f]), \
        "verbatim copy must not recompress"


def test_a_title_in_two_parts_leaves_no_hole_in_the_segment(tmp_path, monkeypatch):
    """Merge #5 died on `seg 15577: 'Max Immelmann' starts at 1846881, expected 1834144`.

    A title that appears in two parts keeps one article row, so the other copy is dropped —
    but its bytes stayed in the segment, leaving a 12,737-byte gap that no article owns. The
    tiling check is what caught it, and it is right to: a reader walking offsets would step
    into text nobody indexed. Segments are now rebuilt from the surviving articles only.
    """
    from slobindex import segments

    # the same title in both parts, with different lengths so a stale offset cannot hide
    shared = "Bauhaus"
    for part, extra in (("01", "kurz."), ("02", "und dies ist die längere Fassung.")):
        titles = {shared: "Der Text ist %s" % extra}
        monkeypatch.setattr(bc.slobread, "Slob", lambda p, t=titles: FakeSlob(
            {k: page(k, v) for k, v in t.items()}))
        bc.build(str(tmp_path / ("corpus-part-de-vol%s.db" % part)), ["fake.slob"], "de",
                 verbose=False, jobs=1)

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)      # must not raise

    con = core.open_corpus(str(out / "corpus-de.db"))
    try:
        n = con.execute("SELECT count(*) FROM articles").fetchone()[0]
        text = segments.read_by_key(con, shared)
        segs = con.execute("SELECT count(*) FROM md_seg").fetchone()[0]
    finally:
        con.close()
    assert n == 1, "one row per title"
    assert "Bauhaus" in text
    assert "längere Fassung" not in text, "the dropped copy's bytes must be gone too"
    assert segs == 1, "an empty segment for the dropped copy must not be shipped"


def test_an_edge_pointing_into_a_later_part_survives_the_merge(tmp_path, monkeypatch):
    """Edges used to be resolved against `docs` while it was still being built.

    An article in part 1 that links to an article in part 2 did not join, so the edge was
    dropped without a word. That is why a 12-part merge reported 32.1 M edges and a 5-part merge
    of the same corpus 63.6 M: fewer parts, fewer unresolved cross-part links. Edges are now
    staged by key and resolved once every part has been read.
    """

    # part 1 links to "Zebra", which only exists in part 2
    link = ('<a id="view-online-link" href="http://de.wikipedia.org/wiki/Zebra">Zebra</a>'
            "<p>Siehe <a href='/wiki/Zebra'>Zebra</a>.</p>")
    two = [("01", ("Aal", link)), ("02", ("Zebra", "<p>Ein Tier.</p>"))]
    for part, (title, body) in two:
        monkeypatch.setattr(bc.slobread, "Slob",
                            lambda p, t=(title, body): FakeSlob({t[0]: t[1]}))
        bc.build(str(tmp_path / ("corpus-part-de-vol%s.db" % part)), ["fake.slob"], "de",
                 verbose=False, jobs=1)

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = core.open_corpus(str(out / "corpus-de.db"))
    try:
        n = con.execute("SELECT count(*) FROM edges").fetchone()[0]
        pairs = con.execute(
            "SELECT s.key, d.key FROM edges e JOIN docs s ON s.id=e.src"
            " JOIN docs d ON d.id=e.dst").fetchall()
    finally:
        con.close()
    assert pairs == [("Aal", "Zebra")], pairs
    assert n == 1
