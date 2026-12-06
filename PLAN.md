# Implementation plan

Concrete, ordered, with exit criteria. This replaces the free-form roadmap; the
per-feature detail stays in the `## N.` sections below.

## Decisions locked in (2026-12-05)

- **Production corpus = `.slob` → `markup.py` (rendered HTML).** The `.slob` already holds
  MediaWiki-rendered HTML (templates expanded, tables resolved, math as MathML
  `data-tex`), so `markup.py` just parses HTML → markdown; the parser long-tail does not
  exist there. The wikitext-dump reader (`dump_reader.py` + `wikitext.py`) is kept as a
  **spike**, not the corpus path: raw wikitext makes *us* the MediaWiki parser (template
  expansion, table parsing, brace balancing), which is exactly the 0.46 % residual and
  every malformed-table class fought this session.
- **`page_id` comes from a side-channel, not from re-parsing wikitext.** The pageviews
  file already carries `pageid`; Wikidata QIDs come from the free `page_props` SQL dump
  (not gated). The HTML-dump route exists only as Wikimedia Enterprise (commercial, gated
  account/TOS) plus stale archives — not adopted.

- **`page_id` is an `int`.** MediaWiki's own docs (Manual:Page ID, Manual:page table): it is
  an auto-incremented integer primary key, unique *within one wiki*, stable across page
  moves. There is no UUID/hash. It is the primary key for `docs` and the join key for
  `page_props` (Wikidata QID) in Phase 5. It is *not* a cross-language id — for cross-wiki
  identity use the Wikidata QID.

- **Converter = pandoc** (spike only; see the Decision above). `wikitext -> markdown`,
  verified on 5 articles: math survives when `<math>` is present (215 `$` in Kreis),
  coordinates/templates are dropped (acceptable — they move to Wikidata).
- **Math is contract**: an article with `<math>` must produce `$…$`; prose-math articles
  (Einstein) stay prose. A pre-clean handles malformed `<ref>` (the Pythagoras crash) and
  an unclosed table at EOF (which makes pandoc abandon the article).
- **Pandoc does not lose formulas** — verified against its own AST: `Math` nodes carry
  `\color`/`\tfrac` verbatim, and plain `-t markdown+tex_math_dollars` emits them. The
  two real differences are *whitespace* (an intra-formula newline becomes a space) and
  *templates* (`{{nowrap|<math>…</math>}}` is emitted as a raw mediawiki span, and
  unparseable nested math is escaped into the output as literal `<math>`). Both are
  handled: templates are unwrapped, and leaked `<math>` triggers the verbatim passthrough.
  Result on Kreis: 413/413 formulas delivered.

- **Measured on 15 fresh math articles (4,865 `<math>` tags):** 38 formulas absent, and
  **all 38 are inside `<ref>` footnotes**, which we deliberately do not render. Body-text
  loss is **0**. Before the HTML-comment fix it was 829 / 17.04 % — one article
  (Goldener Schnitt) was abandoned whole, losing 797 formulas because of a comment in a
  `{|` opener.
- **Pandoc bug found, and confirmed unfixed upstream:** `{| class="x"<!-- note -->` →
  `unexpected ' '`; pandoc never enters table mode and reports "unexpected end of input"
  at EOF, abandoning the article. **Reported as [jgm/pandoc#12189]** (#8110 covered only the
`|-` variant); upstream fixed only the
  `|-` variant (commit `f637ccd`, 2022-07-28) — `tableStart` on `main` still has no comment
  skipping, and 3.14 is the latest release. So `clean()` strips comments, *except* inside
  `<nowiki>`/`<pre>`/`<syntaxhighlight>`/`<source>` where they are literal text. Verified:
  comment after `{|`, after `|-`, inside a cell, in a caption, and on its own line all
  convert.

- **Malformed-table repairs** (in `repair()`): a bare `{{Template}}` line inside a `{|`
  table (period tables, ASCII charts) is dropped; a `!-` row separator typo becomes `|-`;
  junk in a table opener (`class= `, a bare quoted string) is dropped; empty `|-` rows
  from template removal are collapsed. These take the 2 MB dewiki-slice failure rate
  from 8/646 (1.2 %) to 3/646 (0.46 %).
