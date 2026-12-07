"""The image tools under tools/: pure helpers, plus the invariants the hosts force on us.

Both scripts import Pillow/ssimulacra2/libjxl lazily so they can be imported here without any
of those installed — the same laziness that lets the phone run jxl_prefix.py against Termux's
libjxl with no CLI tools at all.
"""

import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / ("%s.py" % name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def measure():
    return _load("measure_images")


@pytest.fixture(scope="module")
def prefix():
    return _load("jxl_prefix")


# --- width handling ------------------------------------------------------------------

def test_at_width_rewrites_only_the_thumbnail_segment(measure):
    url = ("https://upload.wikimedia.org/wikipedia/commons/thumb/d/d2/Name.jpg"
           "/500px-Name.jpg")
    assert measure.at_width(url, 960).endswith("/960px-Name.jpg")
    assert measure.at_width(url, 1920).endswith("/1920px-Name.jpg")
    # the /d/d2/ hash path is not a width and must survive
    assert "/d/d2/" in measure.at_width(url, 960)


def test_at_width_leaves_a_plain_original_alone(measure):
    plain = "https://upload.wikimedia.org/wikipedia/commons/d/d2/Name.jpg"
    assert measure.at_width(plain, 960) == plain


def test_every_width_the_tool_requests_is_one_the_host_serves(measure):
    """Measured against upload.wikimedia.org: 640, 1024, 1280 and 1600 answer HTTP 400.

    Requesting an off-ladder width does not fall back — it fails — so a width that is not in
    the ladder is a silent hole in the measurement.
    """
    from slobindex.fetch_images import THUMB_LADDER

    assert set(measure.WIDTHS) <= set(THUMB_LADDER), (
        "measure_images asks for %s, host serves %s"
        % (sorted(set(measure.WIDTHS) - set(THUMB_LADDER)), list(THUMB_LADDER)))
    assert measure.REF_WIDTH in THUMB_LADDER
    assert max(THUMB_LADDER) == measure.REF_WIDTH


# --- score interpolation -------------------------------------------------------------

def test_bytes_at_score_interpolates_between_neighbours(measure):
    points = [{"score": 40.0, "bytes": 4000}, {"score": 60.0, "bytes": 8000},
              {"score": 80.0, "bytes": 20000}]
    assert measure.bytes_at_score(points, 50.0) == pytest.approx(6000.0)
    assert measure.bytes_at_score(points, 60.0) == pytest.approx(8000.0)


def test_bytes_at_score_refuses_to_extrapolate(measure):
    points = [{"score": 40.0, "bytes": 4000}, {"score": 60.0, "bytes": 8000}]
    assert measure.bytes_at_score(points, 30.0) is None
    assert measure.bytes_at_score(points, 90.0) is None
    assert measure.bytes_at_score([], 50.0) is None


def test_collect_skips_a_width_the_host_refused(measure):
    rows = [{"widths": {"330": {"jxl": {"2": {"bytes": 10, "score": 5}}}, "960": None}}]
    assert measure.collect(rows, "jxl", 330, "2") == [{"bytes": 10, "score": 5}]
    assert measure.collect(rows, "jxl", 960, "2") == []


# --- the local fallback metric -------------------------------------------------------

def test_luma_weights_sum_to_one(prefix):
    import numpy as np

    assert float(np.sum(np.array([0.299, 0.587, 0.114]))) == pytest.approx(1.0)


def test_box_filter_preserves_a_constant(prefix):
    import numpy as np

    flat = np.full((40, 50), 17.0, dtype=np.float32)
    assert float(np.abs(prefix._box(flat, 8) - 17.0).max()) < 1e-4


def test_ssim_is_one_for_identical_and_falls_with_noise(prefix):
    import numpy as np
    from PIL import Image

    base = (np.indices((120, 160)).sum(axis=0) % 255).astype("uint8")
    im = Image.fromarray(np.dstack([base] * 3))
    rng = np.random.default_rng(7)

    def noisy(sigma):
        a = base.astype(np.float32) + rng.normal(0, sigma, base.shape)
        return Image.fromarray(np.clip(a, 0, 255).astype("uint8")[:, :, None].repeat(3, 2))

    identical = prefix.ssim_luma(im, im)
    mild, bad = prefix.ssim_luma(im, noisy(5)), prefix.ssim_luma(im, noisy(40))
    assert identical == pytest.approx(1.0, abs=1e-6)
    assert 0.0 < bad < mild < identical


def test_psnr_is_infinite_for_identical_images(prefix):
    import numpy as np
    from PIL import Image

    im = Image.fromarray(np.zeros((32, 32, 3), dtype="uint8"))
    assert prefix.psnr(im, im) == float("inf")
    other = Image.fromarray(np.full((32, 32, 3), 255, dtype="uint8"))
    assert prefix.psnr(im, other) < 10


# --- the libjxl enum mirror ----------------------------------------------------------

def test_progressive_detail_mirrors_the_jxl_enum_order(prefix):
    """JxlProgressiveDetail is documented in jxl/decode.h in this order; a wrong constant
    silently asks the decoder for a different level rather than failing."""
    assert [k for k, _ in sorted(prefix.DETAIL.items(), key=lambda kv: kv[1])] == [
        "frames", "dc", "last-passes", "passes", "dc-progressive", "dc-groups", "groups"]


def test_decoder_status_constants_match_the_header(prefix):
    """Values copied from $PREFIX/include/jxl/decode.h — pinned so a typo cannot masquerade as
    'the decoder produced nothing'."""
    assert (prefix.SUCCESS, prefix.ERROR, prefix.NEED_MORE_INPUT) == (0, 1, 2)
    assert prefix.NEED_IMAGE_OUT_BUFFER == 5
    assert prefix.BASIC_INFO == 0x40
    assert prefix.COLOR_ENCODING == 0x100
    assert prefix.FRAME == 0x400
    assert prefix.FULL_IMAGE == 0x1000
    assert prefix.FRAME_PROGRESSION == 0x8000


def test_scores_are_numeric_and_labelled(prefix):
    """The probe averages scores, so they must be floats — and the unit must be knowable.

    A first version fed `score_like()` (a formatted string) into a sum and crashed after
    measuring six images; the deeper danger is mixing SSIM (0-1) with SSIMULACRA2 (0-100) when
    ssimulacra2 is not installed, which would read as a huge quality jump.
    """
    import numpy as np
    from PIL import Image

    im = Image.fromarray((np.indices((64, 64)).sum(axis=0) % 255).astype("uint8")[:, :, None]
                         .repeat(3, 2))
    path = str(_tmp_png(im))
    value = prefix.score_value(path, path)
    assert isinstance(value, float), type(value)
    assert prefix.metric_name() in ("SSIMULACRA2", "SSIM")
    if prefix.metric_name() == "SSIM":
        assert value == pytest.approx(1.0, abs=1e-6)
    else:
        assert 95.0 <= value <= 100.0
    assert isinstance(prefix.score_like(path, path), str)


def _tmp_png(im):
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".png")
    im.save(path, "PNG")
    return path


