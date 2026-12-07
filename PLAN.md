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

### Closed: the wikitext/pandoc path

Dropped, not deferred. It was a spike from the start (the corpus comes from `.slob`), and a
whole-dump run finally priced it:

| | `.slob` path (shipped) | pandoc dump path |
|---|---|---|
| throughput | 291 articles/s | **17 articles/s** |
| markdown per article | 6.2 KB | ~50 KB |
| 6.5 M articles | ~2 h of CI | ~106 worker-hours (5-6 h across 20 runners) |
| failures | n/a (already rendered) | 0.66 % on 3.14 |

Converting the dump would cost eight times the bytes for a sixth of the speed, to produce a
markdown rendering the `.slob` already contains. Removed: `build/wikitext.py`,
`build/dump_reader.py`, their tests, `tools/dump_build.py`, and the two workflows that existed
only to watch it (`pandoc-nightly`, `dump-build`). The test job no longer installs pandoc, so CI
is faster and the tree says what it is.

What the effort bought, and what stays: **five upstream reports**, one filed today:

| issue | state |
|---|---|
| #12205 a row separator with a bare quoted value aborts the document | **filed 2026-12-07** |
| #12193 bare template line inside a table | still open upstream |
| #12189 comment after a `{\|` opener | fixed on `main`, unreleased |
| #12191 `=` inside a table cell | fixed on `main`, unreleased |
| #12194 blank line after a caption | fixed on `main`, unreleased |

Those were all found by converting real articles, which is the useful form this spike took.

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

### What *all* images would cost (estimate, and it is not small)

Measured on a 1,600-article slice: **14 distinct image keys per article**, 9 % of them SVG. German
Wikipedia therefore references roughly **40-70 million distinct images** — fewer than 14 per
article because flags, icons and portraits are shared, more because the tail is long.

At the chosen rendition (700 px, d10, ~8 KB each):

| | keys | full files | 2 KB prefixes |
|---|---|---|---|
| 14 per article (upper) | 72 M | 580 GB | 144 GB |
| 10 per article (likely) | 51 M | 412 GB | 103 GB |
| 8 per article (heavy sharing) | 41 M | 329 GB | 82 GB |

Even with icons and SVGs pulling the mean down to 4-6 KB, "all images" lands in the **200-400 GB**
range — two orders of magnitude above the 7.6 GB that covers 94 % of read demand. For scale: the
text corpus is 1.6 KB per article, so all its images at this quality would be ~40 KB per article.

So "all images" is a pipeline limit rather than a budget. The honest shape is tiers: ship the head
(500k = 3.9 GB, or 986k = 7.6 GB) in full, and keep the tail **fetch-on-demand**, where an image
nobody opens costs nothing beyond its index entry.

### Splitting across files: yes, and the index is what costs

Asked whether the store can be one file per million images. It can, in three shapes, and the
measurements say which one to use:

| shape | mechanism | limit |
|---|---|---|
| several SQLite databases | `ATTACH` | **10 files** per connection (measured `MAX_ATTACHED=10`) |
| one index + N data files | key → (file, offset, length) lookup | none |
| packs (shipped unit) | range request per image | none |

An index for **1 M images costs 31 MB with a 63-bit hash key**, and 96 MB with the text key as
primary key (measured; 31 vs 96 bytes per image). Lookup is **8 µs**, so the router shape is free
at query time but not at storage: for all 51 M images the index alone would be 1.6 GB (hashed) or
4.9 GB (text). That is why the index belongs *inside each tier*, not in one global file.

Sizing: at 700 px the per-image cost is ~8 KB, so **1 M images = 8 GB** in one file — too large for
a phone download and awkward as an artifact. 200k images (~1.6 GB) or 100k (~800 MB) are better
units, which is what the tier numbering already assumes.

The *local* database stays one file: it is the writable cache, and the measured cost of writing
into it is 7.2 % overhead with 0.12 s to append 2 000 rows. Splitting the cache would add the
`ATTACH` limit and per-file overhead to buy nothing — the thing that benefits from splitting is
the shipped, read-only data.

### Where the popularity numbers come from, and what they do not say

The score is `pageviews(article) x decay(position)`, and **no part of it counts an image**. The
pageview dump counts requests for the *HTML page*, one row per wiki/title/access method; image
files are served from `upload.wikimedia.org` and never appear in it. So in the model every image
of an article counts once per article view, whether or not anyone scrolled to it.

That is wrong in a known direction: browsers lazy-load, so on a long article most images are
never requested at all. The decay curve is a stand-in for that — a guess about scroll depth, not a
measurement. Within one article an image also counts once even if it appears twice, because
ranking deduplicates a key at its first position.

The measured alternative exists: **mediacounts** records the actual transfers of every file from
`upload.wikimedia.org`, per day, keyed by the file path (the same shape `key_of()` already
normalises). Its own README is explicit about what it does and does not mean:

- counted: HTTP 200, and 206 where the range starts at `bytes=0-` — i.e. real transfers;
- **not** counted: 304 Not Modified, so a reader whose browser cached the image is invisible;
- counted although nobody saw it: Media Viewer prefetches whole sets of images;
- not available at all: position. The file it counts is the same file wherever it is used.

