"""Recorder against a fake microphone and a fake clock: no device is touched."""

import io
import threading
import time
import wave

import numpy as np
import pytest
import sounddevice as sd

from local_wisper import audio
from local_wisper.audio import SAMPLE_RATE, Recorder, is_silent, to_wav

BLOCK = 0.02


class FakeStream:
    def __init__(self, on_block):
        self.on_block = on_block
        self.closed = False

    def abort(self):
        pass

    def close(self):
        self.closed = True


class FakeMicrophones:
    def __init__(self):
        self.time = 100.0
        self.calls = []
        self.streams = []
        self.failures = 0  # how many of the next opens fail
        self.connected = self.known = "Laptop microphone"
        self.gate = threading.Event()  # cleared: open() hangs, as Bluetooth does
        self.gate.set()
        self.opening = threading.Event()

    def now(self):
        return self.time

    def prepare(self):
        self.calls.append("prepare")

    def changed(self):
        return self.connected != self.known

    def refresh(self):
        assert all(s.closed for s in self.streams), "refreshed with a stream open"
        self.calls.append("refresh")
        self.known = self.connected

    def open(self, device, on_block):
        self.opening.set()
        self.gate.wait(5)
        self.calls.append("open")
        if self.failures:
            self.failures -= 1
            raise OSError("PaErrorCode -9999")
        self.streams.append(FakeStream(on_block))
        return self.streams[-1], device or self.known


class Rig:
    """A Recorder whose time and sound the test controls."""

    def __init__(self, **options):
        self.mics = FakeMicrophones()
        self.rec = Recorder(microphones=self.mics, **options)
        self.settle()

    def settle(self):
        """Wait until the audio thread has handled everything it was sent."""
        self.rec._inbox.put(None)
        self.rec._inbox.join()

    def wait(self, seconds):
        """Time passes without any sound arriving."""
        self.mics.time += seconds
        self.settle()

    def speak(self, value, seconds=BLOCK, age=0.0, stream=-1):
        """Sound of one constant sample value, block by block."""
        for _ in range(round(seconds / BLOCK)):
            self.mics.time += BLOCK
            self.mics.streams[stream].on_block(np.full(320, value, dtype=np.int16), age)
            self.settle()

    def start(self, **callbacks):
        self.rec.start(**callbacks)
        self.settle()

    def stop(self):
        """Release; the returned list receives the samples when they are handed over."""
        done = []
        self.rec.stop(done.append)
        self.settle()
        return done


@pytest.fixture
def rig():
    rigs = []

    def make(**options):
        rigs.append(Rig(**options))
        return rigs[-1]

    yield make
    for each in rigs:
        each.mics.gate.set()
        each.rec.close()
        assert not each.rec._thread.is_alive()
        assert all(s.closed for s in each.mics.streams)


def seconds_of(samples, value):
    return round(np.count_nonzero(samples == value) / SAMPLE_RATE, 3)


def test_recording_includes_the_tail_after_the_release(rig):
    r = rig()
    r.start()
    r.speak(1000, 1.0)
    done = r.stop()
    assert not done
    r.speak(2000, 0.14)
    assert not done
    r.speak(2000, 0.1)
    assert len(done) == 1
    assert done[0].dtype == np.int16 and done[0].ndim == 1
    assert seconds_of(done[0], 1000) == 1.0
    assert seconds_of(done[0], 2000) == pytest.approx(0.15, abs=0.011)
    assert r.mics.streams[0].closed


def test_tail_counts_when_sound_was_spoken_not_when_it_arrived(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.4, age=0.1)
    done = r.stop()
    r.speak(1000, 0.1, age=0.1)  # spoken before the release, still on its way
    r.speak(2000, 0.14, age=0.1)
    assert not done
    r.speak(2000, 0.02, age=0.1)
    assert seconds_of(done[0], 1000) == 0.5
    assert seconds_of(done[0], 2000) == pytest.approx(0.15, abs=0.011)


def test_tail_is_capped_when_no_more_sound_comes(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.5)
    done = r.stop()
    r.wait(0.39)
    assert not done
    r.wait(0.02)
    assert seconds_of(done[0], 1000) == 0.5


def test_cap_fires_by_itself(rig):
    """With the real clock and no sound at all, nothing but the thread's own timer can end the tail."""
    r = rig()
    r.mics.now = time.monotonic
    r.start()
    done = threading.Event()
    began = time.monotonic()
    r.rec.stop(lambda samples: done.set())
    assert done.wait(2)
    assert 0.35 < time.monotonic() - began < 1.0


