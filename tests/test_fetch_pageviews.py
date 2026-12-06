"""pageviews file builder, tested on its row parsing, not the 3.9 GB download.

The format bug this pins: `pageview_complete` rows are SPACE-separated with six fields
and underscore-encoded titles. The parser split on TAB, matched nothing, and uploaded a
0-byte artifact — so every build ran without popularity ordering and no step failed.
"""

from __future__ import annotations

import pytest

from slobindex.build import fetch_pageviews as fp


def test_parses_the_current_space_separated_row():
    row = fp.parse_row("de.wikipedia Berlin 1234 desktop 5678 A1B2C3")
    assert row == ("de.wikipedia", "Berlin", 5678)


def test_title_underscores_become_spaces_to_match_refs_key():
    row = fp.parse_row("de.wikipedia Alan_Smithee null mobile-web 7 H1")
    assert row == ("de.wikipedia", "Alan Smithee", 7)


def test_every_access_method_is_accepted():
    for method in ("desktop", "mobile-web", "mobile-app"):
        row = fp.parse_row("de.wikipedia Berlin 1 %s 10 A1" % method)
        assert row == ("de.wikipedia", "Berlin", 10), method


def test_a_null_pageid_is_fine():
    assert fp.parse_row("de.wikipedia X null desktop 3 A1") == ("de.wikipedia", "X", 3)


def test_legacy_tab_separated_rows_still_parse():
    # 2020+ five columns (wiki, title, pageid, total, hourly)
    assert fp.parse_row("de.wikipedia\tBerlin\t1234\t45678\tABCDEFGH") == (
        "de.wikipedia", "Berlin", 45678)
    # four columns, no page id
    assert fp.parse_row("de.wikipedia\tBerlin\t45678\tWXYZ") == (
        "de.wikipedia", "Berlin", 45678)


@pytest.mark.parametrize("line", ["", "not a row", "de.wikipedia Berlin", None])
def test_junk_lines_yield_none(line):
    assert fp.parse_row(line) is None


def test_non_numeric_total_is_rejected():
    assert fp.parse_row("de.wikipedia Berlin 1 desktop NaN A1") is None


def test_other_wikis_are_parsed_but_not_matched():
    row = fp.parse_row("aa.wikibooks Babylon null desktop 1 J1")
    assert row == ("aa.wikibooks", "Babylon", 1)


def test_an_empty_result_is_an_error_not_an_empty_file(tmp_path, monkeypatch):
    """A format change must fail the job, not upload a 0-byte artifact."""
    import bz2
    import io

    payload = bz2.compress(b"aa.wikibooks Babylon null desktop 1 J1\n")

    class Resp(io.BytesIO):
        def read(self, n=-1):
            return super().read(n)

    monkeypatch.setattr(fp.urllib.request, "urlopen", lambda *a, **k: Resp(payload))
    out = tmp_path / "views.tsv"
    with pytest.raises(fp.FetchError, match="no rows"):
        fp.fetch("de", "2026-11", str(out))
    assert not out.exists() or out.stat().st_size == 0


def test_a_truncated_stream_is_an_error_not_a_short_file(tmp_path, monkeypatch):
    """A download that ends early still *looks* like a usable stream; bz2 knows better."""
    import bz2
    import io

    full = bz2.compress(b"de.wikipedia Berlin 1 desktop 10 A1\n" * 1000)
    truncated = full[: len(full) // 2]

    class Resp(io.BytesIO):
        pass

    monkeypatch.setattr(fp.urllib.request, "urlopen", lambda *a, **k: Resp(truncated))
    with pytest.raises(fp.FetchError, match="truncated|end marker"):
        fp.fetch("de", "2026-11", str(tmp_path / "views.tsv"))


def test_the_line_loop_is_linear_not_quadratic(tmp_path, monkeypatch):
    """The old loop re-split the remaining buffer per line (O(n^2)): 11 MB took 339 s.

    The ceiling only has to separate "linear" from "quadratic", and the gap is ~1000x
    (0.4 s vs ~140 s for this input), so it is deliberately loose: a tight bound would
    flake on a loaded runner and prove nothing extra.
    """
    import bz2
    import io
    import time

    rows = "".join(
        "%s Title_%d %d desktop %d A1\n"
        % ("de.wikipedia" if i % 50 == 0 else "aa.wikibooks", i, i, i % 977)
        for i in range(100_000)
    ).encode()

    class Resp(io.BytesIO):
        pass

    monkeypatch.setattr(fp.urllib.request, "urlopen",
                        lambda *a, **k: Resp(bz2.compress(rows, 9)))
    start = time.time()
    fp.fetch("de", "2026-11", str(tmp_path / "views.tsv"))
    assert time.time() - start < 60, "line loop regressed to quadratic behaviour"


def test_stdin_mode_parses_the_same_rows(tmp_path, monkeypatch):
    """`--stdin` lets pbzip2 do the decompression; the filtering must be unchanged.

    Decompression is the entire cost of this stage (56 MB/s single core, so 13.6 min for
    the 3.86 GB file), and the bz2 stream has ~1 MB blocks, so spreading it over cores is
    the only real speedup available.
    """
    import bz2
    import io

    rows = (b"de.wikipedia Berlin 1 desktop 100 A1\n"
            b"aa.wikibooks Other null desktop 5 A1\n"
            b"de.wikipedia Berlin 1 mobile-web 50 A1\n")
    decompressed = io.BytesIO(rows)                       # as pbzip2 would emit it

    def boom(*a, **k):
        raise AssertionError("the URL must not be opened in --stdin mode")

    monkeypatch.setattr(fp.urllib.request, "urlopen", boom)
    out = tmp_path / "views.tsv"
    n = fp.fetch("de", "2026-11", str(out), stream=decompressed)
    assert n == 1
    assert out.read_text().strip() == "Berlin\t150"       # both access methods summed
    # and the bz2 path still works on the same bytes
    out2 = tmp_path / "views2.tsv"
    monkeypatch.setattr(fp.urllib.request, "urlopen",
                        lambda *a, **k: io.BytesIO(bz2.compress(rows)))
    assert fp.fetch("de", "2026-11", str(out2)) == 1
    assert out2.read_text() == out.read_text()


def test_month_url_is_built_in_one_place():
    assert fp.month_url("2026-11").endswith(
        "/monthly/2026/2026-11/pageviews-202611-user.bz2")


def test_fetch_many_creates_its_output_directory(tmp_path, monkeypatch):
    """It wrote into a directory the caller had to create; the CI step forgot once."""
    import bz2
    import io

    rows = b"de.wikipedia Berlin 1 desktop 10 A1\n"
    class Resp(io.BytesIO):
        pass
    monkeypatch.setattr(fp.urllib.request, "urlopen", lambda *a, **k: Resp(bz2.compress(rows)))
    out = tmp_path / "not" / "there" / "views-de.tsv"
    n = fp.fetch_many(["de"], "2026-11", {"de": str(out)})
    assert n["de"] == 1 and out.exists()
