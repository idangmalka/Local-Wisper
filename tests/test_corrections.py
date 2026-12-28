"""The speaker corrects themselves: only the correction is pasted, and nothing else is lost."""

import json
import logging
import re
import threading
import time

import httpx
import pytest

from local_wisper import brain as brain_module
from local_wisper import corrections
from local_wisper.brain import Brain
from local_wisper.config import Config
from local_wisper.faithful import changed_too_much
from local_wisper.lmstudio import LmStudio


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


def test_the_second_look_says_what_to_look_for(monkeypatch):
    mac = Mac(monkeypatch, {PART: "<transcript>\nFor example, let's say there's three.\n</transcript>"})
    assert mac.brain.clean(LONG) == LONG.replace("four. I mean three.", "three.")  # tags are taken off
    first, second = mac.systems
    assert second.startswith(first) and "correct" in second[len(first):]
    assert "I mean three." in second[len(first):] and " becomes " in second[len(first):]  # a small model needs an example


@pytest.mark.parametrize("text", ["no, " * 5000, ", no" * 5000, "1," * 10000, ", scratch that" * 1500, "no, no. " * 2500])
def test_part_a_a_recognizer_stuck_in_a_loop_costs_no_time(text):
    started = time.perf_counter()
    corrections.overlooked(text)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("text, part", [
    ("Hi all. Sorry, Dana. I was late. We need four. I mean three. Bye.", "We need four. I mean three."),
    ("No, Dana, meet at five, no, six, there. Bye.", "No, Dana, meet at five, no, six, there."),
    ("Is it done? No, Dana, meet at five, no, six, there. Bye.", "No, Dana, meet at five, no, six, there."),
])
def test_part_b_a_false_start_does_not_hide_a_correction(text, part):
    start, end = corrections.overlooked(text)
    assert text[start:end] == part


@pytest.mark.parametrize("text", [
    "The plan is done. Sorry, Dana. See you.",
    "Thanks for the notes, Peter. Sorry, Maria.",
    "We are open Saturday, no Sunday.",
])
def test_part_b_a_name_or_a_plain_no_is_not_enough(text):
    assert corrections.overlooked(text) is None


@pytest.mark.parametrize("text", [
    "It is done. We need five.\n\nNo, six.",
    "It is done. Send \u27e6S1\u27e7 at five, no, six. Bye.",
])
def test_part_c_paragraphs_are_not_joined_and_snippets_not_touched(text):
    assert corrections.overlooked(text) is None


def test_look_a_the_full_stop_is_put_back(monkeypatch):
    mac = Mac(monkeypatch, {PART: "For example, let's say there's three"})
    assert mac.brain.clean(LONG) == LONG.replace("four. I mean three.", "three.")


def test_look_b_a_snippet_is_not_lost_with_the_second_answer(monkeypatch):
    said = "The plan is done. Meet at five, no, six, and sign off as Dana. We can start today."
    part = "Meet at five, no, six, and sign off as Dana."
    mac = Mac(monkeypatch, {said: "The plan is done.", part: "Meet at six, and sign off Dana."})
    text = mac.brain.clean(said, snippet_list=[{"trigger": "sign off as Dana", "text": "Best, Dana"}])
    assert "Best, Dana" in text and mac.asked == [said, part]


def test_more1_wait_two_is_not_asked_about():
    assert corrections.overlooked("It is hot. Boil five eggs, wait two, then serve.") is None
    assert corrections.overlooked("It is hot. Turn at the bank, no the old school. Thanks.") is None


@pytest.mark.parametrize("text", [
    "It is done. Send \u27e6S1\u27e7 five. No, six. Bye.",
    "It is done. Send \u27e6S1\u27e7 four I mean three times. Bye.",
])
def test_a_snippet_is_never_in_the_part_asked_about(text):
    assert corrections.overlooked(text) is None


def test_more5_a_problem_with_snippets_does_not_cost_the_text(monkeypatch):
    mac = Mac(monkeypatch, {LONG: REFUSED, PART: "For example, let's say there's three."})
    def broken(text, triggers):
        raise ValueError
    monkeypatch.setattr(brain_module.faithful, "asked_snippets", broken)
    assert mac.brain.clean(LONG, snippet_list=[{"trigger": "my address", "text": "1 Main Street"}]) == LONG


def test_more5_snippets_are_only_compared_after_a_change(monkeypatch):
    mac = Mac(monkeypatch, {LONG: REFUSED})
    calls, real = [], brain_module.faithful.asked_snippets
    monkeypatch.setattr(brain_module.faithful, "asked_snippets", lambda *a: calls.append(a) or real(*a))
    mac.brain.clean(LONG, snippet_list=[{"trigger": "my address", "text": "1 Main Street"}])
    assert len(calls) == 1  # only to put them in


def test_an_answer_from_claude_is_not_looked_at_again(monkeypatch):
    mac = Mac(monkeypatch, {})
    def claude(*args, **kwargs):
        mac.brain.last_provider = "Claude"
        return LONG
    monkeypatch.setattr(mac.brain, "_run", claude)
    assert mac.brain.clean(LONG) == LONG and mac.asked == []


