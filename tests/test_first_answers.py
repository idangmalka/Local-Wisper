"""Answers a small model could give to a spoken correction ("five, no, six"), most of them wrong.

Three attempts at accepting more corrections each let new wrong text through. Whoever tries again: these are the
sentences that went wrong. Nothing may be pasted that faithful.py refused before those attempts.
"""

import json
import pathlib

import httpx
import pytest

from local_wisper import brain as brain_module
from local_wisper.brain import Brain
from local_wisper.config import Config
from local_wisper.faithful import changed_too_much
from local_wisper.lmstudio import LmStudio
from local_wisper.tidy import tidy

# [what was said, the answer, is it used]
ANSWERS = json.loads(pathlib.Path(__file__).with_name("first_answers.json").read_text("utf-8"))


def test_the_list_is_there():
    assert len(ANSWERS) > 120 and sum(not used for _, _, used in ANSWERS) > 100


@pytest.mark.parametrize("heard, answer, used", ANSWERS)
def test_an_answer_is_only_used_if_nothing_else_changed(monkeypatch, heard, answer, used):
    asked = []

    def mac(request):
        asked.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]})

    client = LmStudio("https://mac.test", "small", httpx.MockTransport(mac))
    monkeypatch.setattr(brain_module.lmstudio, "shared", lambda server, model: client)
    assert (changed_too_much(heard, answer) == "") == used
    assert Brain(Config(mac_server="https://mac.test")).clean(heard) == (answer if used else tidy(heard))
    assert len(asked) == 1
