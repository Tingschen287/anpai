"""Distribution: write registered content into each CLI's own files, safely.

`adapters` decide the format and relative path per (cli, kind); `paths` pins a
destination under its registered root; `rules` rewrites only the managed block;
`sync` evaluates every enabled row for the write (sync) and the read-only check.
"""
TEMP_PREFIX = '.anpai-dist-'  # sibling of the target; file observers count it as temporary


class Rejected(Exception):
    """A destination refused before anything was written; `code` names the reason."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Corrupt(ValueError):
    """Existing bytes cannot be parsed, or carry forged markers; nothing is written."""
