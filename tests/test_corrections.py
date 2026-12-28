"""The speaker corrects themselves: only the correction is pasted, and nothing else is lost."""

import json
import re
import time

import httpx
import pytest

from local_wisper import brain as brain_module
from local_wisper import corrections
from local_wisper.brain import Brain
from local_wisper.config import Config
from local_wisper.faithful import changed_too_much
from local_wisper.lmstudio import LmStudio


@pytest.mark.parametrize("heard, cleaned", [
    ("We need five chairs. No, six.", "We need six chairs."),
    ("we need five chairs, no, six", "We need 6 chairs."),
    ("Book a table for four people, sorry, five.", "Book a table for five people."),
    ("The meeting is on Tuesday morning, I mean Wednesday.", "The meeting is on Wednesday morning."),
    ("Take two tablets, wait, no, three.", "Take three tablets."),
    ("It costs forty dollars. I mean fifty.", "It costs $50."),
    ("We need five chairs, no, six, and a table.", "We need six chairs and a table."),
    ("We need five folding chairs, no, six.", "We need six folding chairs."),
    ("We need five chairs, or rather, six, for tonight.", "We need six chairs for tonight."),
])
def test_a_correction_may_take_the_place_of_what_it_corrects(heard, cleaned):
    assert changed_too_much(heard, cleaned) == ""


@pytest.mark.parametrize("heard, cleaned", [
    ("We need five chairs, not six.", "We need six chairs."),
    ("We need five chairs, no, six.", "We need sixty chairs."),
    ("We need five chairs, no, six.", "We need five six chairs."),
    ("We need five folding chairs, no, six.", "We need six chairs."),
    ("We need five chairs, no, six tables.", "We need six chairs."),
    ("We need five chairs, no, six tables.", "We need six chairs tables."),
    ("We need five chairs and two tables, no, six.", "We need six chairs and two tables."),
    ("I have five chairs. No, six people came.", "I have six chairs. People came."),
    ("Do we need five chairs? No, six is enough.", "Do we need six chairs? Is enough."),
    ("Pay five dollars, no, six euros.", "Pay six dollars."),
    ("We need five chairs, no, Tuesday.", "We need Tuesday chairs."),
    ("There are no five chairs, no, six.", "There are six chairs."),
    ("We need five folding chairs, no, six.", "We need six folding."),
    ("We need five folding chairs, no, six.", "We need six chairs folding."),
    ("We need five chairs, no, six.", "Six."),
    ("It takes five to ten minutes, no, six.", "It takes six to ten minutes."),
    ("Pay five dollars on Tuesday, no, six.", "Pay six dollars on Tuesday."),
    ("Meet on Tuesday at five, no, Wednesday.", "Meet on Wednesday at six."),
    ("We need five chairs. No, six. No chairs are left.", "We need six chairs. Chairs are left."),
    ("Not five chairs, no, six.", "Six chairs."),
    ("We need five chairs, or six, for tonight.", "We need six chairs for tonight."),
    ("We need five chairs. There is no six.", "We need six chairs. There is."),
])
def test_a_correction_is_no_excuse_for_other_changes(heard, cleaned):
    assert changed_too_much(heard, cleaned)


class Mac:
    """Answers with `answers[transcript]`, or the transcript itself: a model that missed the correction."""

    def __init__(self, monkeypatch, answers, seconds=0.0):
        self.asked, self.systems, self.answers, self.seconds = [], [], answers, seconds
        client = LmStudio("https://mac.test", "small", httpx.MockTransport(self.handle))
        monkeypatch.setattr(brain_module.lmstudio, "shared", lambda server, model: client)
        self.brain = Brain(Config(mac_server="https://mac.test"))

    def handle(self, request):
        system, user = json.loads(request.content)["messages"]
        self.systems.append(system["content"])
        content = user["content"]
        said = re.search(r"<transcript>\n(.*)\n</transcript>", content, re.DOTALL)[1]
        self.asked.append(said)
        if len(self.asked) > 1:
            time.sleep(self.seconds)
        text = self.answers.get(said, said)
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


LONG = "I looked at the plan again. It is almost done. For example, let's say there's four. I mean three. Then we can start."
PART = "For example, let's say there's four. I mean three."


def test_a_missed_correction_is_looked_at_again_on_its_own(monkeypatch):
    mac = Mac(monkeypatch, {PART: "For example, let's say there's three."})
    assert mac.brain.clean(LONG) == ("I looked at the plan again. It is almost done. For example, let's say there's three. "
                                     "Then we can start.")
    assert mac.asked == [LONG, PART]  # only the sentence with the correction and the one before it
    assert mac.brain.last_error is None and mac.brain.last_provider.startswith("Mac")


def test_a_correction_inside_one_sentence_is_looked_at_again(monkeypatch):
    long = "The room is ready. Let's meet at five, no, six, at the office. Bring the plan."
    part = "Let's meet at five, no, six, at the office."
    mac = Mac(monkeypatch, {part: "Let's meet at six at the office."})
    assert mac.brain.clean(long) == "The room is ready. Let's meet at six at the office. Bring the plan."
    assert mac.asked == [long, part]


@pytest.mark.parametrize("said", [
    "I looked at the plan again. It is done. I mean three things by that.",
    "I looked at the plan again. Is it done? No, we wait until six.",
])
def test_ordinary_speech_stays_as_it_was_said(monkeypatch, said):
    assert Mac(monkeypatch, {}).brain.clean(said) == said


REFUSED = "The plan is done. We can start."  # an answer that lost part of what was said


