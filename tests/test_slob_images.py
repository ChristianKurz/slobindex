"""Reading image references straight from a slob: order, dedupe, and what to ignore."""

from slobindex.build.slob_images import image_urls


def test_urls_come_out_in_document_order():
    """Position is the whole point: the lead image is worth more than the twelfth."""
    html = ('<p><img src="https://upload.wikimedia.org/a/lead.jpg"></p>'
            '<p>text <img src="https://upload.wikimedia.org/b/body.jpg"></p>'
            '<p><img src="https://upload.wikimedia.org/c/last.jpg"></p>')
    assert image_urls(html) == [
        "https://upload.wikimedia.org/a/lead.jpg",
        "https://upload.wikimedia.org/b/body.jpg",
        "https://upload.wikimedia.org/c/last.jpg",
    ]


def test_a_picture_shown_twice_counts_once_at_its_first_position():
    """Repeating a picture in an article does not make that picture more valuable."""
    html = ('<img src="https://upload.wikimedia.org/x/same.jpg">'
            '<img src="https://upload.wikimedia.org/y/other.jpg">'
            '<img src="https://upload.wikimedia.org/x/same.jpg">')
    assert image_urls(html) == ["https://upload.wikimedia.org/x/same.jpg",
                                "https://upload.wikimedia.org/y/other.jpg"]


def test_non_fetchable_sources_are_ignored():
    """`data:` URIs, local paths and other hosts cannot be fetched, ranked or stored."""
    html = ('<img src="data:image/png;base64,AAAA">'
            '<img src="/w/images/local.png">'
            '<img src="https://example.org/elsewhere.jpg">'
            '<img src="https://upload.wikimedia.org/ok.png">')
    assert image_urls(html) == ["https://upload.wikimedia.org/ok.png"]


def test_srcset_is_used_when_src_holds_nothing_useful():
    html = ('<img srcset="https://upload.wikimedia.org/small.jpg 1x, '
            'https://upload.wikimedia.org/big.jpg 2x">')
    assert image_urls(html) == ["https://upload.wikimedia.org/small.jpg",
                                "https://upload.wikimedia.org/big.jpg"]


def test_iter_articles_yields_title_and_urls(monkeypatch, tmp_path):
    """One pass over the slob, one line per article — including articles without images."""
    from slobindex.build import slob_images

    pages = {"Aal": '<img src="https://upload.wikimedia.org/a.jpg">',
             "Baer": "<p>kein Bild</p>"}
    fake = _FakeSlob(pages)
    monkeypatch.setattr("slobindex.slobread.Slob", lambda p: fake)
    got = list(slob_images.iter_articles("unused.slob"))
    assert [k for k, _ in got] == ["Aal", "Baer"]
    assert got[0][1] == ["https://upload.wikimedia.org/a.jpg"]
    assert got[1][1] == []


class _FakeSlob:
    def __init__(self, pages):
        self.pages = list(pages.items())

    def iter_refs(self):
        for i, (key, _html) in enumerate(self.pages):
            yield key, 0, i, None

    def get(self, _b, i):
        return "text/html;charset=utf-8", self.pages[i][1]

    def close(self):
        pass


def test_iter_articles_reads_each_slob_entry_once(monkeypatch):
    from slobindex.build import slob_images

    pages = {"Aal": '<img src="https://upload.wikimedia.org/a.jpg">',
             "Bär": "<p>kein Bild</p>"}
    monkeypatch.setattr(slob_images, "iter_articles",
                        lambda p, limit=None: iter([(k, image_urls(v)) for k, v in pages.items()]))
    got = list(slob_images.iter_articles("unused"))
    assert [k for k, _ in got] == ["Aal", "Bär"]
    assert got[0][1] == ["https://upload.wikimedia.org/a.jpg"]
    assert got[1][1] == []
