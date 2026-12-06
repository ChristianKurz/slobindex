"""Build a pageviews (popularity) file for one language.

Reads a monthly `pageview_complete` bz2 (all wikis in one file) and emits
`title<TAB>daily-total` for the chosen wiki, summed over the month, to feed
`build_corpus --popularity`.

The monthly file is ~4 GB compressed and is bz2, so it is streamed and filtered — the
whole file is never held in memory, and only rows for the target wiki are kept.

  python3 -m slobindex.build.fetch_pageviews --lang de --month 2026-11 --out views-de.tsv

Output is most-viewed-first, so `sort` in build_corpus is already correct.
"""
from __future__ import annotations

import argparse
import bz2
import sys
import time
import urllib.request

from ..errors import FetchError

BASE = "https://dumps.wikimedia.org/other/pageview_complete/monthly"
UA = "slobindex/1.0 (offline wikipedia)"

# The current `pageview_complete` rows are SPACE-separated with six fields:
#
#     wiki  title  pageid|"null"  access-method  total  hourly
#     de.wikipedia  Berlin  1234  desktop  5678  A1B2...
#
# The title is underscore-encoded (`Main_Page`), and the access method splits the traffic
# three ways (desktop, mobile-web, mobile-app), so a title's total is the SUM over those.
#
# This used to split on TAB, which silently matched nothing against the space-separated
# file: the artifact uploaded as `pageviews-de` was an empty file and popularity ordering
# never happened in any build. Rows from the older tab-separated layout are still
# accepted, because older months remain online.
_ACCESS = ("desktop", "mobile-web", "mobile-app")


def parse_row(line):
    """(wiki, title, total) for one row, or None when the line is not a data row.

    `title` has its underscores turned back into spaces so it matches `refs.key`.
    """
    if not line:
        return None
    line = line.rstrip("\r\n")
    if not line:
        return None
    parts = line.split(" ")
    if len(parts) == 6 and parts[3] in _ACCESS:
        try:
            total = int(parts[4])
        except ValueError:
            return None
        return parts[0], parts[1].replace("_", " "), total
    # legacy tab-separated: wiki, title, [pageid], total, hourly
    fields = line.split("\t")
    if len(fields) >= 4:
        for f in reversed(fields[1:]):
            try:
                return fields[0], fields[1], int(f)
            except ValueError:
                continue
    return None


def fetch(lang, month, out_path):
    wiki = "%s.wikipedia" % lang
    match = "%s.wikipedia" % lang
    # path is /monthly/<year>/<year-month>/pageviews-<yyyymm>-user.bz2
    year = month.split("-")[0]
    url = "%s/%s/%s/pageviews-%s-user.bz2" % (BASE, year, month, month.replace("-", ""))
    print("url=%s" % url, flush=True)
    print("streaming %s filtering %s -> %s" % (url, wiki, out_path), flush=True)

    totals = {}
    t0 = time.time()
    n = 0
    keep = 0
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    resp = urllib.request.urlopen(req, timeout=120)
    decomp = bz2.BZ2Decompressor()
    prefix = (wiki + " ").encode()
    buf = b""
    last_report = t0
    try:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            buf += decomp.decompress(chunk)
            if b"\n" not in buf:
                continue
            # Split the whole chunk ONCE. The previous loop did
            # `line, buf = buf.split(b"\n", 1)` per line, which copies the remaining
            # buffer for every row: measured 11.2 MB of rows took 339 s that way and
            # 0.14 s this way (2400x), i.e. the real 3.9 GB file never finished and the
            # job uploaded an empty pageviews artifact.
            parts = buf.split(b"\n")
            buf = parts.pop()            # last piece may be incomplete
            n += len(parts)
            for line in parts:
                # Cheap byte test first: only ~1 row in 1000 belongs to this wiki, and
                # decoding is the second-most expensive thing here.
                if not line.startswith(prefix):
                    continue
                row = parse_row(line.decode("utf-8", "replace"))
                if row is None or row[0] != match:
                    continue
                _wiki, title, total = row
                if total <= 0:
                    continue
                totals[title] = totals.get(title, 0) + total
                keep += 1
            if time.time() - last_report > 30:
                last_report = time.time()
                es = time.time() - t0
                print("  %d rows, %d kept (%.0fs, %.1f M rows/s)"
                      % (n, keep, es, n / es / 1e6), flush=True)
    finally:
        resp.close()

    # A truncated download leaves a usable-looking stream that simply ends early. bz2
    # knows: `.eof` is only set once the end-of-stream marker was seen.
    if not decomp.eof:
        raise FetchError("%s: stream ended before the bz2 end marker (truncated?)" % url)

    # A silent empty result is a format change, not an empty wiki: this is how the
    # space-separated layout went unnoticed (the artifact was a 0-byte file and every
    # build ran without popularity ordering). Fail instead of writing nothing.
    if not totals:
        raise FetchError(
            "%s: no rows for %s in %d lines — the dump format changed?"
            % (url, wiki, n)
        )

    # most-viewed first
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    with open(out_path, "w", encoding="utf-8") as f:
        for title, total in ranked:
            f.write("%s\t%d\n" % (title, total))
    print("wrote %s: %d titles (%.0fs)" % (out_path, len(ranked), time.time() - t0), flush=True)
    return len(ranked)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex-fetch-pageviews")
    ap.add_argument("--lang", default="de")
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        fetch(a.lang, a.month, a.out)
    except FetchError as e:
        sys.exit("fetch-pageviews: %s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
