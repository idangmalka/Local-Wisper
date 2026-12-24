"""Simple tidying without a language model, and a check on what a language model returns."""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence
from difflib import SequenceMatcher
from fractions import Fraction

_FILLER = re.compile(r"(?:(?<=[\s,])|^)(?:um+|uh+|uhm+|erm+|hmm+|mm+)\b[,.…]*\s*", re.IGNORECASE)
# Only words nobody means twice; "that that" and "had had" can be right.
_STUTTER = re.compile(r"\b(the|a|an|i|to|we|is|in|and|it|of|you|my|for|on|this|with)(?:[,\s]+\1\b)+", re.IGNORECASE)
_COMMAND = re.compile(r"\b(?:bullet point|new line|new paragraph|question mark|exclamation (?:mark|point))\b", re.IGNORECASE)  # spoken formatting


def tidy(text: str) -> str:
    """The transcript without "um"s and stuttered small words, starting with a capital, and with spoken
    "new line" and "new paragraph" carried out."""
    parts = re.split(r"[\s,.]*\b(new line|new paragraph)\b[\s,.]*", text, flags=re.IGNORECASE)
    result = _tidy(parts[0]) if parts[0].strip() else ""
    for command, part in zip(parts[1::2], parts[2::2]):
        result += ("\n" if command.lower() == "new line" else "\n\n") + (_tidy(part) if part.strip() else "")
    return result.strip() or text.strip()


def _tidy(text: str) -> str:
    result = _FILLER.sub("", text)
    result = _STUTTER.sub(r"\1", result)
    result = re.sub(r"\s+([,.;:?!])", r"\1", " ".join(result.split())).lstrip(",.;: ")
    result = re.sub(r"([.?!]\s+)([a-z])", lambda m: m[1] + m[2].upper(), result)
    return result[:1].upper() + result[1:] if result else text.strip()


# --- is this still what was said? ---------------------------------------------
#
# A wrong "no" here only costs polish (the text is then tidied locally); a wrong "yes" pastes something
# the user did not say. So the numbers must be the same and in the same order, every "not" must still be
# there and about the same thing, nearly every word must remain, in order, and a new word must at least
# sound like something that was said.

_CUE = re.compile(r"\b(?:no|sorry|i mean|wait|actually|scratch that|rather|instead|make (?:it|that)|correction)\b")
_NEGATIONS = {"not", "never", "without", "nothing", "nobody", "none", "neither", "nor", "no",
              "nowhere", "noone"}
# May come and go: fillers, small grammar words, and words that turn into punctuation or symbols.
_LIGHT = set("""a an the and or so well like you know okay ok oh yeah just really basically actually i mean kind sort of um uh
    to in on at is are was were be am it that this we my our your as if then but do does did have has had will would for with
    let us sorry wait rather instead correction scratch past after half quarter clock o
    dash dot slash underscore hyphen comma period colon semicolon quote unquote point hash at sign
    dollar dollars buck bucks percent euro euros pound pounds bullet new line paragraph open close bracket parenthesis
    equals plus minus negative""".split())
_UNITS = {w: n for n, w in enumerate("""zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen
    fifteen sixteen seventeen eighteen nineteen""".split())}
_TENS = {w: n * 10 for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_SCALES = {"hundred": 100, "thousand": 1000, "k": 1000, "million": 10**6, "billion": 10**9}
_ORDINALS = {w: n for n, w in enumerate("""first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth
    thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth""".split(), 1)} | {"thirtieth": 30}
_VALUES = _UNITS | _TENS | _ORDINALS | {"oh": 0, "dozen": 12}
_HOURS = "one two three four five six seven eight nine ten eleven twelve".split()
_MONEY = {"dollar": r"\$|\bdollars?\b|\bbucks?\b", "euro": r"\u20ac|\beuros?\b", "pound": r"\u00a3|\bpounds?\b",
          "percent": r"%|\bpercent\b"}


def _words(text: str) -> list[str]:
    """Lower-case words, with contractions written out so that "don't" equals "do not"."""
    text = text.lower().replace("\u2019", "'")
    for short, full in (("won't", "will not"), ("can't", "can not"), ("cannot", "can not"), ("n't", " not"), ("'m", " am"),
                        ("'re", " are"), ("'ll", " will"), ("'ve", " have"), ("'d", " would"), ("'s", " is"),
                        ("no where", "nowhere"), ("no one", "noone"), ("no body", "nobody"),
                        ("gonna", "going to"), ("wanna", "want to"), ("gotta", "got to")):
        text = re.sub((r"\b" if short[0].isalpha() and short != "n't" else "") + re.escape(short) + r"\b", full, text)
    return re.findall(r"[^\W_]+", re.sub(r"(?<=\d),(?=\d)", "", text))


# --- numbers


def _number_tokens(text: str) -> list[str]:
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text.lower().replace("\u2019", "'").replace("\u2212", "-"))
    text = re.sub(r"(?<=\d):00\b", "", text)
    # A minus sign, not the dash of a range (5-6), a word (level-5) or a list.
    text = re.sub(r"(?<![\w-])-(?=[$\u20ac\u00a3]?\d)|(?<=\d )- (?=\d)", " minus ", text)
    text = re.sub(r"(?<=\d)k\b", " k ", text)
    return re.findall(r"\d+(?:\.\d+)*|[^\W\d_]+(?:'[^\W\d_]+)*", text)


