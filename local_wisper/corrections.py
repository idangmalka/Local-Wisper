"""Find a self-correction a first clean-up may have missed, so it can be asked about on its own.

Only a correction that ends at once counts: a cue, then a single number, day, month or name,
then punctuation or the end. One other form counts too, with commas allowed around "I mean": a number, then
"I mean", then another number, whatever follows. And something of the same kind must stand before the cue,
close to it, so the correction can be carried out. Anything else is ordinary speech, and asking
again would only risk changing what was said.
"""

from __future__ import annotations

import re

from .faithful import _GOES_ON, _TELLING, NEGATIONS

_LONGEST = 300  # a speech recognizer stuck in a loop repeats a word for ever, and the search gets slow.

_CUES = r"i\s+mean|scratch\s+that|make\s+that|no|sorry|wait|actually|or\s+rather|rather"
_ARTICLES = r"the|a|an|my|our|your"
_NUMBER_WORDS = "|".join(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety "
    "hundred half".split())
_UNITS = "|".join(
    "dollars euros pounds percent minutes hours days weeks months years people am pm o'clock".split())
_AMOUNT = rf"(?:\$?\d+(?:[.,:]\d+)*|(?i:{_NUMBER_WORDS})(?:[ -](?i:{_NUMBER_WORDS})){{0,3}}\b)(?:\s*(?i:{_UNITS})\b)?"
_DAYS = "|".join(
    "monday tuesday wednesday thursday friday saturday sunday".split())
_MONTHS = "|".join(
    "january february march april june july august september october november december".split())

_PLACES = {
    "bank", "school", "library", "museum", "station", "office", "shop", "store",
    "church", "park", "airport", "hotel", "hospital", "bridge", "corner",
    "restaurant", "cafe", "bakery", "pharmacy", "market", "theatre", "cinema",
    "gym", "pool", "beach", "harbour", "kitchen", "garage", "garden",
    "basement", "bathroom", "bedroom", "lobby", "entrance", "exit",
    "clinic", "university", "college", "stadium", "square", "factory",
    "warehouse", "mall", "pub", "bar",
}
# After these a value is part of something longer, or no value at all.
_PART_OF_MORE = {"and", "or", "that", "this", "the", "which", "another", "each", "half", "quarter", "minus", "point"}

_CUE_RE = re.compile(rf"""
    (?:
        ^
      | ,\s*
    )
    (?P<cue>
        (?i:{_CUES})
        (?:
            (?:\s*,\s*|\s+)
            (?i:{_CUES})
        )*
    )
    (?:\s*,\s*|(?<![nN][oO])(?<![wW][aA][iI][tT])\s+)
    (?:
        (?P<amount>{_AMOUNT})
      | (?P<day>(?:(?i:{_DAYS}|{_MONTHS})\b|May\b))
      | (?P<place>(?i:{_ARTICLES})\s+[a-z]+)
      | (?P<name>[A-Z][A-Za-z]*\b(?:\s+[A-Z][A-Za-z]*\b)?)
    )
    (?=[.,?!;]|\Z)
""", re.VERBOSE)

_NUMBER = rf"(?:\d+(?:[.,:]\d+)*|(?i:{_NUMBER_WORDS})(?:[ -](?i:{_NUMBER_WORDS})){{0,3}}\b)"
_INLINE_RE = re.compile(rf"(?:\s*,\s*|\s+)(?P<cue>(?i:i\s+mean))(?:\s*,\s*|\s+)(?P<amount>{_NUMBER})(?!\w)", re.VERBOSE)

_OLD_AMOUNT_RE = re.compile(rf"(?<![A-Za-z0-9$.,:\-])(\$?(?:{_NUMBER}))((?:\s+[\w'-]+){{0,5}})\Z")
_NEW_AMOUNT_RE = re.compile(rf"^(\$?(?:{_NUMBER}))(?:\s*((?i:{_UNITS}))\b)?\Z")
_NUMBER_WORD_SET = set(_NUMBER_WORDS.split("|"))
_DAY_MONTH_WORDS = {*_DAYS.split("|"), *_MONTHS.split("|"), "may"}
_DAY_WORDS = set(_DAYS.split("|"))
_OLD_DAY_RE = re.compile(rf"(?<![A-Za-z])({_DAYS})((?:\s+[\w'-]+){{0,5}})\Z", re.IGNORECASE)
_OLD_MONTH_RE = re.compile(rf"(?<![A-Za-z])({_MONTHS}|May)((?:\s+[\w'-]+){{0,5}})\Z", re.IGNORECASE)
_OLD_PLACE_RE = re.compile(rf"(?<![A-Za-z])({_ARTICLES})\s+([A-Za-z]+)\Z", re.IGNORECASE)
_OLD_NAME_RE = re.compile(r"(?<=\s)([A-Z][A-Za-z]+)(?:\s+([A-Z][A-Za-z]+))?\Z")


def _word_before(before: str, start: int) -> str:
    m = re.search(r"([A-Za-z]+)\s*\Z", before[:start].rstrip(" ,.!;"))
    return m.group(1).lower() if m else ""