def test_quoted_the_whole_text_is_checked_after_a_second_look(monkeypatch):
    """Either check alone must do: here the part on its own looks fine."""
    mac = Mac(monkeypatch, {PART: "For example, let's say there's three."})
    real = changed_too_much
    monkeypatch.setattr(brain_module.faithful, "changed_too_much",
                        lambda heard, *a: "lost" if heard == LONG and len(mac.asked) == 2 else real(heard, *a))
    assert mac.brain.clean(LONG) == LONG


def test_quoted_the_part_is_checked_after_a_second_look(monkeypatch):
    mac = Mac(monkeypatch, {PART: "For example, let's say there's three."})
    real = changed_too_much
    monkeypatch.setattr(brain_module.faithful, "changed_too_much",
                        lambda heard, *a: "lost" if heard == PART else real(heard, *a))
    assert mac.brain.clean(LONG) == LONG


@pytest.mark.parametrize("said, pasted", [
    ("I lost my keys, no, my phone, and my wallet.", "I lost my phone and my wallet."),
    ("My sister, sorry, my mother, and my aunt are coming.", "My mother and my aunt are coming."),
])
def test_these_count_as_corrections(monkeypatch, said, pasted):
    """They could also be lists. The owner chose this on 28 December 2026: more corrections come out right."""
    whole = "Hello Dana. " + said + " See you."
    mac = Mac(monkeypatch, {said: pasted})
    assert mac.brain.clean(whole) == "Hello Dana. " + pasted + " See you."


@pytest.mark.parametrize("refused", [False, True])
def test_no_second_look_while_the_model_is_loading(monkeypatch, refused):
    """The first answer came early, and the second request then went over the limit for a model that is loading."""
    loaded, said = threading.Event(), "We need four chairs. I mean three."
    mac = Mac(monkeypatch, {said: "Good."} if refused else {})
    handle = mac.handle

    def slow(request):
        if "<transcript>\\nok\\n" in request.content.decode():
            loaded.wait(10)
        else:
            time.sleep(0.4)
        return handle(request)

    client = LmStudio("https://mac.test", "small", httpx.MockTransport(slow))
    mac.brain._mac = client
    mac.brain.warm()
    time.sleep(1.6)
    assert mac.brain._loading_timeout(len(said)) < 1
    started = time.monotonic()
    assert mac.brain.clean(said) == said
    assert time.monotonic() - started < 0.75 and mac.asked == [said]
    loaded.set()


@pytest.mark.parametrize("refused", [False, True])
def test_both_looks_together_stay_within_the_time_of_one(monkeypatch, refused):
    monkeypatch.setattr(brain_module, "DEADLINE", 0.8)
    mac = Mac(monkeypatch, {PART: "For example, let's say there's three."} | ({LONG: REFUSED} if refused else {}))
    handle = mac.handle

    def slow(request):
        time.sleep(0.9 if mac.asked else 0.7)
        return handle(request)

    mac.brain._mac = LmStudio("https://mac.test", "small", httpx.MockTransport(slow))
    started = time.monotonic()
    assert mac.brain.clean(LONG) == LONG
    limit = 0.8 + len(LONG) / 250
    assert 1.0 < time.monotonic() - started < limit + 0.15 < 0.7 + brain_module.SECOND_LOOK


def test_without_time_left_nothing_is_asked_again(monkeypatch):
    mac = Mac(monkeypatch, {})
    assert mac.brain._second_look(PART, "", [], [], time.monotonic()) is None and mac.asked == []


def broken(_request):
    raise httpx.ReadError("cut off after SECRET")


@pytest.mark.parametrize("second", [
    broken, lambda _: 1 / 0, lambda _: httpx.Response(500, text="SECRET"), lambda _: httpx.Response(400, text="SECRET"),
    lambda _: httpx.Response(401, text="SECRET"), lambda _: httpx.Response(200, text="SECRET"),
    lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "SECRET"}, "finish_reason": "length"}]}),
])
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_second_request_that_goes_wrong_changes_nothing_and_logs_nothing_said(monkeypatch, caplog, second, refused):
    caplog.set_level(logging.DEBUG)
    whole = "SECRET plan. We need four. I mean three."
    mac = Mac(monkeypatch, {whole: "Good."} if refused else {})
    handle = mac.handle
    mac.brain._mac = LmStudio("https://mac.test", "small",
                              httpx.MockTransport(lambda request: second(request) if mac.asked else handle(request)))
    started = time.monotonic()
    assert mac.brain.clean(whole, snippet_list=[{"trigger": "SECRET snippet", "text": "SECRET text"}]) == whole
    assert time.monotonic() - started < 0.5 and mac.brain.last_error is None
    assert "SECRET" not in caplog.text


def test_a_problem_with_snippets_does_not_bring_them_into_the_log(monkeypatch, caplog):
    def problem(text, triggers):
        raise ValueError("SECRET")

    monkeypatch.setattr(brain_module.faithful, "asked_snippets", problem)
    assert Brain._same_snippets("a", "b", ["c"]) is False
    assert "ValueError" in caplog.text and "SECRET" not in caplog.text
