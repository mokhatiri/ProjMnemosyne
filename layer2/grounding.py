"""Is the quote behind a claim really in the paper? Checked by code, not by a model.

A claim's ``evidence`` is a snippet copied from the paper. PDF text breaks lines,
hyphenates words and swaps ligatures, so both sides are reduced to their letters
and digits before comparing. A quote may skip text with "...".
"""

import re
import unicodedata
from typing import List

VERIFIED, NOT_FOUND, NO_QUOTE, NO_TEXT = "verified", "not_found", "no_quote", "no_text"
_MIN = 12          # shorter fragments match by accident


def _squash(text: str) -> str:
    # \w keeps letters and digits of every alphabet, so Arabic or French quotes work
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text or "").lower())


def check_quote(quote: str, paper_text: str) -> str:
    if not _squash(quote):
        return NO_QUOTE
    if not _squash(paper_text):
        return NO_TEXT
    haystack, at = _squash(paper_text), 0
    parts: List[str] = [p for p in map(_squash, re.split(r"\.{3,}|\u2026|\[\.*\]", quote)) if p]
    if not parts or max(map(len, parts)) < _MIN:
        return NOT_FOUND
    for part in parts:                      # in order: stitched-up quotes fail
        found = haystack.find(part, at)
        if found < 0:
            return NOT_FOUND
        at = found + len(part)
    return VERIFIED
