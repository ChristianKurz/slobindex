"""The standalone full-text FTS builder, against a fake slob."""

from __future__ import annotations

import sqlite3

import pytest

from slobindex.build import build_fts as bf
from slobindex.errors import BuildError
from slobindex.text import fold


class FakeSlob:
    def __init__(self, pages):
        self.pages = dict(pages)

    def iter_refs(self):
        for n, key in enumerate(self.pages):
            yield key, 0, n, ""

    def get(self, b, i):
        key = list(self.pages)[i]
        if key not in self.pages:
            raise KeyError(key)
        return "text/html;charset=utf-8", self.pages[key]

    def close(self):
        pass


@pytest.fixture
def fake(monkeypatch):
    def install(pages):
        monkeypatch.setattr(bf.slobread, "Slob", lambda path: FakeSlob(pages))
    return install


def _build(tmp_path, monkeypatch, pages, **kw):
    monkeypatch.setattr(bf.slobread, "Slob", lambda path: FakeSlob(pages))
    slob = tmp_path / "fake.slob"
    slob.write_bytes(b"")
    db = tmp_path / "out.db"
    return db, bf.build(str(db), [str(slob)], "de", jobs=1, verbose=False, **kw)


def page(body):
    return "<p>%s</p>" % body


def test_fts_finds_article_by_body_text_not_title(tmp_path, monkeypatch):
    pages = {
        "Germany": page("Germany has many trees."),
        "Waldtraut (tree)": page(
            "The Waldtraut tree is the tallest tree in Germany, standing near Freiburg."),
    }
    db, stats = _build(tmp_path, monkeypatch, pages)
    con = sqlite3.connect(str(db))
    rows = con.execute(
        "SELECT d.key, bm25(fts) FROM fts JOIN docs d ON d.id=fts.rowid"
        " WHERE fts MATCH '\"tallest\" OR \"tree\" OR \"germany\"'"
        " ORDER BY 2 LIMIT 5").fetchall()
    con.close()
    assert rows[0][0] == "Waldtraut (tree)"
    assert stats["articles"] == 2
    # contentless: the body is not stored in the index
    con = sqlite3.connect(str(db))
    try:
        val = con.execute("SELECT text FROM fts LIMIT 1").fetchone()
        assert val == (None,) or val is None
    except sqlite3.OperationalError:
        pass
    con.close()


def test_duplicate_titles_collapse_to_one_article(tmp_path, monkeypatch):
    pages = {"A": page("first body")}
    monkeypatch.setattr(bf.slobread, "Slob", lambda path: _DupSlob(pages))
    slob = tmp_path / "fake.slob"
    slob.write_bytes(b"")
    stats = bf.build(str(tmp_path / "out.db"), [str(slob)], "de", jobs=1, verbose=False)
    assert stats["articles"] == 1


class _DupSlob(FakeSlob):
    def iter_refs(self):
        yield "A", 0, 0, ""
        yield "Alias", 0, 0, ""
        yield "~/special", 0, 0, ""


def test_sample_and_include_title(tmp_path, monkeypatch):
    pages = {("T%03d" % i): page("body %d" % i) for i in range(50)}
    pages["Waldtraut"] = page("tallest tree in Germany")
    pages.update({("T%03d" % i): page("body %d" % i) for i in range(50, 100)})
    monkeypatch.setattr(bf.slobread, "Slob", lambda path: FakeSlob(pages))
    slob = tmp_path / "fake.slob"
    slob.write_bytes(b"")
    db = tmp_path / "out.db"
    stats = bf.build(str(db), [str(slob)], "de", jobs=1, verbose=False,
                     sample=4, include_titles=["Waldtraut"])
    assert stats["articles"] == 5
    con = sqlite3.connect(str(db))
    keys = {r[0] for r in con.execute("SELECT key FROM docs")}
    con.close()
    assert "Waldtraut" in keys
    assert "T000" in keys and "T099" in keys


def test_max_chars_truncates(tmp_path, monkeypatch):
    pages = {"A": page("x " * 500 + "needle")}
    db, stats = _build(tmp_path, monkeypatch, pages, max_chars=100)
    assert stats["chars"] <= 100
    con = sqlite3.connect(str(db))
    hit = con.execute("SELECT count(*) FROM fts WHERE fts MATCH 'needle'").fetchone()[0]
    con.close()
    assert hit == 0


def test_rejects_multiple_volumes(tmp_path):
    with pytest.raises(BuildError):
        bf.build(str(tmp_path / "x.db"), ["a.slob", "b.slob"], "de", jobs=1)


def test_compress_writes_smaller_zst(tmp_path, monkeypatch):
    pages = {"A": page("tallest tree in Germany " * 50)}
    db, stats = _build(tmp_path, monkeypatch, pages, zst_path=str(tmp_path / "out.db.zst"))
    assert stats["zst_bytes"] < stats["db_bytes"]
    assert fold("Ä") == "a"


def test_include_title_matches_a_redirect_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(bf.slobread, "Slob", lambda path: _DupSlob({"A": page("body")}))
    slob = tmp_path / "fake.slob"
    slob.write_bytes(b"")
    stats = bf.build(str(tmp_path / "out.db"), [str(slob)], "de", jobs=1, verbose=False,
                     sample=1, include_titles=["Alias"])
    assert stats["articles"] == 1
