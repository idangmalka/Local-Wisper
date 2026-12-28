"""The whole path from key press to paste, with the microphone, models, pill and windows faked."""

import dataclasses
import json
import threading
import time
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from local_wisper import app as app_module
from local_wisper import stt as stt_module
from local_wisper.config import Config
from local_wisper.deliver import Outcome
from local_wisper.stt import SpeechError, Transcriber

TONE = (np.sin(np.arange(32000) / 8) * 9000).astype(np.int16)
SILENCE = np.zeros(32000, dtype=np.int16)


class Pill:
    """Records what is shown, and follows the real overlay's rule that idle() leaves a message alone."""

    def __init__(self, *args):
        self.calls, self.state = [], "idle"

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name in ("arming", "recording", "working", "done", "notice", "error"):
                self.state = name
            elif name == "idle" and self.state in ("arming", "recording", "working"):
                self.state = "idle"
        return call

    def names(self):
        return [c[0] for c in self.calls]


class Mic:
    def __init__(self, **kwargs):
        self.level, self.mic_name, self.open_seconds, self.heard = 0.0, "Test mic", 0.1, True
        self.samples, self.cancelled, self.opens = TONE, 0, True

    def start(self, on_live, on_error):
        self.on_error = on_error
        if self.opens:
            on_live()

    def stop(self, on_done):
        on_done(self.samples)

    def cancel(self):
        self.cancelled += 1

    def snapshot(self):
        return self.samples[:0]

    def close(self):
        pass


class Speech:
    def __init__(self, cfg):
        self.text, self.fail, self.gate = "um hello there", 0, threading.Event()
        self.gate.set()
        self.woken, self.watched, self.stopped = 0, False, False

    def wake(self):
        self.woken += 1

    def watch(self):
        self.watched = True

    def stop_background(self):
        self.stopped = True

    def prepare(self): ...

    def transcribe(self, samples, **_):
        return self.text

    def transcribe_final(self, samples, deadline=None, hebrew_late=False):
        assert self.gate.wait(5)
        if self.fail:
            self.fail -= 1
            raise SpeechError("Speech engine isn't answering", "detail")
        return self.text


class Model:
    def __init__(self, cfg):
        self.last_error, self.last_provider, self.answer, self.asked = None, "Mac", "An answer", []

    def warm(self): ...

    def clean(self, transcript, app, words, snippets):
        return transcript.replace("um ", "").capitalize() + "."

    def ask(self, request, clipboard="", selection="", app=""):
        self.asked.append((request, clipboard, selection, app))
        return self.answer


class Paste:
    def __init__(self, restore):
        self.done, self.outcome, self.slow = [], Outcome("pasted"), False
        self.started, self.stopped = threading.Event(), threading.Event()

    def flush(self): ...

    def stop(self):
        self.stopped.set()

    def deliver(self, text, target, hotkey_held):
        self.started.set()
        if self.slow:
            assert self.stopped.wait(5)
        self.done.append((text, target))
        return self.outcome


@pytest.fixture
def app(monkeypatch, tmp_path):
    for name, fake in dict(Recorder=Mic, Transcriber=Speech, Brain=Model, Deliverer=Paste, Overlay=Pill).items():
        monkeypatch.setattr(app_module, name, fake)
    monkeypatch.setattr(app_module, "Hub", lambda a: SimpleNamespace(is_open=True, open=lambda *x: None))
    monkeypatch.setattr(app_module.keys, "PushToTalk", lambda *a: SimpleNamespace(held=False, stop=lambda: None))
    monkeypatch.setattr(app_module.pystray, "Icon", lambda *a, **k: SimpleNamespace(
        notify=lambda *x: None, update_menu=lambda: None, stop=lambda: None))
    monkeypatch.setattr(app_module, "HISTORY_FILE", tmp_path / "history.jsonl")
    monkeypatch.setattr(app_module.unfinished, "FOLDER", tmp_path / "unfinished")
    monkeypatch.setattr(app_module, "DOUBLE_TAP_GAP", 0.1)
    monkeypatch.setattr(app_module.dictionary, "load", lambda: {"words": [], "snippets": []})
    played = []
    monkeypatch.setattr(app_module.sounds, "play", lambda name, folder=None: played.append(name))
    monkeypatch.setattr(app_module.context, "foreground_app", lambda: SimpleNamespace(name="Notepad"))
    monkeypatch.setattr(app_module.context, "in_front", lambda a: True)
    monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: "")
    made = app_module.App(dataclasses.replace(Config(), meeting_auto_detect=False))
    made.played, made.history = played, tmp_path / "history.jsonl"
    threading.Thread(target=made._worker, daemon=True).start()
    return made


