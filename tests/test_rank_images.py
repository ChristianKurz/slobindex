"""Ranking decides which ~19 % of images the store ships, so the ordering rules are tested.

score = views(article) * decay(position) — the lead image of a popular article must beat the
second image of the same article, which must beat the lead image of an unread one.
"""

import pytest

from slobindex.build.rank_images import coverage, decay, estimate_bytes, load_views, rank
from tests.fixtures import make_split_index

IMG = "https://upload.wikimedia.org/wikipedia/commons/%s/%s/%s"


def _corpus(tmp_path, rows):
    path = str(tmp_path / "corpus-de.db")
    make_split_index(path, rows=rows)
    return path


def _views(tmp_path, pairs):
    path = tmp_path / "views.tsv"
    path.write_text("".join("%s\t%d\n" % p for p in pairs), encoding="utf-8")
    return load_views(str(path))


ROWS = [
    ("Bauhaus", "v", 1, 1,
     "![Lead](%s)\nbody\n![Body](%s)" % (IMG % ("a", "aa", "Lead.jpg"),
                                         IMG % ("b", "bb", "Body.jpg"))),
    ("Winzling", "v", 1, 2, "![Only](%s)" % (IMG % ("c", "cc", "Only.png"),)),
]


def test_lead_image_outranks_a_body_image_of_the_same_article(tmp_path):
    ranked = rank(_corpus(tmp_path, ROWS), _views(tmp_path, [("Bauhaus", 1000)]))
    assert [r[3].rsplit("/", 1)[1] for r in ranked] == ["Lead.jpg", "Body.jpg"]
    assert ranked[0][0] == pytest.approx(1000.0)
    assert ranked[1][0] == pytest.approx(500.0)


def test_a_popular_article_beats_an_unread_one(tmp_path):
    ranked = rank(_corpus(tmp_path, ROWS), _views(tmp_path, [("Bauhaus", 3), ("Winzling", 900)]))
    assert ranked[0][3].endswith("Only.png")


def test_an_article_without_views_contributes_nothing(tmp_path):
    """Pageviews are the demand signal; an article missing from the file is unknown demand,
    and inventing a default would swamp the ranking with unread stubs."""
    ranked = rank(_corpus(tmp_path, ROWS), _views(tmp_path, [("Bauhaus", 10)]))
    assert all("Only.png" not in r[3] for r in ranked)


def test_an_image_reused_by_several_articles_keeps_its_best_score(tmp_path):
    shared = IMG % ("s", "ss", "Shared.jpg")
    rows = [("Kleines", "v", 1, 1, "![A](%s)" % shared),
            ("Grosses", "v", 1, 2, "![B](%s)" % shared)]
    ranked = rank(_corpus(tmp_path, rows), _views(tmp_path, [("Kleines", 5), ("Grosses", 700)]))
    assert len(ranked) == 1                     # one key, stored once
    assert ranked[0][0] == pytest.approx(700.0)


def test_images_are_counted_at_their_first_position_only(tmp_path):
    """An image that appears twice in one article must not also earn a second, decayed entry."""
    dup = IMG % ("d", "dd", "Dup.jpg")
    rows = [("Artikel", "v", 1, 1, "![1](%s)\n![2](%s)" % (dup, dup))]
    ranked = rank(_corpus(tmp_path, rows), _views(tmp_path, [("Artikel", 100)]))
    assert len(ranked) == 1
    assert ranked[0][2] == 0                    # position 0, not 1


@pytest.mark.parametrize("curve,second", [("lead", 0.5), ("flat", 1.0), ("lead-only", 0.0)])
def test_the_decay_curve_is_explicit(curve, second):
    assert decay(0, curve) == 1.0
    assert decay(1, curve) == pytest.approx(second)


def test_estimate_prefers_a_measured_size_over_the_policy_constant():
    url = IMG % ("e", "ee", "Known.jpg")
    assert estimate_bytes(url, {}) == 9216                       # policy: q30 JPEG at 330px
    assert estimate_bytes(url, {"commons/e/ee/Known.jpg": 4321}) == 4321
    assert estimate_bytes(IMG % ("f", "ff", "Pic.png"), {}) == 6144   # PNG stays PNG


def test_views_parser_ignores_junk_and_normalises_titles(tmp_path):
    path = tmp_path / "v.tsv"
    path.write_text("Bauhaus\t12\nbroken line\nLeer\t\nTiger\t9\n", encoding="utf-8")
    views = load_views(str(path))
    assert views == {"bauhaus": 12, "tiger": 9}


