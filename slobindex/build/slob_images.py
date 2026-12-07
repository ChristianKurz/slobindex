#!/usr/bin/env python3
"""Read the images an article references, straight from a `.slob` — no corpus needed.

The image store only needs two things per article: its title (for popularity) and the URLs of
its images **in document order** (for position). Both are in the slob's HTML, so the whole image
pipeline can run off the slobs without building a corpus first:

    python3 -m slobindex.build.slob_images --slob dewiki-vol-01.slob --out vol01.tsv --limit 1000

Output is `title <TAB> url url url ...`, one line per article, URLs in the order they appear.
Deduplicated per article (the second appearance of a picture does not make it more valuable) and
restricted to files Wikimedia serves (upload.wikimedia.org), because a `data:` URI or a local
path is not something we can fetch or rank.
"""
from __future__ import annotations

import argparse
import re
import sys

# <img src="..."> and the srcset variants a MediaWiki page can use. The slob markup is the
# MediaWiki-rendered HTML, so this is the same shape the browser sees.
IMG_SRC = re.compile(r'<img\b[^>]*?\bsrc="([^"]+)"', re.I)
# a fallback for pages that carry the URL only in a srcset
IMG_SRCSET = re.compile(r'\bsrcset="([^"]+)"', re.I)
PAGEVIEW_HOSTS = ("upload.wikimedia.org", "thumb.wikimedia.org")


def image_urls(html: str) -> list[str]:
    """Image URLs in document order, first occurrence kept, fetchable hosts only."""
    out: list[str] = []
    seen: set[str] = set()
    for match in IMG_SRC.finditer(html or ""):
        url = match.group(1).strip()
        if not url.startswith(("http://", "https://")):
            continue
        if not any(host in url for host in PAGEVIEW_HOSTS):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
    if not out:                       # some readers strip src and keep srcset
        for match in IMG_SRCSET.finditer(html or ""):
            for part in match.group(1).split(","):
                url = part.strip().split(" ")[0]
                if url.startswith("http") and url not in seen:
                    seen.add(url)
                    out.append(url)
    return out


def iter_articles(slob_path, limit=None):
    """Yield (title, [image urls]) for every article in one slob."""
    from .. import slobread

    slob = slobread.Slob(slob_path)
    try:
        n = 0
        for key, bin_index, item, fragment in slob.iter_refs():
            if fragment:                       # only the article body, not its headings
                continue
            try:
                ctype, markup = slob.get(bin_index, item)
            except Exception:
                continue
            if not markup or "html" not in (ctype or "html"):
                continue
            yield key, image_urls(markup)
            n += 1
            if limit and n >= limit:
                break
    finally:
        slob.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slob-images", description=__doc__.splitlines()[0])
    ap.add_argument("--slob", required=True)
    ap.add_argument("--out", required=True, help="TSV: title <TAB> url url …")
    ap.add_argument("--limit", type=int, default=None)
    a = ap.parse_args(argv)

    written = with_images = total = 0
    with open(a.out, "w", encoding="utf-8") as f:
        for title, urls in iter_articles(a.slob, a.limit):
            total += 1
            if not urls:
                continue
            with_images += 1
            f.write("%s\t%s\n" % (title, " ".join(urls)))
            written += 1
            if written % 2000 == 0:
                print("  %d articles, %d with images (%.0f%%), %d URLs"
                      % (total, with_images, 100 * with_images / total, written), flush=True)
    print("%s: %d articles, %d with images (%.0f%%), %d rows"
          % (a.out, total, with_images, 100 * with_images / max(total, 1), written), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
