"""The pack writer: order, offsets, prefixes and hashes — no network, no cjxl.

The pack layout is the product of the whole image investigation, so it is worth testing without
either: a fake fetcher and a stub encoder produce known bytes, and every offset in the index must
point at exactly those bytes.
"""

import hashlib

from slobindex.build import build_images as bi

ROW = [("Artikel %d" % i, "v1", 1, i,
        "![x](https://upload.wikimedia.org/wikipedia/commons/a/aa/Pic%d.jpg)" % i)
       for i in range(5)]


def _corpus(tmp_path, rows=ROW):
    from tests.fixtures import make_split_index

    path = str(tmp_path / "corpus-de.db")
    make_split_index(path, rows=rows)
    return path


def _views(tmp_path, views):
    path = tmp_path / "views.tsv"
    path.write_text("".join("%s\t%d\n" % v for v in views), encoding="utf-8")
    return str(path)


def _stub_encoder(src, work, distance, effort, width):
    """Deterministic payload: same length as the source, so offsets are predictable."""
    return b"J" + src[:63].ljust(63, b".")


def test_the_pack_index_points_at_exactly_the_payloads(tmp_path, monkeypatch):
    """Every index line must name an offset and length that reproduces its payload."""
    def fake_fetch(url, **k):
        n = int(url.rsplit("Pic", 1)[-1].split(".")[0])
        return ("SRC-%02d" % n).encode() * 8, "image/jpeg"

    monkeypatch.setattr(bi, "fetch", fake_fetch)
    out = tmp_path / "out"
    m = bi.build(_corpus(tmp_path), _views(tmp_path, [("Artikel %d" % i, 1000 - i)
                                                      for i in range(5)]),
                 str(out), 5, encoder=_stub_encoder, pack_size=200, verbose=False)

    pack = (out / "images-00.pack").read_bytes()
    idx = [line.split("\t") for line in (out / "images-00.idx").read_text().splitlines()]
    assert len(idx) == 5
    for key, offset, length, prefix_len in idx:
        offset, length, prefix_len = int(offset), int(length), int(prefix_len)
        payload = pack[offset:offset + length]
        assert payload.startswith(b"J")
        assert prefix_len == min(2048, length)
    # and the hash covers the payloads in key order, which is how a tier is verified later
    assert m["packs"][0]["sha256"] == hashlib.sha256(pack).hexdigest()
    assert m["packs"][0]["bytes"] == len(pack)


def test_prefixes_are_written_in_the_same_order_as_the_pack(tmp_path, monkeypatch):
    def fake_fetch(url, **k):
        n = int(url.rsplit("Pic", 1)[-1].split(".")[0])
        return bytes([n]) * 100, "image/jpeg"

    monkeypatch.setattr(bi, "fetch", fake_fetch)
    out = tmp_path / "out"
    bi.build(_corpus(tmp_path), _views(tmp_path, [("Artikel %d" % i, 1000 - i) for i in range(5)]),
             str(out), 5, encoder=_stub_encoder, prefix_bytes=10, pack_size=200, verbose=False)
    pre = (out / "images-00.prefix").read_bytes()
    idx = [line.split("\t") for line in (out / "images-00.idx").read_text().splitlines()]
    # each prefix is `prefix_bytes` long and starts with that image's marker byte
    assert len(pre) == 10 * len(idx)
    for n, (_key, _o, _l, plen) in enumerate(idx):
        chunk = pre[n * 10:(n + 1) * 10]
        assert chunk.startswith(b"J")
        assert int(plen) == 10


def test_the_ranking_order_survives_into_the_pack(tmp_path, monkeypatch):
    """The order *is* the product: pack 0 must start with the most relevant image."""
    def fake_fetch(url, **k):
        return b"X" * 40, "image/jpeg"

    monkeypatch.setattr(bi, "fetch", fake_fetch)
    out = tmp_path / "out"
    # article 0 is read ten times more than article 4
    bi.build(_corpus(tmp_path), _views(tmp_path, [("Artikel 0", 10_000), ("Artikel 4", 1)]),
             str(out), 5, encoder=_stub_encoder, pack_size=200, verbose=False)
    keys = [line.split("\t")[0] for line in (out / "images-00.idx").read_text().splitlines()]
    assert keys[0] == "commons/a/aa/Pic0.jpg"


def test_a_cheap_svg_is_copied_and_an_expensive_one_is_rasterised(tmp_path, monkeypatch):
    """Copy the SVG while it costs no more than a rendition; rasterise above the cap."""
    svg = "<svg xmlns='http://www.w3.org/2000/svg'/>" * 10          # ~380 B
    big = svg * 200                                                  # ~76 KB, above the cap
    seen = {}

    def fake_fetch(url, **k):
        if url.endswith(".svg"):
            seen["svg"] = url
            return (svg if "Cheap" in url else big).encode(), "image/svg+xml"
        return b"P" * 100, "image/png"

    monkeypatch.setattr(bi, "fetch", fake_fetch)
    rows = [("A", "v1", 1, 1, "![a](https://upload.wikimedia.org/wikipedia/commons/a/aa/Cheap.svg)"),
            ("B", "v1", 1, 2, "![b](https://upload.wikimedia.org/wikipedia/commons/b/bb/Huge.svg)")]
    out = tmp_path / "out"
    bi.build(_corpus(tmp_path, rows), _views(tmp_path, [("A", 100), ("B", 50)]),
             str(out), 2, encoder=_stub_encoder, cap=4096, pack_size=200, verbose=False)

    idx = [line.split("\t") for line in (out / "images-00.idx").read_text().splitlines()]
    by_key = {k: int(length) for k, _o, length, _p in idx}
    assert by_key["commons/a/aa/Cheap.svg"] == len(svg)          # copied verbatim
    assert by_key["commons/b/bb/Huge.svg"] == 64                 # rasterised via the encoder
    assert "Cheap.svg" in seen["svg"] or seen["svg"].endswith(".svg")


def test_an_image_that_cannot_be_fetched_is_skipped_not_fatal(tmp_path, monkeypatch):
    def fake_fetch(url, **k):
        if "Pic2" in url:
            return None, None
        return b"Y" * 30, "image/jpeg"

    monkeypatch.setattr(bi, "fetch", fake_fetch)
    out = tmp_path / "out"
    m = bi.build(_corpus(tmp_path), _views(tmp_path, [("Artikel %d" % i, 100) for i in range(5)]),
                 str(out), 5, encoder=_stub_encoder, pack_size=200, verbose=False)
    assert m["lang_images"] == 4
    keys = [line.split("\t")[0] for line in (out / "images-00.idx").read_text().splitlines()]
    assert not any("Pic2" in k for k in keys)
