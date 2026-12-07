"""The whole-dump streaming path: multi-stream bz2 and a truncated tail.

Wikimedia ships each dump as *concatenated* bz2 streams, not one stream. Reading it with a single
BZ2Decompressor ends after the first block — which is how the first whole-dump attempt converted
6,400 articles and then hit an XML parse error.
"""

import bz2

from tools.dump_build import open_stream  # noqa: E402


class _Reader:
    def __init__(self, data):
        self.data = data

    def read(self, n=-1):
        if n < 0:
            out, self.data = self.data, b""
            return out
        out, self.data = self.data[:n], self.data[n:]
        return out


def test_concatenated_bz2_streams_are_read_as_one(monkeypatch):
    part = b"<mediawiki>" + b"x" * 500 + b"</mediawiki>"
    data = bz2.compress(part) + bz2.compress(part)     # two independent streams
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Reader(data))
    got = open_stream("https://example.invalid/x.bz2").read()
    assert got.count(b"<mediawiki>") == 2
    assert len(got) == 2 * len(part)


def test_a_local_path_still_goes_through_bz2_open(tmp_path):
    p = tmp_path / "x.bz2"
    p.write_bytes(bz2.compress(b"<mediawiki/>"))
    assert open_stream(str(p)).read() == b"<mediawiki/>"
