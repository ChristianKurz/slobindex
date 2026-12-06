"""Solid markdown segments: pack many articles into one zstd stream.

Per-article zstd cannot see redundancy between articles, so a shared 110 KB dictionary
recovers only a little. Packing a segment's articles into a single stream lets the
compressor match boilerplate across them the way the slob's LZMA2-over-bins does.
Measured on a real dewiki shard: 1.462 GB per-article -> 0.457 GB solid, 3.2x smaller.

Layout: `md_seg(seg, data)` holds one zstd stream; `articles.seg/off/len` are **byte**
offsets into that stream once decompressed. Reading one article therefore decompresses
its whole segment (~9 MB) and slices the range — zstd frames are not seekable at an
arbitrary offset, and a per-frame index is not built. Measured: ~4.3 ms per segment.

`read_article` / `read_by_key` are the one implementation, used by both the lookup
engine (core) and the viewer.
"""

from __future__ import annotations

import sqlite3

import zstandard as zstd

# Articles per segment. Larger finds more redundancy, but a segment is also the unit of
# a seek-and-decompress; ~1000 articles (~9 MB of markdown) stays well inside zstd's
# level-19 window while keeping a read cheap.
SEGMENT_ARTICLES = 1000


class SegmentWriter:
    """Collect articles, then emit (seg, off, len) rows and the stream itself."""
    def __init__(self, level=19, dict_data=None, per_segment=SEGMENT_ARTICLES):
        self.level = level
        self.dict_data = dict_data
        self.per_segment = per_segment
        self._buf = []
        self._plain = 0
        self.seg = 0
        self.segments = []          # [(seg, compressed bytes)]
        self.offsets = []           # [(key, seg, off, len)]

    def add(self, key, markdown):
        data = markdown.encode("utf-8")
        self.offsets.append((key, self.seg, self._plain, len(data)))
        self._buf.append(data)
        self._plain += len(data)
        if len(self._buf) >= self.per_segment:
            self._flush()

    def _flush(self):
        if not self._buf:
            return
        cctx = zstd.ZstdCompressor(
            level=self.level,
            dict_data=zstd.ZstdCompressionDict(self.dict_data) if self.dict_data else None,
        )
        self.segments.append((self.seg, cctx.compress(b"".join(self._buf))))
        self.seg += 1
        self._buf = []
        self._plain = 0

    def close(self):
        self._flush()
        return self.segments, self.offsets


# ------------------------------------------------------------------ reading
# One implementation used by both the lookup engine (core) and the viewer, so a change to
# the layout touches one file. A corpus written before solid segments (per-article `md`
# blobs) is not supported here — `schema.check_version` refuses those files.

# Level-19 segments declare window_log=23 (8 MB); 128 MB is pure headroom, so a corrupt
# frame cannot ask a phone for gigabytes.
SEG_WINDOW_MAX = 2**27


def db_id(con):
    """Stable identity for a connection: its database file path.

    Caches must not be keyed on `id(con)`: Python reuses ids after a connection is
    collected, so a German decompressor could be handed an English connection and return
    silent garbage.
    """
    try:
        row = con.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return ":unknown:"
    return (row[2] if row else "") or ":memory:"


def decompressor_for(con, lang=None, cache=None):
    """zstd decompressor for this corpus' dictionary, cached in `cache`.

    The cache key is the language when known (one corpus per language), otherwise the
    database path — never the connection object.
    """
    key = lang or db_id(con)
    if cache is not None and key in cache:
        return cache[key]
    try:
        if lang:
            row = con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
        else:
            row = con.execute("SELECT data FROM dict LIMIT 1").fetchone()
    except sqlite3.Error:
        # a corpus without a dictionary is legal (it decompresses, just worse); a *broken*
        # one should not be hidden, so the caller still sees the decompression error
        row = None
    d = zstd.ZstdDecompressor(
        dict_data=zstd.ZstdCompressionDict(row[0]) if row and row[0] else None,
        max_window_size=SEG_WINDOW_MAX,
    )
    if cache is not None:
        cache[key] = d
    return d


def read_article(con, seg, off, length, lang=None, cache=None):
    """Markdown for one article, sliced out of its decompressed segment."""
    row = con.execute("SELECT data FROM md_seg WHERE seg=?", (seg,)).fetchone()
    if not row or row[0] is None:
        return ""
    plain = decompressor_for(con, lang, cache).decompress(row[0], max_output_size=64 << 20)
    return plain[off:off + length].decode("utf-8", "replace")


def read_by_key(con, key, lang=None, cache=None):
    """Markdown for `key`, or None when the article is not in this corpus."""
    row = con.execute(
        "SELECT seg, off, len FROM articles WHERE key=? LIMIT 1", (key,)
    ).fetchone()
    if not row:
        return None
    return read_article(con, row[0], row[1], row[2], lang, cache)
