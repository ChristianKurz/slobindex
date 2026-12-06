# slobindex

Offline Wikipedia, searchable, on a phone. One SQLite file per language holds the
articles as markdown, a full-text index, the link graph and coordinates; a warm worker
serves queries to a local model (or anything else) with no network at runtime.

Built for and measured on Android: a German corpus of **5,147,202** articles is **8.44 GB
on disk**, ships as a **4.95 GB** download, and a segment of 1000 articles decompresses in
~4 ms. The markdown itself is only 1.57 GB of that; the rest is the full-text index, the
link graph (32.1 M edges) and the title tables that make a lookup one indexed query.

Two sizes, and both are real:

| | | |
|---|---|---|
| **4.95 GB** | the artifact you download — the ZIP, with the database deflated 1.70x | one `gh run download`, or Git LFS |
| **8.44 GB** | the file after unzipping, `page_count × page_size` — what sits on disk | what the reader opens |

## Two inputs, one of them production

| input | what it already contains | role |
|---|---|---|
| `.slob` (aard2, from the RWTH mirror) | MediaWiki-**rendered** HTML: templates expanded, tables resolved, math as MathML `data-tex` | **production corpus** |
| `pages-articles.xml.bz2` | raw **wikitext**: templates unexpanded, tables unresolved | tested spike only |

The slob path builds the corpus because the hard part — template expansion, table
rendering, math typesetting — has already been done by MediaWiki. Converting raw wikitext
makes *us* the MediaWiki parser, which is open-ended: that work exists, is measured and is
tested (`build/dump_reader.py`, `build/wikitext.py`), but it is deliberately not the build
path. `PLAN.md` records the evidence for both halves of that decision.

## Layout

```
slobindex/
  core.py             title + BM25 + vector ranking (RRF), article reads
  segments.py         solid markdown segments: writer + the one read path
  schema.py           corpus schema and SCHEMA_VERSION (PRAGMA user_version)
  hints.py            disambiguation / redirects / see_also / hatnote per hit
  text.py             folding and HTML-to-text, shared by everything
  serve.py, cli.py    warm JSON worker, command line
  viewer/             read-only HTTP browser over a corpus
  errors.py           domain exceptions; library code never raises SystemExit
  probe_artifact.py   inspect a CI artifact over HTTP Range, without downloading it
  fetch_artifacts.py  pull and verify build artifacts onto the device
  build/
    build_corpus.py   one pass over .slob volumes -> one part per shard
    merge_corpus.py   parts -> one file per language, verified, vacuumed
    markup.py         rendered HTML -> markdown
    links.py          coordinates + wikilink extraction
    fetch_slobs.py    download volumes from the mirror
    fetch_pageviews.py  popularity (chunk ordering)
    dump_reader.py    [spike] wikitext dump -> (page_id, title, wikitext)
    wikitext.py       [spike] wikitext -> markdown via pandoc
```

## Data: one file per language

`index/<lang>.db` is the whole corpus. `articles` carries everything the runtime needs;
the markdown lives once, in solid segments.

| table | contents |
|---|---|
| `articles(key, slug, lang, vol, bin, item, seg, off, len, html_bytes, md_bytes, pop)` | one row per article; `seg/off/len` are **byte** offsets into a decompressed segment |
| `md_seg(seg, data)` | one zstd stream per ~1000 articles. This is where the text is |
| `refs(norm, key, vol, bin, item)` | every title and alias, casefolded for lookup |
| `docs(id, key, norm, vol, bin, item, lat, lon, slug)` | one a link-graph node per article |
| `edges(src, dst)` | wikilinks between docs (25.7 M on dewiki) |
| `aliases(norm, doc, key)` | redirects and surface forms → doc |
| `dict(name, lang, data)` | the zstd dictionary, in the same file as the data |
| `fts(key, vol, bin, item, text)` | **contentless** FTS5: terms only, no stored values |
| `meta(name, value)` | `lang:`, `complete:`, `shard:`, `format` |

**Why solid segments.** Per-article zstd cannot see redundancy *between* articles. Packing
~1000 into one stream recovers it: measured 1.462 GB → 0.457 GB (3.2×) on a real dewiki
shard. Reading one article decompresses its whole segment (~9 MB, ~4.3 ms) and slices the
byte range; zstd frames are not seekable at an arbitrary offset and no frame index is
built. `segments.read_article` / `read_by_key` are the single implementation, shared by the
lookup engine and the viewer.

Compressor settings were measured rather than chosen: level 19 gives 4.1–4.3× on real
markdown, long-distance matching adds nothing at these segment sizes, and level 19 already
declares an 8 MB window — so the reader's accepted window is bounded at 128 MB instead of
the 2 GB it used to allow.

**Why contentless FTS.** A plain-text column cost 3.2× the compressed markdown. FTS5
external-content tables need the text readable; contentless stores terms only, and snippets
come from the decompressed segment.

