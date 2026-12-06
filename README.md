# slobindex

Offline Wikipedia, searchable, on a phone. One SQLite file per language holds the
articles as markdown, a full-text index, the link graph and coordinates; a warm worker
answers queries for a local model or any other client, with no network at runtime.

Measured on the German Wikipedia (dump 2026-11-01): **5,147,202 articles**, 8.44 GB on
disk, ~1,640 bytes per article, and a 1000-article segment decompresses in about 4 ms.
Queries read from disk — the page cache is 2 MB and RSS stays around 40 MB — so the file
is never loaded into memory.

It is a personal tool, not a product. The inputs are other people's work; see
[Prior art](#prior-art) below.

## How it works

The corpus is built from MediaWiki-**rendered** HTML: [aard2 `.slob`](https://github.com/itkach/slob)
volumes already have templates expanded, tables resolved and formulas typeset as MathML,
so the conversion is HTML → markdown, not wikitext → markdown. That choice is the whole
design: converting raw wikitext means reimplementing MediaWiki's parser, which is a
different and much larger project (there is a spike for it, `build/dump_reader.py` +
`build/wikitext.py`, and it is deliberately not the build path).

| step | what happens |
|---|---|
| `slobindex-build-corpus` | one `.slob` volume → markdown, packed into zstd "segments" of ~1000 articles |
| `slobindex-merge-corpus` | parts → one file per language: ordered, verified, vacuumed |
| `slobindex` | search (title + BM25 + optional vectors, RRF), article reads, hints |
| `slobindex-viewer` | read-only HTTP browser over a corpus |

**Why segments.** Compressing each article separately cannot see redundancy *between*
articles. Packing ~1000 into one stream recovered 3.2× on a real dewiki shard, and it is
the same idea as a ZIM cluster. Reading one article decompresses its segment and slices a
byte range; zstd frames are not seekable, so no attempt is made to hide that.

**Why contentless FTS5.** A plain-text column cost 3.2× the compressed markdown, so the
index stores terms only and snippets come from the decompressed segment. `detail=full` is
kept because term frequency comes from the positions — dropping them makes `bm25()` return
0 for every hit.

## Layout

```
slobindex/
  core.py            ranking (RRF: title, bm25, vectors), article reads
  segments.py        solid markdown segments: writer + the one read path
  schema.py          corpus schema, SCHEMA_VERSION (PRAGMA user_version)
  hints.py           disambiguation / redirects / see_also / hatnote per hit
  text.py            folding and HTML-to-text
  serve.py, cli.py   warm JSON worker, command line
  viewer/            read-only HTTP browser
  probe_artifact.py  inspect a CI artifact over HTTP Range, without downloading it
  build/             the builders (see the table above)
```

## Usage

```bash
slobindex --lang de search "Bauhaus" -n 5
slobindex --lang de get "Bauhaus" --max-chars 4000
slobindex --lang de hints "Kalibrierung"
slobindex langs
slobindex serve                       # warm worker: one JSON request per line
slobindex-viewer --db /tmp/corpus-de.db --port 8080
```

```python
from slobindex.core import search
from slobindex.hints import hints
search("Bauhaus", "de", 5)            # lang is the caller's decision, never guessed
```

## Building

CI does the real build: one job per volume to fetch, one per shard to convert, one to
merge, plus a smoke job that builds the 500 most-viewed articles and runs the tests against
them. A tiny real corpus locally, for testing without CI:

```bash
slobindex-build-corpus --db /tmp/smoke/de.db --lang de --jobs 1 --limit 500 \
    --popularity views-de.tsv /sdcard/wikipedia/dewiki20261101-vol-03.slob
slobindex-merge-corpus --parts /tmp/parts --out /tmp/out
```

`--jobs 1` matters: `--limit` is per worker, and one worker keeps the selection
deterministically the first N refs.

A merged corpus is several GB, so `slobindex-probe-artifact` reads a CI artifact by HTTP
Range and feeds SQLite a sparse file holding only a prefix: `PRAGMA user_version`, the page
geometry, the table list, `meta` and real article keys all answer from a few MB. Queries
that must scan the whole file are reported as unavailable rather than guessed.

## Testing

```bash
pytest                     # 222 fast tests: no network, no multi-GB index
pytest -m realcorpus       # needs $SLOBINDEX_SMOKE_DB
pytest -m slow             # the few tests that open a real 1.3 GB .slob
ruff check .
```

`tests/conftest.py` points every path at throwaway fixtures. Build tests pin `jobs=1` on
purpose: since Python 3.14 the Linux default start method is `forkserver`, which does not
inherit monkeypatched module state, and a test relying on the default hangs CI instead of
failing.

## What this does not do

- **No infoboxes or coordinates from the dump.** Coordinates come from the rendered HTML
  (`docs.lat/lon`); Wikidata enrichment is planned, not done.
- **No partial download.** Chunking was designed and dropped: the markdown is 1.57 GB of
  8.44 GB, and the index cannot be sliced usefully, so it saved little and cost a lot.
- **No compressed-on-disk querying.** Keeping the index queryable-compressed needs a
  native VFS *and* a worse ratio (measured 2.17× in 1 MB frames vs 5.05× whole-file).
- **Not a general MediaWiki converter.** Templates reach the output as raw `{{…}}`; four
  pandoc reader bugs we depend on are tracked below.

## Prior art

- [itkach/slob](https://github.com/itkach/slob) — the `.slob` format and [Aard 2](https://aarddict.org/),
  the reader this project's input comes from.
- [openzim/libzim](https://github.com/openzim/libzim) and [kiwix](https://kiwix.org/) —
  single-file offline Wikipedia with compressed clusters and a separate full-text index.
  Closest thing to this project, and mature where this is not.
- [Sauerkrieger/dewiki-sqlite-zstd-builder](https://github.com/Sauerkrieger/dewiki-sqlite-zstd-builder) —
  dewiki → one FTS5 SQLite with shared zstd frames for phones. Same shape, plain text
  instead of markdown.
- [phiresky/sqlite-zstd](https://github.com/phiresky/sqlite-zstd) and
  [mlin/sqlite_zstd_vfs](https://github.com/mlin/sqlite_zstd_vfs) — transparent row-level
  and page-level compression for SQLite. Measured and not adopted; see `PLAN.md`.
- [jgm/pandoc](https://pandoc.org/) — the wikitext conversion in the spike, and four
  MediaWiki-reader bugs reported from here: [#12189](https://github.com/jgm/pandoc/issues/12189),
  [#12191](https://github.com/jgm/pandoc/issues/12191),
  [#12193](https://github.com/jgm/pandoc/issues/12193),
  [#12194](https://github.com/jgm/pandoc/issues/12194).
- [earwig/mwparserfromhell](https://github.com/earwig/mwparserfromhell) — a real wikitext
  parser, considered for the template problem and not adopted.

## Licence

MIT — see `LICENSE`. Wikipedia's text is CC BY-SA 4.0 and must stay attributed.
