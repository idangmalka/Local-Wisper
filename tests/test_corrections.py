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
    assert text == LONG + " 1 Main Street." and mac.asked == [said]  # and then nothing is asked again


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


def test_a_long_sentence_before_the_cue_is_not_asked_about():
    """The limit is for all that is asked about, not for each sentence."""
    assert corrections.overlooked("We need " + "very " * 50 + "big chairs, about four. I mean three.")
    assert corrections.overlooked("We need " + "very " * 60 + "big chairs, about four. I mean three.") is None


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
    assert "Best, Dana" in text and mac.asked == [said]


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
    assert mac.brain.clean(LONG, snippet_list=[{"trigger": "my address", "text": "1 Main Street"}]) == LONG.replace("four. I mean three.", "three.")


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
    assert mac.brain._second_look(PART, "", [], time.monotonic()) is None and mac.asked == []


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


# --- what the check of the second look found ---


@pytest.mark.parametrize("said, answer", [
    ("Book a table for four at six, sorry, seven.", "Book a table for seven."),
    ("Increase the budget by five, no, ten percent.", "Increase the budget to ten percent."),
    ("Please arrive before five, sorry, six.", "Please arrive at six."),
    ("Please send the slides to Maya on Tuesday, sorry, Wednesday.", "Please send the slides on Wednesday."),
    ("\u05d0\u05e0\u05d9 \u05e6\u05e8\u05d9\u05da \u05dc\u05e4\u05d7\u05d5\u05ea five, no, six.", "\u05d0\u05e0\u05d9 \u05e6\u05e8\u05d9\u05da six."),
    ("We need at least five, no, six.", "We need six."),
    ("I told you, no, Sam.", "I told Sam."),
    ("Thanks, sorry, Sam.", "Sam."),
    ("The answer is yes, sorry, Sam.", "The answer is Sam."),
    ("I really need the red one by Monday, no, Tuesday.", "I need the red one by Tuesday."),
    # A word in front of the old value goes with it.
    ("Send her the file, no, the updated file.", "Send the updated file."),
    ("Email only the managers, no, the department heads.", "Email the department heads."),
    ("I am not the owner, sorry, I mean the account owner.", "I am the account owner."),
    ("We need at least one, sorry, a full dozen.", "We need a full dozen."),
    ("We cannot meet before noon, sorry, the deadline.", "We cannot meet the deadline."),
    ("\u05e9\u05dc\u05d7 \u05dc\u05d9 \u05d0\u05ea \u05d4\u05e7\u05d5\u05d1\u05e5, no, the updated file.", "\u05e9\u05dc\u05d7 the updated file."),
    ("Email only managers, no, department heads, at five, no, six.", "Email department heads, at five, no, six."),
    ("I saw Anna Monday, no, Peter Smith.", "I saw Peter Smith."),
    ("Reserve table four six, no, seven thirty.", "Reserve table seven thirty."),
    # A word behind it does.
    ("Send the file only, no, the updated file.", "Send the updated file."),
    ("Send the file tomorrow, no, the updated file.", "Send the updated file."),
    ("Move the car today, no, the car keys.", "Move the car keys."),
    # The word before the cue is not what was corrected.
    ("We drove home, sorry, the office.", "We drove the office."),
    ("Should I, sorry, Sam, leave now?", "Should Sam leave now?"),
    ("Tell Dana no Peter is late, at five, no, six.", "Tell Peter is late, at five, no, six."),
    # A weight is not money.
    ("The baby weighs five pounds, no, six pounds.", "The baby weighs \u00a36."),
])
@pytest.mark.parametrize("refused", [False, True])
def test_a_second_answer_may_not_touch_any_other_word(monkeypatch, said, answer, refused):
    whole = "The plan is done. " + said
    mac = Mac(monkeypatch, {said: answer} | ({whole: "Something else."} if refused else {}))
    assert mac.brain.clean(whole) == whole
    assert mac.asked == [whole, said]