`PRAGMA user_version` carries `SCHEMA_VERSION`. The merger and the viewer refuse a file
written by another version rather than half-read it.

## Usage

```bash
slobindex --lang de search "Bauhaus" -n 5
slobindex --lang de get "Bauhaus" --max-chars 4000
slobindex --lang de hints "Kalibrierung"
slobindex langs
slobindex serve                       # warm worker: JSON per line on stdin/stdout
slobindex-viewer --db /tmp/corpus-de.db --port 8080
```

```python
from slobindex.core import search
from slobindex.hints import hints
search("Bauhaus", "de", 5)            # lang is the caller's decision, never guessed
hints("Kalibrierung", "de")           # {'disambiguation': True, 'see_also': [...]}
```

`--lang` selects one index. An unknown language is reported as such — never a quiet
fallback to another one. With no language, every index is searched and the ranker decides.

## Build

CI does the real build. Two matrices, one file per language:

```
plan  ──> fetch (one job per volume: 9.7 GB from the mirror, once)
      ──> volume (one job per shard: builds corpus-part-<lang>-vol<NN>-s<M>.db)
      ──> merge (concatenate, order by popularity, VACUUM)  ──> corpus-<lang>.db
      └─> smoke (500 most-viewed articles, tested, uploaded for inspection)
```

Each shard used to re-download its whole volume (44.5 GB per build); fetching once and
passing the volume as an artifact cut that to 9.7 GB and took the mirror out of the hot
path. The merge VACUUMs, because dropping the staged FTS text otherwise leaves the dead
pages in the file — 10 of 17.35 GB on the first dewiki build.

A tiny real corpus, for testing without any CI:

```bash
slobindex-build-corpus --db /tmp/smoke/de.db --lang de --jobs 1 --limit 500 \
    --popularity views-de.tsv /sdcard/wikipedia/dewiki20261101-vol-03.slob
```

`--jobs 1` matters: `--limit` is per worker, and only a single worker keeps the selection
deterministically the first N refs (the most-viewed ones, with `--popularity`).

The CI stages above are also plain commands, which is how they are tested in milliseconds:

```bash
slobindex-build-corpus --db /tmp/parts/corpus-part-de-vol03-s1.db --lang de \
    --jobs 4 --shard 1/2 /tmp/slobs/*.slob
slobindex-merge-corpus --parts /tmp/parts --out /tmp/out     # verifies, orders, VACUUMs
```

## Verifying a build without downloading it

A merged corpus is several GB. `slobindex-probe-artifact` reads a CI artifact by HTTP
Range and feeds SQLite a *sparse* file holding only a prefix, so `PRAGMA user_version`,
the page geometry, the table list, `meta`, the dictionary and real article keys all answer
from a few MB:

```bash
export GITHUB_TOKEN=...
slobindex-probe-artifact --run <run-id> --list
slobindex-probe-artifact --run <run-id> --prefix-mb 16
```

Queries that must scan the whole file are reported as unavailable rather than guessed.

## Testing

```bash
pytest                     # 209 fast tests: no network, no multi-GB index
pytest -m realcorpus       # needs $SLOBINDEX_SMOKE_DB (CI builds one per run)
pytest -m slow             # the few tests that open a real 1.3 GB .slob
ruff check .
```

`tests/conftest.py` points every path at throwaway fixtures. New behaviour gets a test at
the leaf — a pure function or a fixture corpus — not a 40-minute CI run. The build tests pin
`jobs=1` on purpose: since Python 3.14 the Linux default start method is `forkserver`, which
does not inherit monkeypatched module state, and a test that relies on the default hangs CI
instead of failing.

`pandoc-nightly` runs the converter against the newest pandoc nightly every Monday: it
reports where four upstream MediaWiki-reader bugs stand, and converts a real 646-article
dump slice to catch regressions before they reach a release.

## Known upstream issues

Four MediaWiki-reader bugs in pandoc cost whole articles. Two are fixed on `main` and not
yet released; two are open. `clean()`/`repair()` work around all four, and the slice
measures the result: **2 articles lost on pandoc 3.14, 0 on the 2026-12-06 nightly.**

| issue | symptom |
|---|---|
| [#12189](https://github.com/jgm/pandoc/issues/12189) | comment after a `{\|` opener aborts the document — fixed upstream, unreleased |
| [#12191](https://github.com/jgm/pandoc/issues/12191) | `=` inside a table cell parsed as an attribute — fixed upstream, unreleased |
| [#12193](https://github.com/jgm/pandoc/issues/12193) | a template on its own line inside a table aborts the document |
| [#12194](https://github.com/jgm/pandoc/issues/12194) | a blank line after a table caption aborts the document |

## Licence

MIT — see `LICENSE`. Wikipedia's text is CC BY-SA 4.0 and must stay attributed.