- **Known residual #1 (`=`-in-cell pandoc bug, now reported):** an `=` inside a table
  *cell content* (`|i = 316|`, `|rḏj.n=j`, `|a = b|`) makes pandoc's MediaWiki reader
  abort the whole article — `cellsep` runs `parseAttrs` even for an attribute-free cell,
  so the `=` in plain content is misread as `attr = value`. **Reported as
  [jgm/pandoc#12191]** (likely a regression from #8231's `rowspan`/`colspan` attribute
  support). Affects only the shelved wikitext spike, not the `.slob` production path.
  The 3 remaining slice failures (Afroasiatische Sprachen, Body-Mass-Index, Cent) all
  hit this.
- **All four filed pandoc bugs are FIXED upstream (2026-12-06), none released.**
  #12193 and #12194 were closed at 19:08 by `212b530` ("handle template at start of table
  row"); #12189 by `98fdc4e` and #12191 by `a31c79d` earlier the same day. No build
  contains all four yet: the newest nightly (#2629) was cut at 07:54 from `c885f100`,
  before `212b530`, so it has two of four. The first build with all four is the next
  nightly (~07:54 UTC the following day); `pandoc-nightly` can now pin a run number.
  Our two lossy workarounds are therefore **probing what the installed pandoc can do**
  (`pandoc_capabilities()`), so a fixed pandoc automatically keeps the template rows that
  #12193 makes renderable — the periodic-table and ASCII-chart data we currently drop.

- **Both filed pandoc bugs are FIXED upstream (2026-12-06), not yet released.**
  #12189 → commit `98fdc4e` (`table` now skips `htmlComment` after the opener);
  #12191 → commit `a31c79d` (`try` around `parseAttrs` in `cellsep`, so `=` in cell content
  stays content while `| align="right" | a = b` still parses). Both verified still broken
  on the 3.14 release (2026-11-11). So:
  * `clean()`'s comment stripping stays until we upgrade; the tests covering it pass
    either way, which makes removing it safe then.
  * the `=`-in-cell loss class (the last 3 failures of the 646-article slice) disappears
    with a pandoc upgrade, with no code change of ours. Re-measure the slice after
    upgrading.
