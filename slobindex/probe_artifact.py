"""Inspect a CI corpus artifact without downloading it.

A merged dewiki corpus is several GB and a single part is ~1 GB. Both are far more than a
sanity check needs, so this reads the artifact's ZIP by HTTP Range requests (inflating
just enough when CI deflated it) and feeds SQLite a *sparse* file holding only a prefix
of the real database.

What that buys, measured on `corpus-part-de-vol03-s1` (1025 MB) with a 16 MB prefix:
20 range requests, 22 s, and `PRAGMA user_version`, the page geometry, the full table
list, `meta` row counts and real article keys all answer correctly. Queries that must
scan the whole file (`count(*)`, reading a segment) honestly fail — a prefix is not the
file, and this reports that rather than guessing.

    python3 -m slobindex.probe_artifact --run 47560237981 --prefix-mb 16
    python3 -m slobindex.probe_artifact --run 47560237981 --name corpus-de --list
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib

API = "https://api.github.com"
UA = "slobindex-probe/1.0"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return the 3xx instead of following it.

    The artifact URL redirects to Azure blob storage, which rejects the request if the
    GitHub Authorization header is forwarded to it.
    """

    def redirect_request(self, *_a, **_k):
        return None


def _token():
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        return tok
    raise SystemExit("no token: set $GITHUB_TOKEN")


def _get(url, tok=None, extra=None, follow=True):
    headers = {"User-Agent": UA}
    if tok:
        headers["Authorization"] = "Bearer " + tok
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, headers=headers)
    if follow:
        return urllib.request.urlopen(req, timeout=120)
    # do not forward the GitHub token to blob storage on redirect
    opener = urllib.request.build_opener(_NoRedirect)
    return opener.open(req, timeout=120)


def artifacts(run, repo, tok):
    """[(name, size, api_url)] for one workflow run."""
    url = "%s/repos/%s/actions/runs/%d/artifacts?per_page=100" % (API, repo, run)
    data = json.load(_get(url, tok, {"Accept": "application/vnd.github+json"}))
    return [(a["name"], a["size_in_bytes"], a["archive_download_url"]) for a in data["artifacts"]]


def blob_url(api_url, tok):
    """Resolve an artifact's API url to the (unauthenticated) blob url."""
    try:
        _get(api_url, tok, follow=False).close()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return e.headers["location"]
        raise
    return api_url


class RangeFile(io.RawIOBase):
    """Minimal seekable file over HTTP Range requests."""

    def __init__(self, url, size, source=None):
        self.url = url
        self.size = size
        self.pos = 0
        self.calls = 0
        self.fetched = 0
        self._source = source          # tests: a callable (start, end) -> bytes

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        if whence == 0:
            self.pos = off
        elif whence == 1:
            self.pos += off
        else:
            self.pos = self.size + off
        return self.pos

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        if n <= 0 or self.pos >= self.size:
            return b""
        start = self.pos
        end = min(start + n, self.size) - 1
        if self._source is not None:
            data = self._source(start, end)
        else:
            resp = _get(self.url, extra={"Range": "bytes=%d-%d" % (start, end)})
            data = resp.read()
            resp.close()
        self.pos += len(data)
        self.calls += 1
        self.fetched += len(data)
        return data


def member_data_offset(archive, name):
    """Byte offset of a ZIP member's data inside the archive."""
    info = archive.getinfo(name)
    fp = archive.fp
    here = fp.tell()
    fp.seek(info.header_offset)
    header = fp.read(30)
    fp.seek(here)
    if len(header) < 30 or header[:4] != b"PK\x03\x04":
        raise ValueError("bad local file header for %s" % name)
    name_len = int.from_bytes(header[26:28], "little")
    extra_len = int.from_bytes(header[28:30], "little")
    return info.header_offset + 30 + name_len + extra_len


def sparse_copy(archive, name, dest, prefix_bytes):
    """Write the first `prefix_bytes` of a member into a sparse `dest` file.

    Handles both ZIP layouts: stored (copy) and deflated (inflate the stream just far
    enough). Whether an artifact is compressed is a CI setting, and the project has used
    both, so the probe must not care.
    """
    info = archive.getinfo(name)
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError("%s: unsupported compression %d" % (name, info.compress_type))
    with open(dest, "wb") as f:
        f.truncate(info.file_size)          # sparse: the rest reads as zeros
    archive.fp.seek(member_data_offset(archive, name))
    want = min(prefix_bytes, info.file_size)
    written = 0
    with open(dest, "r+b") as f:
        if info.compress_type == zipfile.ZIP_STORED:
            while written < want:
                chunk = archive.fp.read(min(1 << 20, want - written))
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
        else:
            inflater = zlib.decompressobj(-15)
            left = info.compress_size
            buf = b""
            while len(buf) < want and left > 0:
                chunk = archive.fp.read(min(1 << 20, left))
                if not chunk:
                    break
                left -= len(chunk)
                buf += inflater.decompress(chunk)
            written = min(len(buf), want)
            f.write(buf[:written])
    return written, info.file_size



