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

## Status (2026-12-06)

| # | thing | state |
|---|---|---|
| — | solid segments + global popularity order | **done**, verified on real parts |
| — | artifact size: 34.7 GB → **4.95 GB** (duplication + 10 GB freelist + deflate) | **done** |
| — | popularity ordering actually works (pageviews parser was dropping every row) | **done**, 6.26 M titles |
| — | viewer reads the current schema (it could not) | **done** |
| — | schema versioning (`PRAGMA user_version`), merger + viewer refuse stale files | **done** |
| — | smoke corpus of the 500 most-viewed articles, tested every build | **done** |
| — | four pandoc bugs isolated, 4 filed 2 fixed upstream; article loss 2 → 0 | **done** |
| — | code review ×2: 3 stale-schema bugs, dead code, CI hygiene | **done** |
| 1 | full-scale `de` merge on CI | **exit pending** build #34's merge |
| 3 | chunked distribution (standalone chunks + spine) | **next**, design recorded below |
| 4 | Git LFS distribution | not started |
| 5 | Wikidata infoboxes + coordinates | not started |
| 6 | dated chunk versions | not started |

Numbers this rests on (build #34, de, dump 20261101 — from the merge job's own output):
**5,147,202 articles == docs**, **32,104,829 edges**, **1,566 MB of solid-segment zstd**,
**8.44 GB** on disk (**1,640 bytes/article**), **4.95 GB** artifact, **10,064 MB reclaimed
by VACUUM**, 6,257,954 popularity titles, 209 unit tests + 7 real-corpus tests.

An earlier note here said 1,135,600 articles because it summed `meta.complete:<vol>` — but
every shard overwrote that key with its own count, so the sum was one shard's total. Fixed:
a shard now writes only `shard:<vol>:<i>/<n>`, and the merger requires the whole set.

## Phases

### Phase 1 — stabilise what exists (no new architecture) — essentially done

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

### Phase 2 — pandoc pipeline (a spike, not the corpus path)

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

### Phase 3 — chunked distribution (revised after measuring)

Measured on build #33 (de, dump 20261101): **1 135 600 articles, 8.44 GB on disk,
7 432 bytes/article**, 6 257 954 popularity titles.

| chunk target | articles/chunk | chunks |
|---|---|---|
| 200 MB | ~26 900 | **42** |
| 500 MB | ~67 300 | 16 |
| 1800 MB (today) | ~242 200 | 4 |

**What changes from the original 4-step plan, and why.** The plan said "one build job per
chunk, reads its chunk's articles". That is not feasible on a hosted runner: popularity
is global, so almost every chunk needs articles from *all three* volumes (13 GB of slobs
each), and 12 parallel jobs would need ~156 GB against 92 GB of disk. Building stays
**volume-major** (each job opens one 4.2 GB volume); chunking moves to the assemble step,
which sees the whole corpus.

Two things this fixes for real:

- Today's `split -b 1800M` cuts the file at a **byte boundary**, which can land inside a
  solid segment, i.e. mid-article. Cutting at article boundaries costs nothing and makes
  "the first chunk holds the top N articles" exactly true.
- Chunk identity becomes an artifact (`chunk_assign.tsv`) instead of an accident of file
  size, which is what dated chunk versions (Phase 6) need.

**Steps**

6. **`plan`** (already exists) gains a global rank list: `title -> rank` from the
   pageviews file, ties broken by folded title so it is deterministic for a dump+month.
   Emitted as `rank.tsv` and uploaded (a few MB), not `chunk_assign.tsv` yet — exact
   chunk boundaries need real sizes.

7. **`volume` + `merge`** stay as they are: parts carry `pop`, the merge orders by
   `pop DESC, key` and VACUUMs. No change, no new failure modes.

8. **`assemble`** (new job, after merge) does the chunking:
   - walks `articles` in rank order, re-segments in that order (so a chunk is a
     contiguous rank range), and writes `chunk-NN.db` files of ~200 MB with
     `articles` + `md_seg` for that range;
   - writes a small `spine.db` with `refs`, `aliases`, `docs`, `edges`, `meta` and a
     `chunks(id, key_from, key_to, rank_from, rank_to, bytes, sha256)` table, so a reader
     can resolve a title to a chunk it may not have downloaded;
   - writes `chunk_assign.tsv` (chunk_id, key, rank, seg, off, len) — the single source
     of truth the reader and Phase 6 both use.
   - Exit: `sum(chunk bytes) + spine == merged size` and every article appears in exactly
     one chunk.

   Cost: re-segmenting is a full zstd-19 pass over 8.44 GB. At the measured ~4.3x ratio
   and level-19 speed that is ~15-20 min on one core, or ~5 min across four — inside the
   job even with the merge's VACUUM already paid.

**Open question to settle before implementing #8:** are chunks *standalone SQLite files*
(a reader can open chunk 7 and read its articles) or *byte ranges of one file* (an
article is readable only once the whole file is present)? Standalone is what makes
Phase 6 ("attach the newest chunks, fall back to older ones") work at all, and it is the
design above. Byte ranges are simpler and match today's artifact layout, but then a
partial download cannot serve any article until the file is whole — which defeats the
point of chunking for a phone.

### Phase 4 — distribution

9. Wire Git LFS for `*.db` in the repo; a `publish` job pushes the assembled corpus.
   - **Exit:** a fresh `git lfs pull` reproduces the corpus; sha256 matches the manifest.

### Phase 5 — Wikidata and infobox (needs `page_id`)

10. `page_props` -> QID join; `wikidata.db` from `latest-truthy` with the six filters in
    FUTURE.md #6; generic infobox renderer. Backfill coordinates from `P625` (the thing pandoc
    drops and Wikidata owns).
    - **Exit:** the coords we deliberately lost in Phase 2 are restored from Wikidata.

### Phase 6 — dated chunk versions (partial updates)

11. Immutable `v1-poprank-<date>` chunks, newest-first attach with fallback,
    `status`/`versions`/safe-to-delete (library-wide `page_id` containment).
    - **Exit:** updating only the popular chunks loses no article; the `versions`
      listing correctly reports "safe to delete".

### Backlog (anytime)
- vectors in CI; vector hash cache; inbound-link popularity fallback.

## Sequence and dependencies

```
1 (stabilise) ──> 3 (chunks) ──> 4 (dist) ──> 5 (wikidata) ──> 6 (versions)
                        │                                        ▲
                        └──────────── spine + chunk ids ─────────┘
     2 (pandoc/dump) — shelved spike, not on the path
```

Phase 3 keeps the volume-major build and adds the chunking step after the merge, because a
chunk-major build would need every volume's slob in every job (13 GB × 12 jobs against
92 GB of runner disk). Phase 6 needs the chunk identity Phase 3 introduces, and Phase 5
needs `page_id` — which the dump reader provides, or the pageviews file already carries.

## Cost (rough, revised)

| phase | effort | note |
|---|---|---|
| 1 | done | the merge is the last unverified step |
| 3 | 2–3 d | re-segmenting + spine + reader plumbing |
| 4 | 0.5 d | LFS wiring |
| 5 | 3–4 d | Wikidata joins, one generic infobox |
| 6 | 2–3 d | dated sets on top of chunk ids |

Phase 2 is a spike: it cost 2–3 d and its value is the four upstream bug reports and the
measured ceiling, not a build path.
