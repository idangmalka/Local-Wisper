"""Simple tidying without a language model, and a check on what a language model returns."""

from __future__ import annotations

import re
from collections.abc import Sequence
from difflib import SequenceMatcher

_FILLER = re.compile(r"(?:(?<=[\s,])|^)(?:um+|uh+|uhm+|erm+|hmm+|mm+)\b[,.…]*\s*", re.IGNORECASE)
# Only words nobody means twice; "that that" and "had had" can be right.
_STUTTER = re.compile(r"\b(the|a|an|i|to|we|is|in|and|it|of|you|my|for|on|this|with)(?:[,\s]+\1\b)+", re.IGNORECASE)
_COMMAND = re.compile(r"\b(?:bullet point|new line|new paragraph)\b", re.IGNORECASE)  # spoken formatting


def tidy(text: str) -> str:
    """The transcript without "um"s and stuttered small words, starting with a capital."""
    result = _FILLER.sub("", text)
    result = _STUTTER.sub(r"\1", result)
    result = re.sub(r"\s+([,.;:?!])", r"\1", " ".join(result.split())).lstrip(",.;: ")
    result = re.sub(r"([.?!]\s+)([a-z])", lambda m: m[1] + m[2].upper(), result)
    return result[:1].upper() + result[1:] if result else text.strip()


# --- is this still what was said? ---------------------------------------------
#
# A wrong "no" here only costs polish (the text is then tidied locally), a wrong "yes" pastes something
# the user did not say. So: every number, every "not" and nearly every word must still be there, and
# new words must at least sound like something that was said.

_SAID_OTHERWISE = re.compile(r"\b(no|sorry|i mean|wait|actually|scratch that|rather|instead|make (?:it|that)|correction)\b")
_NEGATIONS = {"not", "never", "without", "nothing", "nobody", "none", "neither", "nor", "no"}
# May come and go: fillers, small grammar words, and words that turn into punctuation or symbols.
_LIGHT = set("""a an the and or so well like you know okay ok oh yeah just really basically actually i mean kind sort of um uh
    to in on at is are was were be am it that this we my our your as if then but do does did have has had will would for with
    let us sorry wait rather instead correction scratch no
    dash dot slash underscore hyphen comma period colon semicolon quote unquote question exclamation mark point hash at sign
    dollar dollars percent euro euros pound pounds bullet new line paragraph open close bracket parenthesis equals plus minus""".split())
_UNITS = {w: n for n, w in enumerate("""zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen
    fifteen sixteen seventeen eighteen nineteen""".split())}
_TENS = {w: n * 10 for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}
_ORDINALS = {w: n for n, w in enumerate("""first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth
    thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth""".split(), 1)} | {"thirtieth": 30}
_VALUES = _UNITS | _TENS | _ORDINALS | {"oh": 0, "dozen": 12}
_VAGUE = {"one", "first", "second", "oh"}  # often no number at all


def _words(text: str) -> list[str]:
    """Lower-case words, with contractions written out so that "don't" equals "do not"."""
    text = text.lower().replace("\u2019", "'")
    for short, full in (("won't", "will not"), ("can't", "can not"), ("cannot", "can not"), ("n't", " not"), ("'m", " am"),
                        ("'re", " are"), ("'ll", " will"), ("'ve", " have"), ("'d", " would"), ("'s", " is"),
                        ("gonna", "going to"), ("wanna", "want to"), ("gotta", "got to")):
        text = re.sub(re.escape(short) + r"\b", full, text)
    return re.findall(r"[^\W_]+", re.sub(r"(?<=\d),(?=\d)", "", text))


def _number_readings(run: list[str]) -> set[str]:
    """Every way a run of number words can be written: "twenty three" is 23, and also 20 and 3."""
    readings = set()
    for start in range(len(run)):
        total = group = 0
        merged: list[int] = []  # "nineteen ninety nine" as 19, 99
        for i, word in enumerate(run[start:start + 14]):
            if word == "and":
                continue
            if word in _SCALES:
                scale = _SCALES[word]
                if scale == 100:
                    group = (group or 1) * 100
                else:
                    total, group = total + (group or 1) * scale, 0
                readings.add(str(scale))
            else:
                value = _VALUES[word]
                if merged and value < 10 and merged[-1] % 10 == 0 and 20 <= merged[-1] < 100:
                    merged[-1] += value
                else:
                    merged.append(value)
                group += value
                readings.add("".join(map(str, merged)))
            readings.add(str(total + group))
    return readings