def data_budget_mb() -> int:
    """How many megabytes one transfer may pull, from SLOBINDEX_BUDGET_MB (default 100).

    Deliberately dumb: whether the connection is metered is a property of the machine, not of
    this tool, so the caller states the budget. On a phone that number is set per connection;
    a CI runner leaves it alone.
    """
    try:
        return int(os.environ.get("SLOBINDEX_BUDGET_MB", "100"))
    except ValueError:
        return 100


CHECKS = (
    ("user_version", "PRAGMA user_version"),
    ("page_size", "PRAGMA page_size"),
    ("page_count", "PRAGMA page_count"),
    # both live in the 100-byte header, so a prefix answers them: the difference between
    # page_count and the file size is dead space (dropped tables, never reclaimed)
    ("freelist", "PRAGMA freelist_count"),
    ("tables", "SELECT type,name FROM sqlite_master WHERE type IN ('table','index') ORDER BY name"),
    ("meta", "SELECT name, substr(value,1,40) FROM meta LIMIT 10"),
    ("dict", "SELECT name, lang, length(data) FROM dict"),
    ("first keys", "SELECT key FROM articles ORDER BY rowid LIMIT 5"),
)


def report(db_path):
    """Run the checks a prefix can answer; say so when one cannot."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    out = []
    try:
        for label, sql in CHECKS:
            try:
                out.append((label, con.execute(sql).fetchall(), None))
            except sqlite3.Error as e:
                out.append((label, None, str(e)))
    finally:
        con.close()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex-probe-artifact")
    ap.add_argument("--repo", default="ChristianKurz/slobindex")
    ap.add_argument("--run", type=int, required=True)
    ap.add_argument("--name", default=None, help="artifact name (default: the smallest)")
    ap.add_argument("--prefix-mb", type=int, default=16)
    ap.add_argument("--allow-large", action="store_true",
                    help="skip the data-budget guard entirely")
    ap.add_argument("--list", action="store_true", help="only list artifacts and sizes")
    ap.add_argument("--keep", action="store_true", help="keep the sparse file")
    a = ap.parse_args(argv)

    tok = _token()
    arts = artifacts(a.run, a.repo, tok)
    if not arts:
        sys.exit("run %d has no artifacts" % a.run)
    if a.list:
        for name, size, _url in sorted(arts, key=lambda x: x[1]):
            print("%-40s %9.1f MB" % (name, size / 1e6))
        return 0

    # The phone's data is metered. Range requests keep this cheap, but a large --prefix-mb
    # downloads that many megabytes of the artifact, so the default is guarded.
    limit = data_budget_mb()
    if a.prefix_mb > limit and not a.allow_large:
        sys.exit("--prefix-mb %d exceeds the %d MB budget (SLOBINDEX_BUDGET_MB); use "
                 "--allow-large if that is really wanted" % (a.prefix_mb, limit))
    name = a.name or min(arts, key=lambda x: x[1])[0]
    match = [x for x in arts if x[0] == name]
    if not match:
        sys.exit("no artifact named %r" % name)
    _n, size, api_url = match[0]
    url = blob_url(api_url, tok)
    head = urllib.request.urlopen(
        urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA}), timeout=60)
    blob_size = int(head.headers["content-length"])
    rf = RangeFile(url, blob_size)
    zf = zipfile.ZipFile(rf)
    # an artifact can carry several members (corpus-de also ships MANIFEST.txt); probe
    # the database, not whatever happens to be first in the archive
    members = zf.infolist()
    dbs = [m for m in members if m.filename.endswith(".db")]
    member = max(dbs or members, key=lambda m: m.file_size).filename
    dest = os.path.join(tempfile.gettempdir(), "probe-" + os.path.basename(member))
    written, total = sparse_copy(zf, member, dest, a.prefix_mb << 20)

    info = zf.getinfo(member)
    method = "stored" if info.compress_type == zipfile.ZIP_STORED else "deflated"
    print("artifact %s: %.1f MB zip, %d member(s)" % (name, size / 1e6, len(members)))
    # The two numbers people confuse: the download is the zip, the file on disk is the
    # uncompressed member. CI deflates it, so quoting one without the other is misleading.
    print("member   %s: %.1f MB on disk (%s, %.2fx) -> %.1f MB download"
          % (member, total / 1e6, method,
             info.file_size / info.compress_size if info.compress_size else 0,
             info.compress_size / 1e6))
    print("prefix   %.1f MB fetched in %d range requests" % (written / 1e6, rf.calls))
    print()
    for label, rows, err in report(dest):
        if err:
            print("  n/a   %-12s (%s)" % (label, err))
        else:
            print("  ok    %-12s %s" % (label, str(rows)[:100]))
    if a.keep:
        print("\nsparse file kept at %s" % dest)
    else:
        try:
            os.unlink(dest)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
