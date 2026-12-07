# Plan

What is done, what is next, and the measurements that decided the design. Numbers here
were measured unless marked *(estimate)*; "we" is the author, and several of these are
corrections of earlier claims of mine that turned out to be wrong.

## Where it stands

German Wikipedia, dump 2026-11-01: **5,147,202 articles**, 8.44 GB on disk, ~1,640 bytes
per article, 4.95 GB as the current artifact (index `.db.zst` + text `.db`). 247 tests, ruff
clean, one branch (`main`).

| part | per article | total | share |
|---|---|---|---|
| `md_seg` — solid zstd segments | 304 B | 1.57 GB | 19 % |
| FTS5 index of the first 1500 chars | ~1,073 B | ~5.5 GB | 65 % |
| everything else (docs, refs, articles, edges, indexes) | ~262 B | ~1.35 GB | 16 % |

The build path is 12 volume-aligned shards → merge; the merge builds the FTS from `md_seg`
and splits index from text. Solid segments were numbered from 0 in *every* part, and the
merge copied them unshifted, so a second part's segments were dropped and its articles decoded
another part's bytes (reproduced on two real shards). Fixed with a per-part shift plus two
invariants that fail loudly; build #42 re-runs the shards on that code, and its merge has not
run yet — until it does, the fix is verified on 120 articles, not on 5.1 million.

## Next

Ordered by what unblocks what. The first two are in flight as this is written.

1. **Finish build #44 and take the merge.** It is the first build where every shard shares one
   zstd dictionary, so the merge can copy segments verbatim instead of recompressing them:
   the 14.4 GB of text from merge #7 should land near 6.3 GB and the artifact near 9-10 GB.
   Nothing else should be shipped from the 16 GB corpus.
2. **Build image tier 0 for real.** `slobindex.build.build_images` is implemented and tested
   (offsets, prefix alignment, rank order, SVG cap, one dead image skipped); the 500-image run
   is validating the plumbing. Then dispatch 200k at 700 px / d10 / centre-first against the
   slim corpus: ~1.5 GB of pack, ~400 MB of prefixes.
3. **Prove one image end to end on the phone.** Open the pack's index, fetch one prefix by
   range, upgrade it with a second range, decode both with libjxl, and store the result in
   `images.db`. That is the whole reader contract in one test, and it is the last unverified
   assumption (browser behaviour aside).
4. **Viewer: the image half.** Serve `src` from `images.db`, show the prefix while the rest is
   missing, upgrade on click (one range request), pass SVG through untouched, and pick tiers by
   budget. The viewer is currently text-only; this is where the two knobs become visible.
5. **Recall at 800 vs 1500 indexed chars** — the probe works but measures the boundary rather
   than the cost: queries are drawn from text past character 900, which an 800-character index
   cannot contain by construction. It needs queries sampled across the whole article before it
   can price the ~6 GB it would save on English.
6. **English.** 7 volumes / 27.1 GB of slobs, 7.3 M articles, ~20 shards at the new per-language
   shard size. Everything it needs (shared dictionary, shard planner, split corpus) is in place;
   it is a matter of CI time.

Later, unchanged: Wikidata infoboxes (P625 and a small property allowlist), dated versions as
pairs of dated files, and a mediacounts pass to warn image popularity on top of article
popularity.

## Decisions, with the measurement that decided each

### Pandoc: the nightly is usable, one shape still costs us

Checked against pandoc nightly #2630 (2026-12-07), with the four upstream reports behind us:

| issue | 3.14 | nightly |
|---|---|---|
| #12189 comment after a `{\|` opener | fails | fixed |
| #12191 `=` inside a table cell | fails (3 of 646 slice articles) | fixed |
| #12194 blank line after a caption | fails | fixed |
| #12193 bare template line in a table | fails | **still open** |

So on the dump slice the nightly converts **646 of 646** where 3.14 loses 3, and our converter
tests pass against it with the #12193 workaround — which needed a fix: the capability probe sent
*one* template row, the nightly parses that, so `repair()` stopped stripping rows just when the
periodic-table articles (two consecutive rows) still needed it. The probe now sends that shape.