def test_the_order_is_total_and_reproducible(tmp_path):
    """Publishing is append-only: tranche N fills from where N-1 stopped.

    If two images tie on score and the order between them is arbitrary, a later run can swap
    them — and then an image published in tranche 1 belongs in tranche 2, which means rewriting
    published packs. Sorting by (score, key) makes the order total, so the same corpus always
    produces the same list.
    """
    tied = [("Bauhaus", "v", 1, 1, "![a](%s)" % (IMG % ("a", "aa", "Zebra.jpg"),)),
            ("Winzling", "v", 1, 2, "![b](%s)" % (IMG % ("b", "bb", "Alpha.jpg"),))]
    corpus = _corpus(tmp_path, tied)
    views = _views(tmp_path, [("Bauhaus", 100), ("Winzling", 100)])   # identical scores

    first = rank(corpus, views)
    second = rank(corpus, views)
    assert [r[4] for r in first] == [r[4] for r in second], "same corpus, same order"
    assert len(first) == 2
    assert first[0][0] == first[1][0], "the scores really are tied"
    # the tie is broken by key, so the keys come out ascending regardless of input order
    keys = [r[4] for r in first]
    assert keys == sorted(keys), keys


def test_the_segment_cache_holds_one_segment_not_all_of_them(tmp_path):
    """Ranking must not accumulate decompressed segments.

    Rows arrive ordered by segment, so one is enough. The dict version held ~6 GB on the real
    corpus (5.1 M articles, ~5,000 segments of ~1.2 MB) and the image build was OOM-killed at
    16 GB before writing a pack — a failure that a small fixture cannot reproduce by size, only
    by shape: the code must not keep a growing dict.
    """
    import inspect

    from slobindex.build import rank_images

    src = inspect.getsource(rank_images.article_images)
    assert "cache[seg]" not in src and "cache.get(seg)" not in src, src
    assert "seg_now" in src


def _two_articles(rows=None):
    """A popular article with many images and a quiet one with a single lead."""
    return rows or [
        ("Vielgelesen", "v", 1, 1,
         "\n".join("![b%d](%s)" % (i, IMG % ("a", "%02d" % i, "Body%d.jpg" % i))
                   for i in range(6))),
        ("Wenig", "v", 1, 2, "![lead](%s)" % (IMG % ("b", "bb", "Quiet.jpg"),)),
    ]


def test_lead_first_gives_quiet_articles_their_first_image(tmp_path):
    """The two objectives differ: demand coverage and article coverage.

    Sorting purely by score spends the whole budget on the popular article's body images; a
    reader of the quiet article gets nothing. `lead-first` walks articles in view order and takes
    each one's first image before any article's second, which covers far more articles for the
    same bytes — that is the "most articles get their first image" objective.
    """
    views = _views(tmp_path, [("Vielgelesen", 10_000), ("Wenig", 500)])
    corpus = _corpus(tmp_path, _two_articles())

    by_score = rank(corpus, views, strategy="score")
    by_lead = rank(corpus, views, strategy="lead-first")
    assert by_score[0][1] == 10_000 and by_score[1][1] == 10_000

    # with room for two images the score order takes two body images of the popular article
    assert [r[2] for r in by_score[:2]] == [0, 1]
    cheap = coverage(by_score, views, 2 * 8192)
    better = coverage(by_lead, views, 2 * 8192)
    assert better[1] > cheap[1], "lead-first must cover more articles"

    # and the quiet article's only image is in the lead-first order before the popular body ones
    keys = [r[4] for r in by_lead]
    assert keys.index("commons/b/bb/Quiet.jpg") < keys.index("commons/a/01/Body1.jpg")


def test_sum_aggregation_counts_every_article_that_uses_an_image(tmp_path):
    """A flag on 10,000 articles is worth 10,000 articles, not the best one of them.

    `max` (the original) scored a shared image by its most-viewed article, which understates
    exactly the pictures that a reader meets most often.
    """
    shared = IMG % ("s", "ss", "Shared.jpg")
    rows = [("Popular", "v", 1, 1, "![x](%s)" % shared),
            ("Mittel", "v", 1, 2, "![y](%s)" % shared),
            ("Leise", "v", 1, 3, "![z](%s)" % shared)]
    corpus = _corpus(tmp_path, rows)
    views = _views(tmp_path, [("Popular", 900), ("Mittel", 300), ("Leise", 30)])

    top = rank(corpus, views, aggregate="max")[0]
    summed = rank(corpus, views, aggregate="sum")[0]
    assert top[0] == pytest.approx(900.0), "max keeps the best article's score"
    assert summed[0] == pytest.approx(1230.0), "sum adds all three"
    assert top[4] == summed[4], "same image either way"