def _read_number(run: list[str]) -> str:
    """The digits of a run of number words: "twenty three thousand" is 23000, "nineteen ninety nine" 1999,
    "nine oh five" 905."""
    out: list[str] = []
    i = 0
    while i < len(run):
        total = group = Fraction(0)
        last_scale, room = float("inf"), 0  # room: what may still be added to the group (100, 10 or 0)
        started = False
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
                i += 1
            elif word[0].isdigit():
                if started:
                    break
                if word.count(".") > 1 or (word[0] == "0" and len(word) > 1 and "." not in word):
                    out.append(word)  # a version, or the minutes of 9:05
                    i += 1
                    break
                group, started, room = Fraction(word), True, 0
                i += 1
            elif word == "point":
                decimals = ""
                i += 1
                while i < len(run) and (run[i] in _UNITS or run[i].isdigit()):
                    decimals += str(_UNITS.get(run[i], run[i]))
                    i += 1
                group, started, room = group + Fraction(int(decimals or 0), 10 ** len(decimals)), True, 0
            else:
                value = _VALUES[word]
                if started and (value >= room or value == 0):
                    break
                group, started = group + value, True
                room = 10 if value >= 20 and value % 10 == 0 else 0
                i += 1
        if started:
            number = total + group
            out.append(str(number.numerator) if number.denominator == 1 else repr(float(number)))
    return "".join(out)


def _numbers(text: str, retractions: bool = False) -> list[tuple[str, bool]]:
    """The numbers in a text in order, as digits. True marks one the speaker took back ("at five, no, six")."""
    found: list[tuple[str, int, int]] = []  # digits, first and last token
    tokens = [*_number_tokens(text), ""]
    run: list[str] = []
    for i, word in enumerate(tokens):
        following = tokens[i + 1] if i + 1 < len(tokens) else ""
        numeric = word in _VALUES or word in _SCALES or word[:1].isdigit()
        if numeric or (run and word in ("and", "point") and (following in _VALUES or following[:1].isdigit())
                       and (word == "point" or run[-1] in _SCALES)):
            run.append(word)
            continue
        start = i - len(run)
        while run and run[0] == "oh":
            run, start = run[1:], start + 1
        if run and (digits := _read_number(run)):
            sign = "-" if start and tokens[start - 1] in ("minus", "negative") else ""
            found.append((sign + digits, start, i))
        run = []
    result = []
    for n, (digits, _, end) in enumerate(found):
        between = tokens[end:found[n + 1][1]] if n + 1 < len(found) else []
        result.append((digits, retractions and len(between) <= 5 and bool(_CUE.search(" ".join(between)))))
    return result


def _same_numbers(heard: str, cleaned: str) -> bool:
    texts = {heard, _spoken_times(heard)}
    # The numbering of a list may be something that was said ("first ...") or only layout.
    versions = {cleaned}
    if len(re.findall(r"^\s*\d+[.)]\s", cleaned, re.MULTILINE)) > 1:
        versions.add(re.sub(r"^\s*\d+[.)]\s", "", cleaned, flags=re.MULTILINE))
    written = {"".join(digits for digits, _ in _numbers(version)) for version in versions}
    for text in texts:
        possible = {""}
        for digits, taken_back in _numbers(text, retractions=True):
            possible = {p + digits for p in possible} | (possible if taken_back else set())
            possible = {p for p in possible if any(w.startswith(p) for w in written)}
        if possible & written:
            return True
    return False


def _spoken_times(text: str) -> str:
    """"half past three" as "three thirty", the way it may be written."""
    def replace(match: re.Match) -> str:
        part, side, hour = match[1], match[2], _HOURS.index(match[3])
        if side in ("to", "till"):
            return f"{_HOURS[hour - 1]} {'forty five' if part == 'quarter' else 'thirty'}"
        return f"{_HOURS[hour]} {'fifteen' if part == 'quarter' else 'thirty'}"

    pattern = rf"\b(?:a )?(half|quarter) (past|after|to|till) ({'|'.join(_HOURS)})\b"
    return re.sub(pattern, replace, text.lower())


# --- words


@functools.lru_cache(maxsize=4096)
def _alike(a: str, b: str, least: float = 0.6) -> bool:
    return a == b or SequenceMatcher(None, a, b, autojunk=False).ratio() >= least


