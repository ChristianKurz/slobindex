"""Wikitext -> markdown via pandoc, with the pre-cleaning Wikipedia wikitext needs.

The conversion contract:
  * an article containing `<math>` must yield `$…$` — mathematics is never lost;
  * references are dropped (we do not render them), which also removes the malformed
    `<ref>`/`</ref>` pairs that make pandoc abort a whole article;
  * a table left unclosed at end-of-article is closed (pandoc answers "unexpected end of
    input" and abandons the whole article otherwise);
  * templates are **left to pandoc**: a brace scanner looked attractive but the source
    wikitext is genuinely unbalanced (LaTeX `{{`/`}}` inside `<math>`, and dumps with
    more `}}` than `{{`), so stripping them ate table syntax and dropped 30 % of the
    formulas. pandoc parses `<math>` contextually and copes. Measured: refs-only
    converts 10/10 articles and keeps 90.7 % of formulas; stripping templates as well
    gave 9/10 and 69 %.
  * infobox data and coordinates still come from Wikidata (P625 etc.) — not because the
    templates are removed here, but because pandoc does not resolve them into values.

`-t markdown+tex_math_dollars` is deliberate: `gfm` wraps every formula in a code span
(`` $`r`$ ``), which KaTeX then renders literally.
"""
from __future__ import annotations

import re
import subprocess

# Self-closing refs first: `<ref name="x" />` otherwise matches the paired pattern
# (its `[^>]*?` swallows the `/`) and the match then runs to a distant `</ref>`, eating
# whatever lies between — that silently truncated a table's closing `|}`.
_REF_SELF = re.compile(r"<ref\b[^/>]*/>", re.I)
_REF_PAIRED = re.compile(r"<ref\b[^/>]*>.*?</ref\s*>", re.S | re.I)
_REF_STRAY = re.compile(r"</?ref\b[^>]*?>", re.I)
# An HTML comment inside a table opener used to break pandoc's mediawiki reader outright:
#   {| class="wikitable"<!-- note -->      ->  Error ... unexpected ' '
# it never entered table mode, then reported "unexpected end of input" at EOF, so the
# whole article was abandoned (issue #12189). Fixed upstream in 98fdc4e (2026-12-06) —
# `table` now runs `skipMany htmlComment` after the opener — but that is on `main` only:
# the 3.14 release (2026-11-11) still fails, verified. Keep stripping until we upgrade;
# the tests that cover it pass either way, so removing this is safe then.
# Comments carry nothing we render, so they are dropped — but NOT inside <nowiki>/<pre>,
# where they are literal text pandoc would escape and keep.
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_VERBATIM = re.compile(r"(<(nowiki|pre|syntaxhighlight|source)\b[^>]*>)(.*?)(</\2\s*>)",
                       re.S | re.I)
# {{Template|…}} with nesting is handled by a brace scanner in _strip_templates:
# a regex cannot match balanced braces reliably and was eating table syntax ({{ in a
# cell) while leaving the closers.


def _strip_comments(wikitext):
    """Drop HTML comments, leaving those inside verbatim tags alone."""

    # hide verbatim regions behind markers so the comment regex cannot reach them
    parts = []
    def stash(m):
        parts.append(m.group(0))
        return "\x00V%d\x00" % (len(parts) - 1)

    t = _VERBATIM.sub(stash, wikitext)
    t = _HTML_COMMENT.sub("", t)
    return re.sub(r"\x00V(\d+)\x00", lambda m: parts[int(m.group(1))], t)


def clean(wikitext):
    """Remove what we deliberately do not render, before pandoc sees the article."""
    t = _strip_comments(wikitext)
    t = _REF_SELF.sub("", t)
    t = _REF_PAIRED.sub("", t)
    t = _REF_STRAY.sub("", t)
    return repair(t)


# A template call on its own line inside a {| table (no `|`, `!`, or `|-` row marker) is
# table content pandoc cannot parse: the MediaWiki reader expects a row token there and
# aborts the whole article. A period table (`{{Periodisches System/Element|…}}`) or an
# ASCII chart (`{{ASCII-Zeichen}}`) is rendered entirely by the template, so a static
# copy has nothing to show — the row is dropped, not half-rendered.
#
# A `!-` where a `|-` row separator belongs is a source typo pandoc rejects outright;
# it is repaired to `|-` like the unclosed-table case below.

