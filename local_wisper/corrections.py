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


# --- may a second answer be used? ---

_SIGNS = {"$": "dollars", "\u20ac": "euros", "\u00a3": "pounds", "%": "percent"}
_SMALL = {word: n for n, word in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
          "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {word: n for n, word in zip(range(20, 100, 10), "twenty thirty forty fifty sixty seventy eighty ninety".split())}
_PIECE_RE = re.compile(r"\d+(?:[.,:]\d+)*|[^\W\d_]+(?:'[^\W\d_]+)*|\S")


def _row(text: str) -> list[str]:
    """The text as a row of words, numbers and signs. Unlike in faithful.py, nothing is taken for
    something that sounds or looks like it."""
    text = re.sub(r"\.\s*\Z", "", text.replace("\u2019", "'"))
    text = re.sub(rf"\b({'|'.join(_TENS)})-(?=[a-z])", r"\1 ", text, flags=re.IGNORECASE)
    pieces = [piece for piece in _PIECE_RE.findall(text) if piece != ","]
    row: list[str] = []
    i = 0
    while i < len(pieces):
        piece, low = pieces[i], pieces[i].lower()
        following = pieces[i + 1] if i + 1 < len(pieces) else ""
        if low in _TENS:
            ones = _SMALL.get(following.lower(), 0)
            row.append(str(_TENS[low] + (ones if ones < 10 else 0)))
            i += 0 < ones < 10
        elif low in _SMALL and low != "one":  # "the red one" is no number
            row.append(str(_SMALL[low]))
        elif piece in _SIGNS and piece != "%" and following[:1].isdigit():
            row += [_plain(following), _SIGNS[piece]]
            i += 1
        else:
            row.append(_SIGNS["%"] if piece == "%" else _plain(piece))
        i += 1
    return [_first(row[0]), *row[1:]] if row else row


def _first(word: str) -> str:
    """The first word without its capital, unless it is all capitals."""
    return word if word.isupper() else word.lower()


def _plain(piece: str) -> str:
    return piece.replace(",", "") if re.fullmatch(r"\d{1,3}(?:,\d{3})+", piece) else piece


_CUE_ROWS = [cue.split() for cue in ("i mean", "scratch that", "make that", "or rather", "no", "sorry", "wait", "actually", "rather")]


def _after_cues(row: list[str], i: int) -> int:
    """Where the cues that start at `i` end; `i` itself if there is none."""
    while cue := next((c for c in _CUE_ROWS if [word.lower() for word in row[i:i + len(c)]] == c), None):
        i += len(cue)
    return i


def _alike(one: str, other: str) -> bool:
    """Both numbers, both names (or days), or both ordinary words."""
    def kind(word: str) -> str:
        return "number" if word[0].isdigit() else "name" if word[0].isupper() else "word" if word[0].isalpha() else word
    return kind(one) == kind(other)


def only_corrected(part: str, answer: str) -> bool:
    """Is `answer` word for word `part`, without a cue and as many words of the same kind before it as now take
    their place? Everything else must still be there. This is asked on top of faithful.changed_too_much, which
    lets go of whatever stood shortly before a cue."""
    said, kept = _row(part), _row(answer)
    for i in range(1, len(said)):
        after = _after_cues(said, i)
        if after == i:
            continue
        end = i - 1 if said[i - 1] in (".", ";") else i  # "four. I mean three."
        for n in range(1, min(end, len(said) - after) + 1):
            result = said[:end - n] + said[after:]
            same = kept[1:] == result[1:] and kept[:1] == [_first(result[0])]
            if same and all(_alike(said[end - n + k], said[after + k]) for k in range(n)):
                return True
    return False
