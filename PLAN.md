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
- **Known residual #2:** anything *else* inside a template stays literal.
  `{{nowrap|<math>2 \times 2</math>-[[Matrix (Mathematik)|Matrizen]].}}` delivers the
  formula as math but leaves `[[Matrix (Mathematik)|Matrizen]]` as raw wikitext, because
  pandoc emits the whole template as one raw span. Fixing that means resolving wikilinks
  and templates ourselves before pandoc — a separate piece of work.
- **Coordinates/infobox: not from the dump** — they come from Wikidata `P625` etc. (#D).
- **Distribution = Git LFS for our own iteration**; public distribution is a separate
  question (Releases vs Hugging Face vs LFS quota). Not artifacts: GitHub Free has only
  500 MB of plan artifact storage.
- **The current build artifact sizes already work for download** — treat artifacts as a
  transient handoff, never the release store.

## Phases

### Phase 1 — stabilise what exists (no new architecture)

1. Re-run `de` on current `main` and confirm the merge (`docs == articles`) and the
   solid-segment read path pass at full scale. This is the unverified tail of the
   solid-compression + global-popularity work already committed.
   - **Exit:** merged `de` verifies; a sample of marked-up articles reads correctly
     through `_corpus_md`.

2. Record the real compression ratio on the full build (we have 2.70x on 3k articles;
   the full number replaces the projection).
   - **Exit:** `FUTURE.md` #3 updated with the measured full-corpus number.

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

### Phase 3 — the chunk-assignment build (your 4-step plan)

6. **`plan` job** produces the global `chunk_assign.tsv` (chunk_id, key, page_id, rank)
   from pageviews, ordered, cut into ~200 MB chunks. This is the single source of truth;
   it also fixes the per-volume-locality bug (popularity must be global).
   - **Exit:** an offline test asserts shard/chunk boundaries are contiguous in rank.

7. **`build` job** (one per chunk, parallel): reads its chunk's articles, converts
   (pandoc), solid-compresses into `chunk-<id>.db`, uploads for handoff.
   - **Exit:** N parallel chunk files re-assemble exactly; chunk size ≈ 200 MB.

8. **`assemble` job** concatenates in rank order, drops `fts_stage`, writes the manifest.
   - **Exit:** `docs == articles`, order follows popularity, one corpus-file per lang.

### Phase 4 — distribution

9. Wire Git LFS for `*.db` in the repo; a `publish` job pushes the assembled corpus.
   - **Exit:** a fresh `git lfs pull` reproduces the corpus; sha256 matches the manifest.

### Phase 5 — Wikidata and infobox (dependent on #3's `page_id`)

10. `page_props` -> QID join; `wikidata.db` from `latest-truthy` with the six filters in
    #6; generic infobox renderer. Backfill coordinates from `P625` (the thing pandoc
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
1 ─ 2 ──> 3 ─ 4 ─> 5 ─ 6 ─ 7 ─ 8 ──> 9 ──> 10 ─> 11
      (stabilise)   (pandoc)      (chunk build)  (dist)   (wikidata) (versioned chunks)
```

Phases 6–11 need `page_id`, which arrives in Phase 3 (the dump reader). Phases 1–2 are
independent and deliver value immediately; Phase 3 is the step that unblocks the rest.

## Cost (rough)

| phase | effort (impl + test) |
|---|---|
| 1 | 0.5 d |
| 2 | 2–3 d |
| 3 | 3–4 d |
| 4 | 0.5 d |
| 5 | 4–5 d |
| 6 | 3–4 d |

Total ~15–20 d; the critical path is 1→2→3→5→6, with 4 parallelisable against 3.