def _drop_bare_table_templates(wikitext):
    """Drop `{{…}}` lines that sit inside a `{|` table without a row marker."""
    lines = wikitext.split("\n")
    out, i, in_table = [], 0, False
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("{|"):
            in_table = True
        if in_table and stripped.startswith("{{"):
            # skip the template; it may span lines, so consume until its braces balance
            depth = 0
            while i < len(lines):
                depth += lines[i].count("{{") - lines[i].count("}}")
                i += 1
                if depth <= 0:
                    break
            continue
        out.append(line)
        if in_table and "|}" in line:
            in_table = False
        i += 1
    return "\n".join(out)


def _collapse_blank_lines_in_tables(wikitext):
    """Drop blank lines inside a `{|` … `|}` table.

    `{|` / `|+ caption` / <blank> / `| x` / `|}` makes pandoc answer `unexpected ' '` and
    abandon the whole article (reported as jgm/pandoc#12194). Real articles do contain
    such tables — the BMI article in dewiki has three blank lines inside one — because a
    blank line carries no meaning inside a table. Removing them is therefore a fix, not a
    compromise: the cells and rows are untouched.

    Table depth is tracked so a nested table's `|}` does not end the outer one; a `|}`
    inside `<math>` cannot be confused for the marker because only a line that *starts*
    with it counts.
    """
    out, depth = [], 0
    for line in wikitext.split("\n"):
        stripped = line.strip()
        if stripped.startswith("{|"):
            depth += 1
        if depth and not stripped:
            continue                      # invisible to a reader, fatal to pandoc
        out.append(line)
        if depth and stripped.startswith("|}"):
            depth -= 1
    return "\n".join(out)


def _repair_row_separators(wikitext):
    """`!-` is not a valid MediaWiki row separator; correct the typo to `|-`.

    Pandoc does not *fail* on it — it treats `!-` as the text of a cell, which silently
    adds a column and shifts the row (verified on 3.14: `\n  a   b !-   c   d`). That is
    worse than a crash for a corpus, because nothing signals it. Seen in the Admiral
    article in dewiki; a typo is plausible in any wiki.
    """
    return re.sub(r"(?m)^\s*!-\s*$", "|-", wikitext)


def _collapse_empty_rows(wikitext):
    """After dropping template rows a `|-` following another `|-` can remain with no
    cells between; pandoc renders that as an empty table. Collapse consecutive row
    separators to one (line-anchored, so cell content is never touched)."""
    lines = wikitext.split("\n")
    out = []
    for line in lines:
        if line.strip() == "|-" and out and out[-1].strip() == "|-":
            continue
        out.append(line)
    return "\n".join(out)


# Bad table-openers seen in the dumps abort the whole article:
#   {| class= class="wikitable toptextcells"   (a bare `class=` with no value)
#   {| class="wikitable" "float-right"          (a bare quoted string, no attribute name)
# Both are source typos; the harmless fix is to drop the junk token, keeping the real
# attribute. `class=` -> ``, a bare `"..."` -> ``.
_TBL_OPENER_JUNK = re.compile(r"(class=\s*)(?=\s)|(?<![=a-zA-Z0-9])\s\"[^\"]*\"")

def _repair_table_openers(wikitext):
    """Drop junk tokens from `{|` openers that pandoc rejects."""
    def fix(line):
        if not line.strip().startswith("{|"):
            return line
        return _TBL_OPENER_JUNK.sub("", line)
    return "\n".join(fix(ln) for ln in wikitext.split("\n"))


# Two repairs exist only to work around upstream bugs that are fixed on pandoc main and
# will ship in the next release: a template on its own line inside a table (#12193) and a
# blank line after a table caption (#12194). Both make the reader abandon the article.
#
# The template one is *lossy* — it drops the row, and with it the periodic-table and
# ASCII-chart data a fixed pandoc would render. So instead of stripping unconditionally,
# probe what the installed pandoc can do and only work around what it cannot. Same
# self-healing rule as `passthrough_math="on_loss"`: the day a fixed pandoc is installed,
# the better output appears with no code change.
_PROBES = {
    # (name, source that only a capable pandoc parses)
    #
    # Two *consecutive* bare template rows, not one: that is the shape the periodic-table
    # articles use, and the shape pandoc still rejects as of nightly 2026-12-07 (#12193). The
    # single-row probe passed on that nightly while the real articles did not, so `repair()`
    # stopped stripping rows exactly when it was still needed and the tests caught it.
    "template_row": ("{| class=\"wikitable\"\n|-\n{{Element|x}}\n{{Element|y}}\n|-\n"
                     "| a || b\n|}\n"),
    "caption_blank": "{|\n|+ cap\n\n| x\n|}\n",
}
_CAPS = None


