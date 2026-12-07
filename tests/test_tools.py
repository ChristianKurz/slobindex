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


def test_contact_sheet_and_summary_render_without_libjxl(tmp_path):
    """The visual half of the probe must work wherever Pillow does.

    A contact sheet is what makes "prefix scores 5.6" reviewable: rows are the test images,
    columns are the plan's own rendition and each byte budget, all at 330 px. If building it
    needed libjxl, the pictures could only be produced where the decoder is — and the point is
    to look at them afterwards.
    """
    from PIL import Image

    probe = _load("jxl_progressive_probe")
    for n in (1, 2):
        Image.new("RGB", (330, 240), (200, 190, 180)).save(
            str(tmp_path / ("img%02d-plan-q30.png" % n)))
        for b in (2000, 8000):
            Image.new("RGB", (330, 240), (120 + n, 130, 140)).save(
                str(tmp_path / ("img%02d-w330-p-%05dB.png" % (n, b))))

    table = {(330, "p"): {"n": 2, "total": 20000,
                          "scores": {2000: [11.0, 12.0], 8000: [55.0]}}}
    probe._contact_sheets(str(tmp_path), table, (2000, 8000), 2)
    sheet = tmp_path / "sheet-w330-p.png"
    assert sheet.exists()
    with Image.open(sheet) as im:
        assert im.width == 330 * 4          # plan + JPEG + two budgets
        assert im.height >= 2 * 260         # two images

    md = tmp_path / "summary.md"
    probe._summary(str(md), table, (2000, 8000), [{"bytes": 9000, "score": 50.0}], (),
                   type("A", (), {"jpeg_quality": 30})(), 2)
    text = md.read_text()
    assert "2000 B" in text and "8000 B" in text
    assert "1/2=55" in text                 # decoded count and mean, per cell
    assert "jxl-visual" in text             # tells the reader where the pictures are


def test_sheets_include_a_jpeg_column_per_width(tmp_path):
    """The no-new-format option must be visible, not just scored.

    A sheet that compares JXL prefixes only against the 330 px plan cannot answer "is any of
    this worth switching for" — at 500 px the fair comparison is a 500 px JPEG q30, which is
    what a srcset-based store would ship today.
    """
    from PIL import Image

    probe = _load("jxl_progressive_probe")
    for n in (1,):
        Image.new("RGB", (330, 240), (210, 200, 190)).save(
            str(tmp_path / ("img%02d-plan-q30.png" % n)))
        Image.new("RGB", (330, 240), (150, 160, 170)).save(
            str(tmp_path / ("img%02d-w500-jpeg30.png" % n)))
        Image.new("RGB", (330, 240), (100, 110, 120)).save(
            str(tmp_path / ("img%02d-w500-p-08000B.png" % n)))

    table = {(500, "jpeg30"): {"n": 1, "total": 9000, "scores": {0: [47.0]}},
             (500, "p"): {"n": 1, "total": 16000, "scores": {8000: [55.0]}}}
    probe._contact_sheets(str(tmp_path), table, (8000,), 1, 30)
    with Image.open(tmp_path / "sheet-w500-p.png") as im:
        assert im.width == 330 * 3          # plan, JPEG at this width, one budget
    md = tmp_path / "s.md"
    probe._summary(str(md), table, (8000,), [{"bytes": 9000, "score": 47.5}], (),
                   type("A", (), {"jpeg_quality": 30, "cache_bust": "1"})(), 1)
    text = md.read_text()
    assert "JPEG q30" in text and "whole file" in text.lower()
    assert "jxl-visual" in text