def wait(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    raise AssertionError("did not happen in time")


def hold(app, seconds=1.2, ask=False, cancelled=False):
    app._on_start()
    app._pressed_at -= seconds
    if ask:
        app._on_ask()
    app._on_stop(ask, cancelled)


def settled(app):
    wait(lambda: app.jobs.empty() and not app._busy)
    time.sleep(0.03)


def test_a_dictation_is_cleaned_pasted_and_remembered(app):
    hold(app)
    wait(lambda: app.deliverer.done)
    settled(app)
    assert app.deliverer.done[0][0] == "Hello there."
    assert json.loads(app.history.read_text(encoding="utf-8"))["pasted"] == "Hello there."
    names = app.overlay.names()
    assert names.index("arming") < names.index("recording") < names.index("working") < names.index("done")
    assert "start" in app.played and "stop" in app.played


def test_text_goes_to_the_window_in_front_at_release(app, monkeypatch):
    app._on_start()
    app._pressed_at -= 1.2
    monkeypatch.setattr(app_module.context, "foreground_app", lambda: SimpleNamespace(name="Slack"))
    app._on_stop(False, False)
    wait(lambda: app.deliverer.done)
    assert app.deliverer.done[0][1].name == "Slack"


def test_a_new_recording_stays_on_the_pill_while_the_last_one_finishes(app):
    settled(app)
    app.stt.gate.clear()
    hold(app)
    app._on_start()
    app.stt.gate.set()
    wait(lambda: app.deliverer.done and not app._busy)
    time.sleep(0.05)
    after = app.overlay.names()
    last_recording = len(after) - 1 - after[::-1].index("recording")
    assert not {"working", "idle"} & set(after[last_recording:])


def test_two_in_a_row_are_pasted_in_order_and_the_pill_keeps_working(app):
    settled(app)
    app.stt.gate.clear()
    hold(app)
    hold(app)
    assert app._busy == 2
    app.stt.gate.set()
    wait(lambda: len(app.deliverer.done) == 2)
    settled(app)
    assert app.overlay.state == "done" and app._busy == 0


def test_a_failed_recording_can_be_tried_again(app):
    app.stt.fail = 1
    hold(app)
    wait(lambda: app.overlay.state == "error")
    assert app.overlay.calls[[c[0] for c in app.overlay.calls].index("error")][2] == {"retry": True}
    assert app.deliverer.done == []
    app._on_action("retry")
    wait(lambda: app.deliverer.done)
    settled(app)
    assert app.deliverer.done[0][0] == "Hello there." and app._failed == []


def test_every_failed_recording_is_kept(app):
    app.stt.fail = 2
    hold(app)
    hold(app)
    wait(lambda: len(app._failed) == 2)
    app._on_action("retry")
    wait(lambda: len(app.deliverer.done) == 2)
    settled(app)
    assert app._failed == []


def test_retry_on_the_pill_leaves_old_failures_to_the_tray_menu(app):
    app_module.unfinished.save(TONE, False, 1000.0)
    app._load_unfinished()
    app.stt.fail = 1
    hold(app)
    wait(lambda: len(app._failed) == 2)
    app._on_action("retry")
    wait(lambda: app.deliverer.done)
    settled(app)
    assert len(app.deliverer.done) == 1 and [job.made_at for job in app._failed] == [1000.0]
    app._retry(everything=True)
    wait(lambda: len(app.deliverer.done) == 2)


def test_what_is_unfinished_at_quit_is_there_after_a_restart(app, monkeypatch):
    monkeypatch.setattr(app_module, "QUIT_WAIT", 0.1)
    settled(app)
    app.stt.fail = 1
    hold(app)
    wait(lambda: app._failed)
    app.stt.gate.clear()  # the speech engine hangs
    hold(app)
    hold(app, ask=True)
    app._quit()
    app.stt.gate.set()
    time.sleep(0.1)
    assert app.deliverer.done == []  # not pasted while closing, and so not twice

    new = app_module.App(app.cfg)
    new._load_unfinished()
    assert [job.ask for job in new._failed] == [False, False, True]
    assert all(np.array_equal(job.samples, TONE) for job in new._failed)
    threading.Thread(target=new._worker, daemon=True).start()
    wait(lambda: new.overlay.state == "notice")
    new._retry(everything=True)
    wait(lambda: len(new.deliverer.done) == 3)
    settled(new)
    assert app_module.unfinished.load() == []


def restarted(app):
    new = app_module.App(app.cfg)
    new._load_unfinished()
    return new


def test_quitting_just_as_a_recording_is_picked_up_does_not_lose_it(app, monkeypatch):
    settled(app)
    monkeypatch.setattr(app_module, "QUIT_WAIT", 0.0)
    picked, go = threading.Event(), threading.Event()
    get = app.jobs.get

    def slow_get():
        job = get()
        picked.set()
        assert go.wait(5)
        return job

    hold(app)  # wakes the worker out of the original get
    settled(app)
    app.jobs.get = slow_get
    app.deliverer.done.clear()
    hold(app)
    settled_once = app.deliverer.done
    wait(lambda: picked.is_set() or settled_once)
    if not picked.is_set():
        hold(app)
        wait(picked.is_set)
    app.deliverer.done.clear()
    app._quit()
    go.set()
    time.sleep(0.1)
    assert app.deliverer.done == [] and len(restarted(app)._failed) == 1


def test_text_being_typed_at_quit_is_not_offered_again(app, monkeypatch):
    monkeypatch.setattr(app_module, "QUIT_WAIT", 0.0)
    app_module.unfinished.save(TONE, False, 1000.0)
    app._load_unfinished()
    app.deliverer.slow = True
    app._retry(everything=True)
    assert app.deliverer.started.wait(3)
    app._quit()
    assert len(app.deliverer.done) == 1 and restarted(app)._failed == []


@pytest.mark.parametrize("problem", ["long selection", "selection error", "no words", "no answer"])
def test_a_saved_recording_stays_until_it_has_worked(app, monkeypatch, problem):
    app_module.unfinished.save(TONE, True, 1000.0)
    app._load_unfinished()
    if problem == "long selection":
        monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: "x" * (limit + 1))
    elif problem == "selection error":
        monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: 1 / 0)
    elif problem == "no words":
        app.stt.text = ""
    else:
        app.brain.answer = None
    app._retry(everything=True)
    settled(app)
    assert len(app._failed) == 1 and len(app_module.unfinished.load()) == 1 and app.deliverer.done == []


