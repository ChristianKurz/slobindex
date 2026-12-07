"""Link-graph leaf helpers for the unified corpus builder.

Link-graph leaf helpers used by build_corpus: coordinates and wikilink targets.
"""
import html as html
import re
import urllib.parse

_TITLE = re.compile(r'<a[^>]*id="view-online-link"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)
_GEO = re.compile(r'href="geo:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"', re.I)
_HREF = re.compile(r'href="([^"]*)"', re.I)
_SKIP_PREFIX = ("#", "~/", "geo:", "mailto:", "ftp:", "javascript:", "data:", "tel:")
# Aard2 renders an article link as an *absolute* URL — `href="http://de.wikipedia.org/wiki/Coratti"`
# — so treating "http:" as external dropped nearly the whole graph. Measured on a real slob: a
# 1,000-article part kept 48 edges against 1,515 links (3 %). Wikipedia URLs are links; every
# other host still is not.
WIKI_URL = re.compile(
    r"^(?:https?:)?//(?P<lang>[a-z][a-z-]*)\.(?:m\.)?wikipedia\.org/wiki/(?P<title>[^?#]+)",
    re.I)
# Non-article namespaces are not edges, whatever their language. MediaWiki renders
# [[Kategorie:…]]/[[Vorlage:…]] as links in some skins; left in, they become edges to
# titles that never exist as articles (the old `drop=` parameter tried to paper over
# this with a title list that the builder never passed).
_SKIP_NAMESPACE = re.compile(
    r"^(?:datei|file|image|medium|kategorie|category|vorlage|template|hilfe|help|"
    r"portal|wikipedia|spezial|special|diskussion|talk|benutzer|user|medienwiki|"
    r"mediawiki|modul|module|sachgebiet|draft):", re.I)
LIST_ARTICLE = re.compile(r"^(Liste|Liste der|Liste von|Lists? of)\b", re.I)


def markup_title(markup):
    """Article title from the page header, or None."""
    m = _TITLE.search(markup)
    if not m:
        return None
    t = re.sub(r"<[^>]*>", "", m.group(2))
    return html.unescape(t).replace("\xa0", " ").strip()


# group(1) = href (avoided: not a reliable slug, see article_slug), group(2) = label


def article_location(markup):
    """The article's own coordinate, or None.

    Aard2 renders each mapped point as href="geo:lat,lon". Requiring "exactly one
    geo link" (the earlier rule) was wrong: a city page carries the infobox
    coordinate *plus* one per map thumbnail, so Reutlingen, Tübingen and every
    other place with a location map were stored with lat=NULL.

    The infobox coordinate is the FIRST geo link on the page; map thumbnails come
    later. Verified against known centres: Reutlingen 0.9 km, Tübingen 0.2 km,
    Weimar 0.1 km, Stuttgart 0.5 km, Helsinki 0.5 km, Ulm 0.2 km from the true
    city centre.

    Taking the first link is still not safe for list articles ("Kirchengebaude in
    Munchen" links one point per listed item), so those are excluded by title.
    """
    if LIST_ARTICLE.search(markup_title(markup) or ""):
        return None
    hits = _GEO.findall(markup)
    if not hits:
        return None
    try:
        lat, lon = float(hits[0][0]), float(hits[0][1])
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon




def link_targets(markup):
    """Yield candidate article titles in document order, deduplicated.

    Skips external, fragment-only and non-article-namespace links. The graph size is
    inherent to the dump; this removes only what can never be an article.
    """
    seen = set()
    for h in _HREF.findall(markup):
        m = WIKI_URL.match(h)
        if m:
            t = urllib.parse.unquote(m.group("title")).replace("_", " ").strip()
        elif h.startswith(("http://", "https://", "//")):
            continue                       # a link to somewhere that is not a Wikipedia article
        elif h.startswith(_SKIP_PREFIX):
            continue
        else:
            t = urllib.parse.unquote(h.split("#", 1)[0]).replace("_", " ").strip()
        if not t or t in seen:
            continue
        if _SKIP_NAMESPACE.match(t):
            continue
        seen.add(t)
        yield t