def test_a_correction_is_still_looked_at_when_the_first_answer_was_refused(monkeypatch):
    mac = Mac(monkeypatch, {LONG: REFUSED, PART: "For example, let's say there's three."})
    assert mac.brain.clean(LONG) == LONG.replace("four. I mean three.", "three.")
    assert mac.asked == [LONG, PART]


def test_after_two_refused_answers_the_words_stay_as_they_were_said(monkeypatch):
    mac = Mac(monkeypatch, {LONG: REFUSED, PART: "For example, let's say there's thirty."})
    assert mac.brain.clean(LONG) == LONG
    assert mac.brain.last_provider == "" and mac.brain.last_error is None


def test_after_a_refused_answer_snippets_are_still_put_in(monkeypatch):
    said = LONG + " My street address."
    mac = Mac(monkeypatch, {said: REFUSED, PART: "For example, let's say there's three."})
    text = mac.brain.clean(said, snippet_list=[{"trigger": "my street address", "text": "1 Main Street"}])
    assert "there's three. Then" in text and "1 Main Street" in text and "four" not in text


def test_nothing_is_asked_again_when_the_mac_did_not_answer(monkeypatch):
    mac = Mac(monkeypatch, {})
    monkeypatch.setattr(mac.brain, "_run", lambda *a, **k: None)
    assert mac.brain.clean(LONG) == LONG and mac.asked == []


@pytest.mark.parametrize("answer", ["", "For example, let's say there's thirty.", "I think three is a good number, well done!"])
def test_a_bad_second_answer_changes_nothing(monkeypatch, answer):
    mac = Mac(monkeypatch, {PART: answer})
    assert mac.brain.clean(LONG) == LONG
    assert mac.brain.last_error is None and mac.brain.last_provider.startswith("Mac")


def test_a_slow_second_answer_is_not_waited_for_long(monkeypatch):
    mac = Mac(monkeypatch, {PART: "For example, let's say there's three."}, seconds=3)
    started = time.monotonic()
    assert mac.brain.clean(LONG) == LONG
    assert time.monotonic() - started < 1.5
    assert mac.brain.last_error is None


@pytest.mark.parametrize("said", ["The plan is done. We can start on Monday.", "Send it to Dana."])
def test_text_without_a_correction_is_asked_about_once(monkeypatch, said):
    mac = Mac(monkeypatch, {})
    assert mac.brain.clean(said) == said and mac.asked == [said]


def test_a_correction_that_was_carried_out_is_not_asked_about_again(monkeypatch):
    mac = Mac(monkeypatch, {LONG: LONG.replace("four. I mean three.", "three.")})
    assert mac.brain.clean(LONG) == LONG.replace("four. I mean three.", "three.")
    assert mac.asked == [LONG]


@pytest.mark.parametrize("text, part", [
    ("It is done. We need five, or rather six. Thanks.", "We need five, or rather six."),
    ("It is done. It takes twenty minutes, no, twenty five. Thanks.", "It takes twenty minutes, no, twenty five."),
    ("It is done. Pay 30 dollars. I mean, 35 dollars. Thanks.", "Pay 30 dollars. I mean, 35 dollars."),
    ("It is done. Meet at 6:30, wait, 7:15. Thanks.", "Meet at 6:30, wait, 7:15."),
    ("It is done. There are four I mean three people coming. Thanks.", "There are four I mean three people coming."),
    ("It is done. There are four, I mean three people coming. Thanks.", "There are four, I mean three people coming."),
    ("It is done. Turn left at the bank, sorry, the old school. Thanks.", "Turn left at the bank, sorry, the old school."),
    ("Book two rooms. Actually, three.", "Book two rooms. Actually, three."),  # all of it: asked in another way now
    ("Ask Maria, no, Peter, to call me.", "Ask Maria, no, Peter, to call me."),
])
def test_what_is_asked_about_again(text, part):
    start, end = corrections.overlooked(text)
    assert text[start:end] == part


@pytest.mark.parametrize("text", [
    "It is done. Is he in Paris? Actually, London. Thanks.",
    "It is done. Do we need five chairs? No, six. Thanks.",
    "It is done. I mean three things by that. Thanks.",
    "It is done. He has a dog, actually, a big one. Thanks.",
    "It is done. I called him, sorry, the line was bad. Thanks.",
    "Sorry, Dana. I was late.",
    "It is done. We sat down, no, six people had left. Thanks.",
    "It is done. There is no five. Thanks.",
    "It is done. Tell someone I mean three o'clock. Thanks.",
])
def test_what_is_not_asked_about_again(text):
    assert corrections.overlooked(text) is None


@pytest.mark.parametrize("heard, cleaned", [
    ("Do we need five chairs? No, six.", "Do we need six chairs?"),
    ("Do we meet on Tuesday morning? No, Wednesday.", "Do we meet on Wednesday morning?"),
])
def test_an_answer_to_a_question_is_not_a_correction(heard, cleaned):
    assert changed_too_much(heard, cleaned)


def test_the_second_look_says_what_to_look_for(monkeypatch):
    mac = Mac(monkeypatch, {PART: "<transcript>\nFor example, let's say there's three.\n</transcript>"})
    assert mac.brain.clean(LONG) == LONG.replace("four. I mean three.", "three.")  # tags are taken off
    first, second = mac.systems
    assert second.startswith(first) and "correct" in second[len(first):]
    assert "I mean three." in second[len(first):] and " becomes " in second[len(first):]  # a small model needs an example
