"""Stream one `*-pages-articles.xml.bz2` dump into (page_id, title, wikitext) triples.

The dump is a bz2-compressed XML document with one `<page>` element per article. It is
streamed: bz2 decompression is chunked and the XML is parsed pull-style (`ET.iterparse`),
so only one page is in memory at a time, never the whole file.

`pages-articles` dumps already exclude the non-main namespaces (Talk, User, …); what
remains to filter here is redirects, which carry a `#REDIRECT` marker in their text.

    python3 -m slobindex.build.dump_reader --dump dewiki-latest-pages-articles.xml.bz2

Yields `(page_id: int, title: str, wikitext: str)` for every non-redirect main-namespace
article. `page_id` is MediaWiki's integer primary key (auto-incremented, unique per wiki,
stable across moves; see the `page_id is an int` decision in PLAN.md).
"""
from __future__ import annotations

import argparse
import bz2
import sys
import time
import xml.etree.ElementTree as ET


def _local(tag):
    """Strip any namespace prefix: `{…}page` -> `page`, so the reader does not depend on
    the specific export version's xmlns URI."""
    return tag.rsplit("}", 1)[-1]


def iter_pages(stream):
    """Yield (page_id, title, wikitext) from a stream of *decompressed* bytes.

    `stream` is a binary iterator yielding decompressed XML (pass `bz2.open(path)` or an
    already-decompressed buffer). Redirects and empty pages are skipped.
    """
    for page_id, title, text in _iter_page_triples(stream):
        if text is None:
            continue
        stripped = text.strip()
        upper = stripped[:64].upper()
        # redirects start with `#REDIRECT` (or `#WEITERLEITUNG` in de) — the alias table
        # already holds the redirect surface form, so they are not articles.
        if upper.startswith("#REDIRECT") or upper.startswith("#WEITERLEITUNG"):
            continue
        if not stripped:
            continue
        yield page_id, title, stripped


def _iter_page_triples(stream):
    """Yield raw (page_id, title, text) triples; text is None when absent."""
    for _event, elem in ET.iterparse(stream, events=("end",)):
        if _local(elem.tag) != "page":
            continue
        title = text = None
        page_id = 0
        for child in elem:
            name = _local(child.tag)
            if name == "title":
                title = child.text or ""
            elif name == "id":
                page_id = int(child.text) if child.text else 0
            elif name == "revision":
                t = _find_local(child, "text")
                # The wikitext may contain raw XML-ish tags (`<math>…</math>`, `<ref>`),
                # so `.text` only holds the first run. join itertext() to get it all.
                text = "".join(t.itertext()) if t is not None else None
        # free the element's children immediately — dumps are huge and this keeps memory
        # flat across millions of pages
        elem.clear()
        yield page_id, title, text


def _find_local(elem, name):
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def open_dump(path):
    """Open a `.bz2` dump and return a decompressing binary file object."""
    return bz2.open(path, "rb")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex-dump-reader")
    ap.add_argument("--dump", required=True, help="pages-articles.xml.bz2 path")
    ap.add_argument("--max", type=int, default=0, help="stop after N pages (0 = all)")
    a = ap.parse_args(argv)

    t0 = time.time()
    n = 0
    with open_dump(a.dump) as stream:
        for page_id, title, _text in iter_pages(stream):
            print("%d\t%s" % (page_id, title), flush=True)
            n += 1
            if a.max and n >= a.max:
                break
    print("read %d articles in %.1fs" % (n, time.time() - t0), file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