@pytest.mark.parametrize("said, answer", [
    ("Book a table for four at six, sorry, seven.", "Book a table for four at seven."),
    ("Increase the budget by five, no, ten percent.", "Increase the budget by 10%."),
    ("Please arrive before five, sorry, six.", "Please arrive before six."),
    ("The flight lands at nine fifteen, I mean nine fifty.", "The flight lands at nine fifty."),
    ("We need four. I mean three.", "We need three."),
    ("Turn left at the bank, sorry, the school.", "Turn left at the school."),
    ("My sister, sorry, my mother, will call.", "My mother will call."),
    ("Please send me the draft, no, the final version.", "Please send me the final version."),
    ("Send her the file, no, the updated file.", "Send her the updated file."),
    ("Email only the managers, no, the department heads.", "Email only the department heads."),
    ("Email only managers, no, department heads.", "Email only department heads."),
    ("Take the old road, no, the new road.", "Take the new road."),
    ("Bring a cat, no, an owl.", "Bring an owl."),
    ("He was born in March, I mean May.", "He was born in May."),
    ("Ask Anna Smith, no, Maria Smith.", "Ask Maria Smith."),
    ("Ask Maria, no, Peter, to call me.", "Ask Peter to call me."),
    ("I paid Dana, Levi, and Noa on Monday, no, Tuesday.", "I paid Dana, Levi, and Noa on Tuesday."),
    ("Meet at 5:30, no, 6.", "Meet at 6."),
    ("Can you call me Alex, no, Sam?", "Can you call me Sam?"),
    ("Can you call me, Alex, no, Sam?", "Can you call me, Sam?"),
    ("I live in Paris, Texas, no, Ohio.", "I live in Paris, Ohio."),
    ("Pay thirty dollars, no, thirty five dollars.", "Pay $35."),
    ("It costs \u00a35, no, \u00a36.", "It costs \u00a36."),
])
def test_only_the_corrected_value_changes(said, answer):
    assert corrections.only_corrected(said, answer)


@pytest.mark.parametrize("said, answer", [
    ("Email only managers, no, department heads.", "Email department heads."),  # not asked about on its own
    ("Ask for the only copy, no, the new copy.", "Ask for the new copy."),
    ("Call him, no, her.", "Call her."),
    # The opposite of what was said.
    ("The meeting is not on Monday, actually Tuesday.", "The meeting is not on Tuesday."),
    ("I don't want the soup. No, the salad.", "I don't want the salad."),
    ("We serve tea, sorry, no coffee, until five.", "We serve coffee, until five."),
    ("No refunds after five, sorry, six.", "No, refunds after six."),
    ("Refunds after five, sorry, six.", "Refunds, after six."),
    ("I invited Dana, Levi, and Noa for Monday, no, Tuesday.", "I invited Dana Levi and Noa for Tuesday."),
    ("Can you call me Alex, no, Sam?", "Can you call me, Sam?"),
    ("Can you call me, Alex, no, Sam?", "Can you call me Sam?"),
    # Nothing was corrected.
    ("That was my phone, sorry, my bad.", "That was my bad."),
    ("When I say five I mean six.", "When I say six."),
    ("By five I mean six at the latest.", "By six at the latest."),
    ("By five, I mean six at the latest.", "By six at the latest."),
    ("Invite Dana, actually, Noa, too.", "Invite Noa, too."),
    ("Boil it for five minutes, wait ten minutes, and serve.", "Boil it for ten minutes, and serve."),
    # Only a part of the value was corrected, or would be.
    ("I fly to New York, no, Boston.", "I fly to New Boston."),
    ("We will be there at five thirty, no, six.", "We will be there at five six."),
    ("Take bus forty two, no, three.", "Take bus 3."),
    ("It starts at 5:30, no, 45.", "It starts at 45."),
    ("We need twenty two-hour sessions at five, no, six.", "We need 22-hour sessions at six."),
    ("Move the car quickly, no, the car keys.", "Move the car keys."),
    ("Tell Dana no Peter is late.", "Tell Peter is late."),  # no comma: not a cue
    ("We met Dana actually Tom was there.", "We met Tom was there."),
    ("Buy the red, small car, no, the blue, small car.", "Buy the blue, small car."),  # a value has no comma in it
    ("He weighs \u00a35, no, six pounds.", "He weighs six pounds."),
    ("\u05e9\u05dc\u05d7 \u05dc\u05d3\u05e0\u05d4, no, \u05e8\u05d5\u05df.", "\u05e9\u05dc\u05d7 \u05e8\u05d5\u05df."),  # "to" is part of the word
])
def test_in_doubt_the_words_stay(said, answer):
    assert not corrections.only_corrected(said, answer)