So the two sources answer different questions: mediacounts says *which pictures are actually
fetched and how often* (global, no position), pageviews say *which article is read* (per title, no
images). The improvement worth making is to join them: rank by measured transfers, keep position
for the lead-versus-body decision, and — best of all — **fit the decay curve** instead of guessing
it, by comparing, per position, the measured transfer count against article views on the same
articles. One day of mediacounts is 2.39 GB, which is a CI job, not a phone download.

### Ranking: two objectives, and they are not the same order

"Most viewed images" and "most articles get their first image" are different objectives, and a
single score cannot serve both. A popular article with fourteen images and a quiet one with a
single lead tie at any position-weighted score, and a pure score order spends the budget on the
popular article's body shots while the quiet article gets nothing.

So there are two orderings, both in `rank_images.py`:

- **`lead-first`** walks articles in view order and takes each one's *first* image before any
  article's second. This is the "every article anyone reads has its lead illustration" objective,
  and it is cheap: one image per article, so 4 GB covers ~500k articles.
- **`score`** sorts by demand and fills the remaining budget with whatever scores highest — the
  right pass *after* the leads are in, because the marginal lead of an unread article is worth
  less than a body image of an article everyone opens.

Three modelling choices matter more than the ordering itself:

1. **Shared images: sum, not max.** A flag or a portrait used by 10,000 articles serves all of
   their views; scoring it by its best single article (what the first version did) understates
   exactly the pictures a reader meets most often. `--aggregate sum` now counts them, with the
   per-article position decay so the same article cannot inflate a picture by repetition.
2. **Position decay should be steep, and measured.** 1/(1+k) gives the twelfth image 8 % of the
   lead. Real read depth is far shallower, so `--curve depth` exists as the pessimistic shape;
   the two must be compared on the metric, not argued about.
3. **Value per byte, not per image.** The budget is bytes: a 2 KB icon and a 40 KB photograph at
   the same score are not equally worth shipping, and the icon is twenty times cheaper per
   impression. Not implemented yet — sizes are only known after a fetch pass.

The deciding measurement is cheap and does not need the corpus to be built: run the ranking over
the merged corpus and print, for 4 / 20 / 40 GB, both `coverage()` numbers — share of image demand
and share of article views whose lead image is shipped. Four orderings (score/max, score/sum,
lead-first/max, lead-first/sum) × both curves is a table, not an opinion.

### The tier ladder: ten 4 GB packs cover 85 % of image demand

A 4 GB pack holds 524k images at 8 KB each. Since position decay sums equally across an article's
images, the share of image *demand* a prefix of the ranked stream covers equals the share of
pageviews of the articles those images belong to — computed from the real 6.26 M-title pageview
file, not modelled:

| packs | shipped | images | ~articles | share of views |
|---|---|---|---|---|
| 1 | 4 GB | 0.52 M | 37k | **52 %** |
| 2 | 8 GB | 1.05 M | 75k | 63 % |
| 3 | 12 GB | 1.57 M | 112k | 69 % |
| 5 | 20 GB | 2.62 M | 187k | 77 % |
| 8 | 32 GB | 4.19 M | 300k | 83 % |
| **10** | **40 GB** | **5.24 M** | 374k | **85 %** |

Two properties make this a good shape: the **first pack is already half the demand**, and **ten is
exactly the `ATTACH` ceiling**, so ten packs is the largest set a viewer can open in one
connection — a coincidence worth using rather than a limit to work around.

Caveats: image *sharing* (flags, portraits, icons) means 5.24 M distinct keys cover more articles
than 5.24 M / 14, so 85 % is a floor and ~88 % is realistic; the 14-images-per-article figure comes
from a 1,600-article slice. For scale, 40 GB is 4.5x the text corpus, and all 51 M images would
still be ~390 GB — which is why the ladder ends at 85 % and the tail is fetch-on-demand.

### Our own viewer, measured against aard2's feature list

aard2's own README is the spec. It runs **an embedded local HTTP server** and renders articles in
a WebView, loading remote content (images) according to a setting — so the architecture we need is
the one it already has, and the question is only whether to patch it or replace it.

| aard2 feature | who provides it for us | work |
|---|---|---|
| article rendering, in-article links | our server (markdown → HTML) | **done** |
| lookup, case/diacritic-insensitive | our server (FTS5) | **done** |
| math | KaTeX (currently from a CDN — must be vendored for offline) | small |
| images: from a local DB, web fallback | our server | ~3 days with the plan below |
| images: truncated preview, then grow | only our server can (libjxl via ctypes) | included above |
| bookmarks, history, text size, fullscreen, scroll-to-top, share, theming | **the browser** | nothing |
| volume-button scrolling, clipboard auto-paste | browser/none; nice-to-have | drop |
| multiple dictionaries, reorder, activate | one corpus per language, chosen by URL | drop |
| "when to load remote content" | a server setting (`--no-fetch`, Wi-Fi check) | tiny |
| random article | one route | trivial |

