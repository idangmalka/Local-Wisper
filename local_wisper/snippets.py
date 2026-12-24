"""Spoken snippets: saying a trigger phrase inserts the stored text, verbatim.

The model only sees the triggers and writes a placeholder token (⟦S1⟧) where one was said;
the stored text is put in here, so long or exact text is never retyped by the model.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from . import faithful

log = logging.getLogger(__name__)

_TOKEN = re.compile(r"⟦\s*S\s*(\d+)\s*⟧", re.IGNORECASE)


def token(index: int) -> str:
    return f"⟦S{index}⟧"


def prompt_lines(snippets: list[dict]) -> str:
    """One line per snippet for the model: token and trigger phrase."""
    return "\n".join(f'{token(i)} = "{s["trigger"]}"' for i, s in enumerate(snippets, 1))


def expand_tokens(text: str, snippets: list[dict]) -> str:
    """Replace each placeholder token with its snippet text; unknown tokens are dropped."""
    def replace(match: re.Match) -> str:
        index = int(match.group(1))
        return snippets[index - 1]["text"] if 1 <= index <= len(snippets) else ""

    return _TOKEN.sub(replace, text)


def replace_triggers(text: str, snippets: Sequence[dict]) -> str:
    """Without a model: put in the snippets whose trigger was said, by the same rules a model's reply is checked
    with, so that both always mean the same one. What was only nearly said stays as it is."""
    try:
        asked = faithful.asked_snippets(text, [s["trigger"] for s in snippets]) if snippets else []
    except Exception:  # whatever is wrong here must not cost the user their text
        log.exception("Could not look for snippets")
        return text
    for start, end, number in reversed(asked):
        text = text[:start] + snippets[number - 1]["text"] + text[end:]
    return text
