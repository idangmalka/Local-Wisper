"""The speaker corrects themselves: only the correction is pasted, and nothing else is lost."""

import json
import logging
import pathlib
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
from local_wisper.tidy import tidy


class Mac:
    """Answers with `answers[transcript]`, or the transcript itself: a model that missed the correction."""

    def __init__(self, monkeypatch, answers, seconds=0.0):
        self.asked, self.systems, self.answers, self.seconds, self.answer = [], [], answers, seconds, None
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
        text = self.answer(len(self.asked)) if self.answer else self.answers.get(said, said)
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


def pasted(monkeypatch, heard, first, second):
    """What is pasted when the model gives these two answers."""
    mac = Mac(monkeypatch, {})
    mac.answer = lambda n: first if n == 1 else second
    return mac.brain.clean(heard)


def refused(monkeypatch, heard, wrong, first=True):
    """The answer is not used, whether it comes first, second after a good first one, or second after a refused one."""
    plain = tidy(heard)
    if first:
        assert pasted(monkeypatch, heard, wrong, wrong) == plain
    assert pasted(monkeypatch, heard, plain, wrong) == plain
    assert pasted(monkeypatch, heard, "Something else.", wrong) == plain


def accepted(monkeypatch, heard, right):
    plain = tidy(heard)
    start, end, _corrected = corrections.overlooked(plain)
    part = right[start:len(right) - (len(plain) - end)]  # only this is asked about again
    assert pasted(monkeypatch, heard, right, "Something else.") == right
    assert pasted(monkeypatch, heard, plain, part) == right
    assert pasted(monkeypatch, heard, "Something else.", part) == right


