#!/usr/bin/env python3
"""Download the images referenced by a markdown corpus into a second SQLite file.

  python3 fetch_images.py --corpus corpus.db --images images.db --lang de
  python3 fetch_images.py --corpus corpus.db --images images.db --limit 500    # try it out
  python3 fetch_images.py --images images.db --serve --port 8081              # local image server

Why a separate database: the corpus is text and ships with the index; images are
bulk and can be re-fetched, re-sized or dropped without touching it. A second file
also means a new device only needs `corpus.db` + `images.db`, both verifiable with
one sha256 each.

Key is the URL's *stable* part (the file path, without thumbnail size or the
`utm_*` query), so the same picture referenced at 120px and 330px is stored once
and the reader can pick a size.

  images(url_key TEXT PRIMARY KEY, mime TEXT, width INT, height INT, bytes BLOB)
  meta(name, value)

Serving: `--serve` answers GET /img/<url_key> straight from the DB. The viewer
rewrites corpus image links to that path when the DB is present.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

SCHEMA = """
CREATE TABLE IF NOT EXISTS images(
  url_key TEXT PRIMARY KEY,   -- canonical key, see key_of()
  url     TEXT,               -- the URL actually fetched (largest seen)
  mime    TEXT,
  width   INTEGER,
  height  INTEGER,
  level   TEXT DEFAULT 'full',    -- 'prefix' (a progressive preview) or 'full'
  origin  TEXT DEFAULT 'net',     -- 'tier' (came with a shipped pack) or 'net' (fetched)
  bytes   BLOB
);
-- One file, shipped and written to. Replacing a read-only shipped file plus a cache with a
-- single database is simpler for the reader (one path, one connection), at the cost of not
-- being able to hash the file to verify what shipped. So each shipped tier records its own
-- hash and byte count here, and verification walks the rows of a tier instead of the file.
CREATE TABLE IF NOT EXISTS tiers(
  name    TEXT PRIMARY KEY,   -- e.g. images-de-00
  images  INTEGER,
  bytes   INTEGER,
  sha256  TEXT                -- over the payloads, in key order
);
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);
"""
UA = "slobindex/1.0 (+https://github.com/ChristianKurz/slobindex)"

# A Wikimedia thumbnail URL looks like
#   http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/Name.svg/330px-Name.svg.png?utm_source=…
# The path up to the file name is stable; the "NNNpx-" segment and the query are not.
_THUMB = re.compile(r"/thumb(/(?:[0-9a-f]/[0-9a-f]{2})/[^/]+)/[^/]+$", re.I)
MAX_PX = 400      # phone screens: 400 CSS px is already 2x on a typical phone
# An SVG is stored as-is: no rasterisation, sharp at any device pixel ratio. Some of them are
# enormous, though (a map with embedded bitmaps measured 38.5 KB against 0.5 KB for its 500px
# raster, a 82x ratio), so an SVG larger than the mean shipped image is rasterised like any
# other picture. The mean comes from the build (total bytes / count); this is the fallback.
SVG_CAP_BYTES = 12 * 1024


def svg_is_cheap(svg_bytes, cap=SVG_CAP_BYTES):
    """Keep the SVG only while it costs no more than a typical raster rendition."""
    return svg_bytes <= cap
# Wikimedia serves a fixed ladder of thumbnail widths and answers HTTP 400 ("Use thumbnail
# sizes listed on …") for anything else. Measured 2026-12-06 on upload.wikimedia.org by
# requesting 20..2560px of one file: only these returned 200. 640, 1024, 1280 and 1600 are
# rejected outright, so "just ask for the width you want" does not work, and 1920 — the widest
# rendition available — matters because encoding from a wider source and downscaling beat
# encoding at the display width (SSIMULACRA2 +13 at equal bytes, see PLAN.md).
THUMB_LADDER = (40, 60, 120, 250, 330, 500, 960, 1920)


def ladder_width(want):
    """Largest ladder size <= want, else the smallest ladder size."""
    fits = [w for w in THUMB_LADDER if w <= want]
    return fits[-1] if fits else THUMB_LADDER[0]


def source_width(want):
    """The ladder width to fetch so a `want`-wide rendition can be produced by downscaling.

    640/720/800 are not served (measured: HTTP 400), so a width between two ladder steps is
    made locally from the next step up. Downscaling ourselves is also what the store would do,
    so this is not a test-only shortcut.
    """
    fits = [w for w in THUMB_LADDER if w >= want]
    return fits[0] if fits else THUMB_LADDER[-1]

# Wikimedia URL shapes (host varies: thumb.wikimedia.org, upload.wikimedia.org,
# *.wikipedia.org, and both thumb/ and plain forms):
#   /wikipedia/<wiki>/thumb/<h1>/<h2>/<Name>.<ext>/<NNN>px-<Name>.<ext>.png
#   /wikipedia/<wiki>/<h1>/<h2>/<Name>.<ext>
_THUMB_REQ = re.compile(
    r"^(\w+://[^/]+)(/wikipedia/[^/]+/thumb/[0-9a-f]/[0-9a-f]{2}/[^/]+)/[^/]+$", re.I
)
_PLAIN_URL = re.compile(r"^(\w+://[^/]+)(/wikipedia/[^/]+)/([0-9a-f]/[0-9a-f]{2}/[^/]+)$", re.I)
_FILE_EXT = re.compile(r"\.(svg|png|jpe?g|gif|webp|tiff?)$", re.I)


def shrink_url(url, max_px=MAX_PX):
    """Ask Wikimedia for a smaller rendition of an image.

    Thumbnail URLs carry a width segment we can rewrite (`960px-Name.png` ->
    `400px-Name.png`). A plain original is turned into a thumbnail URL; that only
    works for formats Wikimedia rasterises, so anything else is left alone and
    capped by the <img> width instead.
    """
    clean = url.split("?")[0]
    m = _THUMB_REQ.match(clean)
    if m:
        host, path = m.group(1), m.group(2)
        name = path.rsplit("/", 1)[1]
        if not re.search(r"\.(png|jpe?g|gif|webp)$", name, re.I):
            # svg/tiff thumbnails are delivered rasterised; Wikimedia names them .png
            name = re.sub(r"\.(svg|tiff?)$", ".png", name, flags=re.I)
        return "%s%s/%dpx-%s" % (host, path, ladder_width(max_px), name)
    m = _PLAIN_URL.match(clean)
    if m:
        host, prefix, tail = m.groups()
        name = tail.rsplit("/", 1)[1]
        if not _FILE_EXT.search(name):
            return url
        stem, ext = name.rsplit(".", 1)
        # The rendition keeps the source extension: a JPEG original becomes 330px-Name.jpg.
        # Asking for 330px-Name.png on a .jpg source is HTTP 400, not a fallback, and only
        # the formats Wikimedia rasterises (svg, tiff) are delivered as .png.
        if ext.lower() in ("svg", "tif", "tiff"):
            ext = "png"
        return "%s%s/thumb/%s/%dpx-%s.%s" % (host, prefix, tail, ladder_width(max_px),
                                             stem, ext)
    return url


def key_of(url):
    """Stable identity of an image, independent of thumbnail size and tracking query."""
    u = url.split("?")[0].split("#")[0]
    m = _THUMB.search(u)
    if m:
        return "commons" + m.group(1)
    m = _PLAIN_URL.match(u)
    if m:
        return re.sub(r"^/wikipedia/", "", m.group(2) + "/" + m.group(3))
    return u


_SIZE = re.compile(r"/(\d+)px-")


def size_of(url):
    m = _SIZE.search(url.split("?")[0])
    return int(m.group(1)) if m else 0


def image_urls(corpus_db, limit=None):
    """Every image URL in the corpus, best (largest) variant per key."""
    from .segments import decompressor_for

    c = sqlite3.connect("file:%s?mode=ro" % corpus_db, uri=True)
    try:
        md_re = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)|src=\"(http[^\"]+)\"")
        dctx = decompressor_for(c)
        best = {}
        # one decompressed segment at a time: rows arrive ordered by segment, and keeping them
        # all held ~6 GB on the real corpus
        seg_now, stream = None, None
        for seg, off, ln in c.execute("SELECT seg, off, len FROM articles ORDER BY seg"):
            if stream is None or seg != seg_now:
                row = c.execute("SELECT data FROM md_seg WHERE seg=?", (seg,)).fetchone()
                if not row:
                    seg_now, stream = seg, None
                    continue
                try:
                    stream = dctx.decompress(row[0], max_output_size=64 << 20)
                except Exception:
                    seg_now, stream = seg, None
                    continue
                seg_now = seg
            if stream is None:
                continue
            text = stream[off : off + ln].decode("utf-8", "replace")
            for m in md_re.finditer(text):
                url = m.group(1) or m.group(2)
                if not url or not url.startswith("http"):
                    continue
                k = key_of(url)
                if k not in best or size_of(url) > size_of(best[k]):
                    best[k] = url
            if limit and len(best) >= limit:
                break
        return best
    finally:
        c.close()

def fetch(url, timeout=30, retries=3):
    """One image, with backoff. Wikimedia answers 429 when a bot goes too fast, and the
    limit is per client, not per URL, so retrying immediately makes it worse."""
    delay = 1.0
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), r.headers.get("content-type", "").split(";")[0]
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 503):
                time.sleep(delay)
                delay *= 2
                continue
            raise
        except Exception as e:
            last = e
            time.sleep(delay)
            delay *= 2
    raise last if last else RuntimeError("fetch failed")


def build(corpus_db, images_db, limit=None, workers=1, verbose=True, max_px=MAX_PX):
    import concurrent.futures as cf

    con = sqlite3.connect(images_db)
    con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=NORMAL;" + SCHEMA)
    have = {r[0] for r in con.execute("SELECT url_key FROM images")}
    want = image_urls(corpus_db, limit)
    todo = [(k, u) for k, u in want.items() if k not in have]
    print("images referenced: %d, already cached: %d, to fetch: %d"
          % (len(want), len(have), len(todo)), flush=True)

    t0, ok, failed = time.time(), 0, 0

    def one(item):
        k, u = item
        small = shrink_url(u, max_px)
        try:
            data, mime = fetch(small)
            return k, small, mime, data, None
        except Exception as e:
            return k, u, None, None, str(e)

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for i, (k, u, mime, data, err) in enumerate(ex.map(one, todo, chunksize=1)):
            # politeness: Wikimedia's guidance is a modest rate, not a burst
            time.sleep(1.0 / max(workers, 1) / 2)
            if err or not data:
                failed += 1
                if failed <= 5 and verbose:
                    print("  fail %s: %s" % (u[:80], err), file=sys.stderr)
                continue
            con.execute(
                "INSERT OR REPLACE INTO images(url_key,url,mime,width,height,bytes) VALUES(?,?,?,?,?,?)",
                (k, u, mime, size_of(u) or max_px, 0, data),
            )
            ok += 1
            if ok % 200 == 0:
                con.commit()
                if verbose:
                    print("  %d/%d (%.0fs)" % (ok, len(todo), time.time() - t0), flush=True)
    con.commit()
    total = con.execute("SELECT count(*), sum(length(bytes)) FROM images").fetchone()
    con.execute("INSERT OR REPLACE INTO meta VALUES('built',?)", (time.strftime("%F %T"),))
    con.commit()
    con.close()
    print("cached %d images, %.1f MB (failed %d) in %.0fs"
          % (total[0], (total[1] or 0) / 1e6, failed, time.time() - t0), flush=True)
    return total[0]


def serve(images_db, host, port):
    """Tiny image server: GET /img/<url_key> -> bytes, with a long cache header."""
    import urllib.parse
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    def con():
        c = sqlite3.connect("file:%s?mode=ro" % images_db, uri=True)
        return c

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            p = urllib.parse.urlsplit(self.path).path
            if p == "/health":
                c = con()
                n, sz = c.execute("SELECT count(*), sum(length(bytes)) FROM images").fetchone()
                c.close()
                body = json.dumps({"images": n, "mb": round((sz or 0) / 1e6, 1)}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not p.startswith("/img/"):
                self.send_error(404)
                return
            k = urllib.parse.unquote(p[5:])
            c = con()
            r = c.execute("SELECT mime, bytes FROM images WHERE url_key=?", (k,)).fetchone()
            c.close()
            if not r:
                self.send_error(404)
                return
            mime, data = r
            self.send_response(200)
            self.send_header("content-type", mime or "application/octet-stream")
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "public, max-age=31536000, immutable")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            pass

    srv = ThreadingHTTPServer((host, port), H)
    print("serving %s on http://%s:%d/img/…" % (images_db, host, port), flush=True)
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default="corpus.db")
    ap.add_argument("--images", default="images.db")
    ap.add_argument("--limit", type=int, default=None, help="stop after N distinct images")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--delay", type=float, default=0.25, help="seconds to sleep between fetches")
    ap.add_argument("--max-px", type=int, default=MAX_PX, help="request at most this width")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8081)
    a = ap.parse_args()
    if a.serve:
        serve(a.images, a.host, a.port)
        return
    if not os.path.exists(a.corpus):
        sys.exit("no such corpus: %s" % a.corpus)
    build(a.corpus, a.images, a.limit, a.workers, max_px=a.max_px)


if __name__ == "__main__":
    main()
