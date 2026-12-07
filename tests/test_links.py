"""Link-graph leaf helpers: title, coordinate and wikilink extraction.

These carry the whole `edges` table (25.7 M rows on dewiki) and the coordinates, and both
had documented past bugs (`article_location` used to require exactly one `geo:` link, so
every place with a location map got lat=NULL). Pure functions, so they are cheap to pin.
"""

from __future__ import annotations

from slobindex.build import links


def _page(title, body="", geo=None):
    """Minimal aard2-shaped page: header link, optional geo links, then the body."""
    g = "".join('<a href="geo:%s">map</a>' % c for c in (geo or []))
    return (
        '<details id="a2-article-header"><a id="view-online-link" href="https://x/%s">%s</a></details>'
        '<div class="article-body">%s%s</div>' % (title.replace(" ", "_"), title, g, body)
    )


# ---------------------------------------------------------------- title

def test_markup_title_reads_the_header_link():
    assert links.markup_title(_page("Reutlingen")) == "Reutlingen"


def test_markup_title_strips_inline_markup_and_entities():
    page = (
        '<a id="view-online-link" href="x">Satz des <i>Pythagoras</i>&nbsp;&amp; Co</a>'
    )
    assert links.markup_title(page) == "Satz des Pythagoras & Co"


def test_markup_title_is_none_without_a_header():
    assert links.markup_title("<div>no header here</div>") is None


# ---------------------------------------------------------------- coordinates

def test_article_location_takes_the_first_geo_link():
    """The infobox coordinate comes first; map thumbnails follow (the old bug)."""
    page = _page("Reutlingen", geo=["48.4917,9.2042", "48.5,9.3", "48.6,9.4"])
    assert links.article_location(page) == (48.4917, 9.2042)


def test_article_location_is_none_without_a_geo_link():
    assert links.article_location(_page("Kreis", "<p>geometry</p>")) is None


def test_article_location_rejects_out_of_range_values():
    assert links.article_location(_page("Kaputt", geo=["999.0,9.2"])) is None
    assert links.article_location(_page("Kaputt", geo=["48.0,-999.0"])) is None


def test_article_location_ignores_list_articles():
    """A list page links one point per entry; the first would be meaningless."""
    page = _page("Liste von Kirchengebäuden", geo=["48.1,9.1"])
    assert links.article_location(page) is None
    assert links.article_location(_page("List of churches", geo=["48.1,9.1"])) is None


# ---------------------------------------------------------------- wikilinks

def test_link_targets_decodes_underscores_and_percent_escapes():
    body = '<a href="Satz_des_Pythagoras">x</a><a href="K%C3%B6ln">y</a>'
    assert list(links.link_targets(body)) == ["Satz des Pythagoras", "Köln"]


def test_link_targets_drops_fragments_and_duplicates():
    body = '<a href="Tiger#Merkmale">a</a><a href="Tiger">b</a><a href="Katze">c</a>'
    assert list(links.link_targets(body)) == ["Tiger", "Katze"]


def test_link_targets_skips_non_article_hrefs():
    body = (
        '<a href="#section">a</a><a href="https://example.org">b</a>'
        '<a href="mailto:x@y">c</a><a href="geo:48,9">d</a><a href="javascript:void(0)">e</a>'
        '<a href="Datei:foo.png">f</a><a href="Tiger">g</a>'
    )
    assert list(links.link_targets(body)) == ["Tiger"]


def test_link_targets_skips_non_article_namespaces_in_any_case():
    """[[Kategorie:]]/[[Vorlage:]] are links in some skins but never articles."""
    body = (
        '<a href="Kategorie:Physik">a</a><a href="Vorlage:Infobox">b</a>'
        '<a href="File:Foo.png">c</a><a href="benutzer:Someone">d</a>'
        '<a href="Tiger">e</a>'
    )
    assert list(links.link_targets(body)) == ["Tiger"]


def test_link_targets_keeps_document_order():
    body = '<a href="Zebra">z</a><a href="Ameise">a</a><a href="Maus">m</a>'
    assert list(links.link_targets(body)) == ["Zebra", "Ameise", "Maus"]


def test_link_targets_yields_nothing_for_plain_text():
    assert list(links.link_targets("no links at all")) == []


def test_aard2_renders_article_links_as_absolute_wikipedia_urls():
    """The graph was nearly empty because "http:" was treated as external.

    Verified on a real slob: aard2 writes `<a href="http://de.wikipedia.org/wiki/Coratti">`.
    Skipping every http(s) href therefore dropped 97 % of the links — a 1,000-article part kept
    48 edges against 1,515 links. Wikipedia URLs are the graph; other hosts still are not.
    """
    from slobindex.build.links import link_targets

    html = ('<a href="http://de.wikipedia.org/wiki/Coratti">Coratti</a>'
            '<a href="https://de.wikipedia.org/wiki/Berlin">Berlin</a>'
            '<a href="https://en.wikipedia.org/wiki/Tiger_woods">Tiger</a>'
            '<a href="https://example.org/x">external</a>'
            '<a href="//de.wikipedia.org/wiki/Weimar">Weimar</a>'
            '<a href="~/css/x.css">style</a>'
            '<a href="Direkt">relative</a>')
    assert list(link_targets(html)) == ["Coratti", "Berlin", "Tiger woods", "Weimar", "Direkt"]