def _numbers(text: str) -> list[tuple[list[str], set[str]]]:
    """The numbers in a text: the words each is made of, and what it can be written as."""
    found, run = [], []
    for word in [*_words(text), ""]:
        if word in _VALUES or word in _SCALES or (word == "and" and run):
            run.append(word)
            continue
        while run and run[-1] == "and":
            run.pop()
        if run:
            found.append((run, _number_readings(run)))
        run = []
        for digits in re.findall(r"\d+", word):
            found.append(([word], {digits.lstrip("0") or "0"}))
    return found


def _alike(a: str, b: str, least: float = 0.6) -> bool:
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= least


def _sounds_like(phrase: str, said: list[str], least: float = 0.6) -> bool:
    """Whether up to four neighbouring words together resemble `phrase` ("cooper netties", Kubernetes)."""
    target = "".join(_words(phrase))
    return any(_alike(target, "".join(said[i:i + n]), least) for n in range(1, 5) for i in range(len(said) - n + 1))


def heard_phrase(phrase: str, heard: str) -> bool:
    """Whether the phrase was said, allowing for a mis-hearing."""
    return _sounds_like(phrase, _words(heard), 0.75)


def changed_too_much(heard: str, cleaned: str, dictionary: Sequence[str] = (), replaced: Sequence[str] = ()) -> str:
    """Why `cleaned` cannot be a clean-up of `heard`, or "". `dictionary` holds spellings that may replace what
    sounds like them; `replaced` holds phrases that rightly disappeared (snippet triggers)."""
    heard = _COMMAND.sub(" ", tidy(heard))
    # The numbering of a list is layout, not something that was said.
    if len(re.findall(r"^\s*\d+[.)]\s", cleaned, re.MULTILINE)) > 1:
        cleaned = re.sub(r"^\s*\d+[.)]\s", "", cleaned, flags=re.MULTILINE)
    before, after = _words(heard), _words(cleaned)
    if not after and not replaced:
        return "empty"
    if len(after) > 1.3 * len(before) + 5:
        return "longer"
    corrected = bool(_SAID_OTHERWISE.search(heard.lower()))
    spellings = [w for w in dictionary if set(_words(w)) & set(after) and _sounds_like(w, before, 0.5)]
    spelled = {part for w in spellings for part in _words(w)}

    # Numbers: none that was not said, and none lost.
    said, written = _numbers(heard), _numbers(cleaned)
    may_write = {reading for _, readings in said for reading in readings} | {w for w in spelled if w.isdigit()}
    if re.search(r"\b(half|quarter)\b", heard.lower()):
        may_write |= {"15", "25", "30", "45", "50", "75", "5"}
    for run, readings in written:
        if not readings & may_write and not set(run) <= {*before, *spelled, "one"}:
            return "a number changed"
    wrote = {reading for _, readings in written for reading in readings}
    for run, readings in said:
        if not set(run) <= _VAGUE and not readings & wrote and not corrected:
            return "a number is missing"

    before_set, after_set = set(before), set(after)
    gone = {part for phrase in replaced for part in _words(phrase)}
    is_number = _VALUES.keys() | _SCALES.keys()
    joined_before, joined_after = "".join(before), "".join(after)

    def plain(word: str) -> bool:
        return word in _LIGHT or word in is_number or word.isdigit()

    lost = [w for w in before_set - after_set if not plain(w) and not any(_alike(w, g, 0.75) for g in gone) and w not in joined_after
            and w not in _NEGATIONS and not any(_alike(w, a) for a in after_set)]
    content = [w for w in before_set if not plain(w) and w not in _NEGATIONS and w not in gone]

    # "not": may only go when the speaker took something back. Stutters ("no no") count once.
    def negations(words: list[str]) -> int:
        return sum(w in _NEGATIONS for w, previous in zip(words, ["", *words]) if w != previous)

    fewer = negations(before) - negations(after) - sum(w in _NEGATIONS for w in gone)
    if fewer < 0:
        return "a \"not\" was added"
    if fewer > 0 and not (corrected and len(after) < len(before) - fewer):
        return "a \"not\" is missing"

    explained = 3 * len(spellings)
    if len(lost) - explained > (0.6 if corrected else 0.34) * len(content):
        return "shorter"
    new = [w for w in after_set - before_set if not plain(w) and w not in spelled and w not in joined_before
           and w not in _NEGATIONS and not any(_alike(w, b) for b in before_set) and not _sounds_like(w, before)]
    if len(new) > (len(after) // 12):
        return "different words"
    return ""