So implementing our own is **not** re-implementing aard2: roughly 40 % of its feature list is
browser chrome we should never write, and the parts that matter — articles, search, math — exist.
The one real piece is the image layer, and the reason to own the viewer is exactly that piece:
serving a prefix, decoding it when the client cannot, fetching the remainder by range, storing it
and falling back to the web are all *server* behaviours, and aard2's WebView can only be talked
into the first and the last of them (it has no JPEG XL decoder on Android).

What we drop, explicitly: dictionary management (one corpus per language), bookmarks/history UI
(the browser has them), text-size slider, fullscreen toggle, scroll-to-top button, volume-button
navigation, clipboard auto-paste, external-link long-tap sharing, Material You theming. What we
must not drop: **vendoring KaTeX** — the page currently references jsDelivr, so formulas fail
offline, which is the whole point of the corpus.

Patch aard2 instead? Feasible for "complete images from a local DB, web fallback": its local
server can answer `/img/<key>` from our SQLite. Not feasible for truncated previews without
bundling libjxl (JNI), which is a bigger job than the server routes that do it in Python.

### Separate image slob, referenced by a stable URI tag

Images should be **their own file**, so de, en and es share one copy — and the "hardcoded links"
objection has a clean answer, because a slob carries a name we choose:

- `slobj`'s `Slob.getURI()` returns the slob's **`uri` tag**, falling back to `slob:<file id>`;
- `slobber` resolves a request path as `/<slobId or uri>/<key>` and tries id first, then URI.

So the image slob is written with `w.tag("uri", "slob:slobindex-images")`, and article HTML in *any*
language references its blobs by an absolute path:

    <img src="/slob:slobindex-images/img/ab/abcd1234.jpg">

The key is already wiki-agnostic — `key_of()` strips the host and the `/wiki/` prefix — so the same
key exists in the shared file whichever language asks for it. The reader opens the image slob once;
it appears as a dictionary whose index has no article titles, so lookup never matches it and it can
be turned off.

**The writer exists.** `itkach/slob` (Python, 128 KB, "data store for Aard 2") provides
`slob.create(name, compression=…)`, `w.add(blob, *keys, content_type=…)`, `w.add_alias()` and
`w.tag()`. Not on PyPI, so it is vendored — but no format work is needed, and my earlier estimate of
"a day or two for a writer" was wrong.

What the pipeline becomes:

1. **select** images by our metric to a byte budget (exists);
2. **fetch + recompress** each to the chosen rendition (exists);
3. **write** `images.slob`: one blob per image, `content_type` from the format, keys
   `img/<key-with-slashes>`, `uri` tag as above;
4. **rewrite** the language slobs: read each article blob, replace
   `<img src="http://upload.wikimedia.org/…">` with `/slob:slobindex-images/img/<key>`, write a new
   slob with the same index and tags;
5. readers open two files in aard2 — the language slob and the images — and every language reuses
   the same image file.

Open details to verify in the first experiment (hours, not days): that `:` in a path segment
survives slobber's URL-decoding, that aard2 treats `/slob:…` as root-relative, and that a slob whose
index holds only image keys is accepted (else add one dummy title).

Progressive decoding is dropped: 12-16 KB renditions, unreliable 2 KB decodes, nothing a warm cache
rewards. And because aard2's lookup is the slob's **title index**, this route also drops the
body-text FTS — the 5.5 GB that makes us 2.28x the reference dataset and the only part of that gap
that was a choice.

### Tiers: several image slobs, each a rank band, chosen by the reader

The reader decides how many local images to own; the store is delivered as an ordered ladder of
files, each ~4 GB:

    images-00.slob   uri=slob:slobindex-images-00   ranks 1 … 380k
    images-01.slob   uri=slob:slobindex-images-01   ranks 380k … 760k
    images-02.slob   …

Two consequences follow, and one of them changes how the ranking is built:

**The order must be language-independent.** Tiers are shared files, so `images-00.slob` has to
contain the same pictures whichever language asks. That means the score is aggregated **across all
languages we publish** — sum over languages of pageviews x position decay, keyed by the image key —
not the per-language ranking `rank_images.py` produces today. One pass per language accumulates the
scores into a single map, then one total order (score, then key) is cut into bands. Without this,
de's tier 0 and en's tier 0 would overlap and a two-language reader would download the popular
pictures twice.

**Each image reference names its own tier.** Since a key lands in exactly one band, the rewrite
writes that band's URI:

    <img src="/slob:slobindex-images-01/img/ab/abcd1234.jpg">

so within one article the images may come from different files, and the article text does not
depend on how many tiers a reader owns. Anything ranked below the published bands keeps its
original Wikimedia URL and loads remotely (or not), exactly as before.

**Cutting.** Bands are cut by image *count* derived from the target size (4 GB / ~11 KB ≈ 380k
images), because bytes are only known after encoding; the manifest reports the real size per tier.
A band is filled in rank order, so "the first 4 GB" is genuinely the most valuable 4 GB, and
skipping a band is meaningful (a reader with 0 and 2 but not 1 is unusual but not broken).

Metadata per slob: the `uri` tag above plus `count` and the rank range, so a UI can say "Images 1-2 ·
7.6 GB · 94 % of image views" without parsing the file.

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
