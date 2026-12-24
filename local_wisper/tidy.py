"""Simple tidying without a language model."""

from __future__ import annotations

import re

_UM = r"(?:um+|uh+|uhm+|erm+|hmm+|mm+)\b"
_FILLER = re.compile(rf"(?:(?<=[\s,])|^){_UM}(?:[,\u2026]|\.(?!\d))*[^\S\n]*", re.IGNORECASE)
_LAST_FILLER = re.compile(rf"(?<=[^\s,.;:?!\u2026])[\s,]+{_UM}(?:[\s,]+{_UM})*[\s,]*"
                          # Dots are only a hesitation ("um... work"), unless a new sentence may follow.
                          rf"([.?!](?![.?!\d])|(?:\.\.+|\u2026)(?=\s+(?!I\b)(?-i:[A-Z])))[^\S\n]*", re.IGNORECASE)
_NUMBER = ("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
           "nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand zero oh").replace(" ", "|")
_AFTER_NUMBER = re.compile(rf"(?:\d|\b(?:{_NUMBER}|half))[\s,]*$", re.IGNORECASE)
_LENGTH = r"(?:[cmk]?m|inch(?:es)?|feet|microns?|(?:milli|centi|kilo)?met(?:er|re)s?)\b"
# Only words nobody means twice; "that that" and "had had" can be right.
_STUTTER = re.compile(r"\b(the|a|an|i|to|we|is|in|and|it|of|you|my|for|on|this|with)(?:[,\s]+\1\b)+", re.IGNORECASE)
_COMMAND = re.compile(r"[\s,.]*\b(bullet point|new line|new paragraph|question mark|exclamation (?:mark|point)|"
                      r"(?:open|close) (?:bracket|parenthesis|quote)s?)\b(?:[\s,]|\.(?!\d))*", re.IGNORECASE)  # spoken formatting
# Next to these words the phrase is meant itself: "a new line of credit", "add a question mark".
_NAMED_BY = set("""a an the this that these those our my your his her its their another each every any some one no first last
    next add added start started draw in on with per brand entire whole which what of""".split())
_NAMED_WITH = set("of for in from is was are were has that which between break character characters char symbol symbols item items at".split())


def _commands(text: str) -> list[re.Match]:
    """The places where formatting was asked for, not talked about."""
    found = []
    for match in _COMMAND.finditer(text):
        earlier = re.findall(r"\w+", text[:match.start()])[-1:]
        later = re.match(r"\w*", text[match.end():])[0]
        if match[1].split()[1][0].isupper() and re.match(r"\s*[A-Z]", text[match.end(1):]):
            continue  # a name: "New Line Cinema"
        paused = re.search(r"[,.]", match[0][:match.start(1) - match.start()])
        if (paused or not earlier or earlier[0].lower() not in _NAMED_BY) and later.lower() not in _NAMED_WITH:
            found.append(match)
    return found


def without_commands(text: str) -> str:
    """The text without spoken formatting; a new line or paragraph stays as a line break."""
    for match in reversed(_commands(text)):
        gap = "\n" if match[1].lower().startswith("new") else " "
        text = f"{text[:match.start()]}{gap}{text[match.end():]}"
    return text


def tidy(text: str) -> str:
    """The transcript without "um"s and stuttered small words, starting with a capital, and with spoken
    "new line" and "new paragraph" carried out."""
    result, start = "", 0
    for match in _commands(text):
        if (command := match[1].lower()) in ("new line", "new paragraph"):
            result += _tidy(text[start:match.start()]) + ("\n" if command == "new line" else "\n\n")
            start = match.end()
    return (result + _tidy(text[start:])).strip() or text.strip()


def _hesitates(mm: re.Match) -> bool:
    """Whether this "mm" is a sound and not millimetres. Only if it clearly is: a sound too many is a blemish, a unit
    too few is a mistake."""
    before, after = mm.string[:mm.start()].rstrip(" "), mm.string[mm.end():]
    if _AFTER_NUMBER.search(before):
        return False
    if not before or before[-1] in ".!?\u2026\n":  # "Mm, I think so", but "mm to inches"
        return not re.match(rf"[\s,]+(?:to|into|and|or|not|from|than|vs|is|are|per|instead|{_LENGTH})\b", after, re.IGNORECASE)
    return (before[-1] == "," and bool(re.match(r"\s*(?:[,.!?;\u2026]|$)", after))  # "so, mm, yes", but "cm, mm, or inches"
            and not re.search(rf"\b{_LENGTH},$", before, re.IGNORECASE)
            and not re.match(rf"[\s,]+(?:(?:and|or|not)\s+)?{_LENGTH}", after, re.IGNORECASE))


def without_fillers(text: str) -> str:
    """The text without "um"s. One that ends a sentence leaves the end there: "send it, um. Then call"."""
    text = re.sub(r"\bmm\b", lambda m: m[0] if _hesitates(m) else m[0][0] + "\ue000" + m[0][1], text, flags=re.IGNORECASE)
    return _FILLER.sub("", _LAST_FILLER.sub(r"\1 ", text)).replace("\ue000", "")


def _one_space(text: str) -> str:
    return "\n".join(" ".join(line.split()) for line in text.split("\n") if line.strip())


def _tidy(text: str) -> str:
    result = without_fillers(text)
    result = _STUTTER.sub(r"\1", result)
    result = re.sub(r"\s+([,;:?!]|\.(?!\d))", r"\1", _one_space(result))
    result = re.sub(r"^(?:[,;: ]|\.(?!\d))+", "", result)
    result = re.sub(r"((?<!\.\w)[.?!]\s+)([a-z])", lambda m: m[1] + m[2].upper(), result)
    return result[:1].upper() + result[1:] if result else text.strip()
