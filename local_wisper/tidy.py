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
_MILLIMETRES = re.compile(rf"((?:\d|\b(?:{_NUMBER}|half|few|in|of|per))[\s,]+m)(?=m\b)", re.IGNORECASE)  # not a hesitation
_LENGTH = r"(?:[ck]?m|inch(?:es)?|feet|microns?|(?:centi|kilo)?met(?:er|re)s?)"
_LINK = r"\s+(?:to|into|from|and|or|not|than|vs)\s+"
_CONVERSION = re.compile(rf"(\b{_LENGTH}{_LINK}m)(?=m\b)|(\bm)(?=m{_LINK}{_LENGTH}\b)|"  # "cm to mm", "mm to inches"
                         r"(\bconvert\s+m)(?=m\s+(?:to|into)\b)|(\b(?:to|into)\s+m)(?=m\s*(?:[.?!;:]|$))", re.IGNORECASE)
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


def without_fillers(text: str) -> str:
    """The text without "um"s. One that ends a sentence leaves the end there: "send it, um. Then call"."""
    text = _CONVERSION.sub(lambda m: m[0] + "\ue000", text)
    text = _MILLIMETRES.sub("\\1\ue000", text)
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
