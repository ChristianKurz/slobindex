"""The dump reader, tested on a synthetic `<page>` fragment — no 20 GB download."""

from __future__ import annotations

import io

from slobindex.build import dump_reader as dr


def _xml(pages):
    """Wrap page fragments into a minimal dump envelope."""
    head = (
        '<?xml version="1.0"?>\n'
        '<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.11/">\n'
    )
    tail = "</mediawiki>"
    return (head + "".join(pages) + tail).encode("utf-8")


def _iter(stream_bytes):
    return list(dr.iter_pages(io.BytesIO(stream_bytes)))


def test_yields_page_id_title_and_text():
    # Real dumps escape the wikitext: `<math>` is serialised as `&lt;math&gt;`.
    src = _xml([
        "<page><title>Kreis</title><ns>0</ns><id>12345</id>"
        "<revision><text>Ein &lt;math&gt;r&lt;/math&gt; Beispiel.</text></revision></page>",
    ])
    assert _iter(src) == [(12345, "Kreis", "Ein <math>r</math> Beispiel.")]


def test_redirects_are_skipped_including_german_marker():
    src = _xml([
        "<page><title>A</title><id>1</id><revision><text>#REDIRECT [[B]]</text></revision></page>",
        "<page><title>C</title><id>2</id><revision><text>#WEITERLEITUNG [[D]]</text></revision></page>",
        "<page><title>E</title><id>3</id><revision><text>real text</text></revision></page>",
    ])
    assert _iter(src) == [(3, "E", "real text")]


def test_empty_pages_are_skipped():
    src = _xml([
        "<page><title>A</title><id>1</id><revision><text>  </text></revision></page>",
        "<page><title>B</title><id>2</id><revision><text>{{Infobox}}</text></revision></page>",
    ])
    pages = _iter(src)
    assert [p[1] for p in pages] == ["B"]


def test_namespace_prefix_is_stripped_so_export_version_does_not_matter():
    # a page using a *different* export namespace must still parse
    src = (
        b'<?xml version="1.0"?>\n'
        b'<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.10/">'
        b"<page><title>X</title><id>9</id><revision><text>text</text></revision></page>"
        b"</mediawiki>"
    )
    assert _iter(src) == [(9, "X", "text")]


def test_page_without_an_id_yields_id_zero():
    src = _xml([
        "<page><title>A</title><revision><text>t</text></revision></page>",
    ])
    assert _iter(src) == [(0, "A", "t")]


def test_revision_nested_contributor_does_not_confuse_text_lookup():
    # <revision> may carry <contributor><id>…</id><username>…</username></contributor>
    src = _xml([
        "<page><title>A</title><id>1</id>"
        "<revision>"
        "<contributor><id>77</id><username>editor</username></contributor>"
        "<text>body</text>"
        "</revision></page>",
    ])
    assert _iter(src) == [(1, "A", "body")]


def test_text_with_escaped_tags_is_joined_fully():
    # A `<text>` whose escaped content deserialises to nested-looking tags is still
    # captured whole (itertext joins across what the parser sees as child elements).
    src = _xml([
        "<page><title>A</title><id>1</id>"
        "<revision><text>a &lt;math&gt;x&lt;/math&gt; b &lt;ref&gt;c&lt;/ref&gt;</text></revision>"
        "</page>",
    ])
    assert _iter(src) == [(1, "A", "a <math>x</math> b <ref>c</ref>")]


def test_no_page_is_lost_or_duplicated_over_a_long_stream():
    """Regression: `root.clear()` in iterparse destroys the *next* page's fields.

    At page N's end-event the parser has already attached page N+1 to the root, so
    clearing the root lost 32 of 20 000 titles/page_ids. The reader must drop only
    finished siblings, which also keeps memory flat (a husk per page was ~82 bytes,
    ~420 MB per worker across dewiki).
    """
    n = 5000
    pages = "".join(
        "<page><title>T%d</title><ns>0</ns><id>%d</id>"
        "<revision><text>body %d</text></revision></page>" % (i, i, i)
        for i in range(n)
    )
    src = _xml([pages])
    got = _iter(src)
    assert len(got) == n
    assert [g[0] for g in got] == list(range(n))       # no gaps, no duplicates
    assert all(g[1] == "T%d" % i for i, g in enumerate(got))   # title not lost
    assert all(g[2] == "body %d" % i for i, g in enumerate(got))
