"""The whole path from key press to paste, with the microphone, models, pill and windows faked."""

import dataclasses
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from local_wisper import app as app_module
from local_wisper.config import Config
from local_wisper.deliver import Outcome
from local_wisper.stt import SpeechError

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

    def ensure_server(self): ...
    def warm_up(self): ...

    def transcribe(self, samples):
        return self.text

    def transcribe_final(self, samples):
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
        self.done, self.outcome = [], Outcome("pasted")

    def flush(self): ...

    def deliver(self, text, target, hotkey_held):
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
    assert app.deliverer.done[0][0] == "Hello there." and app._failed is None


def test_an_unexpected_failure_keeps_the_recording_too(app, monkeypatch):
    monkeypatch.setattr(app.stt, "transcribe_final", lambda samples: 1 / 0)
    hold(app)
    wait(lambda: app.overlay.state == "error")
    assert app._failed is not None and app._busy == 0


def test_silence_says_so_only_after_a_real_hold(app):
    app.recorder.samples = SILENCE
    settled(app)
    hold(app, 0.5)
    settled(app)
    assert "notice" not in app.overlay.names() and app.overlay.state == "idle"
    hold(app, 2.0)
    settled(app)
    assert app.overlay.state == "notice" and "nothing" in app.played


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


def test_quitting_pastes_what_was_already_said(app):
    settled(app)
    app.stt.gate.clear()
    app._on_start()
    app._pressed_at -= 2
    threading.Timer(0.1, app.stt.gate.set).start()
    app._quit()
    assert app.deliverer.done[0][0] == "Hello there."


def test_the_meeting_always_ends(app, monkeypatch, tmp_path):
    from local_wisper.meeting import MeetingRecorder

    ended = []
    recorder = MeetingRecorder(dataclasses.replace(Config(), meeting_folder=str(tmp_path), meeting_speakers=False),
                               app.stt, app.brain, lambda path, message: ended.append((path, message)))
    monkeypatch.setattr(recorder, "_write_up", lambda: 1 / 0)
    recorder._transcribe_and_finish()
    assert ended == [(None, "Something went wrong with the meeting")]
