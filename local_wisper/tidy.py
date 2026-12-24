"""Simple tidying without a language model, and a check on what a language model returns."""

from __future__ import annotations

import re

_FILLER = re.compile(r"(?:(?<=[\s,])|^)(?:um+|uh+|uhm+|erm+|hmm+|mm+)\b[,.…]*\s*", re.IGNORECASE)
# Only words nobody means twice; "that that" and "had had" can be right.
_STUTTER = re.compile(r"\b(the|a|an|i|to|we|is|in|and|it|of|you|my|for|on|this|with)(?:[,\s]+\1\b)+", re.IGNORECASE)
_COMMAND = re.compile(r"\b(?:bullet point|new line|new paragraph)\b", re.IGNORECASE)  # spoken formatting
_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")


def tidy(text: str) -> str:
    """The transcript without "um"s and stuttered small words, starting with a capital."""
    result = _FILLER.sub("", text)
    result = _STUTTER.sub(r"\1", result)
    result = re.sub(r"\s+([,.;:?!])", r"\1", " ".join(result.split())).lstrip(",.;: ")
    result = re.sub(r"([.?!]\s+)([a-z])", lambda m: m[1] + m[2].upper(), result)
    return result[:1].upper() + result[1:] if result else text.strip()


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower().replace("’", "'"))


def changed_too_much(heard: str, cleaned: str, allowed: str = "") -> str:
    """Why `cleaned` cannot be a clean-up of `heard`, or "". Catches a model that answered the text,
    added to it or lost much of it. Lenient: a wrong "no" only costs polish, but it must not be common.
    `allowed` holds words that may appear anyway (dictionary, snippets)."""
    before, after = _words(_COMMAND.sub(" ", tidy(heard))), _words(cleaned)
    if not after:
        return "empty"
    if len(after) > 1.3 * len(before) + 5:
        return "longer"
    if len(before) >= 12 and len(after) < 0.45 * len(before):
        return "shorter"
    known = set(before) | set(_words(allowed))
    # Numbers may be written as digits, and a join or split ("front end", "frontend") is no new word.
    joined = "".join(before)
    new = [w for w in after if w not in known and not w.isdigit() and w not in joined and w.rstrip("s") not in joined]
    if len(new) > max(2, 0.3 * len(after)):
        return "different words"
    return ""