@pytest.mark.parametrize("heard, cleaned", [
    ("We need five chairs. No, six.", "We need six chairs."),
    ("we need five chairs, no, six", "We need 6 chairs."),
    ("Book a table for four people, sorry, five.", "Book a table for five people."),
    ("The meeting is on Tuesday morning, I mean Wednesday.", "The meeting is on Wednesday morning."),
    ("Take two tablets, wait, no, three.", "Take three tablets."),
    ("It costs forty dollars. I mean fifty.", "It costs $50."),
    ("We need five folding chairs, no, six.", "We need six folding chairs."),
    ("We need five chairs, or rather, six, for tonight.", "We need six chairs for tonight."),
])
def test_a_correction_may_take_the_place_of_what_it_corrects(monkeypatch, heard, cleaned):
    accepted(monkeypatch, heard, cleaned)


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
def test_a_correction_is_no_excuse_for_other_changes(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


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
    ("It is done. Turn left at the bank, sorry, the school. Thanks.", "Turn left at the bank, sorry, the school."),
    ("Book two rooms. Actually, three.", "Book two rooms. Actually, three."),  # all of it: asked in another way now
    ("Ask Maria, no, Peter, to call me.", "Ask Maria, no, Peter, to call me."),
])
def test_what_is_asked_about_again(text, part):
    start, end, _corrected = corrections.overlooked(text)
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
def test_an_answer_to_a_question_is_not_a_correction(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


def test_the_second_look_says_what_to_look_for(monkeypatch):
    mac = Mac(monkeypatch, {PART: "<transcript>\nFor example, let's say there's three.\n</transcript>"})
    assert mac.brain.clean(LONG) == LONG.replace("four. I mean three.", "three.")  # tags are taken off
    first, second = mac.systems
    assert second.startswith(first) and "correct" in second[len(first):]
    assert "I mean three." in second[len(first):] and " becomes " in second[len(first):]  # a small model needs an example


# --- what a review of the first version found ---


@pytest.mark.parametrize("heard, cleaned", [
    ("We are open Saturday all day, no Sunday.", "We are open Sunday all day."),
    ("There are five chairs, no two, alike.", "There are two chairs, alike."),
])
def test_rule1_no_without_a_pause_after_it_is_no_correction(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("Do we need five chairs?\nNo, six.", "Do we need six chairs?"),
    ("Do we need five chairs? ... No, six.", "Do we need six chairs?"),
    ("Do we need five chairs? he asked. No, six.", "Do we need six chairs? he asked."),
    ("Do we need five chairs? That is, no, six.", "Do we need six chairs?"),
])
def test_rule2_an_answer_stays_an_answer_whatever_stands_between(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("Be there at 9:05 sharp, no, ten.", "Be there at 9:10 sharp."),
    ("Be there at five thirty sharp, no, ten.", "Be there at 5:10 sharp."),
    ("We need five chairs, no, six, seven or eight.", "We need six chairs, seven or eight."),
])
def test_rule3_only_a_whole_number_is_replaced_by_a_whole_number(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("I have five kids. Actually, two, Tom and Ann, are adopted.", "I have two kids. Tom and Ann are adopted."),
    ("Monday morning works. No, Tuesday, I have a dentist.", "Tuesday morning works. I have a dentist."),
    ("I was off yesterday with flu. Sorry, tomorrow, I am busy.", "I was off tomorrow with flu. I am busy."),
])
def test_rule4_a_new_sentence_that_goes_on_is_no_correction(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("Meet on Tuesday morning, no, June.", "Meet on June morning."),
    ("We may come early, sorry, tomorrow.", "We tomorrow come early."),
    ("Meet me tomorrow morning, no, Friday.", "Meet me Friday morning."),  # in doubt, as it was said
])
def test_rule5_a_weekday_is_only_replaced_by_a_weekday(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("We do not need five chairs, no, six.", "We do not need six chairs."),
    ("We never had five chairs, no, six.", "We never had six chairs."),
    ("That one is broken, no, two.", "That two is broken."),
])
def test_rule6_after_a_not_or_a_pointing_word_nothing_is_replaced(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("We do not know yet. We need five chairs, no, six.", "We do not know yet. We need six chairs."),
    ("Is it ready? We need five chairs, no, six.", "Is it ready? We need six chairs."),
    ("The trip is in March this year, no, April.", "The trip is in April this year."),
    ("They said no. We need five chairs, no, six.", "They said no. We need six chairs."),
])
def test_an_earlier_sentence_does_not_matter(monkeypatch, heard, cleaned):
    accepted(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("We need five big old wooden folding chairs, no, six.", "We need six big old wooden folding chairs."),
])
def test_a_correction_far_from_its_value_is_left_alone(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("text", ["no, " * 5000, ", no" * 5000, "1," * 10000, ", scratch that" * 1500, "no, no. " * 2500])
def test_part_a_a_recognizer_stuck_in_a_loop_costs_no_time(text):
    started = time.perf_counter()
    corrections.overlooked(text)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("text, part", [
    ("Hi all. Sorry, Dana. I was late. We need four. I mean three. Bye.", "We need four. I mean three."),
    ("No, Dana, meet at five, no, six. Bye.", "No, Dana, meet at five, no, six."),
    ("Is it done? No, Dana, meet at five, no, six. Bye.", "No, Dana, meet at five, no, six."),
])
def test_part_b_a_false_start_does_not_hide_a_correction(text, part):
    start, end, _corrected = corrections.overlooked(text)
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
    said = "The plan is done. Meet at five, no, six, to sign off as Dana. We can start today."
    part = "Meet at five, no, six, to sign off as Dana."
    mac = Mac(monkeypatch, {said: "The plan is done.", part: "Meet at six, to sign off Dana."})
    text = mac.brain.clean(said, snippet_list=[{"trigger": "sign off as Dana", "text": "Best, Dana"}])
    assert "Best, Dana" in text and mac.asked == [said, part]


def test_look_b_a_correction_does_not_make_a_snippet(monkeypatch):
    said = "The plan is done. Meet at five, no, six."
    mac = Mac(monkeypatch, {said: "The plan is done.", "Meet at five, no, six.": "Meet at six."})
    assert mac.brain.clean(said, snippet_list=[{"trigger": "meet at six", "text": "1 Main Street"}]) == said


# --- what the second review found ---


@pytest.mark.parametrize("heard, cleaned", [
    ("Boil five eggs, wait two, then serve.", "Boil two eggs, then serve."),
    ("Ring for five seconds. Wait two. Ring again.", "Ring for two seconds. Ring again."),
])
def test_more1_wait_without_a_pause_after_it_is_no_correction(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


def test_more1_wait_two_is_not_asked_about():
    assert corrections.overlooked("It is hot. Boil five eggs, wait two, then serve.") is None
    assert corrections.overlooked("It is hot. Turn at the bank, no the old school. Thanks.") is None


@pytest.mark.parametrize("heard, cleaned", [
    ("I have five kids, actually, two, Tom and Ann, are adopted.", "I have two kids, Tom and Ann, are adopted."),
    ("Monday morning works, no, Tuesday, I have a dentist.", "Tuesday morning works, I have a dentist."),
    ("I have five kids, actually, two, and Tom, are adopted.", "I have two kids, and Tom, are adopted."),
])
def test_more2_a_sentence_that_goes_on_with_something_else_is_no_correction(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("We invited five. Dana came. Actually, two.", "We invited two. Dana came."),
    ("We leave Monday and return, no, Tuesday.", "We leave Tuesday and return."),
    ("Send five letters or cards, no, six.", "Send six letters or cards."),
])
def test_more3_a_correction_does_not_reach_across_a_sentence_or_an_and(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("The movie is two hours thirty minutes long, no, three.", "The movie is two hours three minutes long."),
    ("Be there at half past nine sharp, no, ten.", "Be there at half past ten sharp."),
    ("Five to ten chairs, no, twelve.", "Five to twelve chairs."),
    ("We need minus five degrees, no, six.", "We need six degrees."),
    ("The red one is broken, no, two.", "The red two is broken."),
])
def test_more4_part_of_an_amount_is_not_replaced(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("It is ten kilometres, sorry, twelve, from the station.", "It is twelve kilometres from the station."),
    ("The box weighs six kilos. Actually, eight. Be careful.", "The box weighs eight kilos. Be careful."),
    ("We need two rooms. Bring five chairs, no, six.", "We need two rooms. Bring six chairs."),
])
def test_clear_corrections_are_still_accepted(monkeypatch, heard, cleaned):
    accepted(monkeypatch, heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("We need five chairs sorry, six.", "We need six chairs."),  # no pause before it
    ("We need five chairs not tables, no, six.", "We need six chairs not tables."),
    ("The trip is in March this year, no, Monday.", "The trip is in Monday this year."),
])
def test_other_things_that_are_left_alone(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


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


@pytest.mark.parametrize("heard, cleaned", [
    ("She offered five dollars, he said, no, six.", "She offered six dollars, he said."),
    ("Dana asked for Friday off, I said, no, Monday.", "Dana asked for Monday off, I said."),
    ("We need five chairs, she told me, no, six.", "We need six chairs, she told me."),
])
def test_quoted_somebody_elses_no_is_no_correction(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


# --- what the check of the two pull requests together found ---


@pytest.mark.parametrize("said, wrong", [
    ("I told you, no, Sam.", "I told Sam."),
    ("The answer is yes, sorry, Sam.", "The answer is Sam."),
    ("We need five chairs, no, six.", "We need six."),
    ("We need five shirts, no, six.", "We need six shorts."),
    ("We need five chairs, no, six.", "We need sixty chairs."),
    ("I told Bob, sorry, Sam.", "I told Sam."),  # said to Sam?
    ("I was on the phone, sorry, the baby.", "I was on the baby."),
    ("We need five good chairs, no, six.", "We need six chairs."),
    ("Please, we really need five chairs, no, six.", "Please, we need six chairs."),
])
@pytest.mark.parametrize("first", ["right", "refused"])
def test_words_are_never_lost_with_a_second_answer(monkeypatch, said, wrong, first):
    whole = "The plan is done. " + said + " We can start today."
    mac = Mac(monkeypatch, {said: wrong} | ({whole: "The plan is done."} if first == "refused" else {}))
    assert mac.brain.clean(whole) == whole


@pytest.mark.parametrize("heard, cleaned", [
    ("We need five shirts, no, six.", "We need six shorts."),
    ("We need five desks, no, six.", "We need six decks."),
])
def test_what_belongs_to_a_corrected_number_stays_exactly_the_same(monkeypatch, heard, cleaned):
    refused(monkeypatch, heard, cleaned)


def test_the_unit_of_a_corrected_number_may_still_be_written_as_a_sign(monkeypatch):
    accepted(monkeypatch, "It costs forty dollars, no, fifty.", "It costs $50.")


@pytest.mark.parametrize("text, corrected", [
    ("We need five chairs, no, six.", "We need six chairs."),
    ("We need four. I mean three.", "We need three."),
    ("He said four. I mean three.", "He said three."),
    ("Buy seven bags of soil, sorry, eight.", "Buy eight bags of soil."),
    ("Pay 30 dollars. I mean, 35 dollars.", "Pay 35 dollars."),
    ("Dinner is on Friday evening, sorry, Saturday.", "Dinner is on Saturday evening."),
    ("He was born in March, I mean May.", "He was born in May."),
    ("There are four, I mean three people coming.", "There are three people coming."),
    ("Ask Maria, no, Peter, to call me.", "Ask Peter, to call me."),
    ("Give the keys to Martin, I mean, Oliver.", "Give the keys to Oliver."),
    ("Turn left at the bank, sorry, the school.", "Turn left at the school."),
    ("Meet me at the museum, I mean, the library.", "Meet me at the library."),
])
def test_what_the_correction_makes_of_it(text, corrected):
    start, end, expected = corrections.overlooked(text)
    assert (start, end) == (0, len(text)) and re.findall(r"\w+", expected) == re.findall(r"\w+", corrected)


@pytest.mark.parametrize("text", [
    "I told you, no, Sam.",
    "The answer is yes, sorry, Sam.",
    "I told Bob, no, Sam.",
    "I told Bob, no, Sam, he is late.",
    "Meet on Monday, sorry, Sam, to talk.",
    "We ate at five, no, Tuesday.",
    "The trip is in March, no, Monday.",
    "I waited for an hour. Wait, two.",
    "The red one is broken, no, two.",
    "It is not five, no, six.",
    "He never came on Monday, sorry, Tuesday.",
    "They can\u2019t come at five, no, six.",
    "We cannot take five chairs, no, six.",
    "We need five chairs, she told me, no, six.",
    "Monday or Tuesday, no, Wednesday.",
    "It takes five to ten minutes, no, six.",
    "Pay five dollars, no, six pounds.",
    "She offered five dollars he said, no, six.",
    "I was on the phone, sorry, the baby.",
    "I lost the key, no, the door.",
    "We are at the bank, sorry, the old school.",
    "I will come at five, I mean three things could go wrong.",
    "Look at the five, no, six.",
    "Aye, five. No, six.",
    "Five in favour. No, six.",
    "See you on Friday the third, no, Saturday.",
    "It is double five, no, six.",
    "Pass it to Bob, no, Sam, please call me.",
    "We need five thousand chairs, no, six.",
    "It is five point two metres, no, six.",
    "\"We need five chairs. No, six.",
    "We need five chairs. No, six.\"",
    "\"We need five chairs, no, six.",
    "We are open Monday. No, Tuesday, for once.",
    "Ring five shops on Monday, no, six.",
    "We need five chairs and tables, no, six.",
    "It takes 5 to 10 minutes, no, 6.",
    "It costs 5, no, $6.",
    "There are five chairs, I mean three people sit there.",
    "Turn left at my bank, no, the school.",
    "Ask Maria, actually, Peter, to call me.",
    "Tell Dr Brown, no, Smith, to wait.",
    "We are at the bank, actually, the school.",
    "I was four I mean 3rd in line.",
    "We need four" + " good" * 4 + " chairs" + "." * 300 + " I mean three.",
])
def test_without_two_things_of_the_same_kind_nothing_is_asked_again(text):
    assert corrections.overlooked(text) is None


def test_the_sign_of_an_amount_is_kept():
    assert corrections.overlooked("I owe you $5, no, 6.")[2] == "I owe you $6."


@pytest.mark.parametrize("one, other, same", [
    ("We need six chairs.", "we need 6 chairs", True), ("It costs $50.", "It costs fifty dollars.", True),
    ("We need six chairs.", "We need sixty chairs.", False), ("Pay six dollars.", "Pay six euros.", False),
    ("We need six chairs.", "We need six chair.", False), ("We need the six chairs.", "We need six chairs.", False),
])
def test_same_words_means_exactly_the_same(one, other, same):
    assert corrections.same_words(one, other) == same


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


@pytest.mark.parametrize("status, body", [
    (400, '{"error": "cannot read: SECRET context"}'), (404, "SECRET"), (500, "SECRET"), (401, "SECRET"),
    (200, "SECRET"), (200, '{"choices": "SECRET"}'), (200, '["SECRET"]'),
    (200, '{"choices": [{"message": {"content": ["SECRET"]}}]}'),
])
def test_nothing_that_was_said_reaches_the_log(caplog, status, body):
    caplog.set_level(logging.DEBUG)
    client = LmStudio("https://mac.test", "small", httpx.MockTransport(lambda request: httpx.Response(status, text=body)))
    text, problem = client.chat("system", [{"role": "user", "content": "SECRET"}], 1.0, 10)
    assert text is None and problem
    assert "SECRET" not in caplog.text and "SECRET" not in problem and (status == 200 or str(status) in caplog.text)


def test_a_broken_connection_does_not_bring_its_text_into_the_log(caplog):
    def broken(_request):
        raise httpx.RemoteProtocolError("illegal status line: SECRET")

    client = LmStudio("https://mac.test", "small", httpx.MockTransport(broken))
    assert client.chat("system", [{"role": "user", "content": "SECRET"}], 1.0, 10)[0] is None
    assert "RemoteProtocolError" in caplog.text and "SECRET" not in caplog.text


# --- what the check of the narrower rules found: in doubt, the words stay as they were said ---


@pytest.mark.parametrize("heard, wrong", [
    ("The budget is five million dollars, no, six.", "The budget is $6."),
    ("Pay five thousand dollars, no, six.", "Pay six dollars."),
    ("I need five pictures of Sam, no, six.", "I need six pictures for Sam."),
    ("We need five boxes, no, six, for the shirts.", "We need six boxes for the shorts."),
    ("Do you prefer tea, or rather, coffee?", "Do you prefer coffee?"),
    ("Send five boxes to their office, no, six.", "Send six boxes to there office."),
    ("I need five chairs, no, six, at 7:15.", "I need six chairs at 7-15."),
    ("The total is five hundred dollars, no, six.", "The total is $6."),
    ("The total is $500, no, six.", "The total is $6."),
    ("The total is $1,000, no, six.", "The total is $6."),
    ("Yes, five votes. No, six.", "Yes, six votes."),
    ("I asked for five chairs. \"No, six.\"", "I asked for six chairs."),
    ("I asked for five chairs. No, six.", "I asked for six chairs."),
    ("\u201cWe need five chairs.\u201d \u201cNo, six.\u201d", "We need six chairs."),
    ("We need five chairs, no, six, and a table.", "We need six chairs and a table."),
    ("There are twenty five people, no, six.", "There are six people."),
])
def test_in_doubt_the_words_stay_as_they_were_said(monkeypatch, heard, wrong):
    refused(monkeypatch, heard, wrong)


@pytest.mark.parametrize("heard, wrong", [
    ("We are open Monday. No, Tuesday, we're closed.", "We are open Tuesday. We're closed."),
    ("We are open Monday, no, Tuesday, we're closed.", "We are open Tuesday, we're closed."),
    ("Meet at six thirty, wait, seven.", "Meet at seven."),
    ("There were four I mean three is fine.", "There were three is fine."),
])
def test_in_doubt_nothing_is_changed_by_the_second_look(monkeypatch, heard, wrong):
    """As a first answer the general rules of faithful.py accept these, with or without the second look."""
    assert changed_too_much(heard, wrong) == ""
    refused(monkeypatch, heard, wrong, first=False)
    assert corrections.overlooked(heard) is None


@pytest.mark.parametrize("heard, right", [
    ("We need five boxes, no, six, for the shirts.", "We need six boxes for the shirts."),
    ("I need five chairs, no, six, at 7:15.", "I need 6 chairs at 7:15."),
    ("The total is five hundred dollars, no, six hundred.", "The total is six hundred dollars."),
])
def test_the_same_sentences_with_the_right_answer(monkeypatch, heard, right):
    accepted(monkeypatch, heard, right)



@pytest.mark.parametrize("text, row", [
    ("We need six chairs.", ["we", "need", "6", "chairs"]),
    ("Twenty five of us, or twenty-six", ["25", "of", "us", "or", "26"]),
    ("It costs $50.", ["it", "costs", "50", "dollars"]), ("fifty dollars", ["50", "dollars"]), ("\u20ac5 or 10%", ["5", "euros", "or", "10", "percent"]),
    ("Meet at 7:15, not 7-15", ["meet", "at", "7:15", "not", "7", "-", "15"]), ("nine fifteen", ["9", "15"]),
    ("five hundred", ["5", "hundred"]), ("1,000 and 3.5", ["1000", "and", "3.5"]),
    ("The red one, twenty one", ["the", "red", "one", "21"]), ("Don\u2019t go", ["don't", "go"]),
    ("It is late. Go!", ["it", "is", "late", ".", "Go", "!"]), ("US law", ["US", "law"]), ("Tell US and Rose", ["tell", "US", "and", "Rose"]),
    ("Is it six?", ["is", "it", "6", "?"]), ("a \u201cbig\u201d dog", ["a", "\u201c", "big", "\u201d", "dog"]), ("", []),
])
def test_exact_row(text, row):
    assert corrections._row(text) == row


@pytest.mark.parametrize("one, other, same", [
    ("Send six boxes to their office.", "Send six boxes to there office.", False), ("at 7:15", "at 7-15", False), ("One.\nTwo.", "One. Two.", False),
    ("Six is enough.", "six is enough", True), ("Go to US", "Go to us", False), ("We need 6 chairs", "We need six chairs.", True),
])
def test_exact_same_words(one, other, same):
    assert corrections.same_words(one, other) == same


@pytest.mark.parametrize("old, new, unclear", [
    ("five", "six", False), ("twelve", "eight", False), ("twenty", "twenty five", False), ("forty", "fifty", False), ("$30", "35", False),
    ("five hundred", "six", True), ("five hundred", "six hundred", False), ("five", "six hundred", True), ("two thousand", "two million", True),
    ("500", "6", True), ("500", "600", False), ("900", "1,000", False), ("1,000", "6", True), ("twenty five", "six", True), ("30", "5", True),
    ("six thirty", "seven", True), ("nine fifteen", "nine fifty", False), ("6:30", "7:15", False), ("6:30", "7", True), ("5.2", "6", True), ("five six seven", "six six seven", True),
])
def test_exact_unclear_amounts(old, new, unclear):
    assert corrections._unclear(old, new) == unclear


# --- the first answer is judged as it was before spoken corrections came ---

VERDICTS = pathlib.Path(__file__).with_name("first_answers.json")  # [heard, answer, was it accepted then]


def pairs():
    """Every sentence with an answer in this file."""
    found = set()
    for test in list(globals().values()):
        for mark in getattr(test, "pytestmark", []):
            names = mark.args[0].split(", ") if mark.name == "parametrize" else []
            if names[:1] in (["heard"], ["said"], ["text"]) and names[1:2] in (["cleaned"], ["wrong"], ["right"], ["corrected"]):
                found |= {(values[0], values[1]) for values in mark.args[1]}
    return found


def test_every_sentence_here_has_a_recorded_verdict():
    assert {(heard, answer) for heard, answer, _ in json.loads(VERDICTS.read_text("utf-8"))} >= pairs()
    assert len(pairs()) > 100


def test_no_first_answer_is_accepted_that_was_refused_before(monkeypatch):
    """Except one that is exactly the text with its correction carried out."""
    for heard, answer, accepted_before in json.loads(VERDICTS.read_text("utf-8")):
        assert (changed_too_much(heard, answer) == "") == accepted_before, heard
        plain = tidy(heard)
        if not accepted_before and not corrections.carried_out(plain, answer):
            assert pasted(monkeypatch, heard, answer, "Something else.") == plain