def test_recordings_come_back_in_the_order_they_were_made(app):
    for made_at, samples in ((3000.0, TONE[:16000]), (1000.0, TONE[:8000]), (2000.0, TONE[:12000])):
        app_module.unfinished.save(samples, False, made_at)
    assert [job.samples.size for job in restarted(app)._failed] == [8000, 12000, 16000]


def test_retry_works_even_if_a_later_dictation_did(app):
    settled(app)
    app.stt.gate.clear()
    app.stt.fail = 1
    hold(app)
    hold(app)
    app.stt.gate.set()
    wait(lambda: app.deliverer.done)
    settled(app)
    app._on_action("retry")
    wait(lambda: len(app.deliverer.done) == 2)


def test_forgotten_recordings_are_deleted(app):
    app_module.unfinished.save(TONE, False, 1000.0)
    app._load_unfinished()
    app._forget_failed()
    assert app._failed == [] and app_module.unfinished.load() == []


def test_ask_is_remembered_when_the_microphone_stops(app):
    app._on_start()
    app._on_ask()
    app._pressed_at -= 3
    app.recorder.on_error("The microphone stopped")
    wait(lambda: app.deliverer.done)
    assert app.deliverer.done[0][0] == "An answer"


def test_the_clipboard_is_not_read_while_the_model_is_off(app, monkeypatch):
    app.cfg = dataclasses.replace(app.cfg, claude_enabled=False, ask_uses_clipboard=True)
    monkeypatch.setattr(app_module.clipboard, "read_text", lambda: pytest.fail("read the clipboard"))
    assert app._clipboard_for_ask() == ""


