# Offline Wikipedia search for local models

Searches Wikipedia entirely offline and hands the text to local models (NPU llama-server
via pi) or any other client.

Two inputs are supported, and they are not equivalent:

| input | what it already contains | use |
|---|---|---|
| `.slob` (aard2) | MediaWiki-**rendered** HTML: templates expanded, tables resolved, math as MathML `data-tex` | **production corpus** |
| `pages-articles.xml.bz2` | raw **wikitext**: templates unexpanded, tables unresolved | spike only (`build/dump_reader.py` + `wikitext.py`) |

The slob path is the corpus builder because the hard work (template expansion, table
rendering, math typesetting) was already done by MediaWiki. Converting raw wikitext makes
*us* the MediaWiki parser, which is an open-ended job; that path is kept, tested and
deliberately not wired into the build. See `PLAN.md` for the decision and its evidence.

## Layout

```
slobindex/
  core.py             title + BM25 + vector ranking (RRF), article reads
  segments.py         solid markdown segments: SegmentWriter + the one read path
  schema.py           the corpus schema and SCHEMA_VERSION (PRAGMA user_version)
  hints.py            disambiguation / redirects / see_also / hatnote per hit
  langs.py            which languages are indexed
  serve.py            warm worker: one JSON request per line
  cli.py              slobindex search|get|hints|langs|serve
  viewer/             read-only HTTP browser over a corpus
  errors.py           domain exceptions (library code never raises SystemExit)
  build/
    build_corpus.py   one pass over .slob volumes -> one .db per volume
    merge_corpus.py   volumes -> one file per language, verified
    markup.py         rendered HTML -> markdown
    links.py          coordinates + wikilink extraction
    fetch_slobs.py    download volumes from the aarddict mirror
    fetch_pageviews.py popularity source (chunk ordering)
    dump_reader.py    [spike] wikitext dump -> (page_id, title, wikitext)
    wikitext.py       [spike] wikitext -> markdown via pandoc
```

## Data: one file per language, nothing stored twice

`index/<lang>.db` is the whole corpus. Every row of `articles` carries everything the
runtime needs; the markdown lives once, in solid segments.

| table | contents |
|---|---|
| `articles(key, slug, lang, vol, bin, item, seg, off, len, html_bytes, md_bytes, pop)` | one row per article; `seg/off/len` are **byte** offsets into a decompressed segment |
| `md_seg(seg, data)` | one zstd stream per segment (~1000 articles). This is where the text is |
| `refs(norm, key, vol, bin, item)` | every title and alias, casefolded for lookup |
| `docs(id, key, norm, vol, bin, item, lat, lon, slug)` | link-graph node per article |
| `edges(src, dst)` | wikilinks between docs (25.7 M on dewiki) |
| `aliases(norm, doc, key)` | redirects and surface forms → doc |
| `dict(name, lang, data)` | the zstd dictionary, in the same file as the data |
| `fts(key, vol, bin, item, text)` | **contentless** FTS5: terms only, no stored values |
| `meta(name, value)` | `lang:`, `complete:`, `format` per volume |

**Why solid segments:** per-article zstd cannot see redundancy *between* articles. Packing
~1000 into one stream recovers it — measured 1.462 GB → 0.457 GB (3.2×) on a real dewiki
shard. Reading one article decompresses its whole segment (~9 MB, ~4.3 ms) and slices the
byte range; zstd frames are not seekable at an arbitrary offset and no frame index is
built. `segments.read_article` / `read_by_key` are the single implementation, used by both
the lookup engine and the viewer.

**Why contentless FTS:** a plain-text column was 3.2× the size of the compressed markdown,
and FTS5 external-content tables would need the text readable. Contentless stores only
terms; snippets come from the decompressed segment.

`PRAGMA user_version` carries `SCHEMA_VERSION`. A file written by another version is
refused by the merger and the viewer rather than half-read.

## Usage

```bash
slobindex --lang de search "Bauhaus" -n 5
slobindex --lang de get "Bauhaus" --max-chars 4000
slobindex --lang de hints "Kalibrierung"
slobindex langs
slobindex serve                      # warm worker for a host
slobindex-viewer --db /tmp/corpus-de.db --port 8080
```

