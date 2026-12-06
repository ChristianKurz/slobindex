# Plan

What is done, what is next, and the measurements that decided the design. Numbers here
were measured unless marked *(estimate)*; "we" is the author, and several of these are
corrections of earlier claims of mine that turned out to be wrong.

## Where it stands

German Wikipedia, dump 2026-11-01: **5,147,202 articles**, 8.44 GB on disk, ~1,640 bytes
per article, 4.95 GB as the current artifact. 222 tests, ruff clean, one branch (`main`).

| part | per article | total | share |
|---|---|---|---|
| `md_seg` — solid zstd segments | 304 B | 1.57 GB | 19 % |
| FTS5 index of the first 1500 chars | ~1,073 B | ~5.5 GB | 65 % |
| everything else (docs, refs, articles, edges, indexes) | ~262 B | ~1.35 GB | 16 % |

**Not yet shipped.** The last full build's markdown may be corrupt: every part numbered its
solid segments from 0 and the merge copied them unshifted, so a second part's segments were
dropped and its articles decoded another part's bytes. Reproduced on two real shards (120
articles, one segment, wrong bodies). Fixed, with two invariants that fail loudly; a build
is running to confirm and to tell us whether earlier artifacts were affected.

## Next

1. **Confirm the merge fix at full scale** (build in flight) — green merge, ~5 GB artifact,
   segment count and byte-range tiling invariants passing.
2. **Split index from text** (1–2 days). `merge` writes `corpus-<lang>-index.db`
   (refs, docs, edges, fts, meta, dict) and `corpus-<lang>-text.db` (articles pointer +
   md_seg). A monthly text refresh then costs 1.57 GB instead of 4.95 GB and rebuilds
   nothing. Needs one schema change: the FTS must be keyed by `docs.id`, not
   `articles.rowid` — the rowid is a storage position, so rebuilding the text would
   silently break search, which is exactly the coupling that already bit the viewer.
   Prototyped: an index built from one layout drove correct reads into a text file
   re-segmented in a different order at different offsets. Both files record their dump
   date, so a mixed-vintage pair is reported rather than silently used.
3. **Ship the two files as artifacts** — text as-is (already zstd inside), index compressed
   once. Download ~3.1 GB; the reader decompresses the index once (~7 s of CPU, 989 MB/s)
   and queries with stock SQLite.
4. **English** (~1 day of CI work) — 7 volumes / 27.1 GB of slobs, 7.3 M articles
   → ~11.8 M corpus entries *(estimate)*, ~20 GB on disk, ~49 shards instead of 12.

## Decisions, with the measurement that decided each

**Input is `.slob`, not the wikitext dump.** A `.slob` already holds MediaWiki-rendered
HTML; the dump is raw wikitext, and converting it means reimplementing MediaWiki's parser.
The spike exists (`build/dump_reader.py`, `build/wikitext.py`) and is not the build path.
Its real value was four upstream pandoc bug reports.

**Solid segments, ~1000 articles.** Per-article compression cannot see cross-article
redundancy; packing recovered 3.2× (1.462 GB → 0.457 GB on a real shard). Same idea as a
ZIM cluster.

**Level 19, no long-distance matching.** LDM gained 0 % at 120-article segments and 1.7 %
at 30 MB for +13–15 % CPU. Level 19 already declares an 8 MB window, so pinning the window
changes nothing; what needed fixing was the *reader*, which accepted a 2 GB window and now
takes 128 MB.

**Contentless FTS5, `detail=full`.** A plain-text column cost 3.2× the compressed markdown.
`detail=column` saves 35 % and `detail=none` 58 %, but term frequency comes from the stored
positions, so both make `bm25()` return 0 for every hit. `MATCH` still finds the same
documents; they just stop being rankable.

**Indexing 1500 characters.** FTS size tracks the indexed characters almost linearly
(1500 → 1,073 B/article, 800 → 573 B, 400 → 315 B). 800 would remove 31 % of the file
(6 GB on en). Kept at 1500 pending a recall measurement — the original 1500 was a guess,
not a measurement.