def test_an_unexpected_failure_keeps_the_recording_too(app, monkeypatch):
    monkeypatch.setattr(app.stt, "transcribe_final", lambda *a, **k: 1 / 0)
    hold(app)
    wait(lambda: app.overlay.state == "error")
    settled(app)
    assert len(app._failed) == 1


def test_silence_says_so_only_after_a_real_hold(app):
    app.recorder.samples = SILENCE
    settled(app)
    hold(app, 0.5)
    settled(app)
    assert "notice" not in app.overlay.names() and app.overlay.state == "idle"
    hold(app, 2.0)
    settled(app)
    assert app.overlay.state == "notice" and "nothing" in app.played


def test_the_press_already_wakes_the_speech_engine(app):
    app._on_start()
    assert app.stt.woken == 1
    app._on_stop(ask=False, cancelled=True)


def test_a_short_press_or_another_key_records_nothing(app):
    hold(app, 0.32)
    hold(app, 2.0, cancelled=True)
    settled(app)
    assert app.recorder.cancelled == 2 and app.deliverer.done == []


def test_a_double_tap_records_hands_free_until_the_next_press(app):
    app._on_start(); app._on_stop(False, False)
    app._on_start(); app._on_stop(False, False)
    time.sleep(0.15)  # past the tap window
    assert app._recording_id and app._manual and "hands_free" in app.overlay.names()
    app._pressed_at -= 2
    app._on_start(); app._on_stop(False, False)
    wait(lambda: app.deliverer.done)
    assert not app._recording_id


def test_a_hands_free_request_with_the_ask_key(app):
    app._on_start(); app._on_ask(); app._on_stop(True, False)
    app._on_start(); app._on_stop(True, False)
    app._pressed_at -= 2
    app._on_start(); app._on_stop(False, False)
    wait(lambda: app.deliverer.done)
    assert app.deliverer.done[0][0] == "An answer"


def test_a_single_tap_is_dropped(app):
    app._on_start(); app._on_stop(False, False)
    wait(lambda: not app._recording_id)
    settled(app)
    assert app.recorder.cancelled == 1 and app.overlay.state == "idle"


def test_ask_edits_the_selection(app, monkeypatch):
    monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: "some text")
    hold(app, ask=True)
    wait(lambda: app.deliverer.done)
    assert app.brain.asked[0][2] == "some text" and app.brain.asked[0][3] == "Notepad"


def test_ask_without_an_answer_pastes_nothing_and_says_why(app):
    app.brain.answer, app.brain.last_error = None, "The clean-up computer isn't answering"
    hold(app, ask=True)
    wait(lambda: app.overlay.state == "error")
    assert app.deliverer.done == [] and app.last_text == "um hello there"


def test_missing_clean_up_is_mentioned_once_per_outage(app):
    settled(app)
    app.brain.last_error = "The clean-up computer isn't answering"
    seen = []
    for error in ("x", "x", None, "x"):
        app.brain.last_error = error
        hold(app)
        settled(app)
        seen.append(app.overlay.state)
    assert seen == ["notice", "done", "done", "notice"]


def test_a_key_problem_is_explained_and_the_text_still_pasted(app):
    settled(app)
    seen = []
    for error in ("The clean-up computer isn't answering", app_module.lmstudio.NO_KEY, app_module.lmstudio.NO_KEY,
                  app_module.lmstudio.BAD_KEY):
        app.brain.last_error = error
        hold(app)
        settled(app)
        seen.append(app.overlay.state)
    assert len(app.deliverer.done) == 4 and seen == ["notice", "notice", "done", "notice"]
    assert [c[1][1:] for c in app.overlay.calls if c[0] == "notice" and c[1][0] == "offline"] == [
        ("Pasted without clean-up",),
        ("Pasted without clean-up. Mac key missing", "Add it in Settings"),
        ("Pasted without clean-up. Mac key refused", "Check it in Settings")]


