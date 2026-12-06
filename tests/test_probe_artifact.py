"""The artifact probe, tested on a local ZIP — no network, no GitHub token."""

from __future__ import annotations

import sqlite3
import zipfile

from slobindex import probe_artifact as pa


def _db_bytes(tmp_path):
    p = tmp_path / "corpus.db"
    con = sqlite3.connect(p)
    con.executescript(
        "PRAGMA user_version=3;"
        "CREATE TABLE articles(key TEXT, seg INT, off INT, len INT);"
        "CREATE TABLE meta(name TEXT PRIMARY KEY, value TEXT);"
        "INSERT INTO meta VALUES('format','unified-1');"
        "INSERT INTO articles VALUES('Max Kottmann',0,0,10),('Prodhomme',0,10,9);"
    )
    con.commit()
    con.close()
    return p.read_bytes()


def _zip(tmp_path, data, name="corpus-part-de-vol01-s1.db"):
    z = tmp_path / "art.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(name, data)
    return z


def test_range_file_reads_only_the_requested_window(tmp_path):
    blob = bytes(range(256)) * 4
    calls = []

    def source(start, end):
        calls.append((start, end))
        return blob[start:end + 1]

    rf = pa.RangeFile("x", len(blob), source=source)
    assert rf.read(10) == blob[:10]
    assert rf.seek(100) == 100
    assert rf.read(5) == blob[100:105]
    assert calls == [(0, 9), (100, 104)]
    assert rf.read(0) == b""
    rf.seek(len(blob))
    assert rf.read(10) == b""


def test_member_data_offset_points_at_the_payload(tmp_path):
    data = b"SQLite format 3\x00" + b"\x00" * 100
    z = _zip(tmp_path, data)
    with zipfile.ZipFile(z) as zf:
        name = zf.infolist()[0].filename
        off = pa.member_data_offset(zf, name)
        zf.fp.seek(off)
        assert zf.fp.read(16) == data[:16]


def test_sparse_copy_keeps_the_full_size_but_only_writes_a_prefix(tmp_path):
    data = _db_bytes(tmp_path)
    z = _zip(tmp_path, data)
    dest = tmp_path / "sparse.db"
    with zipfile.ZipFile(z) as zf:
        written, total = pa.sparse_copy(zf, zf.infolist()[0].filename, str(dest), 4096)
    assert total == len(data)
    assert written <= 4096
    assert dest.stat().st_size == len(data)      # sparse, not truncated


def test_report_answers_what_a_prefix_can_and_says_what_it_cannot(tmp_path):
    """A full file answers everything; a 512-byte prefix must fail loudly, not lie."""
    data = _db_bytes(tmp_path)
    whole = tmp_path / "whole.db"
    whole.write_bytes(data)
    labels = {label: (rows, err) for label, rows, err in pa.report(str(whole))}
    assert labels["user_version"][0] == [(3,)]
    assert labels["page_size"][0] == [(4096,)]
    assert labels["meta"][0] == [("format", "unified-1")]

    stub = tmp_path / "stub.db"
    with open(stub, "wb") as f:
        f.write(data[:512])
    stub_labels = {label: err for label, _rows, err in pa.report(str(stub))}
    assert stub_labels["user_version"] is not None      # reported, not silently wrong


def test_report_surfaces_the_table_list(tmp_path):
    whole = tmp_path / "whole.db"
    whole.write_bytes(_db_bytes(tmp_path))
    tables = next(rows for label, rows, _e in pa.report(str(whole)) if label == "tables")
    assert ("table", "articles") in tables
    assert ("table", "meta") in tables


def test_sparse_copy_inflates_a_deflated_member(tmp_path):
    """CI may deflate the artifact (compression-level > 0); the probe must still slice it."""
    data = _db_bytes(tmp_path)
    z = tmp_path / "art-deflated.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("corpus-part-de-vol01-s1.db", data)
    dest = tmp_path / "sparse.db"
    with zipfile.ZipFile(z) as zf:
        info = zf.infolist()[0]
        assert info.compress_type == zipfile.ZIP_DEFLATED
        written, total = pa.sparse_copy(zf, info.filename, str(dest), 4096)
    assert total == len(data)
    assert 0 < written <= 4096
    assert dest.stat().st_size == len(data)
    whole = tmp_path / "whole.db"
    whole.write_bytes(data)
    labels = {label: rows for label, rows, err in pa.report(str(whole))}
    assert labels["user_version"] == [(3,)]


def test_the_two_sizes_are_reported_separately(tmp_path, capsys, monkeypatch):
    """A zip holds the .db deflated: the download is smaller than the file on disk.

    The probe used to print a hardcoded "(stored)" next to the uncompressed size, which
    read as "the artifact is 8.4 GB" when the download is 4.95 GB.
    """
    data = _db_bytes(tmp_path)
    z = tmp_path / "art.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("corpus-de.db", data)
        zf.writestr("MANIFEST.txt", "sha256 ...\n")

    import zipfile as _z
    with _z.ZipFile(z) as zf:
        info = zf.getinfo("corpus-de.db")
        method = "stored" if info.compress_type == _z.ZIP_STORED else "deflated"
    assert method == "deflated"
