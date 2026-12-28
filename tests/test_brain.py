import json
import time

import httpx
import pytest

from local_wisper import brain as brain_module
from local_wisper import lmstudio
from local_wisper.brain import Brain, _chunks
from local_wisper.config import Config
from local_wisper.lmstudio import LmStudio


def reply(text, finish="stop", status=200):
    return httpx.Response(status, json={"choices": [{"message": {"content": text}, "finish_reason": finish}]})


@pytest.fixture
def mac(monkeypatch):
    """A Brain whose Mac answers through `mac.answer(request)`; `mac.requests` holds what was sent."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv(lmstudio.KEY_VAR, raising=False)

    class Mac:
        requests: list[dict] = []
        headers: list = []

        def __init__(self):
            self.requests, self.headers = [], []
            self.answer = lambda body: reply("ok")
            self.client = LmStudio("https://mac.test/v1", "small", httpx.MockTransport(self._handle))
            monkeypatch.setattr(brain_module.lmstudio, "shared", lambda server, model: self.client)
            self.brain = Brain(Config(mac_server="https://mac.test"))

        def _handle(self, request):
            assert request.url == "https://mac.test/v1/chat/completions"
            body = json.loads(request.content)
            self.requests.append(body)
            self.headers.append(request.headers)
            return self.answer(body)

    return Mac()


def fail(_body):
    raise httpx.ConnectError("refused")


def test_clean_uses_the_mac_without_thinking(mac):
    mac.answer = lambda body: reply("<transcript>\nSend it to Sarah.\n</transcript>")
    assert mac.brain.clean("um send it to to Sarah", "Slack", ["Sarah"]) == "Send it to Sarah."
    assert mac.requests[0]["reasoning_effort"] == "none"
    assert "<app>Slack</app>" in mac.requests[0]["messages"][1]["content"]
    assert mac.brain.last_error is None and mac.brain.last_provider.startswith("Mac")
    assert "authorization" not in mac.headers[0]


def test_the_key_is_sent_when_there_is_one(mac, monkeypatch):
    monkeypatch.setenv(lmstudio.KEY_VAR, "secret")
    mac.brain.clean("hello")
    assert mac.headers[0]["authorization"] == "Bearer secret"


def test_mac_down_pastes_tidied_text_and_does_not_ask_again(mac):
    mac.answer = fail
    assert mac.brain.clean("um hello the the world") == "Hello the world"
    assert mac.brain.last_error == lmstudio.NO_ANSWER
    mac.brain.clean("again")
    assert len(mac.requests) == 1


def test_warm_notices_the_mac_is_back(mac):
    mac.answer = fail
    mac.brain.clean("hello")
    mac.answer = lambda body: reply("Hello.")
    mac.brain.warm()
    deadline = time.monotonic() + 2
    while mac.client.down and time.monotonic() < deadline:
        time.sleep(0.01)
    assert mac.brain.clean("hello") == "Hello."


def test_a_mac_that_is_down_is_looked_for_only_now_and_then(mac):
    mac.answer = fail
    for _ in range(4):  # as the app does: warm at every press, clean at every release
        mac.brain.warm()
        time.sleep(0.05)
        mac.brain.clean("hello")
    assert len(mac.requests) == 1


def test_a_refused_key_is_not_tried_over_and_over(mac):
    mac.answer = lambda body: httpx.Response(401, json={})
    for _ in range(3):
        mac.brain.clean("hello")
        mac.brain.warm()
        assert "key" in mac.brain.last_error
    assert len(mac.requests) == 1
    mac.client.forget()  # the Test button
    mac.answer = lambda body: reply("Ready")
    assert mac.brain.ask("x") == "Ready"


def test_a_hanging_mac_is_given_up_on_in_time(mac, monkeypatch):
    monkeypatch.setattr(brain_module, "DEADLINE", 0.2)
    mac.answer = lambda body: time.sleep(1.5) or reply("late")
    started = time.monotonic()
    assert mac.brain.clean("um hello") == "Hello"
    assert time.monotonic() - started < 1.0
    assert mac.client.down
    time.sleep(1.5)  # the late answer shows that it is up after all
    assert not mac.client.down


def test_an_answer_just_after_the_time_limit_does_not_leave_the_mac_down(mac, monkeypatch):
    def too_late(_seconds, call):
        assert call() == ("Hello.", "")  # arrives between the limit and the mark
        return None, "timeout"

    monkeypatch.setattr(brain_module, "_within", too_late)
    mac.answer = lambda body: reply("Hello.")
    assert mac.brain.clean("um hello") == "Hello"
    assert not mac.client.down
    monkeypatch.setattr(brain_module, "_within", lambda _seconds, call: (None, "timeout"))
    mac.brain.clean("um hello")
    assert mac.client.down


def test_an_answer_instead_of_a_clean_up_is_not_pasted(mac):
    mac.answer = lambda body: reply("The capital of France is Paris, a lovely city on the river Seine.")
    assert mac.brain.clean("uh what's the capital of France") == "What's the capital of France"
    assert not mac.client.down  # the Mac works; only this reply was unusable


@pytest.mark.parametrize("response, words", [
    (httpx.Response(401, json={}), "key"),
    (httpx.Response(400, text='{"error":"exceeds the available context size"}'), "too long"),
    (httpx.Response(200, text="<html>"), "problem"),
    (httpx.Response(200, json={"error": "x"}), "problem"),
    (reply("half", finish="length"), "stopped early"),
])
def test_failures_have_plain_messages(mac, response, words):
    mac.answer = lambda body: response
    assert mac.brain.ask("write something") is None
    assert words in mac.brain.last_error
    assert "{" not in mac.brain.last_error


def test_claude_is_not_called_unless_it_is_switched_on(mac, monkeypatch):
    calls = []
    monkeypatch.setattr(Brain, "_claude_call", lambda self, *a, **k: calls.append(1) or ("From Claude", ""))
    mac.answer = fail
    assert mac.brain.ask("hi") is None and not calls
    backup = Brain(Config(mac_server="https://mac.test", claude_backup=True))
    assert backup.ask("hi") == "From Claude"
    assert backup.last_provider.startswith("Claude")


def test_snippets_are_expanded_with_and_without_the_mac(mac):
    snippets = [{"trigger": "my signature", "text": "Kind regards,\nIdan"}]
    mac.answer = lambda body: reply("Thanks. ⟦S1⟧")
    assert mac.brain.clean("thanks my signature", "", [], snippets) == "Thanks. Kind regards,\nIdan"
    mac.answer = fail
    assert mac.brain.clean("thanks my signature", "", [], snippets) == "Thanks Kind regards,\nIdan"


def test_edited_selection_keeps_its_surrounding_whitespace(mac):
    mac.answer = lambda body: reply("Good morning")
    assert mac.brain.ask("make it formal", selection="  hey\r\n") == "  Good morning\r\n"


def test_long_meetings_are_noted_in_parts_and_merged(mac, monkeypatch):
    monkeypatch.setattr(Brain, "room", lambda self: 100)
    mac.answer = lambda body: reply(f"# Notes {len(mac.requests)}")
    transcript = "\n".join(f"line {i} " + "x" * 30 for i in range(6))
    assert mac.brain.meeting_notes(transcript) == "# Notes 4"
    sent = "".join(r["messages"][1]["content"] for r in mac.requests[:3])
    assert all(f"line {i} " in sent for i in range(6))
    assert "# Notes 3" in mac.requests[3]["messages"][1]["content"]


def test_chunks_lose_nothing():
    text = "\n".join("abc" * i for i in range(30))
    assert "\n".join(_chunks(text, 50)) == text


def test_a_snippet_nobody_asked_for_is_not_pasted(mac):
    stored = [{"trigger": "my signature", "text": "Kind regards"}]
    mac.answer = lambda body: reply("Hello. \u27e6S1\u27e7")
    assert mac.brain.clean("hello", "", [], stored) == "Hello"
    mac.answer = lambda body: reply("\u27e6S1\u27e7")
    assert mac.brain.clean("my signatures", "", [], stored) == "Kind regards"  # slightly mis-heard


def test_nothing_is_sent_while_the_model_is_off(mac):
    brain = Brain(Config(claude_enabled=False, claude_backup=True, mac_server="https://mac.test"))
    assert brain.ask("write something", clipboard="private") is None and "off" in brain.last_error
    assert brain.meeting_notes("x") is None and brain.clean("um hi") == "um hi"
    brain.warm()
    assert mac.requests == []


@pytest.mark.parametrize("answer", ["Send \u27e6s1\u27e7 in London.", "Send \u27e6S1\u27e7 in London.", "Send my address in London.",
                                    "Send \u27e6s2\u27e7.", "Send \u27e6 S 2 \u27e7."])
def test_the_right_snippet_is_pasted_whatever_the_model_does(mac, answer):
    stored = [{"trigger": "my address", "text": "1 Home Street"}, {"trigger": "my address in London", "text": "2 Work Road"}]
    mac.answer = lambda body: reply(answer)
    assert mac.brain.clean("Send my address in London.", "", [], stored) == "Send 2 Work Road."


@pytest.mark.parametrize("answer", ["⟦S2⟧", "⟦S1⟧ 2", "My address 2.", None, "off"])
@pytest.mark.parametrize("heard, expected", [
    ("my address 2", "WORK"), ("my address two", "WORK"), ("My address", "HOME"), ("my address, please", "HOME, please"),
])
def test_every_way_leads_to_the_same_snippet(mac, answer, heard, expected):
    stored = [{"trigger": "my address", "text": "HOME"}, {"trigger": "my address two", "text": "WORK"}]
    mac.answer = fail if answer is None else lambda body: reply(answer)
    brain = Brain(Config(claude_enabled=False)) if answer == "off" else mac.brain
    assert brain.clean(heard, "", [], stored) == expected


@pytest.mark.parametrize("heard, expected", [
    ("send my address in Londen now", "Send my address in Londen now"),
    ("send my address. In London we meet", "Send my address. In London we meet"),  # which one is not clear: neither
    ("um (my address), my  address in London! 25 my address", "(HOME), WORK! 25 HOME"),
    ("send twenty five to my address and nine thirty to my address in London", "Send twenty five to HOME and nine thirty to WORK"),
])
def test_snippets_without_a_model(mac, heard, expected):
    stored = [{"trigger": "my address", "text": "HOME"}, {"trigger": "my address in London", "text": "WORK"}]
    mac.answer = fail
    assert mac.brain.clean(heard, "", [], stored) == expected


@pytest.mark.parametrize("answer", ["\u27e6S2\u27e7", "\u27e6S1\u27e7", None, "off"])
@pytest.mark.parametrize("heard, expected", [
    ("My email new paragraph work starts Monday.", "HOME\n\nWork starts Monday."),
    ("My email um new line, work starts Monday.", "HOME\nWork starts Monday."),
    ("My email in the U.K. starts Monday.", "UK starts Monday."),
    ("My email in the UK starts Monday.", "UK starts Monday."),
])
def test_line_breaks_and_initials_around_snippets(mac, answer, heard, expected):
    stored = [{"trigger": "my email", "text": "HOME"}, {"trigger": "my email work", "text": "WORK"},
              {"trigger": "my email in the U.K.", "text": "UK"}]
    mac.answer = fail if answer is None else lambda body: reply(f"{answer} starts Monday.")
    if answer == "off":  # then nothing is tidied, and spoken formatting stays as it was said
        pasted = Brain(Config(claude_enabled=False)).clean(heard, "", [], stored)
        assert pasted == heard.replace("My email in the U.K.", "UK").replace("My email in the UK", "UK").replace("My email", "HOME")
    else:
        assert mac.brain.clean(heard, "", [], stored) == expected


@pytest.mark.parametrize("reply_text", ["\u27e6S1\u27e7. Work starts Monday.", "\u27e6S2\u27e7 starts Monday.", "My email. Work starts Monday.", None, "off"])
@pytest.mark.parametrize("heard", ["My email, um... Work starts Monday.", "My email um\u2026 Work starts Monday.",
                                   "My email, um. Work starts Monday.", "My email, uh. Work starts Monday.", "My email\nWork starts Monday."])
def test_the_end_of_a_sentence_survives_a_filler(mac, reply_text, heard):
    stored = [{"trigger": "my email", "text": "HOME"}, {"trigger": "my email work", "text": "WORK"}]
    mac.answer = fail if reply_text is None else lambda body: reply(reply_text)
    brain = Brain(Config(claude_enabled=False)) if reply_text == "off" else mac.brain
    assert "WORK" not in brain.clean(heard, "", [], stored)


@pytest.mark.parametrize("key, message", [("", lmstudio.NO_KEY), ("wrong", lmstudio.BAD_KEY)])
def test_a_missing_and_a_refused_key_say_what_to_do(mac, monkeypatch, key, message):
    monkeypatch.setenv(lmstudio.KEY_VAR, key)
    mac.answer = lambda body: httpx.Response(401, json={"error": "secret detail"})
    for _ in range(2):  # the second time it is not even asked
        assert mac.brain.clean("um send it to Bob") == "Send it to Bob"
        assert mac.brain.last_error == message
    assert len(mac.requests) == 1


def test_an_old_request_that_fails_late_does_not_undo_a_newer_answer(mac):
    def first(body):
        mac.answer = lambda _: reply("Hello.")
        assert mac.client.chat("s", [], 1.0, 10) == ("Hello.", "")
        return httpx.Response(503)

    mac.answer = first
    mac.client.chat("s", [], 1.0, 10)
    assert not mac.client.down


def test_notes_on_a_very_long_meeting_are_merged_in_steps(mac, monkeypatch):
    monkeypatch.setattr(mac.brain, "room", lambda: 1200)
    sizes = []

    def answer(body):
        text = body["messages"][1]["content"]
        sizes.append(len(text))
        return reply("# T\n" + "n" * 300)

    mac.answer = answer
    transcript = "\n".join(f"[10:00:{i:02d}] Me: {'word ' * 100}" for i in range(20))
    assert mac.brain.meeting_notes(transcript).startswith("# T")
    assert max(sizes) < 1200 + 400  # a request is never much longer than what fits
    assert len(sizes) > 12


def test_a_model_that_is_still_loading_does_not_hold_up_the_text(mac):
    """Loading took 6.8 s once. The app wakes the model at the press and asks at the release."""
    loaded_at = time.monotonic() + 4.0

    def answer(_body):
        time.sleep(max(0.0, loaded_at - time.monotonic()))
        return reply("Hello there.")

    mac.answer = answer
    mac.brain.warm()
    time.sleep(1.6)
    started = time.monotonic()
    assert mac.brain.clean("um hello there") == "Hello there"
    assert time.monotonic() - started < 1.2
    assert mac.brain.last_error == lmstudio.NO_ANSWER and not mac.client.down
    time.sleep(max(0.0, loaded_at - time.monotonic()) + 0.3)  # it went on loading meanwhile
    assert mac.brain.clean("um hello there") == "Hello there."
    assert mac.client.waking() is None


def test_a_wake_up_stuck_on_a_dead_connection_does_not_stop_the_clean_up(mac):
    mac.answer = lambda body: time.sleep(3) or reply("late") if len(mac.requests) == 1 else reply("Hello there.")
    mac.brain.warm()
    time.sleep(1.6)
    assert mac.brain.clean("um hello there") == "Hello there."
    assert mac.client.waking() is None  # it has answered, so the next one gets the usual time
    mac.answer = lambda body: time.sleep(1.2) or reply("Hello there!")
    assert mac.brain.clean("um hello there") == "Hello there!"
    mac.brain.warm()
    assert len(mac.requests) == 3  # the stuck one still counts as under way


def test_the_back_up_gets_its_full_time_while_the_mac_is_loading(mac, monkeypatch):
    waits = []
    monkeypatch.setattr(Brain, "_claude_call", lambda self, *a, **k: ("Hello there.", ""))
    within = brain_module._within
    monkeypatch.setattr(brain_module, "_within", lambda seconds, call: waits.append(seconds) or within(seconds, call))
    mac.answer = lambda body: time.sleep(4) or reply("late")
    brain = Brain(Config(mac_server="https://mac.test", claude_backup=True))
    brain.warm()
    time.sleep(1.6)
    assert brain.clean("um hello there") == "Hello there."
    assert waits[0] < 1 and waits[1] > 2


def test_an_awake_model_gets_the_usual_time(mac):
    assert mac.brain._loading_timeout(100) is None


def test_a_correction_said_while_the_model_is_loading_is_not_asked_about_twice(mac):
    loaded_at = time.monotonic() + 4.0

    def answer(_body):
        time.sleep(max(0.0, loaded_at - time.monotonic()))
        return reply("The desk is three metres wide.")

    mac.answer = answer
    mac.brain.warm()
    time.sleep(1.6)
    started = time.monotonic()
    assert mac.brain.clean("The desk is two metres wide. I mean three.") == "The desk is two metres wide. I mean three."
    assert time.monotonic() - started < 1.2  # no second look at a Mac that did not answer the first time
    assert len(mac.requests) == 2 and not mac.client.down  # the waking one, and this one
    time.sleep(max(0.0, loaded_at - time.monotonic()) + 0.3)
    assert mac.brain.clean("The desk is two metres wide. I mean three.") == "The desk is three metres wide."


def test_the_clean_up_is_told_the_app_the_dictionary_and_the_snippets(mac):
    mac.answer = lambda body: reply("Hello there.")
    mac.brain.clean("um hello there", "Mail", ["Zorvex"], [{"trigger": "my sign off", "text": "Best, Sam"}])
    said = mac.requests[-1]["messages"][-1]["content"]
    assert "<app>Mail</app>" in said and "<dictionary>\nZorvex\n</dictionary>" in said
    assert "my sign off" in said and said.endswith("<transcript>\num hello there\n</transcript>")