def test_text_left_on_the_clipboard_is_explained(app):
    app.deliverer.outcome = Outcome("copied", "window")
    hold(app)
    wait(lambda: app.overlay.state == "notice")
    kind = [c for c in app.overlay.calls if c[0] == "notice"][0][1]
    assert kind[0] == "copied" and "Ctrl+V" in kind[2]


def test_a_microphone_that_does_not_open(app):
    app.recorder.opens, app.recorder.samples = False, SILENCE[:0]
    app._on_start()
    app.recorder.on_error("No microphone found")
    wait(lambda: app.overlay.state == "error")
    assert app.overlay.calls[[c[0] for c in app.overlay.calls].index("error")][1] == ("No microphone found",)
    app._on_stop(False, False)  # the key comes up afterwards
    assert not app._recording_id


def test_a_microphone_that_stops_half_way_still_pastes_what_it_heard(app):
    app._on_start()
    app._pressed_at -= 3
    app.recorder.on_error("The microphone stopped")
    wait(lambda: app.deliverer.done)
    settled(app)
    assert app.overlay.state == "notice"


def starting(monkeypatch, app, prepare):
    """The same app once more, with a speech engine that is still getting ready."""
    monkeypatch.setattr(Speech, "prepare", prepare)
    made = app_module.App(app.cfg)
    threading.Thread(target=made._worker, daemon=True).start()
    return made


def test_a_dictation_does_not_wait_until_the_speech_engine_is_prepared(monkeypatch, app):
    ready = threading.Event()
    made = starting(monkeypatch, app, lambda self: ready.wait(10))
    try:
        hold(made)
        wait(lambda: made.deliverer.done)
        assert not made.stt.watched
    finally:
        ready.set()
    wait(lambda: made.stt.watched)


def test_a_failed_start_does_not_take_the_retry_away(monkeypatch, app):
    failed = threading.Event()

    def prepare(self):
        failed.wait(10)
        raise SpeechError("Speech engine isn't answering")

    made = starting(monkeypatch, app, prepare)
    made.stt.fail = 1
    hold(made)
    wait(lambda: made._failed)
    failed.set()
    wait(lambda: made.stt.watched)
    errors = [kwargs for name, _args, kwargs in made.overlay.calls if name == "error"]
    assert errors == [{"retry": True}]


def test_a_failed_start_is_told(monkeypatch, app):
    def prepare(self):
        raise SpeechError("Speech engine isn't answering")

    made = starting(monkeypatch, app, prepare)
    wait(lambda: made.stt.watched)
    assert made.overlay.state == "error"