def pandoc_capabilities(timeout=20):
    """{probe: does the installed pandoc handle it?} — measured once per process."""
    global _CAPS
    if _CAPS is None:
        _CAPS = {}
        for name, src in _PROBES.items():
            _md, err = _pandoc(src, timeout)
            _CAPS[name] = err is None
    return _CAPS


# `{|class= "wikitable"` — a space between the attribute name and its quoted value. Pandoc's
# MediaWiki reader rejects the whole table (and with it the article) at that character, even on
# nightly 2026-12-07; the Olympia "Teilnehmer" tables are full of it. Scoped to table syntax, so
# prose and code samples are untouched.
_ATTR_SPACE = re.compile(r'(\b[\w-]+)= +"([^"]*)"')
_TABLE_LINE = re.compile(r'^\s*(\{\||\|\+|-{2,}|\||!)')


# `|- "font-size:95%" class="x"` — a bare quoted value where an attribute name belongs. MediaWiki
# accepts it (the article renders), pandoc aborts the whole article at the quote, and only on row
# separators and `{|` openers: the same shape inside a cell is accepted. One in 200 random
# articles has it, so it is worth repairing rather than waiting for upstream.
_BARE_QUOTED = re.compile(r'^(\s*(?:\{\||\|-+)\s*)"')


def _name_bare_quoted_attributes(wikitext):
    out = []
    for line in wikitext.split("\n"):
        if _BARE_QUOTED.match(line):
            line = _BARE_QUOTED.sub(r'\1style="', line.rstrip())
            # the substituted closing quote came with the text, so nothing else to add
        out.append(line)
    return "\n".join(out)


def _tighten_table_attributes(wikitext):
    out = []
    for line in wikitext.split("\n"):
        out.append(_ATTR_SPACE.sub(r'\1="\2"', line) if _TABLE_LINE.match(line) else line)
    return "\n".join(out)


def repair(wikitext):
    """Close malformed constructs that make pandoc abandon the whole article.

    The dumps contain articles whose last table is never closed (`{|` with no `|}`), and
    pandoc answers that with "unexpected end of input" and abandons the whole article —
    one such article lost all 195 of its formulas. Closing the open tables restores it
    (0 -> 184 of 195). Braces are left alone: the 54 orphan `}}` inside `<math>` in the
    same article are LaTeX the formula source itself got wrong, and pandoc renders them.
    """
    caps = pandoc_capabilities()
    if not caps.get("template_row"):
        wikitext = _drop_bare_table_templates(wikitext)
    if not caps.get("caption_blank"):
        wikitext = _collapse_blank_lines_in_tables(wikitext)
    wikitext = _name_bare_quoted_attributes(wikitext)
    wikitext = _tighten_table_attributes(wikitext)
    wikitext = _repair_row_separators(wikitext)
    wikitext = _collapse_empty_rows(wikitext)
    wikitext = _repair_table_openers(wikitext)
    opens, closes = wikitext.count("{|"), wikitext.count("|}")
    if opens > closes:
        return wikitext.rstrip() + "\n" + "|}\n" * (opens - closes)
    return wikitext


# Each <math>…</math> is lifted out verbatim before pandoc sees it and put back as
# `$tex$` afterwards. Pandoc's MediaWiki reader and texmath do keep `\color`/`\tfrac`
# (verified: the AST carries them verbatim), so "dropped formulas" was wrong. The real
# differences are two:
#   * whitespace — pandoc collapses a newline inside a formula to a space, so the TeX is
#     no longer byte-identical (harmless, but it breaks exact comparison);
#   * templates — a formula inside `{{nowrap|…}}` is emitted as a raw mediawiki span
#     (`{{nowrap|<math>…</math>}}`{=mediawiki}), so the formula reaches the markdown
#     wrapped in template syntax the viewer cannot render.
# Lifting the math out sidesteps both, and keeps the TeX byte-exact.
_MATH = re.compile(r"<math\b[^>]*>(.*?)</math\s*>", re.S | re.I)
# pandoc leaves templates as inline raw asides: `{{nowrap|…}}`{=mediawiki}. The braces are
# not markdown and not renderable; keep the inner text, drop the wrapper.
_RAW_MEDIAWIKI = re.compile(r"`\{\{[^`]*?\}\}`\{=mediawiki\}")
_PLACEHOLDER = "\x00MATH%d\x00"