**No chunks.** The markdown is the small half (1.57 GB of 8.44 GB) and already compressed,
so re-downloading it beats the chunk machinery; the index is 81 % and cannot be sliced
usefully, so partial download would save at most 19 %.

**No compressed-on-disk querying.** Keeping a file queryable costs compression, because the
frame you must decompress to reach a page caps the match distance: 4 KB frames 1.73×,
1 MB 2.17×, 4 MB 3.21×, whole file 5.05×. It would also need a native VFS per ABI. Decompress
once instead — 989 MB/s, ~30 s for the index.

**Pageviews, but no popularity order.** The merge used to rewrite `articles` in `pop DESC`
order. Its two justifications are gone: partial downloads were dropped, and the FTS is keyed
by `docs.id` rather than `articles.rowid`, so no ordering is needed for search correctness.
Nothing reads `pop` at query time and an article costs the same to read at any offset, so the
reorder bought nothing and left dead pages to reclaim. Measured cost was ~1 min of a 38.5-min
merge (10 µs/article), so this was never a speed fix — it removes a rowid rewrite that has
already caused one bug, and it lets `pop` be honest: it is a *build-time input* that lays out
shards and picks the smoke corpus, and it is not shipped.

**Parts carry no staged text.** Parts used to ship the first 1500 characters of every
article as plain text so the merge could index it: 35 % of every part, and 10 GB of dead
pages that then needed a VACUUM. The merge builds the index from `md_seg` instead, one
decompression per segment.

**Parsing the HTML once.** `markdownify(html)` re-parsed a soup we had already built;
`convert_soup()` made conversion 31.5 → 17.7 ms/article and shards 1.7× faster, byte for
byte identical output.

**Pageviews come from one pass with parallel decompression.** The monthly file is a single
bz2 stream (one `BZh` header in 8 MB), so mid-stream init is impossible and binary search is
out; `pbzip2` on ~1 MB blocks decompresses it in parallel instead. The 13-minute stage is
**download**-bound (~5.4 MB/s from dumps.wikimedia.org, 3.86 GB), not decompression-bound —
an earlier version of this note said the opposite from a figure measured on a phone. Row parsing was also O(n²) — `buf.split(b"\n", 1)` per line copied
the remaining buffer 339 s for 11 MB of rows, against 0.14 s when the chunk is split once.

## Corrected claims

Recorded because they were stated confidently and were wrong:

- "pandoc drops formulas". It does not; the AST carries `\color`/`\tfrac` verbatim. The real
  differences are whitespace normalisation and templates reaching the output as raw spans.
- "1,135,600 articles". That summed `meta.complete:<vol>`, which every shard overwrote with
  its own count. The corpus is 5,147,202.
- "the merge is verified". It was not: nothing checked that segments survived, and they
  did not.
- "popularity ordering gives query locality". Nothing reads `pop` at query time.

## Later

- **Wikidata enrichment.** One generic infobox from a fixed property allowlist (~P31, P625,
  P1082, P2046, P571/P576, P17, P131, P1376, P6, P19/P20, P106, P18, P856), labelled per
  language from Wikidata itself. Lossy by design: no per-wiki styling, no infobox images.
  Start from `latest-truthy` (43.8 GB, not 197.8 GB), keep only QIDs a corpus actually has,
  drop everything outside the allowlist while streaming.
- **Dated versions.** Without chunks a version is a pair of dated files, which is much
  simpler than the immutable-chunk design this plan used to carry.
- **Semantic search in CI**, and a content-hash cache for the vectors.

## Images (next piece of work)

Goal: a reader should see the visuals without a network, and a slightly blurry picture
is enough on a phone. Existing groundwork in `fetch_images.py`: a separate `images.db`
(`url_key, url, mime, width, height, bytes`), a thumbnail ladder (Wikimedia only serves
40/60/120/250/330/500/960 px and answers HTTP 400 otherwise), `shrink_url()` to ask for a
smaller rendition, and a viewer that rewrites `<img src>` to the local store when the key is
present.

### There *is* a per-image popularity file

