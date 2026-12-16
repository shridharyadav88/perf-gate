"""Correct fixture: whitespace-collapsing cleaner (equivalence oracle input)."""
import re

_pat = re.compile(r"\s+")


def clean(text):
    return _pat.sub(" ", text).strip()
