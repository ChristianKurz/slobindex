"""The viewer's image fallback: three layers, each one a user-visible behaviour."""

from __future__ import annotations

from slobindex.viewer import serve_markdown as sm

REMOTE = "http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.svg/40px-X.svg.png"


def test_no_image_db_leaves_urls_alone(monkeypatch):
    monkeypatch.setattr(sm, "IMAGES", None)
    monkeypatch.setattr(sm, "_KEYS", None)
    html = '<img src="%s">' % REMOTE
    assert sm.rewrite_images(html) == html


def test_cached_image_is_rewritten(monkeypatch, tmp_path):
    import sqlite3

    db = tmp_path / "images.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE images(url_key TEXT PRIMARY KEY, url, mime, width, height, bytes)")
    con.execute(
        "INSERT INTO images VALUES(?,?,?,?,?,?)",
        (sm._img_key(REMOTE), REMOTE, "image/png", 40, 0, b"x"),
    )
    con.commit()
    con.close()
    monkeypatch.setattr(sm, "IMAGES", str(db))
    monkeypatch.setattr(sm, "_KEYS", None)
    out = sm.rewrite_images('<img src="%s">' % REMOTE)
    assert out.startswith('<img src="/img/')
    assert "?u=" in out          # the remote URL rides along for the fallback


def test_uncached_image_stays_remote(monkeypatch, tmp_path):
    import sqlite3

    db = tmp_path / "images.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE images(url_key TEXT PRIMARY KEY, url, mime, width, height, bytes)")
    con.commit()
    con.close()
    monkeypatch.setattr(sm, "IMAGES", str(db))
    monkeypatch.setattr(sm, "_KEYS", None)
    html = '<img src="%s">' % REMOTE
    assert sm.rewrite_images(html) == html


def test_canonical_key_ignores_size_and_query():
    a = sm._img_key("http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.svg/40px-X.svg.png?utm_source=a")
    b = sm._img_key("http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.svg/330px-X.svg.png")
    assert a == b


# ------------------------------------------------------- reading the real corpus
# These cover the bug that made the viewer useless: it selected `md` from `articles`,
# a column that became seg/off/len + md_seg. Nothing caught it because only the image
# rewriting was tested.

import sqlite3  # noqa: E402

import pytest  # noqa: E402

from slobindex import schema  # noqa: E402
from slobindex.viewer import serve_markdown as sv  # noqa: E402


@pytest.fixture
def viewer(tmp_path):
    """A current-schema corpus pointed at by the viewer's module-global DB."""
    from . import fixtures

    path = str(tmp_path / "de.db")
    fixtures.make_index(path)
    c = sqlite3.connect(path)
    schema.stamp(c)
    c.commit()
    c.close()
    sv.DB = path
    sv._DCTX.clear()
    yield sv
    sv.DB = None


def test_viewer_reads_an_article_from_its_solid_segment(viewer):
    a = viewer.get_article("Bauhaus")
    assert a is not None
    assert a["key"] == "Bauhaus"
    assert "Kunstschule" in a["md"]


def test_viewer_get_article_accepts_space_and_case_forms(viewer):
    for form in ("Bauhaus_Galan", "Bauhaus Galan", "bauhaus galan"):
        a = viewer.get_article(form)
        assert a is not None, form
        assert a["key"] == "Bauhaus Galan", form


def test_viewer_search_returns_title_hits_with_snippets(viewer):
    hits = viewer.search("Bauhaus")
    keys = [h[1] for h in hits]
    assert "Bauhaus" in keys
    assert all(h[3] for h in hits)          # every hit carries a snippet


def test_viewer_search_uses_the_fts_index_for_body_terms(viewer):
    """'Großkatze' is not in any title; only the FTS row knows it."""
    hits = viewer.search("Großkatze")
    assert [h[1] for h in hits] == ["Tiger"]


def test_viewer_search_on_a_missing_term_returns_nothing(viewer):
    assert viewer.search("Hasenpfeffer") == []


def test_viewer_stats_read_the_segment_table(viewer):
    st = viewer.stats()
    assert st["articles"] == 6
    assert st["zstd_mb"] >= 0


def test_viewer_reads_a_split_corpus(tmp_path):
    """The shipped layout: pointers and segments in `<name>-text.db`, titles in the index.

    A single-file fixture cannot catch a query that mixes columns from both files, which
    is exactly how `no such column: slug` reached CI.
    """
    from . import fixtures

    path = str(tmp_path / "de.db")
    fixtures.make_split_index(path)
    sv.DB = path
    sv._DCTX.clear()
    try:
        a = sv.get_article("Bauhaus")
        assert a and "Kunstschule" in a["md"]
        hits = sv.search("Bauhaus")
        assert [h[1] for h in hits][:1] == ["Bauhaus"]
        body = sv.search("Großkatze")          # fts only, no title match
        assert "Tiger" in [h[1] for h in body]
        st = sv.stats()
        assert st["articles"] == 6 and st["zstd_mb"] >= 0
    finally:
        sv.DB = None
