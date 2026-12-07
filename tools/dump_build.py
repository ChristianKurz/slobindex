#!/usr/bin/env python3
"""Convert a whole wiki dump through pandoc, or as much of it as fits in a time budget.

This is the spike, not the build path (the corpus comes from `.slob`). Its purpose is to answer
three questions that only a whole-dump run can:

  * how many articles pandoc cannot convert, at 6.5 M scale rather than on a slice;
  * what throughput one runner gets, and therefore what a full conversion would cost in CI hours;
  * how big the markdown is, before any compression.

The dump is streamed and decompressed on the fly, so memory stays flat and nothing is written to
disk except the markdown (and only when `--out` is given).

    python3 tools/dump_build.py --url file:///path/dewiki.xml.bz2 --time-limit 20
    python3 tools/dump_build.py --url https://dumps.wikimedia.org/dewiki/latest/...bz2 --jobs 4

Stops cleanly at the time limit and reports what it did; `--out` writes one markdown file per
shard so a partial run still leaves something to look at.
"""
import argparse
import bz2
import io
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from slobindex.build import dump_reader, wikitext  # noqa: E402


def open_stream(url, chunk=1 << 20):
    """A binary reader of *decompressed* XML from a URL or a local path."""
    if url.startswith(("http://", "https://")):
        r = urllib.request.urlopen(
            urllib.request.Request(url, headers={"User-Agent": "slobindex-ci/1.0"}), timeout=300)
        def gen():
            # Wikimedia dumps are *multi-stream* bz2: each block is its own stream, so a
            # finished decompressor must be replaced rather than fed more bytes. Treating them
            # as one stream ends the XML mid-document after a few MB — which is what the first
            # whole-dump attempt did (6,400 articles, then a parse error).
            dctx = bz2.BZ2Decompressor()
            while True:
                raw = r.read(chunk)
                if not raw:
                    break
                while raw:
                    out = dctx.decompress(raw)
                    more = dctx.unused_data if dctx.eof else b""
                    if dctx.eof:
                        dctx = bz2.BZ2Decompressor()
                    raw = more
                    if out:
                        yield out

        return io.BufferedReader(_Generator(gen()))
    return bz2.open(url, "rb")


class _Generator(io.RawIOBase):
    """Minimal raw stream over a generator of bytes, so BufferedReader can wrap it."""

    def __init__(self, gen):
        self._gen = gen
        self._buf = b""

    def readable(self):
        return True

    def readinto(self, b):
        while not self._buf:
            try:
                self._buf = next(self._gen)
            except StopIteration:
                return 0
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n


_SAMPLE = {"dir": None, "left": 0}


def one(job):
    """Convert a batch in a worker: [(id, title, wikitext)] -> (n, failures, md_bytes, samples)."""
    total = failed = md_bytes = 0
    samples = []
    for _pid, title, text in job:
        md, err = wikitext.convert(text)
        total += 1
        if err:
            failed += 1
            if len(samples) < 5:
                samples.append((title, err.splitlines()[0][:80]))
        else:
            md_bytes += len(md.encode())
            if _SAMPLE["dir"] and _SAMPLE["left"] > 0:
                _SAMPLE["left"] -= 1
                safe = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in title)[:80]
                with open(os.path.join(_SAMPLE["dir"], safe + ".md"), "w") as f:
                    f.write(md)
    return total, failed, md_bytes, samples


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dump-build", description=__doc__.splitlines()[0])
    ap.add_argument("--url", required=True, help="bz2 dump: http(s) URL or a local path")
    ap.add_argument("--jobs", type=int, default=0, help="worker processes (0 = cpu count)")
    ap.add_argument("--batch", type=int, default=200, help="articles per work unit")
    ap.add_argument("--time-limit", type=float, default=0, metavar="MINUTES",
                    help="stop after this many minutes and report (0 = no limit)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N articles (0 = all)")
    ap.add_argument("--sample-out", default=None,
                    help="write the first --sample-count converted articles here, for inspection")
    ap.add_argument("--json", default=None, help="write the summary here")
    ap.add_argument("--sample-count", type=int, default=200)
    a = ap.parse_args(argv)

    import multiprocessing as mp

    jobs = a.jobs or (os.cpu_count() or 2)
    global _SAMPLE
    if a.sample_out:
        os.makedirs(a.sample_out, exist_ok=True)
        _SAMPLE = {"dir": a.sample_out, "left": a.sample_count}
    deadline = time.time() + a.time_limit * 60 if a.time_limit else None
    t0 = time.time()
    total = failed = md_bytes = 0
    samples = []
    stream = open_stream(a.url)
    pool = mp.Pool(jobs) if jobs > 1 else None

    def report(final=False):
        elapsed = time.time() - t0
        rate = total / elapsed if elapsed else 0
        print("%s: %d articles, %d failed (%.2f%%), %.1f MB markdown, %.1f articles/s%s"
              % ("done" if final else "progress", total, failed,
                 100.0 * failed / total if total else 0, md_bytes / 1e6, rate,
                 (", %.0f min elapsed" % (elapsed / 60)) if final else ""), flush=True)
        for title, err in samples[:3]:
            print("   %-40r %s" % (title[:40], err), flush=True)
        if final:
            summary = {"articles": total, "failed": failed, "md_bytes": md_bytes,
                       "seconds": round(elapsed, 1), "jobs": jobs,
                       "articles_per_s": round(rate, 1),
                       "projected_hours_for_6_5M": round(6_500_000 / rate / 3600, 1) if rate else None}
            print(json.dumps(summary, indent=1))
            if a.json:
                with open(a.json, "w") as f:
                    json.dump(summary, f, indent=1)

    try:
        batch = []
        pending = []
        last = time.time()
        import xml.etree.ElementTree as ET

        pages = dump_reader.iter_pages(stream)
        while True:
            try:
                pid, title, text = next(pages)
            except StopIteration:
                break
            except ET.ParseError as e:
                print("stream ended mid-document: %s" % e, flush=True)
                break
            batch.append((pid, title, text))
            if len(batch) < a.batch:
                continue
            if pool:
                pending.append(pool.apply_async(one, (batch,)))
            else:
                n, f, mb, s = one(batch)
                total += n
                failed += f
                md_bytes += mb
                samples += s
            batch = []
            if pool and len(pending) >= jobs * 2:
                for res in pending:
                    n, f, mb, s = res.get()
                    total += n
                    failed += f
                    md_bytes += mb
                    samples += s
                pending = []
            if time.time() - last > 60:
                report()
                last = time.time()
            if (deadline and time.time() > deadline) or (a.limit and total >= a.limit):
                break
        if batch:
            n, f, mb, s = one(batch)
            total += n
            failed += f
            md_bytes += mb
            samples += s
        for res in pending:
            n, f, mb, s = res.get()
            total += n
            failed += f
            md_bytes += mb
            samples += s
    finally:
        if pool:
            pool.close()
            pool.join()
        report(final=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