KNOCK = np.concatenate([SILENCE[:4000], TONE[:1600] // 3, SILENCE[:4000]])  # too short for a word


def with_hebrew(monkeypatch, app, first, second):
    """The app with the real speech code and automatic language. The stock model hears Hebrew and answers `first`
    in good time; `second` is what the Hebrew model does."""
    def post(_path, data, **_kwargs):
        if data["model"] == "hebrew":
            return second()
        return httpx.Response(200, json={"text": first, "language": "he"})

    def speech(cfg):
        made = Transcriber(dataclasses.replace(cfg, language="auto", hebrew_model="hebrew"))
        monkeypatch.setattr(made._http, "post", post)
        for name in ("prepare", "watch", "wake", "ensure_server", "_prompt"):
            monkeypatch.setattr(made, name, lambda *a, **k: "")
        return made

    monkeypatch.setattr(app_module, "Transcriber", speech)
    monkeypatch.setattr(stt_module, "DICTATION_SECONDS", 0.3)
    made = app_module.App(app.cfg)
    threading.Thread(target=made._worker, daemon=True).start()
    return made


@pytest.mark.parametrize("first, samples", [("wrong name", TONE[:8000]), ("Thanks.", KNOCK)])
def test_a_slow_hebrew_model_keeps_the_recording(monkeypatch, app, first, samples):
    answer = threading.Event()

    def slow():
        answer.wait(10)
        return httpx.Response(200, json={"text": "the right name"})

    made = with_hebrew(monkeypatch, app, first, slow)
    made.recorder.samples = samples
    hold(made)
    wait(lambda: made._failed or made.deliverer.done or not (made._busy or made._recording_id), 5)
    settled(made)
    assert not made.deliverer.done and len(made._failed) == 1
    assert ("error", {"retry": True}) in [(name, kwargs) for name, _args, kwargs in made.overlay.calls]
    answer.set()  # and Retry gives the right words
    made._retry()
    wait(lambda: made.deliverer.done, 5)
    assert made.deliverer.done[0][0] == "The right name."


class BusyHebrew:
    """Healthy, but it needs `free` to finish, and refuses other requests meanwhile."""

    def __init__(self):
        self.free, self.busy, self.asked, self.late = threading.Event(), False, 0, threading.Event()

    def __call__(self):
        self.asked += 1
        if self.busy:
            return httpx.Response(503, text="busy")
        self.busy = True
        if self.free.is_set():
            self.busy = False
            return httpx.Response(200, json={"text": "the right name"})
        self.free.wait(10)
        self.busy = False
        self.late.set()
        return httpx.Response(200, json={"text": "a late answer"})


def failed_once_more(app):
    wait(lambda: app._failed and not app._busy, 5)
    assert not app.deliverer.done and len(app._failed) == 1


def test_after_a_hebrew_timeout_a_refusal_does_not_bring_the_stock_words(monkeypatch, app):
    hebrew = BusyHebrew()
    made = with_hebrew(monkeypatch, app, "wrong name", hebrew)
    made.recorder.samples = TONE[:8000]
    hold(made)
    failed_once_more(made)
    made._retry()
    failed_once_more(made)
    assert hebrew.asked >= 2
    hebrew.free.set()
    assert hebrew.late.wait(5)
    time.sleep(0.1)
    failed_once_more(made)  # the late answer belongs to nobody
    made._retry()
    wait(lambda: made.deliverer.done, 5)
    settled(made)
    assert [text for text, _target in made.deliverer.done] == ["The right name."] and not made._failed


def test_after_a_hebrew_timeout_in_a_preview_the_stock_words_are_not_pasted(monkeypatch, app):
    hebrew = BusyHebrew()
    made = with_hebrew(monkeypatch, app, "wrong name", hebrew)
    made.recorder.samples = TONE[:8000]
    made.recorder.snapshot = lambda: TONE[:8000]
    made._on_start()
    made._pressed_at -= 1.2
    wait(lambda: hebrew.asked == 2, 5)  # the first preview ran out of time, and the next one was refused
    made._on_stop(False, False)
    failed_once_more(made)
    hebrew.free.set()
    assert hebrew.late.wait(5)
    made._retry()
    wait(lambda: made.deliverer.done, 5)
    settled(made)
    assert [text for text, _target in made.deliverer.done] == ["The right name."] and not made._failed


def test_retry_has_time_for_a_hebrew_model_that_is_always_slow(monkeypatch, app):
    monkeypatch.setattr(stt_module, "RETRY_SECONDS", 4.0, raising=False)

    def slow():
        time.sleep(1.2)  # a dictation gets 0.8 s
        return httpx.Response(200, json={"text": "the right name"})

    made = with_hebrew(monkeypatch, app, "wrong name", slow)
    made.recorder.samples = TONE[:8000]
    hold(made)
    failed_once_more(made)
    made._retry()
    wait(lambda: made.deliverer.done or made._failed, 6)
    settled(made)
    assert [text for text, _target in made.deliverer.done] == ["The right name."] and not made._failed


def test_retry_does_not_wait_for_ever_either(monkeypatch, app):
    monkeypatch.setattr(stt_module, "RETRY_SECONDS", 1.0, raising=False)
    hebrew = BusyHebrew()
    made = with_hebrew(monkeypatch, app, "wrong name", lambda: hebrew.free.wait(10) and httpx.Response(500, text="no"))
    made.recorder.samples = TONE[:8000]
    hold(made)
    failed_once_more(made)
    started = time.monotonic()
    made._retry()
    failed_once_more(made)
    assert 1.2 < time.monotonic() - started < 3  # 1 s, and 0.5 s of sound
    hebrew.free.set()


def test_a_broken_hebrew_model_never_ends_in_silence(monkeypatch, app):
    made = with_hebrew(monkeypatch, app, "Thanks.", lambda: httpx.Response(500, text="no memory"))
    made.recorder.samples = KNOCK
    hold(made)
    wait(lambda: made._failed or made.deliverer.done, 5)
    assert not made.deliverer.done and len(made._failed) == 1


def test_a_broken_hebrew_model_still_leaves_the_stock_words(monkeypatch, app):
    made = with_hebrew(monkeypatch, app, "some words", lambda: httpx.Response(500, text="no memory"))
    hold(made)
    wait(lambda: made.deliverer.done, 5)
    assert made.deliverer.done[0][0] == "Some words."


def test_the_speech_engine_is_watched_until_quitting(app):
    settled(app)
    deadline = time.monotonic() + 3
    while not app.stt.watched and time.monotonic() < deadline:
        time.sleep(0.01)
    assert app.stt.watched and not app.stt.stopped
    app._quit()
    assert app.stt.stopped


def test_quitting_pastes_what_was_already_said(app):
    settled(app)
    app.stt.gate.clear()
    app._on_start()
    app._pressed_at -= 2
    threading.Timer(0.1, app.stt.gate.set).start()
    app._quit()
    assert app.deliverer.done[0][0] == "Hello there."


def test_a_meeting_that_breaks_stops_recording(app, monkeypatch, tmp_path):
    from local_wisper.meeting import MeetingRecorder

    ended = []
    recorder = MeetingRecorder(dataclasses.replace(Config(), meeting_folder=str(tmp_path), meeting_speakers=False),
                               app.stt, app.brain, lambda path, message: ended.append((path, message)))
    capture = threading.Thread(target=recorder._stop.wait, daemon=True)
    capture.start()
    recorder._threads.append(capture)
    monkeypatch.setattr(recorder, "_write_up", lambda: 1 / 0)
    recorder._transcribe_and_finish()
    assert ended == [(None, "Something went wrong with the meeting")]
    assert not capture.is_alive()


def test_a_meeting_ends_even_if_saving_what_was_said_breaks(app, monkeypatch, tmp_path):
    from local_wisper.meeting import MeetingRecorder

    ended = []
    recorder = MeetingRecorder(dataclasses.replace(Config(), meeting_folder=str(tmp_path), meeting_speakers=False),
                               app.stt, app.brain, lambda path, message: ended.append((path, message)))
    monkeypatch.setattr(recorder, "_write_up", lambda: 1 / 0)
    monkeypatch.setattr(recorder, "_rescue", lambda: 1 / 0)
    recorder._transcribe_and_finish()
    assert ended == [(None, "The meeting could not be saved")] and recorder._stop.is_set()


def test_a_slow_notification_does_not_hold_up_the_next_recording(app):
    settled(app)
    app.cfg = dataclasses.replace(app.cfg, overlay="off")
    shown, release = threading.Event(), threading.Event()
    app.tray.notify = lambda *a: shown.set() or release.wait(5)
    app.stt.fail = 1
    hold(app)
    assert shown.wait(3)
    started = time.monotonic()
    app._on_start()
    took = time.monotonic() - started
    release.set()
    assert took < 0.5 and app._recording_id


def test_a_paste_that_fails_while_closing_keeps_the_recording(app):
    app.deliverer.slow, app.deliverer.outcome = True, Outcome("copied", "failed")
    hold(app)
    assert app.deliverer.started.wait(3)
    app._stop_working()
    assert len(app_module.unfinished.load()) == 1


def test_a_request_tried_again_uses_the_window_in_front(app, monkeypatch):
    selected = []
    monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: selected.append(a.name) or "")
    app.stt.fail = 1
    hold(app, ask=True)
    wait(lambda: app._failed)
    settled(app)
    monkeypatch.setattr(app_module.context, "foreground_app", lambda: SimpleNamespace(name="Slack"))
    app._on_action("retry")
    wait(lambda: app.deliverer.done)
    assert selected == ["Notepad", "Slack"] and app.deliverer.done[0][1].name == "Slack"
    assert "forget_retry" in app.overlay.names()


def test_one_bad_piece_does_not_end_a_meeting(app, monkeypatch, tmp_path):
    from local_wisper.meeting import MeetingRecorder

    ended = []
    recorder = MeetingRecorder(dataclasses.replace(Config(), meeting_folder=str(tmp_path), meeting_speakers=False,
                                                   claude_enabled=False),
                               app.stt, app.brain, lambda path, message: ended.append((path, message)))
    answers = iter([ValueError("odd reply"), "we start on Monday"])

    def transcribe(samples):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    app.stt.transcribe_meeting = transcribe
    for _ in range(2):
        recorder._chunks.put((time.time(), "Me", TONE))
    recorder._transcribe_and_finish()
    assert len(ended) == 1 and "we start on Monday" in ended[0][0].read_text(encoding="utf-8")


@pytest.mark.parametrize("problem", ["failed", "half", "raises"])
def test_a_recording_whose_text_did_not_arrive_is_kept(app, monkeypatch, problem):
    app_module.unfinished.save(TONE, False, 1000.0)
    app._load_unfinished()
    if problem == "raises":
        monkeypatch.setattr(app.deliverer, "deliver", lambda *a: 1 / 0)
    else:
        app.deliverer.outcome = Outcome("copied", problem)
    app._retry(everything=True)
    settled(app)
    assert len(app._failed) == 1 and len(app_module.unfinished.load()) == 1 and app.last_text == "Hello there."
    shown = [c for c in app.overlay.calls if c[0] == "error"][-1]
    assert shown[2]["retry"] == (problem == "failed")  # the others may have arrived in part
    if problem != "failed":
        app._on_action("retry")  # a click that comes late
        settled(app)
        assert len(app._failed) == 1 and len(app.deliverer.done) == (problem == "half")


def test_a_request_still_waiting_at_quit_does_nothing_more(app, monkeypatch):
    settled(app)
    read = []
    monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: read.append(a) or "")
    app.stt.gate.clear()
    hold(app)
    hold(app, ask=True)
    app._stop_working()
    app.stt.gate.set()
    settled(app)
    assert read == [] and app.brain.asked == [] and app.deliverer.done == []
    assert [job.ask for job in restarted(app)._failed] == [False, True]