[Wikimedia mediacounts](https://dumps.wikimedia.org/other/mediacounts/), daily, one
`.tsv.bz2` per day, **2.39 GB compressed** for 2026-12-05. Rows are
`<url-path> <bytes> <requests> ...` where the path is on `upload.wikimedia.org` — global, so
an image used by de, en and es is one row. One recent day is enough: image popularity is
stable over months, unlike article traffic.

Our own keys are already global too: `key_of()` strips the host and the `/wikipedia/` prefix,
so the same Commons picture referenced from de and en is **one row**. The two key shapes
differ by a `/thumb/` segment and a trailing size suffix, so the join needs a normalisation,
not a redesign.

### What an 8 GB store actually buys (measured)

Sampled 79 real 330 px renditions from a corpus, then applied a policy — JPEG → q30
progressive, PNG (diagrams, maps) → palette-64 — and measured:

| | mean | median |
|---|---|---|
| 330 px as Wikimedia serves it | 37 KB | 20 KB |
| after the policy | **9 KB** | 6 KB |

Format mix matters: 38 JPEG (photographs, 10 KB after q30), 40 PNG (diagrams, 6 KB after
palette), 1 GIF. PNG must not become JPEG — text and edges blur.

**Wikimedia thumbnails are baseline, not progressive** (0 of 30 sampled JPEGs carried the
flag). Recompression is cheap anyway, and for a different reason: they are encoded at high
quality for their pixel count, so q30 at 330 px costs little visually. Ours can be written
progressive (`progressive=True`) — same bytes, renders top-down while loading.

Two facts fix the coverage arithmetic:

- **75 % of articles reference at least one image** (482 of 646 in a real dewiki slice,
  8.1 image references per article on average);
- **the 986,000 most-read titles carry 94.0 % of all pageviews** (of 6.26 M titles,
  587 M views).

| budget | per image | images | of all articles | of image-bearing | read demand covered |
|---|---|---|---|---|---|
| 8 GB, 330 px as fetched | 37 KB | 225 k | 4.4 % | 5.8 % | ~80 % |
| **8 GB, after the policy** | **9 KB** | **986 k** | **19 %** | **26 %** | **94 %** |

So: **~19 % of articles get their lead image — and that is 94 % of what people actually
read.** Without the recompression step the same 8 GB covers 4.4 %, which is the argument for
doing it.

### Design

1. **Select by byte budget, not by file count.** Image sizes differ by orders of magnitude,
   so "top 30 % of files" could be 5 % or 80 % of the bytes. Rank by popularity and take
   until a budget is reached (8 GB would be comparable to the whole text).
2. **Weight by where the image sits.** The lead image of an article is worth far more than
   the twelfth; position in the markdown is a free relevance signal. Score ≈ article
   popularity × image popularity × position decay, so the lead image of every article comes
   first and body images only for popular articles.
3. **One rendition per image, in a size column.** `images(url_key, width, mime, bytes)` with
   `(url_key, width)` as the key: ship 250 px, and fetch 960 px on demand when the reader
   clicks a picture that is too coarse to interpret.
4. **Read-only shipped store, separate writable cache.** `images.db` ships and is verified by
   sha256; a second `images-cache.db` takes runtime fetches so the shipped file stays
   immutable and the cache can be evicted, capped and deleted. The viewer is otherwise
   read-only by construction and this keeps that property for the shipped file.
5. **Shared across languages.** Keys are wiki-agnostic, so one store serves de, en and es.

### Prior art

- **[Kiwix](https://get.kiwix.org/en/faq-items/what-do-mini-nopic-and-maxi-mean-in-the-wikipedia-zim-files/)**
  ships three flavours: `nopic` (**75 % smaller** — so images are ~75 % of a full ZIM),
  `mini` (lead + infobox only, 95 % smaller), `maxi` (full). They *drop* images rather than
  shrink them; low-resolution-but-present is the gap this design fills.
- **[mediacounts](https://dumps.wikimedia.org/other/mediacounts/)** — the popularity source,
  and its own README warns the counts are approximate ("several shortcomings"), which is fine
  for ranking.
- **Wikimedia's thumbnail ladder** — a hard constraint, already handled by `ladder_width()`.
- **`pageimages` / `/page/media-list/`** — the API that answers "which image represents this
  article", a better relevance signal than global popularity alone if we ever want it.

## Considered and rejected

**Cache: one stage qualifies.** Wall-clock per stage, measured on builds #34/#39:

| stage | wall | what would be cached | verdict |
|---|---|---|---|
| plan — pageviews | **13.0 min** | 64 MB extract (150 MB de+en) | **cached** — key `pageviews-v1-<month>-<langs>` |
| fetch volumes ×3 | 1.0–2.3 min | 9.7 GB | no: fills a 10 GB free cache and would evict the row above |
| shard build | 36–46 min | 2.5 GB per part, ~30 GB | no: real work, output far over quota |
| shard artifact download | 3.1–3.9 min | the same 4.19 GB | no: it *is* the transfer |
| merge | 50.9 min | 4.95 GB result | no: over quota, and it is the work |
| smoke | 3.1–4.7 min | 500 articles | no: cheap already |
| uv dependencies | ~1 min | wheel cache | already cached by `setup-uv` |

The pageviews extract is the only stage whose cost is dominated by something immutable and
small: a finished month's file never changes, the filter is deterministic, and 64 MB buys 13
minutes. It is also the only one where the cache cannot be beaten by simply waiting.

**The merge (50.9 min) is the next target, but it needs speed, not cache**: 38.5 min of it is
the per-language merge — VACUUM plus building the FTS by decompressing 1.57 GB of segments
and indexing 5.15 M x 1500 characters. Both are parallelisable CPU work.

**Sharding by volume, and why not to change it.** Measured: the volumes duplicate **0.7 %**
of titles (38,095 of 5,185,297), so building by volume wastes almost nothing; scanning a
volume's refs to build the work queue takes **5 s**; and per-article slob reads are a
negligible share of the cost. So neither duplicates nor slob access argue for a different
strategy.

What *does* cost something is the per-shard artifact download (3.1–3.9 min), because each
shard pulls the whole 4.19 GB volume it needs only a fifth of. Fetching bin ranges instead
would cut that to ~30 s and, for en, 201 GB of transfer to ~40 GB — but with jobs queued in
waves the wall-time saving is minutes, and **the shard count is the bigger lever**:
`ARTICLES_PER_JOB` was tuned for the old 45 art/s build, so en would have needed 48 shards
(3–5 waves, 201 GB). At the measured 290 art/s it is 600k articles per job: de 9 shards, en
20 — one wave each, 84 GB.

**Caching the `.slob` volumes between runs.** Measured, this is a bad trade on both axes.
Fetching a 4.19 GB volume takes **1.0–2.3 min** from the mirror (it is fast), and the three
volumes fetch *in parallel*, so a cache would save ~2 minutes of wall clock. Against that:

- the free Actions cache is 10 GB per repository with 7-day retention; de's three volumes are
  **9.7 GB**, i.e. 97 % of it for 2 minutes. en's are **27.1 GB**, which needs a paid plan
  (going past 10 GB is pay-as-you-go since Nov 2025);
- worse, it would **evict the 64 MB pageviews extract**, whose stage costs 13.5 minutes — the
  cache would trade a 13.5-minute saving for a 2-minute one.

The 3.86 GB pageviews *source* is not worth caching either: the extract is 64 MB, immutable
per finished month, and skipping the download *and* the decompression is the whole point.

If the mirror ever becomes the bottleneck, the answer is a release asset (split, since one
asset is capped at 2 GB) or a self-hosted copy — not the action cache.

- **`mwparserfromhell`** for templates: a real parser, but it has no writer, and we would
  trade a tested converter for a parser plus a renderer of our own.
- **Row-level compression** ([sqlite-zstd](https://github.com/phiresky/sqlite-zstd)):
  rewrites a table as a view, putting indexed columns behind a view, and needs a loadable
  extension.
- **Incremental indexing**: the build is already sharded, so a failure costs one job. The
  expensive step (vectors) wants a content-hash cache, not an incremental indexer.
- **Chunk-level RAG into a vector store**: duplicates what FTS already answers; section-level
  reading gets the same token savings from headings we already store.