A random sample then found the last class of failure: 500 articles, **2 failures**, both Olympia
"Teilnehmer" tables, both at `{|class= "wikitable"` — a space between an attribute and its quoted
value. Pandoc rejects the table and the article with it, on both versions, so it is ours to
repair: table lines are now tightened to `attr="value"`. After that both articles convert.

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
- "q30 at 330 px is enough on a phone". SSIMULACRA2 puts it at 49.4, i.e. clearly damaged.
  The first JXL comparison said otherwise (JXL *worse* at 2x the bytes) because it scored a
  330 px JPEG against a 500 px JXL judged by plain SSIM and, worse, against a 500 px reference
  that was itself one of the candidates.
- "Wikimedia serves 40/60/120/250/330/500/960 px". It also serves 1920, and refuses 640,
  1024, 1280 and 1600 outright.
- "shipping a JXL prefix is impossible". Only the *CLI* refuses it; libjxl's own API flushes
  partial images, and the decoders browsers ship (jxl-rs) have explicit progressive support.
- "a prefix would be a cheap way to get quality early". Measured: at 9 KB a prefix of a
  progressive 500 px file scores 5.6 against 54.7 for a complete 330 px q30 JPEG. It needs
  16-25 KB to catch up.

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
(`url_key, url, mime, width, height, bytes`), a thumbnail ladder, `shrink_url()` to ask for a
smaller rendition, and a viewer that rewrites `<img src>` to the local store when the key is
present.

**The ladder is shorter than it looks.** Measured 2026-12-06 by asking one Commons file for
every width from 20 to 2560 px: only **40, 60, 120, 250, 330, 500, 960, 1920** were served;
640, 1024, 1280 and 1600 came back HTTP 400 ("use thumbnail sizes listed on …"). So the width
cannot be chosen freely — and 1920, the widest one, turns out to matter (next section). The
host also throttles hard: probes spaced 0.15 s apart got 429s, which is why the CI download
sleeps 1.2 s between images and backs off on 429 rather than retrying at once.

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

### The merge costs 2.2x the size, and the dictionary is why (measured, twice)

The merge produces a correct corpus — **5,147,202 articles == docs, 32,104,829 edges**, all 12
parts, 38,095 duplicate rows dropped (matching the measured volume overlap exactly) — but it is
far bigger than the parts it came from:

| | raw markdown | md_seg | ratio |
|---|---|---|---|
| one part (621,712 articles, 3,109 segments) | 3.86 GB | 772 MB | **0.200** |
| merged, vol01's dictionary (run #6) | ~31 GB | 14.4 GB | 0.456 |
| merged, no dictionary at all (run #7) | ~31 GB | 14.1 GB | 0.450 |

Two corrections of my own, both from measuring on the wrong text:

1. First I blamed the *mismatched* dictionary alone. Recompressing without any dictionary barely
   helped (14.4 → 14.1 GB), so that was not the whole story.
2. My segment-size sweep said a dictionary earns nothing above ~1 MB per segment. That sweep
   sliced one 49 MB file of **98 KB articles**; the real corpus averages **6.2 KB per article**,
   and short documents are exactly where a trained dictionary pays. On this corpus it is worth
   **2.2x** (0.200 with each volume's dictionary, 0.45 without).

So the only way to keep the parts' compression is to keep the parts' dictionaries. Two options:

- **Per-segment dictionary (schema v5).** `md_seg(seg, dict, data)`, the text file carries each
  part's dictionary (110 KB each), and the reader picks per segment. Merge then copies blobs
  verbatim — no decompression, no recompression, ~6.3 GB instead of 14.1 GB, and faster merges.
  Costs a schema change, but nothing shipped yet.
- **One dictionary per language, trained in the build** (`build_corpus --dict FILE`, already
  implemented). Then all parts share it and merge copies verbatim too — but it needs a rebuild
  (~4 h of CI) to produce parts that use it.

Recommendation: the first, because it fixes the artifact from the parts that already exist.

### The rendition: 700 px, d10, centre-first (measured)

Fixed: **700 px, `-d 10 -p --group_order=1`, default effort**. A complete file is ~8 KB and scores
79 against a 330 px reference (~90 reads as visually indistinguishable). Measured complete files,
8 real images, SSIMULACRA2:

| rendition | per image | score |
|---|---|---|
| 330 px, d4 | 8 KB | 75 |
| **700 px, d10, g1** | **8 KB** | **79** |
| 960 px, d12 | 11.5 KB | 83 |
| 1920 px, d12 | 30.8 KB | 88 |

700 px buys the same bytes as a 330 px file and 4 points more, because the reader's downscale
averages the artefacts away — and 700 px still fills a 330 CSS px slot at 2x. Pushing further
(960, 1920) costs 44 % and 285 % more for the last few points.

Storage at 8 KB per image:

| images shipped | full files | 2 KB prefix pack |
|---|---|---|
| 200k | 1.5 GB | 400 MB |
| 500k | 3.9 GB | 1 GB |
| 986k (94 % of read demand) | 7.6 GB | 2 GB |

Shipping a *complete* progressive JXL changes the economics: the reader can stop at a prefix for
a fast preview and take the rest only when it matters, so the store's cost is the finished file
and the preview is free.

| rendition | per image | score | 986k images (94 % of read demand) |
|---|---|---|---|
| 330 px, d4 | 8 KB | 75 | 7.9 GB |
| **960 px, d12** | **11.5 KB** | **83** | **11.3 GB** |
| 960 px, d10 | 13.4 KB | 85 | 13.2 GB |
| 960 px, d8 | 16.0 KB | 86 | 15.8 GB |
| 1920 px, d12 | 30.8 KB | 88 | 30.4 GB |

The cheapest option that is still *good on a phone* is **960 px at d12**: 11.5 KB per image, and
a 960 px file still fills a 330 CSS px slot at 3x. 330 px is smaller but visibly soft on a modern
screen, and 1920 triples the storage for 5 points.

Storage is therefore a coverage decision, not a quality one:

| images shipped | at 11.5 KB | pageviews covered |
|---|---|---|
| 300k | 3.5 GB | most of it |
| 500k | 5.8 GB | more |
| 986k | 11.3 GB | 94 % |

A total of **6 GB** buys ~500k images at 960 px / d12 — comparable to the text corpus, and the
reader still only downloads the prefix it needs. Note the keys are wiki-agnostic, so de, en and
es share one store: the second language costs nothing extra for images already selected.

### Resolution beats quality-per-pixel (measured)

Scored with **SSIMULACRA2** (the metric the JPEG XL authors use: 0-100, ~90 reads as visually
indistinguishable, ~50 as clearly damaged), 38 real images, everything judged at the 330 px a
phone renders:

| pipeline | bytes | score |
|---|---|---|
| 330 px JPEG q30 — the plan | 8.6 KB | **49.4** |
| 500 px JXL `-d6`, decoded and downscaled to 330 | 9.0 KB | **62.5** |
| 500 px JXL `-d2`, same | 16.4 KB | 70.4 |

Same bytes, **+13 points** for spending them on *more pixels* instead of on finer pixels.
That is the srcset argument: a wider image, downscaled by the compositor, averages its own
artefacts away. So a rendition should be **wider than its display size**, and the store
should encode at, say, 660-960 px for a 330 CSS px slot rather than at exactly 330.

It also says the plan's quality knob was set too low: **q30 at 330 px scores 49.4, "clearly
damaged"**. Whatever format wins, that number is not shippable.

### JXL truncation: possible, and not worth it (measured)

The idea was: ship a prefix of one big JXL, let the decoder render what arrived, fetch the rest
when the reader wants detail. It survives every mechanical objection and then loses on bytes.

**It is mechanically possible.** `djxl` refuses a truncated codestream, and
`--allow_partial_files` is not in the build we have — not in Ubuntu's libjxl 0.7, and not in
Debian trixie's 0.11.2 either (checked by running `djxl --help` inside trixie). The *library*
has always supported it: feed bytes, and `JxlDecoderFlushImage` returns what is decodable,
documented as "maximum once per frame, when a 8x8th resolution (DC) image is ready (the image
data is still returned at full resolution, giving upscaled DC)". `tools/jxl_prefix.py` drives
that through ctypes, which is why it runs on the phone with libjxl 0.13 and no CLI tools at all.

**Two preconditions, both verified.** Progressive encoding is required — a non-progressive
varDCT file has no early DC, and libjxl answers `JXL_DEC_ERROR` for every prefix (measured: 0 of
3 large photos at 5-50 % of the stream). `cjxl -p/--progressive` exists from libjxl 0.11;
Ubuntu's 0.7 has no such flag, which is why every earlier sample was silently non-progressive.
With `-p` in a trixie container, **4 of 6 prefixes decoded at 4 KB**.

**And here is why it loses.** Scored against a 330 px reference, at *the same bytes* as the
330 px q30 JPEG the plan already ships (SSIMULACRA2, higher is better):

| image | plan: 330 px q30 | prefix of the 500 px progressive JXL at the plan's bytes | same prefix at 16 KB |
|---|---|---|---|
| 1 | 50.3 (9.8 KB) | **−63.5** | −62.2 |
| 2 | 88.5 (2.9 KB) | 69.8 | 91.6 |
| 3 | 83.1 (9.6 KB) | **29.7** | 82.3 |
| 4 | 45.6 (6.9 KB) | **−2.1** | 78.7 |
| 5 | 54.7 (9.3 KB) | **5.6** | 61.0 |

A prefix does not merely look soft: the first pass is the low-frequency image of a *larger*
picture, and until more of it arrives it is visibly wrong (negative scores). To match what a
complete 330 px q30 JPEG delivers at 9 KB, the prefix needs 16-25 KB. The byte budget is spent
on the LF pass of an image the reader is not going to get, which is the exact opposite of what
"spend bytes on pixels" wants.

**Every progressive knob, and three widths (second pass).** `-p` alone is the mildest mode, so
the matrix tried the others too, at 330/500/960 px, cutting each file at 2/4/8/16 KB. Mean
SSIMULACRA2 per cell, with how many of six images decoded:

| width | cjxl flags | whole file | 2 KB | 4 KB | 8 KB | 16 KB |
|---|---|---|---|---|---|---|
| 330 | `-p` | 8 KB | 3/6 (−25) | 4/6 (−34) | 4/6 (**26**) | — |
| 330 | `-p --progressive_ac` | 8 KB | byte-identical to `-p` | | | |
| 330 | `-p --progressive_dc 2` | 10 KB | 1/6 (−638) | 2/6 (−209) | 3/6 (−122) | 2/6 (−1) |
| 500 | `-p` | 16 KB | 1/6 (64) | 4/6 (20) | 4/6 (−5) | 4/6 (**40**) |
| 960 | `-p` | 34 KB | 0/6 | 0/6 | 2/6 (32) | 4/6 (**19**) |

against the plan's 330 px q30 renditions, which score 46-83 (mean ~64) at 6.8-10.4 KB.

- `--progressive_ac` produces **byte-identical files** at lossy distances: it only applies to
  the lossless/modular path, so there is nothing to gain there.
- `--progressive_dc` is *worse*, not better: separate DC frames give a very coarse image very
  early, but a flush taken mid-DC-frame is not a half-quality image, it is a wrong one
  (scores down to −638). Whatever djxl's partial mode does with DC frames, our flush does not.
- Smaller images do not rescue it either: at 330 px the whole file is ~8 KB, so the "prefix" is
  already nearly complete and still averages 26 against 64.

So: **no prefix shipping.** One complete rendition per image, fetched or upgraded on demand —
which is the original on-demand design, now with a measurement behind it instead of a hunch.
The tools stay (`tools/jxl_prefix.py`, `tools/jxl_progressive_probe.py`) because they answer the
question in one dispatch if anything changes (e.g. jxl-rs gaining partial decoding that Blink
paints, which would make the prefix render *without* our decoder).

### Shipping: packs with byte ranges, not one artifact and not (necessarily) an object store

Selection is a sorted stream — every image in the corpus ranked by pageview × position decay — so
the budget is a cut point, and the two knobs the reader gets are **which image** (the order) and
**how much of it** (a prefix length).

**The quality knob is free, because the file is progressive.** Measured on 960 px d12 files
(11.5 KB complete, score 83): an 8 KB prefix scores ~44, the complete file 83. So one file per
image answers "low quality now, full quality when you look" without storing a second rendition.
Two tiers are still worth considering — 330 px d4 (8 KB) for the long tail, 960 px d12 for the
head — because the tail is most of the images and least of the reads.

**What the container should be.** One file per tier (`images-de-00.pack`, `-01`, …), each ~1 GB:
a fixed-size index at the front (key hash 8 B + offset 5 B + length 2 B + flags 1 B = 16 B, so
986k images = 15.8 MB) and the JXL payloads behind it, each stored contiguously. The reader
fetches the index once, then **one HTTP range request per image** — the layout an object store
would give, without a service in the path. `slobindex.probe_artifact.RangeFile` already does
exactly this against a zip; the same idea over a flat pack is simpler.

An object store is better in one respect only: per-object CDN caching and no index file. At
11 KB objects the request cost is trivial either way (1M GETs ≈ $0.36 on S3, free egress on R2;
storage ~$0.17/month for 11 GB), so it is not a cost argument. It costs us the properties the
corpus already relies on — one file, verifiable by one sha256, mirrorable and archivable — and
adds credentials, a bucket and a lifecycle to keep. So: packs plus ranges for the shipped
product; mirroring those packs to an object store later is a distribution choice, not a design
change.

**Growing over time, tranche by tranche.** Because the order is a total one (score, then key),
publishing can be append-only: each release takes the next band of the ranking and writes it as
a new `images-<lang>-NN.pack`, leaving earlier packs untouched. A reader who downloaded the first
two packs keeps them and adds the third; nothing is rewritten and each pack is verified by its
own sha256. That is also why the tie-break had to be fixed in `rank_images.py`: with an arbitrary
order among equal scores, an image could drift from tranche 1 to tranche 2 between releases and
force a republish.

The cost of append-only is that a picture that becomes famous later sits in a later tranche, and
the ranking is recomputed monthly while published tranches stay frozen. A "hot" pack that
re-ships the current top-N regardless of membership would fix that if it ever matters — it is a
policy on top of the same layout, not a different one.

**Line art: the SVG, capped.** 14 of the 50 sample URLs are rasterised SVGs — flags, maps,
diagrams, the content where rasterising does the most damage — but only **9 % of a real corpus's
images** (2,117 of 22,381), and their sizes swing wildly:

| file | SVG | its 500 px raster |
|---|---|---|
| Flag_of_France | 193 B | 713 B |
| Flag_of_Ukraine | 429 B | 682 B |
| Occupied_Berlin | 64.6 KB | 61.1 KB |
| Flag_of_Spain | 152 KB | 21.2 KB |
| Flag_of_Brandenburg | 38.5 KB | 0.5 KB (82x) |

So: **store the SVG as-is while it costs no more than a typical shipped image** (the build knows
that mean; `SVG_CAP_BYTES` is the fallback), and rasterise anything above the cap like any other
picture. Simple flags stay vector and sharp at any DPR; the outliers cost the same as a photo.

**Volume.** All images, ranked, is the right input: 986k keys already carry 94 % of read demand,
and cutting at 500k (5.8 GB) or 300k (3.5 GB) is a budget decision rather than a rebuild, since
the order does not change.

### Design

0. **Ship wider than display.** A rendition for a 330 CSS px slot should be ~660-960 px
   wide, scored at 330, because bytes spent on resolution beat bytes spent on quality per
   pixel (table above). The store can re-encode to any width; the *source* width is limited to
   the observed ladder.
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
