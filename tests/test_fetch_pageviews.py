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
