"""Find a self-correction a first clean-up may have missed, so it can be asked about on its own.

Only a correction that ends at once counts: a cue, then a single number, day, month or name,
then punctuation or the end. One other form counts too, with commas allowed around "I mean": a number, then
"I mean", then another number, whatever follows. Anything else is ordinary speech, and asking
again would only risk changing what was said.
"""

from __future__ import annotations

import re

_LONGEST = 300  # a speech recognizer stuck in a loop repeats a word for ever, and the search gets slow.

_CUES = r"i\s+mean|scratch\s+that|make\s+that|no|sorry|wait|actually|or\s+rather|rather"
_ARTICLE_CUES = r"i\s+mean|scratch\s+that|no|sorry|or\s+rather|rather"
_ARTICLES = r"the|a|an|my|our|your"
_NUMBER_WORDS = "|".join(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety "
    "hundred half".split())
_UNITS = "|".join(
    "dollars euros pounds percent minutes hours days weeks months years people am pm o'clock".split())
_AMOUNT = rf"(?:\$?\d+(?:[.,:]\d+)*|(?i:{_NUMBER_WORDS})(?:[ -](?i:{_NUMBER_WORDS})){{0,3}}\b)(?:\s*(?i:{_UNITS})\b)?"
_DAYS_MONTHS = "|".join(
    "monday tuesday wednesday thursday friday saturday sunday january february march april may "
    "june july august september october november december".split())

_CUE_RE = re.compile(rf"""
    (?:
        ^
      | ,\s*
    )
    (?:
        (?:
            (?i:{_CUES})
            (?:\s*,\s*|\s+)
        )*
        (?i:{_ARTICLE_CUES})
        (?:\s*,\s*|(?<![nN][oO])(?<![wW][aA][iI][tT])\s+)
        (?i:{_ARTICLES})\s+[a-z]+(?:\s+[a-z]+)?
      | (?i:{_CUES})
        (?:
            (?:\s*,\s*|\s+)
            (?i:{_CUES})
        )*
        (?:\s*,\s*|(?<![nN][oO])(?<![wW][aA][iI][tT])\s+)
        (?:
            {_AMOUNT}
          | (?i:{_DAYS_MONTHS})\b
          | (?P<name>[A-Z][A-Za-z]*\b(?:\s+[A-Z][A-Za-z]*\b)?)
        )
    )
    (?=[.,?!;]|\Z)
""", re.VERBOSE)

_NUMBER = rf"(?:\d+(?:[.,:]\d+)*|(?i:{_NUMBER_WORDS})(?:[ -](?i:{_NUMBER_WORDS})){{0,3}}\b)"
_INLINE_RE = re.compile(rf"(?<!\w){_NUMBER}(?:\s*,\s*|\s+)(?i:i\s+mean)(?:\s*,\s*|\s+){_NUMBER}", re.VERBOSE)


def _sentences(text: str) -> list[tuple[int, int]]:
    """(start, end) of each sentence, excluding surrounding whitespace. A sentence ends at
    . ? ! followed by whitespace or the end, or at a line break; "3.5" is no end."""
    sentences: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        start, end = i, len(text)
        j = i
        while j < len(text):
            if text[j] in "\r\n":
                end = j
                break
            if text[j] in ".?!" and (j + 1 >= len(text) or text[j + 1].isspace()):
                end = j + 1
                break
            j += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        sentences.append((start, end))
        i = end
    return sentences


def overlooked(text: str) -> tuple[int, int] | None:
    """Start and end of the first part worth asking about again, else None. The part is the
    sentence with the cue, plus the sentence before it when the cue starts its sentence."""
    sentences = _sentences(text)
    for index, (start, end) in enumerate(sentences):
        if end - start > _LONGEST:
            continue
        for match in _CUE_RE.finditer(text[start:end]):
            if match.start() == 0:
                if index == 0:
                    continue  # nothing before it to correct
                if "\n" in text[sentences[index - 1][1]:start] or "\r" in text[sentences[index - 1][1]:start]:
                    continue  # paragraphs are not joined
                if text[sentences[index - 1][0]:sentences[index - 1][1]].endswith("?"):
                    continue  # an answer to a question, not a correction
                if match.group("name"):
                    continue  # "Sorry, Dana." is mostly said to Dana
                if "\u27e6" in text[sentences[index - 1][0]:end]:
                    continue  # a snippet's token, the second look cannot be checked with it
                return (sentences[index - 1][0], end)
            if "\u27e6" in text[start:end]:
                continue  # a snippet's token, the second look cannot be checked with it
            return (start, end)
        if _INLINE_RE.search(text[start:end]) is not None and "\u27e6" not in text[start:end]:
            return (start, end)
    return None
