"""Is a language model's clean-up still what the user said?

Both texts become a row of words, numbers and units, and the two rows must line up from start to end. Only
these may differ: fillers and small grammar words, repeats, what the speaker took back ("at five, no, six"),
spoken symbols and formatting that were carried out, and spellings. Everything else, such as another number,
unit, "not", name or order, is refused. A wrong refusal only costs polish, because the text is then tidied
without the model; a wrong pass pastes something the user did not say. So in doubt this refuses.
"""

from __future__ import annotations

import bisect
import functools
import logging
import re
from collections.abc import Iterator, Sequence
from difflib import SequenceMatcher
from fractions import Fraction
from itertools import product
from typing import NamedTuple

from .tidy import without_commands, without_fillers

log = logging.getLogger(__name__)

NEGATIONS = {"not", "never", "without", "nothing", "nobody", "none", "neither", "nor", "no", "nowhere", "noone"}
# Grammar words that may come and go.
_FREE = set("""a an the and is are was were be am been being to in on at for of as that do does did have has had
    um uh""".split())
# May be left out, but not added.
_CHATTER = set("well like so okay ok oh yeah just really basically actually then anyway literally hmm uhm erm".split())
_CHATTER_PAIRS = {("you", "know"), ("i", "mean"), ("kind", "of"), ("sort", "of")}
# Said to take something back. One of these alone can also be ordinary speech ("no refund").
_TAKE_BACK = {"no", "sorry", "wait", "actually", "rather", "instead", "correction"}
_TAKE_BACK_PAIRS = {("scratch", "that"), ("i", "mean"), ("make", "it"), ("make", "that"), ("or", "rather")}
_SYMBOLS = {"dash": r"[-\u2013\u2014]", "hyphen": "-", "minus": r"[-\u2212]", "dot": r"\.", "period": r"\.", "comma": ",", "colon": ":",
            "semicolon": ";", "underscore": "_", "hash": "#", "sign": "[@#=+$%&]",
            "quote": "[\"'\u2018\u2019\u201c\u201d]", "unquote": "[\"'\u2018\u2019\u201c\u201d]"}
_WEEKDAYS = set("""monday tuesday wednesday thursday friday saturday sunday""".split())
_MONTHS = set("""january february march april june july august september october november december""".split())
# "may" is left out of _MONTHS: it is mostly the verb, but it stays in _DAYS.
_DAYS = _WEEKDAYS | _MONTHS | {"today", "tomorrow", "yesterday", "may"}
# Words after a corrected value that show the sentence goes on with it, not that it ended there.
_GOES_ON = {"and", "for", "at", "on", "in", "from", "to", "please"}
# Words of telling: between the values it quotes somebody, not a correction ("he said, no, six").
_TELLING = set("""say says said ask asks asked reply replied tell tells told answer answered think thought""".split())
# Close in spelling to another word that means something else: never taken for a spelling of it.
_EXACT = NEGATIONS | _DAYS | set("""i we you he she it they me us him her them my our his more most less least all any some
    same than then this these those there where when were with within can could will would should must might""".split())

_OPENERS = {"if", "i", "we", "you", "he", "she", "it", "they"}

_UNITS = {w: n for n, w in enumerate("""zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen
    fifteen sixteen seventeen eighteen nineteen""".split())}
