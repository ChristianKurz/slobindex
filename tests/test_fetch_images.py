"""Image URL plumbing: stable keys, thumbnail rewriting, and the served width ladder."""

import pytest

from slobindex.fetch_images import THUMB_LADDER, key_of, ladder_width, shrink_url, size_of

THUMB = ("http://thumb.wikimedia.org/wikipedia/commons/thumb/d/d2/Name.jpg"
         "/960px-Name.jpg")
PLAIN = "https://upload.wikimedia.org/wikipedia/commons/d/d2/Name.jpg"


def test_ladder_only_contains_widths_wikimedia_actually_serves():
    """The ladder is not a preference list: anything not on it is an HTTP 400.

    Measured 2026-12-06 on upload.wikimedia.org by requesting 20..2560px of one Commons file
    (HEAD, spaced out because the host throttles): 640, 1024, 1280 and 1600 were refused,
    1920 worked. A guessed width therefore fails at fetch time rather than snapping, which is
    why the constant is asserted against what the server answered.
    """
    measured_accepted = {40, 60, 120, 250, 330, 500, 960, 1920}
    assert set(THUMB_LADDER) == measured_accepted
    assert list(THUMB_LADDER) == sorted(THUMB_LADDER)


def test_the_widest_rendition_is_available():
    """Encoding from a wider source and downscaling beats encoding at display width, so the
    ladder has to reach past the phone's 330-400 px, and 1920 is where it stops."""
    assert max(THUMB_LADDER) == 1920


@pytest.mark.parametrize("want,expect", [
    (1000, 960),    # not 1024: refused
    (1600, 960),    # not 1280: also refused
    (1920, 1920),
    (400, 330),
    (1, 40),        # below the ladder, snap up to the smallest served width
])
def test_a_width_off_the_ladder_snaps_to_a_served_one(want, expect):
    assert ladder_width(want) == expect


def test_key_is_stable_across_widths():
    """The same picture at two sizes must share one key, or the store duplicates it."""
    assert key_of(THUMB) == key_of(THUMB.replace("960px-", "120px-"))
    assert key_of(THUMB) == key_of(THUMB + "?utm_source=x&utm_content=y")


def test_key_is_stable_across_hosts():
    """thumb.wikimedia.org (the URL form in old dumps), upload.wikimedia.org and any
    language subdomain all name the same file."""
    assert key_of(THUMB) == key_of(
        "https://upload.wikimedia.org/wikipedia/commons/thumb/d/d2/Name.jpg/330px-Name.jpg")
    assert key_of(PLAIN).endswith("d/d2/Name.jpg")


def test_shrink_url_rewrites_a_thumb_and_keeps_the_name():
    out = shrink_url(THUMB, 330)
    assert out.endswith("/330px-Name.jpg")
    assert "960px-" not in out
    assert out.startswith("http")


def test_shrink_url_snaps_an_off_ladder_request():
    assert shrink_url(THUMB, 1000).endswith("/960px-Name.jpg")


def test_shrink_url_leaves_a_non_rasterisable_original_alone():
    """A plain .svg cannot be turned into a thumb URL by guessing the extension, and the
    reader caps it with the <img> width instead."""
    assert shrink_url("https://upload.wikimedia.org/wikipedia/commons/d/d2/Logo", 330) \
        == "https://upload.wikimedia.org/wikipedia/commons/d/d2/Logo"


@pytest.mark.parametrize("name,expect_ext", [
    ("Name.jpg", "jpg"),     # a .jpg source stays .jpg
    ("Name.jpeg", "jpeg"),
    ("Name.png", "png"),
    ("Name.gif", "gif"),
    ("Name.webp", "webp"),
    ("Logo.svg", "png"),     # rasterised by Wikimedia, delivered as png
    ("Scan.tif", "png"),
])
def test_shrink_url_of_a_plain_original_keeps_the_source_extension(name, expect_ext):
    """Measured: asking for 330px-Name.png on a .jpg original is HTTP 400, and a JPEG
    rendition is served as 330px-Name.jpg. Getting this wrong 400s every article that links an
    original rather than a thumbnail."""
    plain = "https://upload.wikimedia.org/wikipedia/commons/d/d2/" + name
    out = shrink_url(plain, 330)
    assert out.endswith("/330px-%s.%s" % (name.rsplit(".", 1)[0], expect_ext)), out


def test_size_of_reads_the_width_segment():
    assert size_of(THUMB) == 960
    assert size_of(PLAIN) == 0


@pytest.mark.parametrize("want,served", [(330, 330), (500, 500), (640, 960), (800, 960),
                                         (900, 960), (1000, 1920), (2000, 1920)])
def test_a_width_between_ladder_steps_is_fetched_from_the_next_step_up(want, served):
    """640/720/800 are not served — measured, HTTP 400 — so the picture has to be downscaled
    locally from the next step up. That is also what the store would do, so supporting an
    arbitrary encode width costs nothing."""
    from slobindex.fetch_images import source_width

    assert source_width(want) == served


def test_an_svg_is_kept_only_while_it_costs_no_more_than_a_typical_image():
    """Copy the SVG — it is sharp at any DPR — but rasterise the monsters.

    Measured on corpus images: a flag is 193 B as SVG against 713 B as a 500px raster, while a
    map with embedded bitmaps is 38.5 KB against 0.5 KB (82x). Keeping every SVG would put those
    outliers into the byte budget for no benefit the reader can see.
    """
    from slobindex.fetch_images import SVG_CAP_BYTES, svg_is_cheap

    assert svg_is_cheap(200)                       # a simple flag
    assert svg_is_cheap(SVG_CAP_BYTES)
    assert not svg_is_cheap(SVG_CAP_BYTES + 1)     # rasterise instead
    assert not svg_is_cheap(38_500)
