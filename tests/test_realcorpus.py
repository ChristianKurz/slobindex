"""Integration tests against a real corpus built from real slobs.

Skipped unless `SLOBINDEX_SMOKE_DB` points at a corpus, which CI sets to a `--limit`
build made from the most-viewed articles of one real volume. Locally:

    slobindex-build-corpus --db /tmp/smoke/de.db --lang de --jobs 1 --limit 2000 \\
        --popularity views-de.tsv /sdcard/wikipedia/dewiki20261101-vol-03.slob
    SLOBINDEX_SMOKE_DB=/tmp/smoke/de.db pytest -m realcorpus

The point is to exercise the *whole* path — solid segments, the dictionary, the FTS
index, the link graph, the viewer — on data nobody hand-picked, so a layout change
cannot pass by only satisfying the synthetic fixtures.
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from slobindex import core, segments
from slobindex.schema import SCHEMA_VERSION, version_of

DB = os.environ.get("SLOBINDEX_SMOKE_DB")

pytestmark = [
    pytest.mark.realcorpus,
    pytest.mark.skipif(not DB or not os.path.exists(DB or ""),
                       reason="set SLOBINDEX_SMOKE_DB to a built corpus"),
]


@pytest.fixture(scope="module")
def con():
    c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    yield c
    c.close()


def test_corpus_is_versioned_and_non_empty(con):
    assert version_of(con) == SCHEMA_VERSION
    assert con.execute("SELECT count(*) FROM articles").fetchone()[0] > 100


def test_counts_agree_across_tables(con):
    """docs == articles == fts rows, and no edge points at a missing doc."""
    articles = con.execute("SELECT count(*) FROM articles").fetchone()[0]
    assert con.execute("SELECT count(*) FROM docs").fetchone()[0] == articles
    assert con.execute("SELECT count(*) FROM fts").fetchone()[0] == articles
    assert con.execute("SELECT count(*) FROM refs").fetchone()[0] >= articles
    orphans = con.execute(
        "SELECT count(*) FROM edges e LEFT JOIN docs s ON s.id=e.src"
        " LEFT JOIN docs t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL"
    ).fetchone()[0]
    assert orphans == 0


def test_every_article_sits_in_a_segment_that_slices_to_its_text(con):
    missing = con.execute(
        "SELECT count(*) FROM articles a LEFT JOIN md_seg s ON s.seg = a.seg"
        " WHERE s.seg IS NULL"
    ).fetchone()[0]
    assert missing == 0
    empty = 0
    seen = set()
    for key, seg, off, ln in con.execute("SELECT key, seg, off, len FROM articles"):
        if seg not in seen:
            seen.add(seg)
        md = segments.read_article(con, seg, off, ln, cache={})
        if not md or not md.strip():
            empty += 1
    assert empty == 0
    assert seen, "no segments at all"


def test_markdown_is_real_markdown_not_raw_html(con):
    """The corpus stores converted markdown: headings, and no <details> chrome."""
    row = con.execute("SELECT seg, off, len FROM articles ORDER BY length(len) DESC LIMIT 1").fetchone()
    md = segments.read_article(con, row[0], row[1], row[2], cache={})
    assert "a2-article-header" not in md
    assert md.lstrip().startswith("#") or "\n#" in md or "\n-" in md


def test_popular_articles_contain_math_where_wikipedia_does(con):
    """The most-viewed slice must include maths: a corpus without `$` would mean the
    conversion silently dropped formulas."""
    cache = {}
    with_math = 0
    checked = 0
    for seg, off, ln in con.execute("SELECT seg, off, len FROM articles LIMIT 400"):
        md = segments.read_article(con, seg, off, ln, cache=cache)
        checked += 1
        if "$" in md:
            with_math += 1
    assert checked > 100
    assert with_math > 0, "no formula survived in %d articles" % checked


def test_search_finds_a_title_and_an_fts_term(con, tmp_path):
    """core.search needs an `index/<lang>.db`; link the corpus in and query it."""
    index_dir = tmp_path / "index"
    index_dir.mkdir()
    os.symlink(os.path.abspath(DB), index_dir / "de.db")
    idx = core.Index(data_dir=str(tmp_path), links_db="", slob_dir=str(tmp_path))
    idx.vi = False

    key = con.execute("SELECT key FROM articles ORDER BY rowid LIMIT 1").fetchone()[0]
    hits = core.search(key, "de", 5, index=idx)
    assert hits, "exact title %r not found" % key
    assert any(h["title"] == key for h in hits)
    assert hits[0]["snippet"] or hits[0]["title"]


def test_viewer_reads_an_article(con):
    from slobindex.viewer import serve_markdown as sv

    key = con.execute("SELECT key FROM articles ORDER BY rowid LIMIT 1").fetchone()[0]
    sv.DB = DB
    sv._DCTX.clear()
    a = sv.get_article(key)
    assert a and a["md"].strip()
