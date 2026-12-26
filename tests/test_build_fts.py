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


def _section_page(lead, history, refs):
    return (
        "<section><p>%s</p></section>"
        "<section><h2>History</h2><p>%s</p></section>"
        "<section><h2>References</h2><p>%s</p></section>" % (lead, history, refs)
    )


def test_extract_text_drops_boilerplate_and_caps_sections():
    lead = "L" * 600 + " leadneedle"
    history = "H" * 300 + " historyneedle"
    refs = "refonly needle"
    html = _section_page(lead, history, refs)
    text = bf.extract_text(html, drop_boilerplate=True, lead_chars=500, section_chars=200)
    parts = [x for x in text.split("\n") if x]
    assert parts[0] == "L" * 500
    assert "History" in parts[1]
    assert "leadneedle" not in text
    assert "historyneedle" not in text              # past the 200-char section cap
    assert "refonly" not in text                     # boilerplate section dropped
    assert len(parts[1]) <= 200


def test_extract_text_keeps_sections_without_boilerplate_drop():
    text = bf.extract_text(_section_page("lead", "body", "refonly"),
                           drop_boilerplate=False, lead_chars=500, section_chars=200)
    assert "refonly" in text
    assert "body" in text


def test_extract_text_german_boilerplate_heading():
    html = ('<section><p>Anfang</p></section>'
            '<section><h2>Einzelnachweise</h2><p>refonly</p></section>')
    assert "refonly" not in bf.extract_text(html, drop_boilerplate=True, lead_chars=500,
                                             section_chars=200)


def test_extract_text_fallback_without_sections():
    html = "<div><body><p>plain article text</p></body></div>"
    text = bf.extract_text(html, drop_boilerplate=True, lead_chars=5, section_chars=200)
    assert text == "plain"


def test_build_with_section_options_excludes_boilerplate_and_tail(tmp_path, monkeypatch):
    pages = {"A": _section_page("lead text", "history tail", "refonly")}
    db = tmp_path / "sections.db"
    slob = tmp_path / "fake.slob"
    slob.write_bytes(b"")
    monkeypatch.setattr(bf.slobread, "Slob", lambda path: FakeSlob(pages))
    bf.build(str(db), [str(slob)], "en", jobs=1, verbose=False,
             drop_boilerplate=True, lead_chars=500, section_chars=200)
    con = sqlite3.connect(str(db))
    meta = dict(con.execute("SELECT name, value FROM meta"))
    con.close()
    assert meta["drop_boilerplate"] == "true"
    assert meta["lead_chars"] == "500"
    assert meta["section_chars"] == "200"


def test_one_fts_row_per_section_stores_seq_and_heading(tmp_path, monkeypatch):
    pages = {"A": _section_page("lead text", "history body text", "refonly")}
    db = tmp_path / "sections.db"
    db, stats = _build(tmp_path, monkeypatch, pages, drop_boilerplate=True,
                       lead_chars=800, section_chars=300)
    con = sqlite3.connect(str(db))
    docs = con.execute("SELECT key, seq, heading FROM docs ORDER BY seq").fetchall()
    meta = dict(con.execute("SELECT name, value FROM meta"))
    nrows = con.execute("SELECT count(*) FROM fts").fetchone()[0]
    con.close()
    assert docs == [("A", 0, ""), ("A", 1, "History")]
    assert nrows == 2
    assert stats["articles"] == 1
    assert stats["sections"] == 2
    assert meta["format"] == "slob-fts-2"
    assert meta["rows"] == "section"
    assert meta["contentless_delete"] == "true"


def test_contentless_delete_allows_deleting_rows(tmp_path, monkeypatch):
    pages = {"A": _section_page("needle one", "history needle two", "refs")}
    db, _stats = _build(tmp_path, monkeypatch, pages, drop_boilerplate=True,
                        lead_chars=800, section_chars=300, contentless_delete=True)
    con = sqlite3.connect(str(db))
    before = con.execute("SELECT count(*) FROM fts WHERE fts MATCH 'needle'").fetchone()[0]
    con.execute("DELETE FROM fts WHERE rowid=1")
    con.commit()
    after = con.execute("SELECT count(*) FROM fts WHERE fts MATCH 'needle'").fetchone()[0]
    con.close()
    assert before == 2
    assert after == 1


def test_no_contentless_delete_is_recorded(tmp_path, monkeypatch):
    pages = {"A": page("needle")}
    db, _stats = _build(tmp_path, monkeypatch, pages, contentless_delete=False)
    con = sqlite3.connect(str(db))
    meta = dict(con.execute("SELECT name, value FROM meta"))
    con.close()
    assert meta["contentless_delete"] == "false"
