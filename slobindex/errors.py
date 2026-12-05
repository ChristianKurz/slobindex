"""Project exceptions.

Library functions raise these instead of `SystemExit`. `SystemExit` inherits from
`BaseException`, so `except Exception` does not catch it: a builder that raised it from
inside a loop could tear the process down mid-transaction, and a test could not assert on
it without `pytest.raises(SystemExit)`. Only `main()` turns these into an exit status.

`BuildError` subclasses `ValueError` so existing callers that already validate input with
`except ValueError` keep working.
"""

from __future__ import annotations


class SlobIndexError(Exception):
    """Base for everything this package raises deliberately."""


class BuildError(SlobIndexError, ValueError):
    """The inputs to a build are wrong: bad part name, no parts, failed verification."""


class FetchError(SlobIndexError, ValueError):
    """A remote lookup or download cannot be satisfied (unknown workflow, no token)."""


__all__ = ["SlobIndexError", "BuildError", "FetchError"]
