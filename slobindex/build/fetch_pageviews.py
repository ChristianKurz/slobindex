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
import os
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


def month_url(month):
    """The all-wikis monthly file. path is /monthly/<year>/<year-month>/pageviews-<yyyymm>-user.bz2"""
    year = month.split("-")[0]
    return "%s/%s/%s/pageviews-%s-user.bz2" % (BASE, year, month, month.replace("-", ""))


def fetch(lang, month, out_path, stream=None):
    """Sum one wiki's pageviews for the month (thin wrapper over `fetch_many`)."""
    return fetch_many([lang], month, {lang: out_path}, stream=stream)[lang]


def fetch_many(langs, month, out_paths, stream=None):
    """Sum several wikis in ONE pass. Returns {lang: titles written}.

    One pass matters: the file is 3.86 GB and every wiki shares it, so filtering `de` and
    `en` separately decompressed it twice.

    `stream` is an already-decompressed byte stream (`--stdin`). Passing one lets the
    caller decompress in parallel: the file is a single bz2 stream with ~1 MB blocks, so
    pbzip2/lbzip2 spread it over cores. Decompression is the whole cost — measured
    56 MB/s on one core, i.e. 13.6 min for 3.86 GB, which was the entire stage.
    """
    for path in out_paths.values():
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
    wanted = {"%s.wikipedia" % lg: lg for lg in langs}
    prefixes = [w.encode() + b" " for w in wanted]
    url = month_url(month)
    print("url=%s" % url, flush=True)
    print("streaming %s, keeping %s (%.0fs so far 0)"
          % (url, ", ".join(sorted(wanted)), 0), flush=True)

    totals = {lg: {} for lg in langs}
    kept = dict.fromkeys(langs, 0)
    n = 0
    t0 = time.time()
    own_stream = stream is None
    decomp = None
    if own_stream:
        resp = urllib.request.urlopen(
            urllib.request.Request(url, headers={"User-Agent": UA}), timeout=120)
        decomp = bz2.BZ2Decompressor()
    buf = b""
    last_report = t0
    try:
        while True:
            chunk = resp.read(1 << 20) if own_stream else (stream.read(1 << 20) or b"")
            if not chunk:
                break
            buf += (decomp.decompress(chunk) if own_stream else chunk)
            if b"\n" not in buf:
                continue
            # Split the chunk ONCE. Splitting per line copies the remaining buffer for
            # every row: 11.2 MB of rows took 339 s that way and 0.14 s this way.
            parts = buf.split(b"\n")
            buf = parts.pop()            # last piece may be incomplete
            n += len(parts)
            for line in parts:
                # cheap byte test first: only ~1 row in 1000 belongs to a wanted wiki
                if not line.startswith(tuple(prefixes)):
                    continue
                row = parse_row(line.decode("utf-8", "replace"))
                if row is None or row[0] not in wanted:
                    continue
                _wiki, title, total = row
                if total <= 0:
                    continue
                lg = wanted[row[0]]
                totals[lg][title] = totals[lg].get(title, 0) + total
                kept[lg] += 1
            if time.time() - last_report > 30:
                last_report = time.time()
                es = time.time() - t0
                print("  %d rows, kept %s (%.0fs, %.1f M rows/s)"
                      % (n, dict(kept), es, n / es / 1e6), flush=True)
    finally:
        if own_stream:
            resp.close()

    # A truncated download looks like a shorter file. bz2 knows: `.eof` is only set once
    # the end-of-stream marker was seen.
    if own_stream and not decomp.eof:
        raise FetchError("%s: stream ended before the bz2 end marker (truncated?)" % url)

    out = {}
    for lg in langs:
        if not totals[lg]:
            # A silent empty result is a format change, not an empty wiki: this is how the
            # space-separated layout went unnoticed and every build ran unordered.
            raise FetchError("%s: no rows for %s in %d lines — the dump format changed?"
                             % (url, "%s.wikipedia" % lg, n))
    for lg in langs:
        ranked = sorted(totals[lg].items(), key=lambda kv: kv[1], reverse=True)
        path = out_paths[lg]
        with open(path, "w", encoding="utf-8") as f:
            for title, total in ranked:
                f.write("%s\t%d\n" % (title, total))
        print("wrote %s: %d titles (%.0fs)" % (path, len(ranked), time.time() - t0),
              flush=True)
        out[lg] = len(ranked)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex-fetch-pageviews")
    ap.add_argument("--lang", default="de")
    ap.add_argument("--langs", default=None,
                    help="comma-separated; filters every listed wiki in ONE pass")
    ap.add_argument("--out-dir", default=None, help="with --langs: writes <dir>/views-<lg>.tsv")
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--out", default=None)
    ap.add_argument("--stdin", action="store_true",
                    help="read already-decompressed rows from stdin (lets pbzip2 do the work)")
    ap.add_argument("--print-url", action="store_true", help="print the file URL and exit")
    a = ap.parse_args(argv)
    if a.print_url:
        print(month_url(a.month))
        return 0
    langs = [x.strip() for x in (a.langs or a.lang).split(",") if x.strip()]
    if a.out_dir:
        out_paths = {lg: os.path.join(a.out_dir, "views-%s.tsv" % lg) for lg in langs}
    elif a.out and len(langs) == 1:
        out_paths = {langs[0]: a.out}
    else:
        ap.error("--out (one language) or --out-dir (any) is required")
    try:
        fetch_many(langs, a.month, out_paths,
                   stream=sys.stdin.buffer if a.stdin else None)
    except FetchError as e:
        sys.exit("fetch-pageviews: %s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
