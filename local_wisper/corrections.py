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
                if end - sentences[index - 1][0] > _LONGEST:
                    continue
                return (sentences[index - 1][0], end)
            if "\u27e6" in text[start:end]:
                continue  # a snippet's token, the second look cannot be checked with it
            return (start, end)
        if _INLINE_RE.search(text[start:end]) is not None and "\u27e6" not in text[start:end]:
            return (start, end)
    return None


# --- may a second answer be used? ---

# "Six pounds" can be a weight, so a pound sign only equals a pound sign.
_SIGNS = {"$": "dollars", "\u20ac": "euros", "\u00a3": "\u00a3", "%": "percent"}
_SMALL = {word: n for n, word in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
          "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {word: n for n, word in zip(range(20, 100, 10), "twenty thirty forty fifty sixty seventy eighty ninety".split())}
_PIECE_RE = re.compile(r"\d+(?:[.,:]\d+)*|[^\W\d_]+(?:'[^\W\d_]+)*|\S")


def _row(text: str) -> tuple[list[str], set[int]]:
    """The text as a row of words, numbers and signs, and the places in it that come after a comma. Unlike in
    faithful.py, nothing is taken for something that sounds or looks like it."""
    text = re.sub(r"\.\s*\Z", "", text.replace("\u2019", "'"))
    text = re.sub(rf"\b({'|'.join(_TENS)})-(?=[a-z])", r"\1 ", text, flags=re.IGNORECASE)
    pieces = _PIECE_RE.findall(text)
    row: list[str] = []
    commas: set[int] = set()
    i = 0
    while i < len(pieces):
        piece, low = pieces[i], pieces[i].lower()
        following = pieces[i + 1] if i + 1 < len(pieces) else ""
        if piece == ",":
            commas.add(len(row))
        elif low in _TENS:
            two_hour = pieces[i + 2:i + 3] == ["-"]  # "twenty two-hour sessions" are not 22
            ones = 0 if two_hour else _SMALL.get(following.lower(), 0)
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
    return ([_first(row[0]), *row[1:]] if row else row), commas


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


# Words that carry the meaning of a sentence or hold it together. They are never what gets corrected.
_SMALL_WORDS = frozenset(
    "the a an my our your his her hers its their theirs mine yours ours this that these those "
    "he she it we you they me him us them myself yourself himself herself itself ourselves themselves who whom whose which what "
    "not no never none nobody nothing nowhere neither nor cannot without unless except but hardly barely scarcely "
    "only just even also too still yet already almost nearly about around roughly exactly least most more less fewer few "
    "all both every each either any some many much several enough half one another other same "
    "before after until till since during while when where why how if whether because although though as than like "
    "at by for from in into of off on onto out over under up down to toward towards with within against between among "
    "through across along behind below above beside besides near past per via and or so then "
    "is are was were be been being am do does did done have has had can could will would shall should may might must "
    "now today tonight tomorrow yesterday soon later early late again once twice always often sometimes ever here there "
    "yes ok okay please maybe perhaps really very quite rather actually sorry wait first last".split())
_DAYS = frozenset(_DAYS_MONTHS.split("|"))


def _kind(word: str) -> str:
    if word[0].isdigit():
        return "number"
    if word[0].isupper() and word.lower() in _DAYS:  # before the small words: "May" and "may"
        return "day"
    if re.match(r"I(?:'|\Z)", word) or word.lower() in _SMALL_WORDS:
        return "small"
    if word[0].isupper():
        return "name"
    # Hebrew writes "to", "in" and "the" onto the word itself, so none of its words can be told to be safe.
    return "word" if re.fullmatch(r"[a-z]+", word) else "other"


def _takes_its_place(old: list[str], new: list[str]) -> bool:
    """Is `new` the same value as `old` with one word corrected? All other words must be the same, so none can be
    lost with the old value. The corrected word is a number, a day or a name, or an ordinary word right after an
    article ("the draft", "the final version"), or the only one."""
    def same(one: str, other: str) -> bool:
        return one == other or {one, other} == {"a", "an"}
    changed = [k for k in range(len(old)) if not same(old[k], new[k])]
    if len(changed) != 1:
        return False
    k = changed[0]
    kind = _kind(old[k])
    if kind != _kind(new[k]) or kind in ("small", "other"):
        return False
    return kind != "word" or len(old) == 1 or k > 0 and re.fullmatch(_ARTICLES, old[k - 1]) is not None


_NEGATIONS = frozenset("not no never none nobody nothing neither nor cannot without".split())


def _is_no_correction(before: list[str], cue: list[str], after: list[str]) -> bool:
    """Do the words around the cue say that nothing was corrected?"""
    low, following = [word.lower() for word in before], [word.lower() for word in after[:2]]
    if any(word in _NEGATIONS or word.endswith("n't") for word in low):
        return True  # "It is not on Monday, actually Tuesday": without Monday it would say the opposite
    if following[:1] == ["my"] and following[1:] and following[1] in ("bad", "fault", "mistake", "friend", "apologies"):
        return True  # "Sorry, my bad."
    if cue[-1].lower() == "mean" and (("i", "say") in zip(low, low[1:]) or low[0] == "by"):
        return True  # "When I say five I mean six", "By five I mean six"
    return False


def _fits(before: list[str], old: list[str], after: list[str], apart: bool) -> bool:
    """Was `old` the whole old value, and is the new one instead of it? `apart`: a comma stands before `old`."""
    rest = [word.lower() for word in after[len(old):len(old) + 1]]
    if rest and rest[0] in ("too", "also", "either", "as"):
        return False  # "Invite Dana, actually, Noa, too."
    if before and not apart and _kind(before[-1]) == _kind(old[0]) in ("number", "name"):
        return False  # "New York, no, Boston" is not New Boston
    one, other = old[0], after[0]
    if one.isdigit() and other.isdigit() and int(one) > 20 and int(one) % 10 and int(other) < 10:
        return False  # "forty two, no, three" may be 43
    return not (":" in one and other.isdigit() and int(other) > 12)  # "5:30, no, 45"


def _commas_kept(said: set[int], kept: set[int], start: int, skipped: int) -> bool:
    """Are the commas still where they were? Only the first one after the corrected value may go. One before it
    decides who is spoken to: "call me Sam", "call me, Sam"."""
    left = {place if place <= start else place - skipped for place in said if not start < place <= start + skipped}
    after = min((place for place in left if place > start), default=None)
    return left - {after} <= kept <= left


def only_corrected(part: str, answer: str) -> bool:
    """Is `answer` word for word `part`, without one cue and the value that was corrected? Everything else must
    still be there. This is asked on top of faithful.changed_too_much, which lets go of whatever stood shortly
    before a cue. When in doubt the answer is no, and the text stays as it was said."""
    (said, commas), (kept, kept_commas) = _row(part), _row(answer)
    for i in range(1, len(said)):
        after = _after_cues(said, i)
        if after == i or not (i in commas or said[i - 1] in (".", ";") or said[i].lower() == "i"):
            continue  # no cue, or an ordinary "no" or "actually" in the middle of a sentence
        if said[after - 1].lower() in ("no", "wait") and after not in commas:
            continue  # "sorry, no coffee", "wait ten minutes"
        if _is_no_correction(said[:i], said[i:after], said[after:]):
            continue
        end = i - 1 if said[i - 1] in (".", ";") else i  # "four. I mean three."
        for n in range(1, min(end, len(said) - after) + 1):
            if any(end - n + k in commas or after + k in commas for k in range(1, n)):
                break  # a value has no comma in it
            result = said[:end - n] + said[after:]
            same = kept[1:] == result[1:] and kept[:1] == [_first(result[0])]
            start = end - n
            if same and _takes_its_place(said[start:end], said[after:after + n]) \
                    and _fits(said[:start], said[start:end], said[after:], start in commas) \
                    and _commas_kept(commas, kept_commas, start, after - start):
                return True
    return False
