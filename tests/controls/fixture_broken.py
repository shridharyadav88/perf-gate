"""Faster-but-wrong fixture: returns the input unchanged (output differs).

Exists so the equivalence control can prove a speed-shaped rewrite that
changes behavior is rejected on output alone.
"""


def clean(text):
    return text
