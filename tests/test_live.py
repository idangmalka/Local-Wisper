import threading
import time

import numpy as np
import pytest

from local_wisper import live, stt
from local_wisper.audio import SAMPLE_RATE, to_wav
from local_wisper.config import Config
from local_wisper.live import LiveTranscript, cut_point, speech_end
from local_wisper.stt import SpeechError, Transcriber, drop_phantom


def tone(seconds, level=8000):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (np.sin(t * 2 * np.pi * 300) * level).astype(np.int16)


def quiet(seconds):
    return np.random.default_rng(1).integers(-40, 40, int(seconds * SAMPLE_RATE)).astype(np.int16)


class FakeStt:
    """"Transcribes" to the length in tenths of a second, so lost or doubled audio shows."""

    def __init__(self, fail=False, seconds=0.0):
        self.calls, self.finals, self.fail, self.seconds = [], 0, fail, seconds

    def transcribe(self, samples, **_):
        if self.fail:
            raise SpeechError("no")
        time.sleep(self.seconds)
        self.calls.append(samples.copy())
        return f"<{samples.size}>"

    def transcribe_final(self, samples, deadline=None, hebrew_late=False):
        self.finals += 1
        self.calls.append(samples.copy())
        return f"<{samples.size}>"


def run_until(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def test_speech_end_keeps_a_quiet_last_word():
    samples = np.concatenate([tone(1), quiet(0.2), tone(0.2, level=600), quiet(0.5)])
    assert abs(speech_end(samples) / SAMPLE_RATE - 1.4) < 0.05
    assert speech_end(quiet(1)) == 0


def test_cut_point_is_inside_a_pause_and_late():
    samples = np.concatenate([tone(5), quiet(0.6), tone(9), quiet(0.6), tone(7)])
    assert 14.6 < cut_point(samples) / SAMPLE_RATE < 15.2
    assert cut_point(tone(25)) == 0


def test_the_last_preview_is_reused_when_nothing_followed():
    recording = [np.concatenate([tone(2), quiet(0.4)])]
    fake, shown = FakeStt(), []
    lt = LiveTranscript(fake, lambda: recording[0], shown.append)
    lt.start()
    run_until(lambda: shown)
    text = lt.finish(np.concatenate([recording[0], quiet(0.3)]))
    assert lt.reused and fake.finals == 0
    assert text == f"<{recording[0].size}>" == shown[0]


def test_words_after_the_last_preview_are_transcribed():
    recording = [np.concatenate([tone(2), quiet(0.4)])]
    fake = FakeStt()
    lt = LiveTranscript(fake, lambda: recording[0])
    lt.start()
    run_until(lambda: fake.calls)
    final = np.concatenate([recording[0], tone(0.2, level=500)])
    assert lt.finish(final) == f"<{final.size}>"
    assert fake.finals == 1


def test_a_quiet_word_after_loud_ones_is_not_lost():
    recording = [np.concatenate([tone(2, level=20000), quiet(0.4)])]
    fake = FakeStt()
    lt = LiveTranscript(fake, lambda: recording[0])
    lt.start()
    run_until(lambda: fake.calls)
    final = np.concatenate([recording[0], tone(0.3, level=650)])
    assert lt.finish(final) == f"<{final.size}>"


def room(seconds, level):
    return np.random.default_rng(3).integers(-level, level, int(seconds * SAMPLE_RATE)).astype(np.int16)


@pytest.mark.parametrize("noise, word", [(100, 750), (280, 750), (400, 750), (400, 650), (600, 800)])
def test_a_quiet_word_in_a_noisy_room_is_not_lost(noise, word):
    recording = [np.concatenate([tone(2, level=20000), room(0.4, noise)])]
    fake = FakeStt()
    lt = LiveTranscript(fake, lambda: recording[0])
    lt.start()
    run_until(lambda: fake.calls)
    final = np.concatenate([recording[0], tone(0.3, level=word), room(0.2, noise)])
    assert lt.finish(final) == f"<{final.size}>"


@pytest.mark.parametrize("noise", [280, 400])
def test_quiet_speech_is_not_a_place_to_cut(noise):
    samples = np.concatenate([tone(19, level=20000), room(0.3, noise), tone(0.6, level=650), room(0.1, noise),
                              tone(2, level=20000)])
    assert cut_point(samples) == 0


@pytest.mark.parametrize("seconds", [2, 24])
def test_an_empty_live_result_is_not_final(seconds):
    samples = np.concatenate([tone(seconds - 2), quiet(0.6), tone(1), quiet(0.4)])
    fake = FakeStt()
    fake.transcribe = lambda part, **_: fake.calls.append(part) or ""
    lt = LiveTranscript(fake, lambda: samples)
    lt.start()
    run_until(lambda: fake.calls)
    assert lt.finish(samples) == f"<{samples.size}>" and fake.finals == 1


def test_a_long_recording_is_split_without_losing_or_repeating_audio():
    full = np.concatenate([tone(17), quiet(0.6), tone(6), quiet(0.6), tone(14), quiet(0.6), tone(4), quiet(0.2)])
    position = [21 * SAMPLE_RATE]
    fake = FakeStt()
    lt = LiveTranscript(fake, lambda: full[:position[0]])
    lt.start()
    run_until(lambda: len(lt._parts) == 1)
    position[0] = full.size
    run_until(lambda: len(lt._parts) == 2)
    text = lt.finish(full)
    sizes = [int(n) for n in text.replace("<", "").replace(">", "").split()]
    assert len(sizes) == 3 and sum(sizes) == full.size


def test_a_silent_end_is_not_sent():
    fake = FakeStt()
    lt = LiveTranscript(fake, lambda: np.zeros(0, np.int16))
    lt.start()
    assert lt.finish(quiet(1)) == ""
    assert not fake.calls


def test_live_goes_on_when_the_speech_engine_comes_back(monkeypatch):
    monkeypatch.setattr(live, "_PREVIEW_GAP", 0.05)
    recording, shown = np.concatenate([tone(2), quiet(0.4)]), []
    fake = FakeStt(fail=True)
    monkeypatch.setattr(fake, "transcribe", failing_first(fake, 2))
    lt = LiveTranscript(fake, lambda: recording, shown.append)
    lt.start()
    run_until(lambda: shown)
    assert lt.finish(recording) == f"<{recording.size}>" and lt.reused


def failing_first(fake, times):
    tries = []

    def transcribe(samples, **_):
        tries.append(1)
        fake.fail = len(tries) <= times
        return FakeStt.transcribe(fake, samples)
    return transcribe


def test_live_gives_up_on_a_speech_engine_that_stays_down(monkeypatch):
    monkeypatch.setattr(live, "_PREVIEW_GAP", 0.02)
    fake, tries = FakeStt(), []

    def transcribe(samples, **_):
        tries.append(1)
        raise SpeechError("no")

    monkeypatch.setattr(fake, "transcribe", transcribe)
    lt = LiveTranscript(fake, lambda: tone(2))
    lt.start()
    lt._thread.join(3)
    assert not lt._thread.is_alive() and len(tries) == live._MOST_FAILURES


def test_the_end_still_works_when_live_requests_fail():
    fake = FakeStt(fail=True)
    samples = tone(2)
    lt = LiveTranscript(fake, lambda: samples)
    lt.start()
    time.sleep(0.2)
    assert lt.finish(samples) == f"<{samples.size}>"


# --- stt ---


@pytest.mark.parametrize("text", [".", "...", "", "♪"])
def test_text_without_words_is_nothing(text):
    assert drop_phantom(text, tone(1)) == ""


def test_thank_you_is_dropped_only_without_speech():
    clicks = quiet(2)
    clicks[8000:8300] = 9000
    assert drop_phantom("Thank you.", clicks) == ""
    assert drop_phantom("Thank you.", np.concatenate([quiet(0.3), tone(0.5), quiet(0.3)])) == "Thank you."
    assert drop_phantom("Call Dana.", clicks) == "Call Dana."
    short_word = np.concatenate([quiet(0.2), tone(0.24), quiet(0.2)])
    assert drop_phantom("Thanks.", short_word) == "Thanks."
    for seconds in (1, 1.02, 3):
        assert drop_phantom("Thanks.", tone(seconds)) == "Thanks."
    after_a_bang = np.concatenate([tone(0.02, level=32000), quiet(0.3), tone(0.24, level=3000), quiet(0.2)])
    assert drop_phantom("OK", after_a_bang) == "OK"


class FakeHttp:
    def __init__(self, monkeypatch, cfg=None, body=None):
        self.sent, self.body, self.errors = [], body or {"text": " Hello\n there"}, 0
        self.stt = Transcriber(cfg or Config(language="en"))
        monkeypatch.setattr(self.stt, "_prompt", lambda: "")
        monkeypatch.setattr(self.stt._http, "post", self.post)

    def post(self, _path, data, files, timeout):
        import httpx
        self.sent.append(data)
        if self.errors:
            self.errors -= 1
            return httpx.Response(500, text='{"error":"CURL error"}')
        return httpx.Response(200, json=self.body)


def test_fixed_english_is_one_plain_request(monkeypatch):
    http = FakeHttp(monkeypatch)
    assert http.stt.transcribe_wav(to_wav(tone(1))) == "Hello there"
    assert http.sent == [{"model": "Whisper-Large-v3-Turbo", "response_format": "json", "language": "en"}]


def test_hebrew_still_gets_its_second_pass_with_auto(monkeypatch):
    http = FakeHttp(monkeypatch, Config(language="auto"), {"text": "x", "language": "hebrew"})
    http.stt.transcribe_wav(to_wav(tone(1)))
    assert [d["model"] for d in http.sent] == ["Whisper-Large-v3-Turbo", "Whisper-Large-v3-Turbo-ivrit"]


@pytest.mark.parametrize("cfg, models", [
    (Config(language="en"), ["Whisper-Large-v3-Turbo"]),
    (Config(language="auto"), ["Whisper-Large-v3-Turbo", "Whisper-Large-v3-Turbo-ivrit"]),
    (Config(language="en", meeting_language="he"), ["Whisper-Large-v3-Turbo", "Whisper-Large-v3-Turbo-ivrit"]),
])
def test_warm_up_loads_the_hebrew_model_only_when_it_can_be_used(monkeypatch, cfg, models):
    http = FakeHttp(monkeypatch, cfg)
    http.stt.warm_up()
    assert [d["model"] for d in http.sent] == models


def test_a_failed_final_request_is_tried_again(monkeypatch):
    http = FakeHttp(monkeypatch)
    monkeypatch.setattr(http.stt, "ensure_server", lambda wait=0: None)
    monkeypatch.setattr(stt.time, "sleep", lambda s: None)
    http.errors = 1
    assert http.stt.transcribe_final(tone(1)) == "Hello there"
    http.errors = 2
    with pytest.raises(SpeechError) as caught:
        http.stt.transcribe_final(tone(1))
    assert "CURL" not in str(caught.value) and "CURL" in caught.value.detail


@pytest.mark.parametrize("size", [0, 1, 320, 500, 640, 960, 1280])
def test_a_very_short_recording(size):
    samples = tone(1)[:size]
    assert speech_end(samples) <= size and cut_point(samples) == 0
    fake = FakeStt()
    assert LiveTranscript(fake, lambda: samples).finish(samples) == (f"<{size}>" if size >= 320 else "")


def test_the_next_recording_never_ends_up_in_a_cancelled_one():
    fake = FakeStt()

    def snapshot():  # cancelled while the live thread was about to look
        lt.cancel()
        return np.concatenate([tone(2), quiet(0.4)])

    lt = LiveTranscript(fake, snapshot)
    lt.start()
    lt._thread.join(3)
    assert not fake.calls and lt._latest == (0, 0, "")


def test_a_microphone_that_mutes_silence_does_not_lose_a_short_word():
    samples = np.concatenate([tone(0.3, level=1000), quiet(0.2) * 0]).astype(np.int16)
    assert drop_phantom("Thanks.", samples) == "Thanks."


def test_a_preview_that_never_ends_does_not_hold_the_release_for_ever(monkeypatch):
    monkeypatch.setattr(stt, "DICTATION_SECONDS", 0.2)
    answer, samples, fake = threading.Event(), tone(1), FakeStt()
    fake.transcribe = lambda part, **_: fake.calls.append(part) or answer.wait(10) and ""
    lt = LiveTranscript(fake, lambda: samples)
    lt.start()
    run_until(lambda: fake.calls)
    started = time.monotonic()
    with pytest.raises(SpeechError):
        lt.finish(samples)
    assert time.monotonic() - started < 2
    answer.set()
    assert lt.finish(samples) == f"<{samples.size}>"  # Retry
    lt._thread.join(3)
    assert not lt._thread.is_alive()