From python:

```python
from slobindex.core import search
from slobindex.hints import hints
search("Bauhaus", "de", 5)           # lang is the caller's decision, never guessed
hints("Kalibrierung", "de")          # {'disambiguation': True, 'see_also': [...]}
```

`--lang` selects one index. An unknown language is reported as such — never a quiet
fallback to another language. With no language, every index is searched and the ranker
decides.

## Build

CI does this; runners have the RAM and disk the build needs.

```bash
# one volume -> one part file
python3 -m slobindex.build.fetch_slobs --lang de --dump 20261101 --dest /tmp/slobs --volume 01
python3 -m slobindex.build.build_corpus /tmp/corpus-part-de-vol01.db /tmp/slobs/*.slob --lang de

# all parts -> one file per language, then verified
python3 -m slobindex.build.merge_corpus --parts /tmp/parts --out /tmp/out
```

`.github/workflows/build-corpus.yml` runs that as a matrix (language × volume × shard),
then `merge-corpus.yml` concatenates. On the device:

```bash
export GITHUB_TOKEN=...              # token with actions:read
slobindex fetch-artifacts --list
slobindex fetch-artifacts --latest  # downloads, reassembles, verifies sha256
```

## Verifying a build without downloading it

The merged dewiki corpus is ~35 GB and one part is ~1 GB, which is far more than a sanity
check needs. Two cheaper options, both measured:

**1. Probe a CI artifact over HTTP Range** (~17 MB, 20 requests, ~20 s). The artifact is a
ZIP with the `.db` stored uncompressed, so the probe reads the ZIP directory, then writes
a *sparse* file holding only a prefix of the database and lets SQLite answer what a prefix
can:

```bash
export GITHUB_TOKEN=...
slobindex-probe-artifact --run <run-id> --list          # artifact names and sizes
slobindex-probe-artifact --run <run-id> --prefix-mb 16  # smallest artifact by default
```

It reports `user_version`, page geometry, the table list, `meta` counts, the dictionary
and real article keys. Queries that must scan the whole file (`count(*)`, reading a
segment) are reported as unavailable rather than guessed.

**2. Build a tiny real corpus locally** — the slobs are already on the device, so this
needs no download at all:

```bash
slobindex-build-corpus --db /tmp/smoke/de.db --lang de --limit 400 --jobs 1 \
    /sdcard/wikipedia/dewiki20261101-vol-03.slob
```

500 real articles compressed into a few MB in well under a minute (plus one-off
dictionary training), and
every path works against it: solid segments, `core.search`, the viewer, `user_version`.
This is the right way to test behaviour; the artifact probe is for checking a *CI
artefact*'s shape.

## Client

The pi extension (outside this repo: `~/.pi/agent/extensions/wikipedia-offline/`)
exposes `wiki_search`, `wiki_read`, `wiki_map` and a web fallback (`web_search`,
`web_read`). It calls the engine's `serve` worker, so a query costs no interpreter start.

Where the two halves meet:

- **Engine decides facts:** which languages exist, which hits rank where, whether a page
  is a disambiguation stub, which surface forms redirect to a title.
- **Model decides language:** it passes `lang`; the engine never guesses.
- **Client carries behaviour:** `promptGuidelines` tell the model that a hit list is a
  shortlist to judge, to re-query when scores are flat, and to cite rather than paste.

Every title in tool output is printed as a finished `[Title](https://…)` link, so no tool
output has to be reassembled into something clickable.

## Development

```bash
uv sync --extra all
pytest                     # fast suite, no network and no multi-GB index
pytest -m slow             # the four tests that need a real .slob
ruff check .
```

`tests/conftest.py` points every path at throwaway fixtures, so no test touches the real
5 GB index. New behaviour gets a test at the leaf (a pure function or a fixture corpus),
not a 40-minute CI run.

## Licence

MIT — see `LICENSE`. Wikipedia's text is CC BY-SA 4.0 and must stay attributed.