def test_new_recording_during_the_tail_of_the_last(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.4)
    first = r.stop()
    r.speak(1001, 0.06)
    r.start()
    r.speak(2000, 0.3)
    assert seconds_of(first[0], 1000) == 0.4
    assert seconds_of(first[0], 1001) == 0.06
    assert seconds_of(first[0], 2000) == pytest.approx(0.09, abs=0.011)  # the rest of its 150 ms
    second = r.stop()
    r.speak(2001, 0.2)
    assert set(second[0]) == {2000, 2001}
    assert seconds_of(second[0], 2000) == 0.3
    assert len(r.mics.streams) == 1


def test_late_sound_from_before_the_press_is_not_in_the_new_recording(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.4, age=0.1)
    first = r.stop()
    r.start()
    r.speak(1000, 0.1, age=0.1)
    r.speak(2000, 0.3, age=0.1)
    assert seconds_of(first[0], 1000) == 0.5
    assert set(r.rec.snapshot()) == {2000}


def test_nothing_leaks_into_the_next_recording(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.4)
    r.stop()
    r.speak(1000, 0.2)
    old = r.mics.streams[0]
    r.wait(1)
    r.start()
    old.on_block(np.full(320, 1000, dtype=np.int16), 0.0)  # a straggler of the closed stream
    r.speak(2000, 0.2)
    assert set(r.rec.snapshot()) == {2000}


def test_keep_open_adds_300_ms_from_before_the_press(rig):
    r = rig(keep_open=True)
    r.speak(1, 1.0)
    r.speak(1000, 0.3)
    r.start()
    assert seconds_of(r.rec.snapshot(), 1000) == 0.3
    assert r.rec.snapshot().size <= 0.33 * SAMPLE_RATE
    r.speak(2000, 0.1)
    done = r.stop()
    r.speak(2000, 0.2)
    assert seconds_of(done[0], 1000) == 0.3
    assert not r.mics.streams[0].closed
    assert r.mics.calls.count("open") == 1


def test_keep_open_preroll_does_not_repeat_the_previous_recording(rig):
    r = rig(keep_open=True)
    r.start()
    r.speak(1000, 0.3)
    r.stop()
    r.speak(1000, 0.14)
    r.speak(1001, 0.1)
    r.start()
    assert 1000 not in r.rec.snapshot()
    assert 1001 in r.rec.snapshot()


def test_on_live_waits_for_real_sound_and_fires_once(rig):
    r, live = rig(), []
    r.start(on_live=lambda: live.append(r.mics.time))
    r.speak(0, 0.5)
    assert not live
    r.speak(5, 0.1)
    assert len(live) == 1


def test_on_live_fires_after_a_while_of_only_zeros(rig):
    r, live = rig(), []
    r.start(on_live=lambda: live.append(1))
    r.speak(0, 1.4)
    assert not live
    r.speak(0, 0.2)
    assert live == [1]
    assert not r.rec.heard


def test_level_and_heard(rig):
    r = rig()
    r.start()
    r.speak(-16384)
    assert r.rec.level == 0.5 and r.rec.heard
    r.speak(100)
    assert 0 < r.rec.level < 0.01 and r.rec.heard
    r.stop()
    assert r.rec.level == 0 and r.rec.heard
    r.speak(9000, 0.2)
    assert r.rec.level == 0
    r.start()
    assert not r.rec.heard
    r.speak(399)
    assert not r.rec.heard


def test_methods_return_at_once_while_the_microphone_opens(rig):
    r = rig()
    r.mics.gate.clear()
    done, began = [], time.perf_counter()
    r.rec.start()
    r.rec.stop(done.append)
    r.rec.start()
    r.rec.cancel()
    r.rec.start()
    r.rec.snapshot()
    assert time.perf_counter() - began < 0.05
    r.mics.time += 0.5
    r.mics.gate.set()
    r.settle()
    r.speak(1000, 0.2)
    assert [d.size for d in done] == [0]
    assert seconds_of(r.rec.snapshot(), 1000) == 0.2
    assert r.rec.open_seconds == pytest.approx(0.52)


def test_cancel_drops_only_the_current_recording(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.2)
    first = r.stop()
    r.start()
    r.rec.cancel()
    assert r.rec.snapshot().size == 0
    r.speak(1000, 0.2)
    assert len(first) == 1
    assert r.mics.streams[0].closed
    r.start()
    r.speak(3000)
    r.rec.cancel()
    r.settle()
    assert r.mics.streams[1].closed