@pytest.mark.parametrize("refused", [False, True])
def test_a_second_answer_never_puts_in_a_snippet(monkeypatch, refused):
    said = "Forward my emails to Jane, no, Kate, to be safe."
    mac = Mac(monkeypatch, {said: "Something else."} if refused else {})
    mac.answers |= {} if refused else {said: said}
    handle = mac.handle

    def with_token(request):
        if mac.asked:
            mac.answers = {said: "Forward \u27e6S1\u27e7 to Kate, to be safe."}
        return handle(request)

    mac.brain._mac = LmStudio("https://mac.test", "small", httpx.MockTransport(with_token))
    assert mac.brain.clean(said, snippet_list=[{"trigger": "my email", "text": "dana@example.test"}]) == said
    assert len(mac.asked) == 2


def test_a_snippet_is_refused_whatever_the_word_check_says(monkeypatch):
    said = "Forward my emails to Jane, no, Kate, to be safe."
    mac = Mac(monkeypatch, {})
    monkeypatch.setattr(corrections, "only_corrected", lambda *_: True)
    monkeypatch.setattr(mac.brain, "_second_look", lambda *_: "Forward \u27e6S1\u27e7 to Kate, to be safe.")
    assert mac.brain.clean(said, snippet_list=[{"trigger": "my email", "text": "dana@example.test"}]) == said


def test_a_text_with_a_snippet_is_not_mixed_with_a_second_answer(monkeypatch):
    said = "Meet at five, no, six. Add my my signature."
    listed = [{"trigger": "add my signature", "text": "Best, Dana"}]
    today = Mac(monkeypatch, {said: "Something else."})
    monkeypatch.setattr(today.brain, "_look_again", lambda result, *a: result)
    mac = Mac(monkeypatch, {said: "Something else.", "Meet at five, no, six.": "Meet at six."})
    assert mac.brain.clean(said, snippet_list=listed) == today.brain.clean(said, snippet_list=listed)


@pytest.mark.parametrize("problem", [503, 401, httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("gone")])
def test_a_failed_second_request_does_not_spoil_the_next_dictation(monkeypatch, problem):
    mac = Mac(monkeypatch, {})
    handle = mac.handle

    def fails(request):
        if len(mac.asked) == 1:
            mac.asked.append("failed")
            if isinstance(problem, int):
                return httpx.Response(problem)
            raise problem
        return handle(request)

    mac.brain._mac = LmStudio("https://mac.test", "small", httpx.MockTransport(fails))
    assert mac.brain.clean(PART) == PART and not mac.brain._mac.down
    mac.answers = {"um hello there": "Hello there!"}
    assert mac.brain.clean("um hello there") == "Hello there!" and mac.brain.last_error is None


def test_a_correction_never_makes_a_snippet(monkeypatch):
    said = "The plan is done. Meet at five, no, six."
    mac = Mac(monkeypatch, {said: "Something else.", "Meet at five, no, six.": "Meet at six."})
    assert mac.brain.clean(said) == "The plan is done. Meet at six."
    mac.asked.clear()
    assert mac.brain.clean(said, snippet_list=[{"trigger": "meet at six", "text": "1 Main Street"}]) == said
    assert len(mac.asked) == 2


def test_the_second_request_is_not_told_about_snippets(monkeypatch):
    mac = Mac(monkeypatch, {})
    told = []
    chat = mac.brain._mac.chat
    monkeypatch.setattr(mac.brain._mac, "chat", lambda system, messages, *a, **k: told.append(messages) or chat(system, messages, *a, **k))
    mac.brain.clean(PART, snippet_list=[{"trigger": "my address", "text": "1 Main Street"}])
    assert ["my address" in str(messages) for messages in told] == [True, False]