- **FOURTH issue filed:** [#12194](https://github.com/jgm/pandoc/issues/12194) — a blank
  line after a table caption (`|`+ … blank … `| x`) aborts the whole document, on 3.14 *and*
  on the nightly. Real source, not synthetic: dewiki's *Body-Mass-Index* has that shape.
  Fixed locally by `_collapse_blank_lines_in_tables`, which is semantically free (a blank
  line means nothing inside a table).

- **Article loss measured, 646-article dewiki slice:**

  | pandoc | failures | remaining cause |
  |---|---|---|
  | 3.14 release | **2** | `=`-in-cell (#12191, fixed on main only) |
  | 3.14-nightly-2026-12-06 | **0** | — |

  A weekly `pandoc-nightly` job checks this and annotates the workaround to remove when an
  upstream fix lands.
- **Third issue filed:** [#12193](https://github.com/jgm/pandoc/issues/12193) — a template
  on its own line inside a `{|` table (`{{Periodisches System/Element}}`) aborts the whole
  document with `unexpected '{'`. Still open; `repair()` drops those rows meanwhile, which
  costs the table's data but keeps the article. `!-` turned out *not* to be a crash but a
  silent extra column, so that repair is a correctness fix, not a workaround.
- **Known residual #2:** anything *else* inside a template stays literal.
  `{{nowrap|<math>2 \times 2</math>-[[Matrix (Mathematik)|Matrizen]].}}` delivers the
  formula as math but leaves `[[Matrix (Mathematik)|Matrizen]]` as raw wikitext, because
  pandoc emits the whole template as one raw span. Fixing that means resolving wikilinks
  and templates ourselves before pandoc — a separate piece of work.
- **Coordinates/infobox: not from the wikitext** — they come from Wikidata `P625`.
  The corpus already stores `docs.lat/lon` from the rendered slob, so Phase 5 is an
  enrichment, not a dependency.
- **Distribution = Git LFS for our own iteration**; public distribution is a separate
  question (Releases vs Hugging Face vs LFS quota). Not artifacts: GitHub Free has only
  500 MB of plan artifact storage.
- **The current build artifact sizes already work for download** — treat artifacts as a
  transient handoff, never the release store.

## Status and plan (2026-12-06)

**Where it stands.** A de corpus of 5,147,202 articles: 8.44 GB on disk, 4.95 GB as the
current artifact, 4 ms per segment, queried from disk with ~40 MB RSS. Not yet shippable,
because the last build's markdown may be corrupt — see step 1.

| | |
|---|---|
| done | solid segments, popularity ordering that actually works, viewer reading the current schema, schema versioning, smoke corpus, artifact 34.7 → 4.95 GB, 4 pandoc bugs isolated (2 fixed upstream), 211 tests |
| done | parts carry no staged text; the merge builds the index from `md_seg` |
| done | merge shifts `seg` per part (it did not, see below) + two invariants that would have caught it |
| now | **build #35** validates the merge fix at full scale |
| next | split index from text, then `.db.zst`, then en |

**The bug that reorders the plan.** Every part numbered its solid segments from 0 and the
merge copied them unshifted, so the second part's segments were dropped and its articles
decoded another part's bytes. Two real 60-article shards reproduced it: 120 articles, one
segment, wrong bodies. The fix is in; what is not yet known is whether earlier builds were
hit. #35 answers that, because the merged segment count must now equal what the parts
brought or the merge fails.

### 1. Validate the merge (build #35) — in flight

Green merge, artifact ~5 GB, both new invariants passing (segment count, and article ranges
tiling each segment). If it fails, the invariant says exactly which part and which segment.

### 2. Split index from text (~1–2 days)

`merge_corpus` writes two files instead of one:

| file | holds | de |
|---|---|---|
| `corpus-<lang>-index.db` | `refs`, `aliases`, `docs`, `edges`, `fts`, `meta`, `dict` | 6.87 GB raw |
| `corpus-<lang>-text.db` | `articles(key, seg, off, len)`, `md_seg` | 1.57 GB, already zstd |

One schema change is required: **key the FTS by `docs.id`, not `articles.rowid`** — the
rowid is a storage position, so today any rebuild of the text silently breaks search (the
coupling that already bit the viewer and `hints`). Then the reader opens the index for
search and the text for content, and the two can be updated separately.

The prototype works: an index built from one layout drove correct reads into a text file
re-segmented in a different order at different offsets. Monthly updates then cost 1.57 GB
and rebuild nothing. Terms and links from the index's own dump go stale — drift, not
corruption — so both files record their dump date in `meta` and the reader reports a
mismatch instead of quietly mixing vintages.

### 3. Ship `.db.zst` (~half a day)

Text stored as-is (a second compression pass gains 1.18x for minutes of CPU — not worth
it); index compressed once at 4.59x. Download ~3.1 GB. The user decompresses the index
once (~30 s, 989 MB/s) and queries with stock SQLite. No VFS, no page frames, no chunks:
measured, keeping the index queryable-compressed would need a native extension *and* 1.8 GB
more download to save 3.7 GB of flash.

### 4. en (~1 day of CI work)

7 volumes / 27.1 GB of slobs, 7.27 M wiki articles, ~11.8 M corpus entries, ~20 GB on disk,
~8 GB download. Needs ~49 shards instead of 12, and the merge disk budget is what makes
removing the staged text mandatory rather than optional. Then measure and decide the one
big lever: indexing 800 chars instead of 1500 removes 31 % of the file (6 GB on en).

### Later, unchanged

- Git LFS for the two files.
- Wikidata `P625` coordinates and one generic infobox (the corpus already carries
  `docs.lat/lon` from the rendered HTML, so this is enrichment).
- Dated versions: with no chunks, a version is just a pair of dated files.

## Phases

### Reference: Phase 1 (superseded by step 1 above)

1. Re-run `de` and confirm the merge (`docs == articles`) and the solid-segment read path
   at full scale.
   - **Verified already:** all 12 volume shards build, the smoke job passes its 7
     real-data tests, parts reach the merge intact (shard markers present, no missing
     shard), and a merged corpus probed from build #33 answers `user_version 3`,
     `freelist 0`, 2,060,848 pages.
   - **Exit met (build #34):** all 12 shards + smoke green, merge green, artifact
    **4,950.7 MB**. The merged file answers `user_version 3`, `freelist 0` (10,064 MB
    reclaimed), 2,060,391 pages × 4096 = 8.44 GB, all 12 `shard:` markers present, and
    `docs == articles == 5,147,202`.

2. Record the real compression ratio on the full build.
   - **Done:** 8.44 GB for 1.14 M articles, 4.95 GB as a compressed artifact — smaller than
     the 9.7 GB of source slobs.

### pandoc: where it stands (2026-12-06)

Not the build path — `.slob` → `markup.py` is, because the rendered HTML already has
templates expanded and tables resolved. The spike's value is the four upstream bugs and the
measured ceiling.

| issue | upstream | our workaround |
|---|---|---|
| [#12189](https://github.com/jgm/pandoc/issues/12189) comment after a `{|` opener | **fixed** 98fdc4e, not released | `clean()` strips comments — removable after 3.15 |
| [#12191](https://github.com/jgm/pandoc/issues/12191) `=` in table cell content | **fixed** a31c79d, not released | none needed — the loss disappears with the upgrade |
| [#12193](https://github.com/jgm/pandoc/issues/12193) template on its own line in a table | **open** | `repair()` drops the row (loses that table's data) |
| [#12194](https://github.com/jgm/pandoc/issues/12194) blank line after a table caption | **open** | `repair()` drops blank lines inside tables |

Release 3.14 (2026-11-12) predates both fixes. Measured on a real 646-article dewiki slice:
**2 conversions fail on 3.14, 0 on the 2026-12-06 nightly** (`pandoc-nightly` run #4). The
nightly job now checks all four issues and would annotate the workaround to remove when one
of them lands.

Two repairs are *not* pandoc bugs and stay: `!-` written for `|-` silently becomes a cell
(adding a column), and a malformed table opener (`class= class=`, a bare quoted string)
makes pandoc abandon the article.

### Reference: Phase 2 (a spike, not the corpus path)

**Status: shelved as the production path** (see the Decision above). The `.slob` →
`markup.py` path remains the corpus converter; the wikitext-dump work is kept as a
recorded spike and may be revived only if the slob mirror disappears or a future phase
*needs* raw-wikitext features that HTML cannot provide.

What the spike produced and measured:

- `wikitext.convert(wikitext, passthrough_math="on_loss")` — refs/comments stripped,
  unclosed tables repaired, `<math>` lifted verbatim and restored as `$…$`, KaTeX render
  gate. **135 tests green; 0 body-text formula loss across 30 real math articles
  (8,026 `<math>` tags).**
- `dump_reader.py` — streams `pages-articles.xml.bz2` into `(page_id, title, wikitext)`.
- Real-article fixtures, `katex_check.mjs`/`katex_compare.mjs`, `pandoc` in CI.
- Two pandoc findings: (1) an HTML comment in a `{|` opener abandons the whole article
  ([jgm/pandoc#12189]); (2) an `=` inside table cell content aborts the article
  (known residual, candidate for an upstream report).

### Template residual (decided, do not re-open without a real parser)

Templates are left to pandoc. Content nested in them stays raw (`{{nowrap|…}}`).
Four separate attempts to reduce this (fenced-block stripping, pre-pandoc unwrap,
delegate-and-re-run) all regressed formula loss from the 0 baseline to +36/+227.
The math contract is already met; template rendering is cosmetic. Revisiting it requires
`mwparserfromhell`, which the project has chosen not to add.

### Artifact size: where 34.7 GB came from (measured on run #30)

`PRAGMA freelist_count` and `PRAGMA page_count` live in the SQLite header, so the probe
reads them from a 1 MB prefix. The merged file was 17.35 GB of which **10.01 GB was
freelist** (2 444 466 pages) — dead space left by dropping `fts_stage` without VACUUM.
And the artifact was **34.7 GB** because the upload globs both `corpus-*.db` *and*
`corpus-*.db.part*`, and the merger kept the original after splitting it.

| | size |
|---|---|
| artifact as uploaded (run #30) | 34.70 GB |
| after uploading one form only | 17.35 GB |
| after VACUUM (measured live data) | 7.34 GB |
| after artifact deflate (measured −24 %) | ~5.6 GB |

1 135 600 articles → 6 459 bytes/article live. For comparison the source slobs are 9.7 GB,
so a compacted corpus is *smaller than the input*.

Per-table breakdown, measured with `dbstat` on a 17 400-article real build:

| table | share of a part |
|---|---|
| `md_seg` (solid zstd markdown) | 41 % |
| `fts_stage` (staged text, dropped at merge) | 35 % |
| `fts_data` (FTS5 btree) | 15 % |
| docs/articles/refs/edges/indexes | ~9 % |

**Next structural win, not done:** `fts_stage` is 35 % of every part and 10 GB of merge
disk. It exists only so the merger can build the FTS with final rowids. The merger could
instead derive the FTS from `md_seg` (decompress each segment once, index its first 1500
chars), which removes the table from the parts entirely and makes the trailing VACUUM
unnecessary. Cost: one extra decompression pass over the corpus at merge time.

### The 81 % that is not compressed: measured, and the answer is "leave it"

Only 18.6 % of the merged corpus is `md_seg` (zstd); the other 81 % — FTS b-tree, `docs`,
`refs`, `articles`, `edges`, indexes — is plain SQLite pages. Question: compress that too?

Measured on a merged local corpus, isolating the metadata pages with `dbstat.pageno` and
compressing them three ways (8.80 MB of metadata pages):

| method | result |
|---|---|
| whole-file zstd -19 | 1.92 MB — **4.59x** |
| whole-file deflate -6 (what the artifact does today) | 4.85 MB — 1.81x |
| **per-page zstd -19 (what a page VFS would do)** | 5.08 MB — **1.73x** |

A page-level VFS — `mlin/sqlite_zstd_vfs` style, compressing each 4096-byte page as SQLite
writes it — makes it **worse than the deflate we already get free in the artifact**, because
per-page framing throws away every cross-page match and a b-tree's pages are highly
redundant. 1 µs/page to decompress (1 M pages/s) would have been affordable; it is simply
not worth buying. `phiresky/sqlite-zstd` (row-level, dictionary) needs a loadable Rust
extension and a table→view rewrite, which would put the indexed columns behind a view and
break the lookups everything depends on.

**Consequence: ship whole-file zstd, not a page VFS.** Compressing the `.db` once at merge
time reaches the 4.59x on the metadata that random access cannot, and GitHub serves the
result as a stored member with no further work:

| | download |
|---|---|
| today (zip deflate of the .db) | 4.95 GB |
| `.db.zst` inside the artifact | **~3.1 GB** (estimated: 1.57 GB md_seg + ~1.5 GB metadata) |

Cost: one zstd -19 pass over 8.44 GB. Measured **4.1 MB/s on 4 threads → ~34 min**, inside
the merge job's 240-minute budget.

**And the file never needs to be in RAM.** SQLite reads pages on demand: the default page
cache is 2 MB (`cache_size = -2000` KiB) and `mmap_size` is 0. Measured: querying a 52 MB
corpus (50 segment reads + a range scan) peaked at 38 MB RSS, of which 25 MB was the one
decompressed segment. So compacting the file buys installed size and download size, not
memory — there is no memory pressure forcing compression.

### Where the bytes actually are, per article (real corpus, measured + one estimate)

| part | per article | total | share |
|---|---|---|---|
| `md_seg` — already zstd | 304 B | 1.57 GB | **19 %** |
| FTS5 index of 1500 chars | ~1,073 B | ~5.52 GB | **65 %** |
| everything else (docs, refs, articles, edges, indexes) | ~262 B | ~1.35 GB | 16 % |
| | **1,640 B** | **8.44 GB** | |

The markdown is *not* the bulk — the search index is, by 3.4x. This decides the chunk
design, so it is worth stating plainly:

- **Chunks of markdown only + one central index** (the obvious split) means the index is
  81 % of the corpus and must be downloaded whole. Partial download could then skip at
  most 19 % — the point of chunking would be lost.
- **Chunks carrying their own index share** (FTS, docs, edges) with a small global spine
  for title->chunk resolution is what makes partial download real: a chunk's cost is ~1 kB
  of index per article, i.e. two thirds of it.
- **The one big lever is how much text is indexed.** Measured on 1600 real articles,
  FTS size tracks the indexed characters almost linearly:

  | indexed chars | FTS per article | index | corpus on disk |
  |---|---|---|---|
  | 1500 (today) | 1,073 B | 5.52 GB | 8.44 GB |
  | 1000 | 714 B | 3.70 GB | 6.62 GB (78 %) |
  | 800 | 573 B | 2.93 GB | 5.84 GB (69 %) |
  | 400 | 315 B | 1.60 GB | 4.52 GB (54 %) |

  Today's 1500 was chosen as "the lead, terms beyond it add nothing" — not measured. Cutting
  to 800 removes ~2.6 GB (31 % of the file) and would need a recall check before adoption.

### Does popularity ordering still earn its keep? No — keep the data, drop the claim

Nothing reads `articles.pop` at query time (checked: the only references are the schema and
the builder). Reading an article costs the same wherever it sits, and SQLite's 2 MB page
cache is LRU, so physical order does not change how many pages a query touches. The reason
the merge reorders — "a user who downloads only the first few chunks keeps ~90 % of query
locality" — died with the chunks.

What is left is determinism (a `key` tie-break gives that anyway) and an option value: the
`pop` column makes a "lite" corpus (top N articles) or popularity tiering trivial later.
So: **keep the column, stop describing the reorder as a query optimisation**, and treat
dropping the reorder as an available simplification — it rewrites `articles` and rebuilds
its indexes for no measured gain, and it is the step whose rowid shift caused the FTS bug.

### The en case (measured counts, projected sizes)

`siteinfo` says de has 3,169,855 articles and en 7,274,085 — 2.29x. Our corpus keeps
redirects, so de's 5,147,202 entries are 1.62 per wiki article; en projects to ~11.8 M
entries. The slob mirror: **de 3 volumes / 9.7 GB, en 7 volumes / 27.1 GB.**

| | de (measured) | en (projected) |
|---|---|---|
| corpus entries | 5.15 M | ~11.8 M |
| on disk | 8.4 GB | ~19–21 GB |
| text file | 1.6 GB | 3.6–5 GB |
| index file (81 %) | 6.9 GB | ~15.8 GB |
| index as `.db.zst` | 1.5 GB | ~3.4 GB |
| **first download** | **3.1 GB** | **~8 GB** |
| **monthly update (text only)** | **1.6 GB** | **~4 GB** |

The FTS lever matters more here than for de: at 800 indexed chars instead of 1500, en goes
from ~21 GB to ~14 GB on disk and its download from ~8 GB to ~7 GB — 6 GB of installed
size for a truncation change.

**Blocker the en numbers expose: the merge runs out of disk.** Parts for de were 21.1 GB
for an 8.44 GB corpus (2.5x) because each part carries `fts_stage` as plain text — 35 % of
a part, measured. en would produce ~52 GB of parts, plus a ~21 GB output, plus a ~21 GB
VACUUM temp: ~94 GB against the runner's 92 GB free.

So **dropping `fts_stage` from the parts is required for en, not an optimisation**: the
merger rebuilds the FTS from `md_seg` (decompress each segment once, index its first 1500
chars) instead of receiving staged text. That removes ~35 % of every part, removes the
10 GB of dead pages that made VACUUM necessary in the first place, and keeps the merge
inside the disk budget.

### Can the index stay compressed on disk and be queried on demand? Not with stock SQLite

SQLite addresses pages at `N x page_size`; a compressed container has no such
addressability, so random access requires a VFS — a native extension per ABI in every
reader, including the app. And keeping the file queryable costs compression, because the
frame you must decompress to reach one page sets the worst-case match distance. Measured on
real metadata pages, level 19:

| frame | ratio |
|---|---|
| 4 KB (one page — what a page VFS does) | 1.77x |
| 64 KB | 1.91x |
| 1 MB | 2.17x |
| 4 MB | 3.21x |
| whole file | **5.05x** |

Applied to the ~6.87 GB index:

| approach | download | on disk | needs a VFS |
|---|---|---|---|
| whole-file `.db.zst`, decompress once | **1.4 GB** | 6.87 GB | no |
| 1 MB seekable frames, query in place | 3.2 GB | **3.2 GB** | **yes** |
| 4 KB page frames, query in place | 3.9 GB | 3.9 GB | yes |

So "keep it compressed and query it" trades **1.8 GB more download and a native extension**
for 3.7 GB less flash. Decompression is not the reason to avoid it: measured **989 MB/s**,
so 1.4 GB -> 6.87 GB is about **7 s of CPU plus ~23 s of writing, once per version**. After
that `PRAGMA mmap_size` lets the OS page the file and RSS stays in the tens of MB.

Decision: decompress once, query with stock SQLite. Revisit only if flash becomes the
binding constraint — and if it does, the answer is 1 MB seekable frames, not page frames.

Monthly updates do not pay it again: the text changes (1.57 GB, already plain), and a reused
index needs no decompression because it never left.

### Do not compress twice

`md_seg` is already zstd, so the artifact's deflate achieves ~1.0x on 19 % of the file and
only works on the other 81 %. That is why the split above is also the compression plan:
ship the markdown chunks as they are (already compressed, no second pass) and compress the
index once, as a whole, where it pays 4.59x. Artifact deflate on the whole `.db` is
therefore not "double compression" in a harmful sense, but it is wasted CPU on the markdown
and it prevents the 4.59x that whole-file zstd would get on the index.

### FTS5 options: bm25 is what you pay for

Rebuilding the index from the same text, on 1600 real articles:

| index | size | bm25 |
|---|---|---|
| `detail=full` (today) | 1.72 MB | works |
| `detail=column` | 1.11 MB (−35 %) | **returns -0.0 for every hit** |
| `detail=none` | 0.72 MB (−58 %) | **returns -0.0 for every hit** |

Term frequency comes from the stored positions, so dropping them costs bm25 entirely —
`MATCH` still finds the same documents (verified: 8 and 9 hits), they just stop being
rankable. Not worth it: bm25 is one of the three signals in the RRF ranking.

### Solid segments: compressor settings measured (decided)

Run on 30.4 MB of real markdown (643 dewiki articles converted through `wikitext`),
segment sizes 120 and 643 articles, zstd level 19:

| variant | ratio (120) | ratio (643) | compress time |
|---|---|---|---|
| plain `level=19` (current) | 4.11x | 4.34x | 10.4 s |
| `window_log=23` + LDM | 4.11x | 4.34x | 11.7 s |
| `window_log=27` + LDM | 4.11x | 4.41x | 12.0 s |

Conclusions, so nobody re-runs this:

- **Long-distance matching is not worth it.** 0 % gain at 120-article segments (which fit
  inside the window anyway), 1.7 % at 30 MB, for +13–15 % CPU.
- **`window_log` needs no pinning.** Level 19 already declares `window_log=23` (8 MB) for
  multi-MB segments — measured from the frame header. Pinning it changes nothing today;
  it only guards against a future level change.
- **What did need fixing was the reader.** It accepted a **2 GB** window
  (`max_window_size=2**31-1`). Now bounded at 128 MB (16x the 8 MB we actually produce),
  so a corrupt frame cannot ask for gigabytes.
- Level-19 compression costs ~35 MB of working memory on a 30 MB segment, so 4 workers
  stay well under the phone's budget.

### Reference: the index/text split in full (step 2 above)

**Chunks are dropped.** The markdown is the small half (1.57 GB of 8.44 GB for de) and it
is already zstd; re-downloading all of it is cheaper than the chunk machinery, the
partial-update bookkeeping and the "which chunk is missing" state. The index is the other
81 % and cannot be sliced usefully, so chunking the text would buy at most 19 %.

**Instead: two files, updated independently.**

| file | holds | size (de) |
|---|---|---|
| `corpus-<lang>-index.db` | `refs`, `aliases`, `docs`, `edges`, `fts`, `meta`, `dict` | 6.87 GB raw → ~1.5 GB as `.db.zst` |
| `corpus-<lang>-text.db` | `articles(key, seg, off, len)`, `md_seg` | 1.57 GB, already zstd |

A monthly update then re-downloads **1.57 GB** instead of 4.95 GB and rebuilds nothing.
The search index, the link graph and the coordinates stay until a deliberate rebuild.

**It works, and the prototype is the proof.** One schema change is required: the FTS must
be keyed by a *stable* per-article id, not by storage position.

- today: `fts.rowid = articles.rowid` — `articles` is the pointer table, so rebuilding the
  text renumbers every rowid and silently breaks search (exactly the class of bug that hit
  the viewer and `hints`).
- needed: `fts.rowid = docs.id`. `docs` already exists, is keyed by title and has an
  integer id, so it is the identity table the design wants. Then lookups go
  index → `docs.key` → text file's own pointer table.

Prototype (1600 real articles): index.db 2.37 MB built from the original layout, text.db
34.44 MB re-segmented **in a different order with different offsets**; searching the index
returned titles and their content was read correctly from the rebuilt text
(`Kreiszahl` at seg 1 / off 25 961 810 in the new layout). Nothing needed to agree.

**What goes stale, and why it is "good enough".**
- *Search terms*: the index holds the terms of the dump it was built from. Terms added later
  cannot be found; terms since removed still match, and `_snippet` falls back to the
  article's opening when the term is gone from the text. Between monthly dumps most terms
  persist.
- *Links* (`edges`): built from the old text, so renamed or new targets are missing and
  deleted ones dangle. `aliases` already carries redirects, which bounds the damage.
- *Coordinates, titles*: barely change.

The failure mode is drift, not corruption, so it must be **visible**: both files record their
dump date in `meta`, and the reader reports a mismatch instead of quietly mixing them. A
full index rebuild stays a deliberate, occasional act (quarterly, say).

**Work this implies** (small, no new architecture):
1. `merge_corpus` writes the two files; FTS rows are built `JOIN docs d ON d.key = s.key`
   and keyed `rowid = d.id` instead of `a.rowid`.
2. `core`/viewer open the index for search and the text for content; search resolves
   `docs.key` and the text file supplies `seg/off/len`.
3. `meta` gains `dump:` and `built:` per file; the reader warns when they differ.
4. The artifact is `.db.zst` per file (index compressed once at 4.59x, text as-is).

Longer measurements belong in CI, not on the phone: recall at 800 vs 1500 indexed
characters, and the compression effect of segment order at full scale (2.7 % on 300
articles, so probably not worth changing).

### Reference: distribution

9. Wire Git LFS for `*.db` in the repo; a `publish` job pushes the assembled corpus.
   - **Exit:** a fresh `git lfs pull` reproduces the corpus; sha256 matches the manifest.

### Reference: Wikidata and infobox

10. `page_props` -> QID join; `wikidata.db` from `latest-truthy` with the six filters in
    FUTURE.md #6; generic infobox renderer. Backfill coordinates from `P625` (the thing pandoc
    drops and Wikidata owns).
    - **Exit:** the coords we deliberately lost in Phase 2 are restored from Wikidata.

### Reference: dated versions

11. Immutable `v1-poprank-<date>` chunks, newest-first attach with fallback,
    `status`/`versions`/safe-to-delete (library-wide `page_id` containment).
    - **Exit:** updating only the popular chunks loses no article; the `versions`
      listing correctly reports "safe to delete".

### Backlog (anytime)
- vectors in CI; vector hash cache; inbound-link popularity fallback.

## Cost (rough)

| step | effort |
|---|---|
| 1 validate the merge | in flight |
| 2 split index from text | 1–2 d |
| 3 ship `.db.zst` | 0.5 d |
| 4 en | ~1 d of CI work |
| later: LFS, Wikidata, dated versions | 5–7 d |

The pandoc/dump spike cost 2–3 d and its value turned out to be four upstream bug reports
and a measured ceiling, not a build path.