def test_failed_open_is_retried_with_a_fresh_device_list(rig):
    r, errors = rig(), []
    r.mics.failures = 1
    r.start(on_error=errors.append)
    assert r.mics.calls[-3:] == ["open", "refresh", "open"]
    r.speak(1000, 0.1)
    assert not errors and r.rec.snapshot().size


def test_failed_open_reports_once_and_leaves_a_clean_state(rig):
    r, errors = rig(), []
    r.mics.failures = 2
    r.start(on_error=errors.append)
    assert len(errors) == 1 and "PaError" not in errors[0]
    assert [d.size for d in r.stop()] == [0]
    r.start(on_error=errors.append)
    r.speak(1000, 0.1)
    assert len(errors) == 1
    assert seconds_of(r.rec.snapshot(), 1000) == 0.1


def test_microphone_that_dies_keeps_what_was_said(rig):
    r, errors = rig(), []
    r.start(on_error=errors.append)
    r.speak(1000, 0.6)
    r.wait(0.9)
    assert not errors
    r.wait(0.2)
    assert len(errors) == 1
    assert r.rec.level == 0 and r.mics.streams[0].closed
    assert seconds_of(r.rec.snapshot(), 1000) == 0.6
    assert seconds_of(r.stop()[0], 1000) == 0.6
    r.start()
    r.speak(2000, 0.1)
    assert set(r.rec.snapshot()) == {2000}


def test_a_slow_callback_is_not_mistaken_for_a_dead_microphone(rig):
    """While on_live hangs, blocks pile up in the queue; they must all count once it returns."""
    r, errors = rig(), []

    def slow():
        for _ in range(100):
            r.mics.time += BLOCK
            r.mics.streams[0].on_block(np.full(320, 1000, dtype=np.int16), 0.0)

    r.start(on_live=slow, on_error=errors.append)
    r.speak(1000)
    r.settle()
    assert not errors
    assert seconds_of(r.rec.snapshot(), 1000) == 2.02


def test_slow_first_block_gets_more_patience(rig):
    r, errors = rig(), []
    r.start(on_error=errors.append)
    r.wait(2.5)
    assert not errors
    r.wait(0.6)
    assert len(errors) == 1


def test_new_default_microphone_is_noticed_between_and_before_recordings(rig):
    r = rig()
    r.start()
    r.speak(1000)
    assert r.rec.mic_name == "Laptop microphone"
    r.mics.connected = "Headset"
    r.stop()
    r.speak(1000, 0.2)
    assert r.mics.known == "Headset"  # caught up right after the recording
    r.mics.connected = "Desk microphone"
    r.start()
    assert r.rec.mic_name == "Desk microphone"
    assert r.mics.calls.count("refresh") == 2


def test_keep_open_moves_to_a_new_default_after_the_recording(rig):
    r = rig(keep_open=True)
    r.start()
    r.speak(1000, 0.1)
    r.mics.connected = "Headset"
    done = r.stop()
    r.speak(1000, 0.2)
    assert done and r.rec.mic_name == "Headset"
    assert [s.closed for s in r.mics.streams] == [True, False]


def test_callbacks_that_raise_do_not_kill_the_audio_thread(rig):
    r = rig()

    def broken(*_):
        raise RuntimeError("bug in the app")

    r.mics.failures = 2
    r.start(on_error=broken)
    r.start(on_live=broken)
    r.speak(1000, 0.1)
    r.rec.stop(broken)
    r.speak(1000, 0.2)
    r.start()
    r.speak(2000, 0.1)
    done = r.stop()
    r.speak(2000, 0.2)
    assert set(done[0]) == {2000}


def test_a_callback_may_call_the_recorder(rig):
    r, done = rig(), []
    r.mics.failures = 2
    r.start(on_error=lambda message: r.rec.stop(done.append))
    assert [d.size for d in done] == [0]


def test_stop_without_a_recording_still_answers(rig):
    assert [d.size for d in rig().stop()] == [0]


def test_close_hands_over_a_pending_recording(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.2)
    done = r.stop()
    r.rec.close()
    assert seconds_of(done[0], 1000) == 0.2


def test_idle_recorder_sleeps_until_woken(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.1)
    r.stop()
    r.speak(1000, 0.2)
    assert r.rec._patience() is None