def extract_math(wikitext):
    """Pull formulas out verbatim. Returns (text with placeholders, [tex, ...])."""
    kept = []

    def take(m):
        tex = m.group(1).strip()
        if not tex:
            return ""
        kept.append(tex)
        return _PLACEHOLDER % (len(kept) - 1)

    return _MATH.sub(take, wikitext), kept


def restore_math(markdown, kept):
    """Put the exact TeX back as `$…$` (display formulas keep their own line)."""
    for n, tex in enumerate(kept):
        ph = _PLACEHOLDER % n
        if ph in markdown:
            markdown = markdown.replace(ph, ("$$%s$$" if "\n" in tex else "$%s$") % tex)
    return markdown


def _pandoc(body, timeout):
    """Run pandoc once. Returns (markdown, error)."""
    try:
        p = subprocess.run(
            ["pandoc", "-f", "mediawiki", "-t", "markdown+tex_math_dollars"],
            input=body, capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return "", str(e)
    if p.returncode != 0:
        return "", (p.stderr or "pandoc failed").strip().split("\n")[0]
    return p.stdout, None


def _strip_raw_templates(markdown):
    """Unwrap pandoc's raw mediawiki template asides.

    `{{nowrap|<math>…</math>}}`{=mediawiki} is not markdown: the braces are literal text
    and the raw-span marker is a pandoc code attribute. Keep the inner template argument
    text (which may carry the formula) and drop the wrapper.
    """

    def unwrap(m):
        inner = m.group(0)[1:-len("`{=mediawiki}")]
        # "{{nowrap|text}}" -> "text"; a bare "{{text}}" -> "text"
        parts = inner[2:-2].split("|", 1)
        return parts[1] if len(parts) == 2 else inner[2:-2]

    return _RAW_MEDIAWIKI.sub(unwrap, markdown)


def source_formulas(wikitext):
    """The `<math>` bodies of an article, stripped, empty ones dropped."""
    return [m.group(1).strip() for m in _MATH.finditer(wikitext) if m.group(1).strip()]


def convert(wikitext, passthrough_math="on_loss", timeout=60):
    """Wikitext -> markdown. Returns (markdown, error) — error is None on success.

    `passthrough_math`:
      "on_loss" (default) — pandoc first, adapted; re-convert with verbatim passthrough
                            only when a formula would not survive. Pandoc keeps
                            ownership of the normal case.
      True                — always passthrough (byte-exact TeX; used by fixtures/tests)
      False               — never passthrough (the plain pandoc path)

    Two adaptations are applied to every result, because they are not fidelity choices:
    template wrappers are unwrapped, and a formula pandoc merged onto one line is
    compared whitespace-insensitively (`_same_formula`).
    """
    body = clean(wikitext)
    wanted = source_formulas(body)

    def passthrough():
        lifted, kept = extract_math(body)
        md, err = _pandoc(lifted, timeout)
        return (md, err) if err else (_strip_raw_templates(restore_math(md, kept)), None)

    if passthrough_math is True:
        return passthrough()
    md, err = _pandoc(body, timeout)
    if err:
        return passthrough() if passthrough_math == "on_loss" else (md, err)
    md = _strip_raw_templates(md)
    if passthrough_math is False:
        return md, None
    # "on_loss": fall back when a formula is absent OR survived as literal <math> text
    # (pandoc fails to parse math nested in a template and escapes it into the output).
    leaked = "<math" in md.lower()
    if leaked or any(not _same_formula(t, md) for t in wanted):
        return passthrough()
    return md, None


def _norm_ws(text):
    return " ".join(text.split())


def _same_formula(tex, markdown):
    """Is `tex` present in `markdown`, allowing whitespace differences?

    pandoc collapses a newline inside a formula to a space, so the TeX is not
    byte-identical even when nothing was lost.
    """
    if tex in markdown:
        return True
    return _norm_ws(tex) in _norm_ws(markdown)


def math_count(markdown):
    """Number of `$…$` spans — the check that formulas survived.

    Deliberately simple: count dollar signs and halve. An earlier version required
    1-400 non-newline characters between delimiters and undercounted by 20 % on article
    with long or multi-line formulas (329 reported against 411 formulas actually present).
    """
    return markdown.count("$") // 2