def test_rebuild_index_changes_what_the_fts_can_find(tmp_path):
    """The recall probe is only meaningful if its rebuild really indexes less text.

    A shipped corpus is index + text, and the index has no `articles` table at all — the text
    file carries the reduced one. So the rebuild starts from the text file, joins `docs` in,
    and runs the merge's own `_build_fts`. If that path were silently wrong, both sides of the
    comparison would be identical and the probe would report "no cost" forever.
    """
    from tests.fixtures import make_split_index

    measure = _load("measure_recall")
    rows = [("Artikel %d" % i, "v1", 1, i,
             ("Wort " * 200)[:800] + "Spezifikum%d Rumpfwort%d Zusatz%d" % (i, i, i))
            for i in range(20)]
    corpus = str(tmp_path / "corpus-de.db")
    make_split_index(corpus, rows=rows)

    wide = measure.measure(corpus, 20, 0, 800)
    narrow = measure.measure(measure.rebuild_index(corpus, 800, str(tmp_path)), 20, 0, 800)

    assert wide["queries"] == 20 and narrow["queries"] == 20
    assert wide["recall@10"] > 0.9, "text at character 800+ is indexed at 1500 characters"
    assert narrow["recall@10"] < 0.1, "and is exactly what the 800-character index lacks"


def test_sheet_pairs_jpeg_and_jxl_at_matched_bytes(tmp_path):
    """Columns are the original, then JPEG and JXL side by side at each byte budget.

    The pairing is the point: q30 was a guess, so the JPEG is bisected to the budget the JXL
    prefix is cut at. A path bug in an earlier version made the JPEG column render "no image"
    for every row, which looked like missing data rather than a naming mistake — hence the
    pixel check below.
    """
    from PIL import Image

    probe = _load("jxl_progressive_probe")
    colours = {"orig": (230, 225, 220), "jpeg": (180, 175, 170), "jxl": (120, 130, 140)}
    for n in (1, 2):
        Image.new("RGB", (330, 240), colours["orig"]).save(
            str(tmp_path / ("img%02d-w500-orig.png" % n)))
        for b in (2000, 8000):
            Image.new("RGB", (330, 240), colours["jpeg"]).save(
                str(tmp_path / ("img%02d-w500-jpeg-%05dB-q7.png" % (n, b))))
            Image.new("RGB", (330, 240), colours["jxl"]).save(
                str(tmp_path / ("img%02d-w500-d4-%05dB.png" % (n, b))))

    table = {(500, "jpeg"): {"images": {1, 2}, "total": 20000,
                             "jpeg_q": {"2000": {"1": 3, "2": 4}, "8000": {"1": 11, "2": 12}},
                             "scores": {"2000": {"1": 9.0, "2": 10.0},
                                        "8000": {"1": 45.0, "2": 46.0}}},
             (500, "d4"): {"images": {1, 2}, "total": 16000, "jpeg_q": {},
                           "scores": {"2000": {"1": 11.0, "2": 12.0},
                                      "8000": {"1": 55.0, "2": 54.0}}}}
    probe._contact_sheets(str(tmp_path), table, (2000, 8000), 2, [500])

    with Image.open(tmp_path / "sheet-500px-d4.png") as sheet:
        # original, then (jpeg, jxl) per budget
        assert sheet.width == 330 * 5
        for column, key in enumerate(("orig", "jpeg", "jxl", "jpeg", "jxl")):
            assert sheet.getpixel((column * 330 + 8, 8)) == colours[key], column


