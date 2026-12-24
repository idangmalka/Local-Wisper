"""Spoken snippets: saying a trigger phrase inserts the stored text, verbatim.

The model only sees the triggers and writes a placeholder token (⟦S1⟧) where one was said;
the stored text is put in here, so long or exact text is never retyped by the model.
"""

from __future__ import annotations

import re

_TOKEN = re.compile(r"⟦\s*S\s*(\d+)\s*⟧")


def token(index: int) -> str:
    return f"⟦S{index}⟧"


def prompt_lines(snippets: list[dict]) -> str:
    """One line per snippet for the model: token and trigger phrase."""
    return "\n".join(f'{token(i)} = "{s["trigger"]}"' for i, s in enumerate(snippets, 1))


def used_tokens(text: str) -> list[int]:
    """The numbers of the tokens in the text, in order."""
    return [int(n) for n in _TOKEN.findall(text)]


def without_tokens(text: str) -> str:
    return _TOKEN.sub(" ", text)


def expand_tokens(text: str, snippets: list[dict]) -> str:
    """Replace each placeholder token with its snippet text; unknown tokens are dropped."""
    def replace(match: re.Match) -> str:
        index = int(match.group(1))
        return snippets[index - 1]["text"] if 1 <= index <= len(snippets) else ""

    return _TOKEN.sub(replace, text)


def replace_triggers(text: str, snippets: list[dict]) -> str:
    """Without a model: case-insensitive replacement of whole trigger phrases, longest first.

    One pass, so text that was just inserted is never matched again.
    """
    if not snippets:
        return text
    ordered = sorted(snippets, key=lambda s: len(s["trigger"]), reverse=True)
    alternatives = ["(" + r"[\s,]+".join(re.escape(w) for w in s["trigger"].split()) + ")" for s in ordered]
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)
    return pattern.sub(lambda m: ordered[m.lastindex - 1]["text"], text)