def test_a_microphone_that_opens_slowly_still_gets_time_for_its_first_block(rig):
    r, errors = rig(), []
    r.mics.gate.clear()
    r.rec.start(on_error=errors.append)
    assert r.mics.opening.wait(2)
    r.mics.time += 4
    r.mics.gate.set()
    r.settle()
    r.wait(0.5)
    assert not errors
    r.speak(1000, 0.1)
    assert seconds_of(r.rec.snapshot(), 1000) == 0.1


def test_jumpy_block_times_do_not_cut_holes_in_a_recording(rig):
    """The capture time a driver reports can jump back; sound after the first wanted block is still wanted."""
    r = rig(keep_open=True)
    r.speak(1, 0.5)
    r.rec.cancel()
    r.start()
    r.speak(1000, age=0.0)
    r.speak(2000, age=0.35)
    r.speak(3000, age=0.0)
    assert {1000, 2000, 3000} <= set(r.rec.snapshot())


def test_idle_microphone_that_never_delivers_is_not_reopened_forever(rig):
    r = rig(keep_open=True)
    r.speak(1, 0.1)
    for _ in range(10):  # it dies, is reopened once, and stays quiet
        r.wait(3.1)
    assert r.mics.calls.count("open") == 2
    r.start()  # a press tries again
    r.speak(1000, 0.1)
    assert seconds_of(r.rec.snapshot(), 1000) == 0.1


@pytest.mark.parametrize("keep_open", [False, True])
def test_press_while_checking_for_new_microphones_keeps_the_stream(rig, keep_open):
    r = rig(keep_open=keep_open)
    r.start()
    r.speak(1000, 0.1)
    r.stop()

    def changed():
        r.mics.changed = lambda: False
        r.rec.start()
        return True

    r.mics.changed = changed
    r.speak(1000, 0.2)
    r.speak(2000, 0.1)
    assert not r.mics.streams[0].closed
    assert seconds_of(r.rec.snapshot(), 2000) == 0.1


def test_stray_release_does_not_shorten_the_next_preroll(rig):
    r = rig(keep_open=True)
    r.speak(1000, 0.5)
    r.stop()
    r.start()
    assert seconds_of(r.rec.snapshot(), 1000) == pytest.approx(0.3, abs=0.021)


def test_microphone_name_is_unknown_after_a_failed_open(rig):
    r = rig()
    r.start()
    r.speak(1000)
    r.stop()
    r.speak(1000, 0.2)
    r.mics.failures = 2
    r.start()
    assert r.rec.mic_name == ""


def test_quick_tap_does_not_pick_up_sound_from_before_it(rig):
    r = rig()
    r.start()
    r.speak(1000, 0.4, age=0.1)
    r.stop()
    r.rec.start()
    second = r.stop()
    r.speak(1000, 0.1, age=0.1)
    r.speak(2000, 0.3, age=0.1)
    assert set(second[0]) == {2000}


def test_tail_still_in_the_queue_counts_after_the_cap(rig):
    """A slow callback holds the audio thread past the cap; the last word has arrived and must not be dropped."""
    r, done = rig(), []

    def slow():
        r.rec.stop(done.append)
        for _ in range(25):
            r.mics.time += BLOCK
            r.mics.streams[0].on_block(np.full(320, 2000, dtype=np.int16), 0.0)

    r.start(on_live=slow)
    r.speak(1000)
    r.settle()
    assert seconds_of(done[0], 2000) == pytest.approx(0.15, abs=0.011)


def test_cancelled_recording_reports_no_error(rig):
    r, errors = rig(), []
    r.mics.failures = 2
    r.mics.gate.clear()
    r.rec.start(on_error=errors.append)
    assert r.mics.opening.wait(2)
    r.rec.cancel()
    r.mics.gate.set()
    r.settle()
    assert not errors


def test_keep_open_preroll_does_not_bring_back_a_cancelled_recording(rig):
    r = rig(keep_open=True)
    r.start()
    r.speak(1000, 0.3)
    r.rec.cancel()
    r.speak(2000, 0.1)
    r.start()
    assert set(r.rec.snapshot()) == {2000}


MME_NAME = "Microphone (Jabra Evolve2 65 Fl"  # cut at 31 characters


