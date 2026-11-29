"""Small wording helpers for text people read."""

_PLURALS = {"advisory": "advisories", "query": "queries"}


def plural(count: int, word: str) -> str:
    """`1 file`, `2 files`: the real singular or plural, never `file(s)`."""
    many = _PLURALS.get(word, word + "s")
    return f"{count} {word if count == 1 else many}"