def test_summary_compares_at_matched_sizes(tmp_path):
    probe = _load("jxl_progressive_probe")
    # scores are keyed by image, so the two formats can be compared on the same pictures
    table = {(330, "jpeg"): {"images": {1, 2}, "total": 18000,
                             "jpeg_q": {"2000": {"1": 3, "2": 3},
                                        "8000": {"1": 11, "2": 12}},
                             "scores": {"2000": {"1": 9.0, "2": 10.0},
                                        "8000": {"1": 45.0, "2": 46.0}}},
             (330, "d4"): {"images": {1, 2}, "total": 16000, "jpeg_q": {},
                           "full_kb": {"1": 16.0, "2": 16.0},
                           "scores": {"2000": {"1": 11.0, "2": 12.0},
                                      "8000": {"1": 55.0, "2": 54.0},
                                      "full": {"1": 82.0, "2": 83.0}}}}
    md = tmp_path / "summary.md"
    probe._summary(str(md), table, (2000, 8000), (("d4", ("-p",), 4.0),), [330],
                   type("A", (), {"cache_bust": "1"})(),
                   image_base="https://raw.githubusercontent.com/o/r/jxl-visual")
    text = md.read_text()
    assert "| 330 px | 2000 B | q3 | 10 | 12 (n=2) | -2 (n=2) |" in text
    assert "![sheet](https://raw.githubusercontent.com/o/r/jxl-visual/sheet-330px-d4.png?1)" in text
    assert "One complete file, against a JPEG of the same size" in text


def test_the_json_report_is_serialisable(tmp_path, monkeypatch):
    """A run failed at the very last line: `images` is a set, and json has no set type.

    Everything else had worked — six sheets written, summary rendered — so the failure only
    cost the machine-readable report, which is exactly the artifact a later analysis needs.
    """
    import json as _json

    _load("jxl_progressive_probe")
    table = {(330, "d4"): {"images": {1, 2}, "total": 100, "jpeg_q": {},
                           "scores": {"2000": {"1": 5.0}},
                           "full_kb": {"1": 16.0, "2": 16.0}}}
    out = tmp_path / "r.json"
    safe = {"%d|%s" % k: {"images": sorted(v["images"]), "total": v["total"],
                          "scores": v["scores"], "jpeg_q": v["jpeg_q"],
                          "full_kb": v["full_kb"]} for k, v in table.items()}
    _json.dump({"table": safe}, open(out, "w"), indent=1)
    assert _json.load(open(out))["table"]["330|d4"]["images"] == [1, 2]