def _sounds_like(phrase: str, said: list[str], least: float = 0.6) -> bool:
    """Whether up to four neighbouring words together resemble `phrase` ("cooper netties", Kubernetes)."""
    target = "".join(_words(phrase))
    return any(_alike(target, "".join(said[i:i + n]), least) for n in range(1, 5) for i in range(len(said) - n + 1))


def heard_phrase(phrase: str, heard: str) -> bool:
    """Whether the phrase was said, allowing for a mis-hearing."""
    return _sounds_like(phrase, _words(heard), 0.75)


def _plain(word: str) -> bool:
    return word in _LIGHT or word in _VALUES or word in _SCALES or word[0].isdigit()


def _negated(words: list[str]) -> list[tuple[str, tuple[str, ...], str]]:
    """Every "not" with the two words it is about, and the word or number before it."""
    found = []
    for i, word in enumerate(words):
        if word in _NEGATIONS and words[i - 1:i] != [word]:  # "no no" counts once
            about = [w for w in words[i + 1:] if not _plain(w) and w not in _NEGATIONS][:2]
            earlier = [w for w in words[:i] if (w in _VALUES or w[0].isdigit() or not _plain(w)) and w not in _NEGATIONS]
            found.append((word, tuple(about), earlier[-1] if earlier else ""))
    return found


def _same_negations(before: list[str], after: list[str]) -> str:
    said, written = _negated(before), _negated(after)

    def same(a, b) -> bool:
        if a[0] != b[0]:
            return False
        if len(a[1]) == len(b[1]) and all(_alike(x, y) for x, y in zip(a[1], b[1])):
            return True
        x, y = "".join(a[1]), "".join(b[1])  # "front end" may have become "frontend"
        return bool(x and y) and (x.startswith(y) or y.startswith(x))

    n = 0
    for negation in said:
        if n < len(written) and same(negation, written[n]):
            n += 1
            continue
        word, about, previous = negation
        taken_back = word == "no" and previous and previous not in after  # "to Mark, no, to Sarah"
        repeated = any(same(negation, other) for other in written)
        if not taken_back and not repeated:
            return 'a "not" is missing'
    return "" if n == len(written) else 'a "not" was added'


def _in_order(before: list[str], after: list[str]) -> int:
    """How many words of `after` appear in `before` in the same order."""
    row = [0] * (len(before) + 1)
    for word in after:
        diagonal = 0
        for i, said in enumerate(before, 1):
            above = row[i]
            row[i] = diagonal + 1 if word == said else max(above, row[i - 1])
            diagonal = above
    return row[-1]


def changed_too_much(heard: str, cleaned: str, dictionary: Sequence[str] = (), replaced: Sequence[str] = ()) -> str:
    """Why `cleaned` cannot be a clean-up of `heard`, or "". `dictionary` holds spellings that may replace what
    sounds like them; `replaced` holds phrases that rightly disappeared (snippet triggers)."""
    heard = _COMMAND.sub(" ", tidy(heard))
    before, after = _words(heard), _words(cleaned)
    if not after and not replaced:
        return "empty"
    if len(after) > 1.3 * len(before) + 5:
        return "longer"
    if not _same_numbers(heard, cleaned):
        return "a number changed"
    for name, pattern in _MONEY.items():
        if bool(re.search(pattern, heard.lower())) != bool(re.search(pattern, cleaned.lower())):
            return f"{name} added or missing"
    if problem := _same_negations(before, after):
        return problem

    spellings = [w for w in dictionary if set(_words(w)) & set(after) and _sounds_like(w, before, 0.5)]
    spelled = {part for w in spellings for part in _words(w)}
    before_set, after_set = set(before), set(after)
    gone = {part for phrase in replaced for part in _words(phrase)}
    joined_before, joined_after = "".join(before), "".join(after)
    content = [w for w in before_set if not _plain(w) and w not in _NEGATIONS and not any(_alike(w, g, 0.75) for g in gone)]
    lost = [w for w in content if w not in after_set and w not in joined_after and not any(_alike(w, a) for a in after_set)]
    corrected = bool(_CUE.search(heard.lower()))
    if len(lost) - 3 * len(spellings) > (0.6 if corrected else 0.34) * len(content):
        return "shorter"
    allowed_changes = len(after) // 12
    new = [w for w in after_set - before_set if not _plain(w) and w not in spelled and w not in joined_before
           and w not in _NEGATIONS and not any(_alike(w, b) for b in before_set) and not _sounds_like(w, before)]
    if len(new) > allowed_changes:
        return "different words"
    kept = [w for w in after if w in before_set and not _plain(w)]
    if len(kept) - _in_order([w for w in before if not _plain(w)], kept) > allowed_changes:
        return "different order"
    return ""