_TENS = {w: n * 10 for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_SCALES = {"hundred": 100, "thousand": 1000, "k": 1000, "million": 10**6, "billion": 10**9}
_ORDINALS = {w: n for n, w in enumerate("""first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth
    thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth""".split(), 1)} | {"thirtieth": 30}
_VALUES = _UNITS | _TENS | _ORDINALS | {"oh": 0, "dozen": 12}
_PARTS = {"half": "0.5", "quarter": "0.25"}
_HOURS = "one two three four five six seven eight nine ten eleven twelve".split()
_MEASURES = {"$": "dollar", "dollar": "dollar", "dollars": "dollar", "buck": "dollar", "bucks": "dollar",
             "\u20ac": "euro", "euro": "euro", "euros": "euro", "\u00a3": "pound sterling", "pound": "pound", "pounds": "pound", "lb": "pound weight", "lbs": "pound weight",
             "mm": "mm", "millimeter": "mm", "millimeters": "mm", "millimetre": "mm", "millimetres": "mm",
             "%": "percent", "percent": "percent", "cent": "cent", "cents": "cent", "\u00a2": "cent"}

_VARIABLE = r"(?:[b-hj-z](?![\w'])|[ai](?:$|[^\w' ]| (?:[^a-z]|(?:equals?|is|plus|minus|times|over|divided|and|or|then)\b)))"
_NUMBER_WORD = "|".join([*_UNITS, *_TENS, *_SCALES, r"\d+"])
_REWRITES = [(re.compile(pattern), new) for pattern, new in (
    (r"(?<![\w.])[a-z](?:\.[a-z])+(?!\w)", lambda m: m[0].replace(".", "")),  # U.K.
    (r"(?<=\d),(?=\d{3})", ""), (r"(?<![\w.])\.(?=\d)", "0."), (r"\s*\bo'?clock\b", ""), (r"(?<=\d)(?:st|nd|rd|th)\b", ""),
    (r"(?<=\d)\s*\u00bd", " and a half"), (r"(?<=\d)\s*\u00bc", " and a quarter"), (r"(?<=\d)\s*\u00be", " and three quarters"),
    ("\u00bd", " half "), ("\u00bc", " quarter "),
    (rf"\b({_NUMBER_WORD}) and (?:a|one) half\b", r"\1 point five"),
    (rf"\b({_NUMBER_WORD}) and (?:a|one) quarter\b", r"\1 point two five"),
    (rf"\b({_NUMBER_WORD}) and three quarters\b", r"\1 point seven five"),
    (r"\b(first|second|third|fourth) quarter\b", r"q \1"),
    (r"\b24/7\b", "24 | 7"), (r"(?<=\d)['\u2032](?=\d)", " | "), (r"\^|(?<=[\w)]) *\*\* *(?=-?[\w(])", " to the power of "),
    (r"(?<=\d)e-(?=\d)", " e minus "), (rf"(?:(?<=\d)|\b({_NUMBER_WORD}) )\s*([ap])\.? ?m\b", r"\1 \2m-time"),
    ("/", " slash "), (r"\+", " plus "), (r"(?<=[\w)]) *(?:\*|\u00d7) *(?=-?[\w(])", " times "),
    ("<=|\u2264", " less than or equal to "), (">=|\u2265", " greater than or equal to "), ("!=|\u2260", " does not equal "),
    ("==?", " equals "), ("<", " less than "), (">", " greater than "),
    # A minus sign, not the dash of a range (5-6), a word (level-5) or a list.
    (r"(?<![\w-])-(?=[$\u20ac\u00a3]?\d)|(?<=\d )- (?=\d)", " minus "),
    # x - y, x - 5 and 5 - x, but not "plan b - i think" or "step 5 - a new one".
    (r"(?<![\w'])([a-z]) [-\u2013] (?=\d+(?![\w'])|" + _VARIABLE + ")", r"\1 minus "),
    (r"(?<![\w'.])(\d+(?:\.\d+)?) [-\u2013] (?=" + _VARIABLE + ")", r"\1 minus "),
    # 5-10 are two numbers (555-1234 was handled before).
    (r"(?<=\d) *[-\u2010-\u2013\u2015] *(?=[$\u20ac\u00a3]?\d)", " | "),
    (r"\bper cent\b", "percent"),
    # Spellings that count as the same, written one way.
    (r"\bwon't\b", "will not"), (r"\b(?:can't|cannot)\b", "can not"), (r"n't\b", " not"), (r"\b(?:let's|lets)\b", "let us"),
    (r"\bits\b", "it is"), (r"\byour\b", "you are"), (r"'m\b", " am"), (r"'re\b", " are"), (r"'ll\b", " will"),
    (r"'ve\b", " have"), (r"'d\b", " would"), (r"'s\b", " is"), (r"\bno where\b", "nowhere"), (r"\bno one\b", "noone"),
    (r"\bno body\b", "nobody"), (r"\bgonna\b", "going to"), (r"\bwanna\b", "want to"), (r"\bgotta\b", "got to"),
    (r"\btheir\b", "there"), (r"\bhere\b", "hear"), (r"\bbuy\b", "by"), (r"\bwrite\b", "right"), (r"\bwhether\b", "if"),
)]


_MOST_EFFORT = 30_000  # steps, about half a second; 800 ordinary words take a few thousand


class _Token(NamedTuple):
    kind: str  # "word", "number", "unit" or "snippet" (its number)
    text: str
    run: int = -1  # numbers said or written without a word between them share this
    pause: bool = False  # punctuation follows
    stop: str = ""  # "sentence" or "line" if that ends here too
    asks: bool = False  # a question mark follows


# --- reading a text -----------------------------------------------------------------


def _tokens(text: str, written: bool = False) -> list[_Token]:
    """`written`: digits in groups, as in 555-1234 and 9:05, may stand for digits said one by one."""
    text = without_fillers(text).lower().replace("\n", " ; ")  # an "um..." is judged by the capital after it
    text = text.replace("\u2019", "'").replace("\u2212", "-").replace("|", " pipe ")
    text = re.sub(r"(?<![\d:])(\d{1,2}):00(?![\d:])", r"\1", text)  # 3:00
    if written:
        text = re.sub(r"(?<![\d-])((?:\d{3}-)?\d{3})-(\d{4})(?![\d-])", lambda m: m[1].replace("-", " ") + " " + m[2], text)
        text = re.sub(r"(?<![\d:])(\d{1,2}):([0-5]\d)(?![\d:])", r"\1 \2", text)
    text = re.sub(r"(?<=\d):(?=\d)", " | ", text)
    for pattern, new in _REWRITES:
        text = pattern.sub(new, text)
    raw = re.findall(r"\u27e6\s*s\s*\d+\s*\u27e7|\d+(?:\.\d+)*|[^\W\d_]+|[$\u20ac\u00a3\u00a2%|]|[,.;:!?\u2026\u2014]+", text)
    found: list[_Token] = []
    sign = symbol = ""
    i = 0
    while i < len(raw):
        word = raw[i]
        following = raw[i + 1] if i + 1 < len(raw) else ""
        if word[0] in ",.;:!?\u2026\u2014":
            if found:
                stop = "line" if ";" in word else "sentence" if word.strip(",\u2014") else ""
                found[-1] = found[-1]._replace(pause=True, asks=found[-1].asks or "?" in word,
                                               stop=max(found[-1].stop, stop, key=["", "sentence", "line"].index))
        elif word == "|":
            pass
        elif word[0] == "\u27e6":
            found.append(_Token("snippet", re.search(r"\d+", word)[0]))
        elif word in ("minus", "negative") and (_numeric(following) or following in ("$", "\u20ac", "\u00a3")):
            sign = "-"
        elif word in ("$", "\u20ac", "\u00a3") and _numeric(following):
            symbol = _MEASURES[word]
        elif _numeric(word) and not (word == "oh" and not _numeric(following)) or word == "point" and following in _UNITS:
            end = i + 1
            while end < len(raw) and (_numeric(raw[end]) or end + 1 < len(raw) and (
                    raw[end] == "point" and _numeric(raw[end + 1])
                    or raw[end] == "and" and raw[end - 1] in _SCALES and _numeric(raw[end + 1]))):
                end += 1
            run = raw[i:end]
            while len(run) > 1 and run[0] == "oh":
                run = run[1:]
            pieces = _read_number(run)
            pieces[0] = sign + pieces[0]
            found += [_Token("number", piece, i) for piece in pieces]
            if symbol:
                found.append(_Token("unit", symbol))
            sign = symbol = ""
            i = end
            continue
        elif word in _PARTS:
            found.append(_Token("number", _PARTS[word], i))
        elif word in _MEASURES:
            found.append(_Token("unit", _MEASURES[word]))
        else:
            found.append(_Token("word", word))
        i += 1
    return _plain_amounts(_with_cents(found))


def _numeric(word: str) -> bool:
    return word in _VALUES or word in _SCALES or word[:1].isdecimal()


def _read_number(run: list[str]) -> list[str]:
    """The numbers in a run of number words: "twenty three thousand" is 23000, "nineteen ninety nine" 19 and 99,
    "nine oh five" 9, 0 and 5."""
    out: list[str] = []
    i = 0
    while i < len(run):
        total = group = Fraction(0)
        last_scale, room = float("inf"), 0  # room: what may still be added to the group (100, 10 or 0)
        started, written = False, ""  # written: a decimal, kept as it is (3.10 is not 3.1)
        while i < len(run):
            word = run[i]
            if word == "and":
                i += 1
            elif word in _SCALES:
                scale = _SCALES[word]
                if not started:
                    group, started = Fraction(1), True
                if scale == 100 and group < 100:
                    group, room = group * 100, 100
                elif scale > 100 and scale < last_scale:
                    total, group, last_scale, room = total + group * scale, Fraction(0), scale, 1000
                else:
                    break
                written = ""
                i += 1
            elif word[0].isdecimal():
                if started:
                    break
                i += 1
                if word.count(".") > 1 or (word[0] == "0" and len(word) > 1 and "." not in word):
                    out.append(word)  # a version, or the minutes of 9:05
                    break
                group, started, room, written = Fraction(word), True, 0, word if "." in word else ""
            elif word == "point":
                if written:  # the next part of a version: "three point fifteen point two"
                    break
                decimals = ""
                i += 1
                while i < len(run) and (run[i] in _UNITS or run[i].isdecimal()):
                    decimals += str(_UNITS.get(run[i], run[i]))
                    i += 1
                if not started and out:  # "three point fifteen point two"
                    out[-1] += "." + decimals
                    break
                if decimals:
                    written = f"{int(total + group)}.{decimals}"
                    group += Fraction(int(decimals), 10 ** len(decimals))
                started, room = True, 0
            else:
                value = _VALUES[word]
                if started and (value >= room or value == 0):
                    break
                group, started = group + value, True
                room = 10 if value >= 20 and value % 10 == 0 else 0
                i += 1
        if started:
            number = total + group
            out.append(written or (str(number.numerator) if number.denominator == 1 else repr(float(number))))
    return out


def _with_cents(tokens: list[_Token]) -> list[_Token]:
    """"5 dollars and 5 cents" as 5.05 dollars."""
    result: list[_Token] = []
    i = 0
    while i < len(tokens):
        rest = [t for t in tokens[i:i + 5] if t.text != "and"][:4]
        if ([(t.kind, t.text if t.kind == "unit" else "") for t in rest] ==
                [("number", ""), ("unit", "dollar"), ("number", ""), ("unit", "cent")]
                and rest[0].text.isdecimal() and rest[2].text.isdecimal() and int(rest[2].text) < 100):
            result += [rest[0]._replace(text=f"{rest[0].text}.{int(rest[2].text):02d}"), rest[1]]
            i += 4 + (tokens[i + 2].text == "and")
        else:
            result.append(tokens[i])
            i += 1
    return result


def _plain_amounts(tokens: list[_Token]) -> list[_Token]:
    """5.00 dollars as 5 dollars. Without a unit it may be a version, where 3.10 is not 3.1."""
    return [t._replace(text=t.text.rstrip("0").rstrip(".")) if t.kind == "number" and t.text.count(".") == 1
            and i + 1 < len(tokens) and tokens[i + 1].kind == "unit" else t for i, t in enumerate(tokens)]


def _clock_times(text: str) -> str:
    """"half past three" and "ten past five" as "3 30" and "5 10", the way they may be written."""
    minutes = {"half": 30, "quarter": 15, "five": 5, "ten": 10, "twenty": 20, "twenty five": 25}

    def replace(match: re.Match) -> str:
        said, side, hour = match[1], match[2], match[3]
        part = minutes.get(said) or int(said)
        hour = _HOURS.index(hour) + 1 if hour in _HOURS else int(hour)
        if side in ("to", "till"):
            part, hour = 60 - part, hour - 1 or 12
        return f"{hour} {part:02d}"

    hours = rf"({'|'.join(_HOURS)}|1[0-2]|[1-9])\b"
    text = re.sub(rf"\b(?:a )?(half|quarter) (past|after|to|till) {hours}", replace, text.lower())
    # Without "minutes", "five to ten" is a range.
    text = re.sub(rf"\b(twenty five|five|ten|twenty|[1-5]?\d) minutes (past|after|to|till) {hours}", replace, text)
    return re.sub(rf"\b(twenty five|five|ten|twenty|[1-5]?\d) (past|after) {hours}", replace, text)


# --- comparing ----------------------------------------------------------------------


@functools.lru_cache(maxsize=8192)
def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


@functools.lru_cache(maxsize=8192)
def _same_word(a: str, b: str) -> bool:
    """The same word, or another form or spelling of it."""
    if a == b:
        return True
    if a in _EXACT or b in _EXACT or a[0] != b[0] or a.endswith("less") != b.endswith("less"):
        return False
    shared = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    if shared >= max(3, min(len(a), len(b)) - 1) and abs(len(a) - len(b)) <= 3:
        return True
    return max(len(a), len(b)) >= 6 and _ratio(a, b) >= 0.8


def _best_match(tokens: list[_Token], start: int, target: str) -> int:
    """How many tokens from `start` together sound most like `target`; 0 if none do."""
    best, length = 0.5, 0
    joined = ""
    for n, token in enumerate(tokens[start:start + 6], 1):
        joined += token.text
        if (ratio := _ratio(target, joined)) >= best and (ratio > best or not length):
            best, length = ratio, n
    return length


# --- snippets


def _find_triggers(row: list[_Token], triggers: Sequence[list[_Token]]) -> dict[int, tuple[int, int, bool]]:
    """Where a snippet was asked for: start -> (end, its number, whether it was said to the letter). As without
    a model, the first and longest counts: "my address in London" is not "my address". One that was only nearly
    said gives way, unless it is longer; if it is unclear which was meant, none may be used (number 0)."""
    spans: dict[int, tuple[int, int, bool]] = {}
    sizes = {(i, number): _said_at(row, i, trigger) for i in range(len(row))
             for number, trigger in enumerate(triggers, 1)}
    taken = 0
    for i in range(len(row)):
        exact = [(size, -number) for number in range(1, len(triggers) + 1)
                 for size, how in [sizes[i, number]] if how == "exact"]
        if exact and i >= taken:
            size, number = max(exact)
            taken = i + size
            spans[i] = taken, -number, True
    taken = 0
    for i in range(len(row)):
        nearly = [(size, number if how == "nearly" else 0) for number in range(1, len(triggers) + 1)
                  for size, how in [sizes[i, number]] if how in ("nearly", "unclear")]
        if not nearly or i < taken:
            continue
        size = max(nearly)[0]
        crossed = [start for start, (end, *_) in spans.items() if start < i + size and i < end]
        if any(spans[start][0] - start >= size for start in crossed):
            continue
        for start in crossed:
            del spans[start]
        numbers = [number for n, number in nearly if n == size]
        taken = i + size
        spans[i] = taken, numbers[0] if len(numbers) == 1 else 0, False
    return spans


def _said_at(before: list[_Token], i: int, trigger: list[_Token]) -> tuple[int, str]:
    """How many tokens from `i` are this trigger, 0 if it was not said here, and how ("exact", "nearly", "unclear"). Strict,
    because the wrong one puts in something else entirely ("my home address", "my work address")."""
    row = before[i:i + len(trigger)]
    if not trigger or before[i].text[0] != trigger[0].text[0]:
        return 0, ""
    if any(t.stop == "line" for t in row[:-1]):
        return 0, ""
    if [t[:2] for t in row] == [t[:2] for t in trigger]:
        # "Send my address. In London we ...": is "my address in London" meant?
        stopped = any(a.stop and not b.stop for a, b in zip(row[:-1], trigger))
        return len(trigger), "unclear" if stopped else "exact"
    joined = "".join(t.text for t in trigger)
    for n in range(1, len(trigger) + 4):
        if "".join(t.text for t in before[i:i + n]) == joined:  # "sign off", "signoff"
            return n, "unclear" if any(t.stop for t in before[i:i + n - 1]) else "nearly"
    close = len(row) == len(trigger) and all(
        a.kind == b.kind and (a.text == b.text or a.kind == "word" and _same_word(a.text, b.text))
        for a, b in zip(row, trigger))
    if not close:
        return 0, ""
    return len(trigger), "unclear" if any(t.stop for t in row[:-1]) else "nearly"


def asked_snippets(text: str, triggers: Sequence[str]) -> list[tuple[int, int, int]]:
    """Which snippets the text asks for to the letter: (start, end, number of the trigger from 1), in order."""
    row = _tokens(text)
    words = list(re.finditer(r"\S+?(?=\s|$|(?<=[,;!?])[^\W\d_])", text))  # "Thanks,my signature" is three
    found = []
    word = done = 0  # everything before this word and this token is dealt with
    for start, (end, number, to_the_letter) in sorted(_find_triggers(row, [_tokens(t) for t in triggers]).items()):
        if not to_the_letter or word == len(words):
            continue

        def count(until: int) -> int:
            """The tokens between the last snippet and the end of this word."""
            return len(_tokens(text[words[word].start():words[until].end()]))

        said = [t[:2] for t in row[start:end]]
        reach = min(len(words) - 1, word + 2 * (start - done) + 8)
        while reach < len(words) - 1 and count(reach) <= start - done:
            reach = min(len(words) - 1, 2 * reach)
        near = bisect.bisect_right(range(len(words)), start - done, word, reach + 1, key=count)
        for first in range(min(len(words) - 1, near + 2), max(word, near - 2) - 1, -1):  # the last one: without an "um"
            last = next((n for n in range(first, min(len(words), first + end - start + 4))
                         if [t[:2] for t in _tokens(text[words[first].start():words[n].end()])] == said), None)
            if last is not None and (count(first - 1) if first > word else 0) == start - done:
                a, b = words[first].start(), words[last].end()
                a += len(re.match(r"[^\w$\u20ac\u00a3@#/+-]*", text[a:b])[0])
                if b == len(text) or not re.search(r"\w\.\w\.$", text[a:b]):  # the last dot of "U.K." belongs to it
                    b -= len(re.search(r"[^\w%+]*$", text[a:b])[0])
                found.append((a, b, number))
                word, done = last + 1, end
                break
    return found


# --- lining up


class _Comparison:
    def __init__(self, before: list[_Token], after: list[_Token], cleaned: str,
                 spellings: Sequence[list[_Token]], triggers: Sequence[list[_Token]], effort: int = 0) -> None:
        self.before, self.after, self.cleaned = before, after, cleaned.lower()
        self.spellings, self.triggers = spellings, triggers
        self.effort = effort
        self.content = [i for i, t in enumerate(before) if not self._free(t)]
        self._places = {i: n for n, i in enumerate(self.content)}
        self._cues = self._find_cues()
        self._asked = _find_triggers(before, triggers)
        # What was said to the letter must become its snippet, as a whole.
        self._due = {start for start, (_, _, to_the_letter) in self._asked.items() if to_the_letter}
        self._within = {k for start in self._due for k in range(start + 1, self._asked[start][0])}

    @staticmethod
    def _free(token: _Token) -> bool:
        return token.kind == "word" and token.text in _FREE

    def problem(self) -> str:
        """"" if the rows line up, else what stopped them."""
        goal = (len(self.before), len(self.after))
        seen, waiting, furthest = {(0, 0)}, [(0, 0)], (0, 0)
        while waiting:
            state = waiting.pop()
            self.effort += 1
            if self.effort > _MOST_EFFORT:
                return "too tangled to compare"
            if state == goal:
                return ""
            if sum(state) > sum(furthest):
                furthest = state
            steps = [(i, state[1]) for i in self._deleted(state[0])]
            if state[1] < goal[1] and self._insertable(state[1]):
                steps.append((state[0], state[1] + 1))
            for step in (*steps, *self._matched(*state)):  # the last one is tried first
                if step not in seen and step[0] not in self._within:
                    seen.add(step)
                    waiting.append(step)
        i, j = furthest
        there = [*self.before[i:i + 1], *self.after[j:j + 1]]
        if any(t.kind != "word" for t in there):
            return "a number or unit changed"
        return 'a "not" changed' if any(t.text in NEGATIONS for t in there) else "words changed"

    def _matched(self, i: int, j: int) -> Iterator[tuple[int, int]]:
        before, after = self.before, self.after
        if i == len(before) or j == len(after):
            return
        a, b = before[i], after[j]
        if b.kind == "snippet":
            end, number, _ = self._asked.get(i, (0, 0, False))
            if number and number == int(b.text):
                yield end, j + 1
            return
        if i in self._due:
            return
        if a.kind == b.kind == "number":
            yield from self._matched_numbers(i, j)
        elif a.kind == b.kind == "unit":
            # Said, "pounds" may be either; written, a weight must not become money.
            if a.text == b.text or "pound" in (a.text, b.text) and a.text[:5] == b.text[:5]:
                yield i + 1, j + 1
        elif a.kind == b.kind == "word":
            if _same_word(a.text, b.text):
                yield i + 1, j + 1
            for n in range(2, 5):  # "front end", "frontend"
                if self._joined(before[i:i + n], b, n) and not self._due.intersection(range(i, i + n)):
                    yield i + n, j + 1
                if self._joined(after[j:j + n], a, n):
                    yield i + 1, j + n
        for spelling in self.spellings:
            if [t.text for t in after[j:j + len(spelling)]] != [t.text for t in spelling]:
                continue
            n = _best_match(before, i, "".join(t.text for t in spelling))
            texts = {t.text for t in spelling}
            if n and not self._due.intersection(range(i, i + n)) and all(t.text in texts or t.kind == "word" and t.text not in NEGATIONS for t in before[i:i + n]):
                yield i + n, j + len(spelling)
        yield from self._deferred_correction(i, j)

    def _deferred_correction(self, i: int, j: int) -> Iterator[tuple[int, int]]:
        """A value corrected after the words that go with it: "five chairs, no, six" as "six chairs". The
        correction takes the place of the first value, and the words between them must all survive."""
        before, after = self.before, self.after
        if i > 0 and before[i - 1].text in ("that", "this", "the", "which", "another", "each"):
            return
        first = before[i]
        if first.kind == "number" and first.text == "1":
            return
        if first.kind == "number" and first.text.startswith("-"):  # "minus five" is one amount
            return
        if first.kind == "number" and ((i > 0 and before[i - 1].kind == "number")
                                       or (i + 1 < len(before) and before[i + 1].kind == "number")):
            return
        if first.kind != "number" and not (first.kind == "word" and first.text in (_WEEKDAYS | _MONTHS)):
            return
        for p in range(i - 1, -1, -1):
            if before[p].stop:
                break
            if before[p].text in NEGATIONS:
                return
            if first.kind == "number" and i - p <= 4 and (
                    before[p].kind == "number" or before[p].text in ("half", "quarter", "minus")):
                return
        for k in range(i + 1, min(len(before), i + 8)):
            if k not in self._cues or not before[k - 1].pause or any(t.asks for t in before[i:k]) \
                    or any(t.stop for t in before[i:k - 1]):
                continue
            rest = before[i + 1:k]
            if any(t.text in ("and", "or", "but", "then") or t.text in _TELLING for t in rest):
                continue
            if not 1 <= sum(not self._free(t) for t in rest) <= 3:
                continue
            if any(t.text in NEGATIONS or t.kind == "number" or t.kind == "word" and t.text in _DAYS
                   or t.kind not in ("word", "unit") for t in rest):
                continue
            end, _strong = self._cues[k]
            if end >= len(before) or self._due.intersection(range(i, end + 1)):
                continue
            if before[end - 1].text in ("no", "wait") and not before[end - 1].pause:
                continue
            second = before[end]
            if end + 1 < len(before) and before[end + 1].kind == "number":
                continue
            if second.kind != first.kind or first.kind == "word" and (
                    first.text in _WEEKDAYS and second.text not in _WEEKDAYS
                    or first.text in _MONTHS and second.text not in _MONTHS):
                continue
            if end + 1 != len(before):
                if before[k - 1].stop:
                    if not second.stop:
                        continue
                elif not second.stop and not (
                        second.pause and before[end + 1].text in _GOES_ON
                        and before[end - 1].text != "actually"):
                    continue
            if j >= len(after) or after[j].kind != second.kind or after[j].text != second.text:
                continue
            q = j + 1
            for token in rest:
                if self._free(token):
                    continue
                while q < len(after) and self._free(after[q]):
                    q += 1
                if q >= len(after):
                    break
                if token.kind == after[q].kind and token.text == after[q].text:
                    q += 1
                else:
                    break
            else:
                yield end + 1, q

    @staticmethod
    def _joined(parts: list[_Token], whole: _Token, n: int) -> bool:
        if len(parts) < n or any(p.kind != "word" or p.text in NEGATIONS for p in parts) or whole.text in _EXACT:
            return False
        joined = "".join(p.text for p in parts)
        if joined == whole.text:
            return True
        # Not if one part already is the word: the others would go unnoticed.
        return not any(_same_word(p.text, whole.text) for p in parts) and len(joined) >= 6 and _ratio(joined, whole.text) >= 0.9

    def _matched_numbers(self, i: int, j: int) -> Iterator[tuple[int, int]]:
        """The same digits, however they are grouped: "nine oh five" and 905. Only for single digits, pairs, and
        long numbers such as a phone number, so that 100 and 200 do not become 100200."""
        a, b = self.before[i].text, self.after[j].text
        m, n = i + 1, j + 1
        while a != b:
            shorter, tokens, end, first = (a, self.before, m, i) if len(a) < len(b) else (b, self.after, n, j)
            if len(a) == len(b) or end == len(tokens) or tokens[end].run != tokens[first].run or tokens[end].kind != "number":
                return
            if shorter is a:
                a, m = a + tokens[end].text, m + 1
            else:
                b, n = b + tokens[end].text, n + 1
        parts = [t.text for t in (*(self.before[i:m] if m > i + 1 else ()), *(self.after[j:n] if n > j + 1 else ()))]
        if not parts or all(p.lstrip("-").isdecimal() for p in parts) and (len(a) >= 7 or max(map(len, parts)) <= 2):
            yield m, n

    def _insertable(self, j: int) -> bool:
        return self._free(self.after[j]) or self._shared_unit(self.after, j)

    @staticmethod
    def _shared_unit(tokens: list[_Token], i: int) -> bool:
        """"5 to 10 dollars" and "$5 to $10": the first unit is only said once."""
        if tokens[i].kind != "unit":
            return False
        rest = tokens[i + 1:i + 4]
        while rest and rest[0].text in ("to", "or", "and"):
            rest = rest[1:]
        return len(rest) > 1 and rest[0].kind == "number" and rest[1][:2] == tokens[i][:2]

    def _deleted(self, i: int) -> Iterator[int]:
        """Where the spoken row may go on after leaving something out at `i`."""
        before = self.before
        if i == len(before):
            return
        token, following = before[i], before[i + 1].text if i + 1 < len(before) else ""
        yield from self._repeated(i)
        yield from self._taken_back(i)
        if i in self._due:
            return
        if self._free(token) or token.text in _CHATTER or self._shared_unit(before, i) or self._carried_out(i):
            yield i + 1
        if (token.text, following) in _CHATTER_PAIRS:
            yield i + 2
        yield from self._said_again(i)

    def _carried_out(self, i: int) -> bool:
        """A symbol that was spelled out ("dash b") and now stands next to the same word."""
        symbol = _SYMBOLS.get(self.before[i].text)
        if not symbol:
            return False
        earlier = i and re.escape(self.before[i - 1].text)
        later = i + 1 < len(self.before) and re.escape(self.before[i + 1].text)
        return bool(earlier and re.search(rf"\b{earlier}\s*{symbol}", self.cleaned)
                    or later and re.search(rf"{symbol}\s*{later}\b", self.cleaned))

    def _repeated(self, i: int) -> Iterator[int]:
        """Something said twice in a row: the first time may go."""
        if i not in self._places:
            return
        first = self._places[i]
        words = [self.before[k][:2] for k in self.content[first:first + 16]]
        for n in range(1, len(words) // 2 + 1):
            if words[:n] == words[n:2 * n] and any(kind == "word" for kind, _ in words[:n]):
                yield self.content[first + n]

    def _said_again(self, i: int) -> Iterator[int]:
        """"if it is the server or if it is the network": the second "if it is" may go."""
        before = self.before
        if not i or before[i - 1].text not in ("and", "or"):
            return
        n = 0
        while n < 6 and i + n < len(before) and (before[i + n].text in _OPENERS or self._free(before[i + n])):
            n += 1
        said = [t.text for t in before[max(0, i - 12):i - 1]]
        for length in range(1, n + 1):
            again = [t.text for t in before[i:i + length]]
            if any(said[k:k + length] == again for k in range(len(said))):
                yield i + length

    def _taken_back(self, i: int) -> Iterator[int]:
        """"at five, no, six": from `i` to after the "no", if what follows clearly takes its place."""
        before = self.before
        spoken = 0  # words with meaning between i and the cue
        negated = False
        for k in range(i, min(len(before), i + 14)):
            end, strong = self._cues.get(k, (0, False))
            if end and spoken and end < len(before):
                paused = before[k - 1].pause and before[end - 1].pause and spoken <= 3
                replaced = before[i].kind == before[end].kind != "word" or (
                    before[i].kind == "word" and before[i].text == before[end].text and spoken <= 6) or (
                    before[i].text in _DAYS and before[end].text in _DAYS)
                if negated:  # "we are not sorry we came": a "not" only goes if the speaker clearly stopped
                    allowed = before[k - 1].pause and (strong or replaced)
                else:
                    allowed = strong or paused or replaced
                if allowed:
                    yield end
            if not self._free(before[k]):
                spoken += 1
                negated |= before[k].text in NEGATIONS

    def _find_cues(self) -> dict[int, tuple[int, bool]]:
        """For every place where something may be taken back: where that phrase ends, and whether it is clear."""
        def length(k: int) -> int:
            texts = tuple(t.text for t in self.before[k:k + 2])
            return 2 if texts in _TAKE_BACK_PAIRS else int(texts[:1] != () and texts[0] in _TAKE_BACK)

        cues = {}
        for start in range(len(self.before)):
            end = start
            count = 0
            while count < 6 and (n := length(end)):
                end, count = end + n, count + 1
            if count:
                cues[start] = end, count > 1
        return cues


# --- the check ------------------------------------------------------------------------


def same_words(one: str, other: str) -> bool:
    """Exactly the same words, numbers and units in the same order. Only capitals, punctuation, fillers and the
    way a number is written may differ."""
    try:
        rows = [[token[:2] for token in _tokens(text, written=True)] for text in (one, other)]
    except Exception:  # as in changed_too_much
        log.exception("Could not compare the second answer")
        return False
    return rows[0] == rows[1]


def changed_too_much(heard: str, cleaned: str, dictionary: Sequence[str] = (), triggers: Sequence[str] = ()) -> str:
    """Why `cleaned` cannot be a clean-up of `heard`, or "". `dictionary` holds spellings that may replace what
    sounds like them. In `cleaned`, ⟦S1⟧ stands for the first of the snippet `triggers`."""
    if not re.search(r"\w", cleaned):
        return "empty"
    try:
        return _problem(heard, cleaned, dictionary, triggers)
    except Exception:  # whatever is wrong here must not cost the user their text
        log.exception("Could not compare the clean-up with what was heard")
        return "the comparison failed"


def _problem(heard: str, cleaned: str, dictionary: Sequence[str], triggers: Sequence[str]) -> str:
    # What was said can be written in more than one way.
    said = {t for text in {without_fillers(heard), without_fillers(without_commands(heard))}
            for t in (text, _clock_times(text))}
    written = {cleaned, re.sub(r"(?<![\d/])1/2(?![\d/])", "half", cleaned)}
    if len(re.findall(r"^\s*\d+[.)]\s", cleaned, re.MULTILINE)) > 1:  # the numbers of a list may be mere layout
        written |= {re.sub(r"^\s*\d+[.)]\s", "", text, flags=re.MULTILINE) for text in written}
    after = [(text, _tokens(text, written=True)) for text in sorted(written, key=len, reverse=True)]
    spellings = [t for word in dictionary if (t := _tokens(word))]
    phrases = [_tokens(t) for t in triggers]
    reason, effort = "", 0
    for before, (text, row) in product([_tokens(t) for t in sorted(said, key=lambda t: t != heard)], after):
        present = {t.text for t in row}
        comparison = _Comparison(before, row, text, [s for s in spellings if s[0].text in present], phrases, effort)
        problem = comparison.problem()
        effort = comparison.effort
        if not problem:
            return ""
        reason = reason or problem
    return reason
