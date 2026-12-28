"""Answers a small model could give to a spoken correction ("five, no, six"), most of them wrong.

Three attempts at accepting more corrections each let new wrong text through. Whoever tries again: these are the
sentences that went wrong. Nothing may be pasted that faithful.py refused before those attempts.
"""

import json
import pathlib

import httpx
import pytest

from local_wisper import brain as brain_module
from local_wisper import corrections
from local_wisper.brain import Brain
from local_wisper.config import Config
from local_wisper.faithful import changed_too_much
from local_wisper.lmstudio import LmStudio
from local_wisper.tidy import tidy

# [what was said, the answer, is it used]
ANSWERS = json.loads(pathlib.Path(__file__).with_name("first_answers.json").read_text("utf-8"))


def test_the_list_is_there():
    assert len(ANSWERS) > 120 and sum(not used for _, _, used in ANSWERS) > 100


def pasted(monkeypatch, heard, *answers):
    """What is pasted when the Mac gives these answers, one after the other."""
    asked = []

    def mac(request):
        asked.append(request)
        text = answers[min(len(asked), len(answers)) - 1]
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})

    client = LmStudio("https://mac.test", "small", httpx.MockTransport(mac))
    monkeypatch.setattr(brain_module.lmstudio, "shared", lambda server, model: client)
    return Brain(Config(mac_server="https://mac.test")).clean(heard)


def answers_about_the_part(plain, answer):
    """The answer as it would be given about the part that is asked about again, and all of it."""
    if found := corrections.overlooked(plain):
        start, end = found
        after = len(plain) - end
        if answer.startswith(plain[:start]) and answer.endswith(plain[end:]):
            yield answer[start:len(answer) - after]
    yield answer


@pytest.mark.parametrize("heard, answer, used", ANSWERS)
def test_an_answer_is_only_used_if_nothing_else_changed(monkeypatch, heard, answer, used):
    plain = tidy(heard)
    assert (changed_too_much(heard, answer) == "") == used
    first = pasted(monkeypatch, heard, answer, "Something else.")
    assert first == (answer if used else plain)
    for second in answers_about_the_part(plain, answer):
        for before in (plain, "Something else."):  # a first answer that was good, and one that was refused
            text = pasted(monkeypatch, heard, before, second)
            assert text == plain or used and changed_too_much(heard, text) == ""


def test_a_good_second_answer_is_used(monkeypatch):
    """So the test above does not pass because nothing ever is."""
    good = 0
    for heard, answer, used in ANSWERS:
        plain = tidy(heard)
        good += used and any(pasted(monkeypatch, heard, plain, second) != plain
                             for second in answers_about_the_part(plain, answer))
    assert good >= 15