def test_long_notes_do_not_push_a_question_over_the_limit():
    from local_wisper.meeting import meeting_context

    meeting = {"notes": "n" * 20_000, "entries": [{"clock": "10:00", "who": "Me", "text": "we start on Monday"}]}
    text = meeting_context(meeting, 10_000)
    assert len(text) < 10_000 and "notes was left out" in text and "we start on Monday" in text
    assert "n" * 20_000 in meeting_context(meeting)


@pytest.mark.parametrize("broken", ["nothing", "folder", "everything"])
def test_a_meeting_that_cannot_be_written_up_says_where_the_transcript_is(app, monkeypatch, tmp_path, broken):
    from local_wisper import meeting as module

    ended = []
    recorder = module.MeetingRecorder(
        dataclasses.replace(Config(), meeting_folder=str(tmp_path / "notes"), meeting_speakers=False),
        app.stt, app.brain, lambda path, message: ended.append((path, message)))
    recorder.entries.append((1000.0, "Me", "we start on Monday"))
    recorder.path.write_text("", encoding="utf-8")  # it exists, but what was said is not in it
    monkeypatch.setattr(module, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(recorder, "_write_up", lambda: 1 / 0)
    whole = module._write_whole

    def write(path, text):
        if broken == "everything" or broken == "folder" and path == recorder.path:
            raise OSError("disk full")
        whole(path, text)

    monkeypatch.setattr(module, "_write_whole", write)
    recorder._transcribe_and_finish()
    [(path, message)] = ended
    if broken == "nothing":
        assert "we start on Monday" in path.read_text(encoding="utf-8") and "transcript is saved" in message
    elif broken == "folder":
        kept = tmp_path / "data" / recorder.path.name
        assert path is None and str(kept) in message and "we start on Monday" in kept.read_text(encoding="utf-8")
    else:
        assert path is None and "could not be saved" in message