@pytest.fixture
def devices(monkeypatch):
    """Two microphones as Windows shows them in MME and WASAPI; the laptop's is the default."""
    names = ["Laptop microphone", MME_NAME, "Speakers (Jabra Evolve2 65 Flex)",
             "Laptop microphone", "Microphone (Jabra Evolve2 65 Flex)"]
    infos = [{"name": n, "max_input_channels": 0 if "Speakers" in n else 1} for n in names]
    apis = [{"name": "MME", "devices": [0, 1], "default_input_device": 0},
            {"name": "Windows WASAPI", "devices": [2, 3, 4], "default_input_device": 3}]

    class Default:
        hostapi = 0

    monkeypatch.setattr(sd, "query_hostapis", lambda: apis)
    monkeypatch.setattr(sd, "query_devices", lambda i: infos[i])
    monkeypatch.setattr(sd, "default", Default)
    return apis


def opened(device, monkeypatch, failing=(), error=sd.PortAudioError):
    """Which devices are tried in order, with the WASAPI ones marked, and the name finally used."""
    tried = []

    def fake_open(self, index, settings, on_block):
        tried.append((index, settings is not None))
        if index in failing:
            raise error("no")
        return object()

    monkeypatch.setattr(audio._Microphones, "_open", fake_open)
    return tried, audio._Microphones().open(device, lambda *_: None)[1]


def test_wasapi_is_preferred(devices, monkeypatch):
    assert opened("", monkeypatch) == ([(3, True)], "Laptop microphone")


def test_falls_back_to_the_default_host_api(devices, monkeypatch):
    assert opened("", monkeypatch, failing=[3]) == ([(3, True), (0, False)], "Laptop microphone")


def test_microphone_is_found_by_part_of_its_name(devices, monkeypatch):
    assert opened("65 flex", monkeypatch)[0] == [(4, True)]
    assert opened("65 flex", monkeypatch, failing=[4]) == ([(4, True), (1, False)], MME_NAME)


def test_missing_named_microphone_uses_the_default(devices, monkeypatch):
    assert opened("Studio", monkeypatch)[1] == "Laptop microphone"


def test_no_microphone_at_all_is_an_error(devices, monkeypatch):
    for api in devices:
        api["default_input_device"] = -1
    with pytest.raises(OSError):
        opened("", monkeypatch)


def test_any_kind_of_open_error_falls_back(devices, monkeypatch):
    assert opened("", monkeypatch, failing=[3], error=ValueError)[0] == [(3, True), (0, False)]


def test_refresh_restarts_portaudio_and_remembers_the_devices(monkeypatch):
    calls = []

    def terminate():
        calls.append("terminate")
        sd._initialized -= 1

    monkeypatch.setattr(sd, "_initialized", 2)
    monkeypatch.setattr(sd, "_terminate", terminate)
    monkeypatch.setattr(sd, "_initialize", lambda: calls.append("initialize"))
    connected = ["laptop", "laptop"]
    monkeypatch.setattr(audio._Microphones, "_connected", lambda self: tuple(connected))
    mics = audio._Microphones()
    assert mics.changed()
    mics.refresh()
    assert calls == ["terminate", "terminate", "initialize"]
    assert not mics.changed()
    connected[0] = "headset"  # same devices, another default
    assert mics.changed()


@pytest.mark.parametrize("adc, age", [(9.93, 0.05), (0.0, 0.18), (10.01, 0.18)])
def test_age_of_a_block_falls_back_to_the_latency(monkeypatch, adc, age):
    """Some drivers give no capture time, or one in the future."""
    class Stream:
        latency = 0.18

        def __init__(self, callback, **_):
            self.callback = callback

        def start(self):
            times = type("Times", (), {"currentTime": 10.0, "inputBufferAdcTime": adc})
            self.callback(np.zeros((320, 1), dtype=np.int16), 320, times, None)

    ages = []
    monkeypatch.setattr(sd, "InputStream", Stream)
    audio._Microphones()._open(0, None, lambda samples, age: ages.append(age))
    assert ages == [pytest.approx(age)]


def test_stream_that_cannot_start_is_closed(monkeypatch):
    closed = []

    class Stream:
        def __init__(self, **_):
            pass

        def start(self):
            raise sd.PortAudioError("busy")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(sd, "InputStream", Stream)
    with pytest.raises(sd.PortAudioError):
        audio._Microphones()._open(0, None, lambda *_: None)
    assert closed


def test_to_wav_and_is_silent():
    samples = np.array([0, 399, -399], dtype=np.int16)
    with wave.open(io.BytesIO(to_wav(samples))) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
        assert wav.readframes(3) == samples.tobytes()
    assert is_silent(samples) and is_silent(np.zeros(0, dtype=np.int16))
    assert not is_silent(np.array([-32768], dtype=np.int16))