def _put_in(before: str, start: int, new: str, rest: str, after: str) -> str | None:
    for word in rest.split():
        w = word.strip(".,!?;\"'").lower()
        if w in {"and", "or", "but", "then"} or w in _TELLING or w in _DAY_MONTH_WORDS:
            return None
        if any(ch.isdigit() for ch in w) or all(part in _NUMBER_WORD_SET for part in re.split(r"[ -]", w.strip("$")) if part):
            return None
    if _word_before(before, start) in _PART_OF_MORE:
        return None
    return before[:start] + new + rest + after


def _cue_ends(cue: str, *phrases: str) -> bool:
    norm = " ".join(cue.lower().replace(",", " ").split())
    return any(norm == phrase or norm.endswith(" " + phrase) for phrase in phrases)


def _corrected_day(before: str, match: re.Match[str], after: str) -> str | None:
    new = match.group("day")
    m = (_OLD_DAY_RE if new.lower() in _DAY_WORDS else _OLD_MONTH_RE).search(before)
    if m is None:
        return None
    return _put_in(before, m.start(1), new, m.group(2) or "", after)


def _corrected_place(before: str, match: re.Match[str], after: str) -> str | None:
    if _cue_ends(match.group("cue"), "actually", "wait"):
        return None
    new_article, new_noun = match.group("place").split()
    m = _OLD_PLACE_RE.search(before)
    if m is None or m.group(1).lower() != new_article.lower():
        return None
    if m.group(2).lower() not in _PLACES or new_noun.lower() not in _PLACES:
        return None
    return _put_in(before, m.start(1), match.group("place"), "", after)


def _corrected_name(before: str, match: re.Match[str], after: str) -> str | None:
    cue = match.group("cue")
    if _cue_ends(cue, "actually"):
        return None
    if not _cue_ends(cue, "i mean", "scratch that", "make that", "or rather"):
        m = re.match(r",\s*([A-Za-z]+)", after)
        if m is None or m.group(1).lower() == "and" or m.group(1).lower() not in _GOES_ON:
            return None
    old = _OLD_NAME_RE.search(before)
    if old is None or old.start(1) == 0:
        return None
    if len(old[0].split()) != len(match.group("name").split()):
        return None  # "Dr Brown, no, Smith" would lose the "Dr"
    if any(word.lower() in _DAY_MONTH_WORDS for word in old.groups() if word):
        return None
    return _put_in(before, old.start(1), match.group("name"), "", after)


def _corrected(before: str, match: re.Match[str], after: str, inline: bool = False) -> str | None:
    """The text with the correction in the place of what it corrects; None unless something of the same kind stands
    before the cue, close to it. In doubt None: losing a correction is better than losing a word."""
    before = before.rstrip(" ,.!;")
    for word in before.rsplit(",", 1)[-1].split():  # after the last comma only
        w = word.strip(".,!?;\"'").lower().replace("\u2019", "'")
        if w in NEGATIONS or w.endswith("n't") or w == "cannot":
            return None
    if match.group("amount") is not None:
        new = match.group("amount")
        m = _OLD_AMOUNT_RE.search(before)
        if m is None:
            return None
        old, start, rest = m.group(1), m.start(1), m.group(2) or ""
        if old.strip("$").lower() in {"one", "1", "half"}:
            return None
        n = _NEW_AMOUNT_RE.match(new)
        if n is None:
            return None
        new_num, new_unit = n.group(1), n.group(2)
        if new_unit is not None:  # rest must start with the same unit
            parts = rest.lstrip().split(None, 1)
            if not parts or parts[0].strip(".,!?;").lower() != new_unit.lower():
                return None
            rest = rest.lstrip()[len(parts[0]):]
        if new_num.startswith("$") and not old.startswith("$"):
            return None
        if old.startswith("$") and not new_num.startswith("$"):
            new = "$" + new
        if inline:
            if rest.strip():
                return None
            if _word_before(before, start) in {"at", "by"}:
                return None
        return _put_in(before, start, new, rest, after)
    if match.group("day") is not None:
        return _corrected_day(before, match, after)
    if match.group("place") is not None:
        return _corrected_place(before, match, after)
    if match.group("name") is not None:
        return _corrected_name(before, match, after)
    return None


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


def overlooked(text: str) -> tuple[int, int, str] | None:
    """Start, end and corrected text of the first part worth asking about again, else None. The part is the
    sentence with the cue, plus the sentence before it when the cue starts its sentence. The corrected text is
    what the part becomes when the correction is carried out."""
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
                if sentences[index - 1][1] - sentences[index - 1][0] > _LONGEST:
                    continue  # the sentence before is too long to search
                corrected = _corrected(text[sentences[index - 1][0]:sentences[index - 1][1]], match, text[start:end][match.end():])
                if corrected is None:
                    continue
                return (sentences[index - 1][0], end, corrected)
            if "\u27e6" in text[start:end]:
                continue  # a snippet's token, the second look cannot be checked with it
            corrected = _corrected(text[start:end][:match.start()], match, text[start:end][match.end():])
            if corrected is None:
                continue
            return (start, end, corrected)
        for match in _INLINE_RE.finditer(text[start:end]):
            if "\u27e6" in text[start:end]:
                continue  # a snippet's token, the second look cannot be checked with it
            corrected = _corrected(text[start:end][:match.start()], match, text[start:end][match.end():], inline=True)
            if corrected is None:
                continue
            return (start, end, corrected)
    return None