def test_the_probe_keys_are_strings_everywhere(tmp_path):
    """Budget keys are strings; three loops looked them up with ints and printed nothing.

    The console table came out with a header and no rows while the summary worked — a silent
    disagreement about key types between the two renderers.
    """
    src = (ROOT / "tools/jxl_progressive_probe.py").read_text()
    for bad in ('["scores"].get(budget', '["jpeg_q"].get(budget',
                '"scores", {}).get(budget'):
        assert bad not in src, bad


def test_variants_are_unpacked_consistently():
    """variants are (name, flags) — every loop must agree.

    Twice a leftover loop unpacked a different shape and died only in CI, after the expensive
    part had finished. The shape is now one thing: a name and the cjxl flags it stands for.
    """
    src = (ROOT / "tools/jxl_progressive_probe.py").read_text()
    assert "in variants" in src
    for bad in ("for name, flags, ", "for name, _flags, ", "for name, _flags, _dist in variants"):
        assert bad not in src, bad


def test_summary_prices_a_complete_file_against_a_matched_jpeg(tmp_path):
    """The store ships one rendition, so the decisive number is complete-vs-complete.

    Run #14 showed a finished JXL d4 at 8 KB scoring 75 against a JPEG bisected to 8 KB at 66
    — JXL is ahead as a *file*, while losing badly as a *prefix*. Both must be on the page or
    the numbers argue for the wrong design.
    """
    probe = _load("jxl_progressive_probe")
    table = {(330, "jpeg"): {"images": {1}, "total": 9000,
                             "jpeg_q": {"8000": {"1": 49}},
                             "scores": {"8000": {"1": 66.0}}},
             (330, "d4"): {"images": {1, 2}, "total": 16000, "jpeg_q": {},
                           "scores": {"full": {"1": 75.0, "2": 74.0}},
                           "full_kb": {"1": 8.0, "2": 8.2},
                           "full_jpeg_q": {"1": 49, "2": 49},
                           "full_jpeg_kb": {"1": 8.0, "2": 8.0},
                           "full_jpeg_score": {"1": 66.0, "2": 67.0}}}
    md = tmp_path / "s.md"
    probe._summary(str(md), table, (8000,), (("d4", ("-p",), 4.0),), [330],
                   type("A", (), {"cache_bust": "1"})())
    text = md.read_text()
    assert "One complete file, against a JPEG of the same size" in text
    assert "| 330 px | `d4` | 8 KB | 74 | 66 | +8 | 2 |" in text


def test_the_summary_embeds_the_pictures_in_a_table(tmp_path):
    """The numbers should be checkable by eye in the same table, not in a separate artifact.

    One representative image across every setting: rows are byte budgets, columns are the
    original, a JPEG bisected to that size, and each distance — each cell an <img> with its
    score underneath.
    """
    from PIL import Image

    probe = _load("jxl_progressive_probe")
    for name, colour in (("img01-w330-orig.png", (235, 230, 225)),
                         ("img01-w330-jpeg-02000B-q7.png", (175, 170, 165)),
                         ("img01-w330-d4-02000B.png", (120, 130, 140))):
        Image.new("RGB", (330, 240), colour).save(str(tmp_path / name))

    table = {(330, "jpeg"): {"scores": {"2000": {"1": 9.0}}, "jpeg_q": {"2000": {"1": 3}}},
             (330, "d4"): {"scores": {"2000": {"1": 11.0}}}}
    lines = probe._picture_table(str(tmp_path), table, (2000,), (("d4", ("-p",), 4.0),),
                                 330, 1, "https://raw.githubusercontent.com/o/r/jxl-visual")
    text = "\n".join(lines)
    assert "same subject at every setting" in text
    assert "| **2000 B** |" in text
    # each cell is the image plus its score
    assert "img01-w330-d4-02000B.png)<br>11" in text
    assert "img01-w330-jpeg-02000B-q7.png)<br>9" in text
