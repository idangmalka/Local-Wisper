"""The pretend outside world for tests of the whole app: devices, speech engine, Mac, pill and paste. Everything
else is the app's own code. The fixtures `app` (dictation) and `meetings` in conftest.py put it together."""

import io
import json
import queue
import re
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np

from local_wisper import pieces
from local_wisper.audio import SAMPLE_RATE
from local_wisper.brain import NOTES_SYSTEM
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


class Jobs(queue.Queue):
    """The app's queue of recordings, or of changes to the tray icon. The thread that reads it never ends by itself;
    END ends it after the test."""

    END = object()

    class Ended(Exception):
        pass

    def get(self, *args, **kwargs):
        job = super().get(*args, **kwargs)
        if job is self.END:
            raise self.Ended
        return job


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


# --- meetings ---


def full_disk(monkeypatch, room=0):
    """From now on a new file can be made, but only this many characters can be written in it."""
    real = Path.open

    def open_(self, mode="r", *args, **kwargs):
        file = real(self, mode, *args, **kwargs)
        if mode == "x":
            write = file.write

            def until_full(text):
                write(text[:room])
                raise OSError("disk full")

            file.write = until_full
        return file

    monkeypatch.setattr(Path, "open", open_)

WORD = 0.3  # seconds a pretend word lasts: also the size of the pieces of sound the meeting recorder asks for
STEP = 40  # Hz between two words


class Clock:
    """The time as the meeting sees it. It goes on as sound is played, so nothing has to wait for real."""

    def __init__(self, start=datetime(2026, 3, 2, 10, 0)):
        self._start, self._samples = start.timestamp(), 0
        self._changes = []  # (from which sample, seconds the PC's clock is then put forward, or back if below 0)

    def time(self):
        changed = sum(seconds for since, seconds in self._changes if self._samples >= since)
        return self._start + changed + self._samples / SAMPLE_RATE

    def change(self, seconds, after):
        """Put the PC's clock forward by this, or back if below 0, `after` so many seconds."""
        self._changes.append((self._samples + round(after * SAMPLE_RATE), seconds))

    def monotonic(self):
        return 1000.0 + self._samples / SAMPLE_RATE

    def move(self, seconds):
        self._samples += round(seconds * SAMPLE_RATE)

    def install(self, monkeypatch, module):
        """Let `module` see this clock wherever it uses `time` or `datetime`."""
        clock = self

        class Datetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(clock.time(), tz)

        monkeypatch.setattr(module, "time", SimpleNamespace(time=self.time, monotonic=self.monotonic))
        monkeypatch.setattr(module, "datetime", Datetime)


@dataclass
class Sound:
    side: str  # "microphone" or "speakers"
    words: str = ""
    noise: float = 0.0  # seconds of a noise without words
    at: float | None = None  # seconds after the start of play(); None: after the sound before it
    voice: tuple = ()  # who is speaking, for sound from the speakers
    volume: float = 1.0
    length: float | None = None  # seconds after which it breaks off


def me(words, at=None, volume=1.0, length=None):
    return Sound("microphone", words, at=at, volume=volume, length=length)


VOICE_TONES = (100, 200, 300)  # Hz, below those of the words


def voice(degrees=0):
    """How somebody sounds: the strength of each of the low tones under their words. The closer the degrees, the more
    two voices are alike. 90 degrees apart they have nothing in common, and (0, 0, 1) has that with all of them."""
    angle = np.radians(degrees)
    return float(np.cos(angle)), float(np.sin(angle)), 0.0


def others(words, at=None, voice=voice(), volume=1.0, length=None):  # noqa: B008 - never changed
    return Sound("speakers", words, at=at, voice=voice, volume=volume, length=length)


def noise(seconds, at=None):
    return Sound("microphone", noise=seconds, at=at)


class Room:
    """The sound devices of a PC in a pretend room, in place of the `soundcard` library. Every word is a tone of its
    own, which SpeechEngine turns back into that word.

    Both sides get their sound in step. The app deals with a moment of the speakers before it gets that moment of the
    microphone. `speakers_first = False` turns that round, which can happen on a real PC too. While nothing is played it
    is quiet."""

    PAUSE = 1.5  # seconds between two sounds

    def __init__(self, clock):
        self.clock = clock
        self.headphones = False  # else the microphone hears the speakers too
        self.echo_late = 0.0  # seconds from the speakers' recording to the microphone hearing it; can be below 0
        self.speakers_first = True
        self.unplugged = set()  # sides that can't be recorded: opening or recording one fails, as in the library
        self.fails_to_close = False  # an error once the recording is over
        self.microphones = {"microphone": "Pretend microphone"}  # id -> name, as Windows lists them; the first is its default
        self.blocked = set()  # ids of microphones that are listed but do not open
        self.spoken_into = None  # id of the only microphone that hears anything; None: whichever is recorded
        self.words = []  # position -> word; the position decides the tone
        self.before_last = None  # called once, just before the devices give the last piece of what is played
        self._changed = threading.Condition()
        self._tape = np.zeros((2, 0), dtype=np.float32)  # still to be played: speakers, microphone
        self._rounds = {}  # number -> the piece of sound both sides get
        self._next = 0  # number of the next round to be made
        self._asking = {}  # side being recorded -> the round it wants, having dealt with those before it
        self._heard = set()  # sides that have had some sound
        self._together = False  # whether the first side waits until the other is recorded too

    # What the app uses of the soundcard library

    def default_microphone(self):
        return self.all_microphones()[0]

    def all_microphones(self):
        return [_Device(self, "microphone", id, name) for id, name in self.microphones.items()]  # noqa: A001

    def default_speaker(self):
        return SimpleNamespace(id="speakers", name="Pretend speakers")

    def get_microphone(self, id, include_loopback=False):  # noqa: A002 - the library's name
        assert id == "speakers" and include_loopback
        return _Device(self, "speakers", "speakers", "Pretend speakers")

    # What the tests use

    def play(self, *sounds, rest=0.0):
        """Play these to a running recording, then `rest` seconds of quiet, and return when both sides have had all of
        it. The answer is the time each of them started, as the transcript writes it."""
        tape, starts = self._mixed(sounds, rest)
        with self._changed:
            self._until(lambda: self._heard >= {"microphone", "speakers"} - self.unplugged and not self._tape.size)
            began = self.clock.time()
            self._tape = tape
            self._changed.notify_all()
            self._until(lambda: not self._tape.size)
            last = self._next
            self._until(lambda: all(wanted >= last for wanted in self._asking.values()))
        return [f"{datetime.fromtimestamp(began + start):%H:%M:%S}" for start in starts]

    def already_plays(self, *sounds):
        """The recording that starts next begins with these, without any quiet before them."""
        self._tape, _starts = self._mixed(sounds, 0)
        self._together = True

    def _mixed(self, sounds, rest):
        """What both sides hear of them, and the seconds after which each starts."""
        placed, end = [], 0
        for sound in sounds:
            start = end if sound.at is None else round(sound.at * SAMPLE_RATE)
            wave_ = self._noise(sound.noise) if sound.noise else self._speech(sound.words, sound.voice)
            if sound.length:
                wave_ = wave_[:round(sound.length * SAMPLE_RATE)]
            placed.append((start, sound.side, wave_ * sound.volume))
            end = start + wave_.size + round(self.PAUSE * SAMPLE_RATE)
        length = max(start + w.size for start, _side, w in placed) + round(rest * SAMPLE_RATE)
        tape = np.zeros((2, length), dtype=np.float32)
        for start, side, wave_ in placed:
            tape[0 if side == "speakers" else 1, start:start + wave_.size] += wave_
        if not self.headphones:
            late = round(self.echo_late * SAMPLE_RATE)
            assert not tape[0, :max(0, -late)].any() and not tape[0, length - max(0, late):].any(), "echo cut off"
            tape[1] += np.roll(tape[0], late) * 0.3
        return tape, [start / SAMPLE_RATE for start, _side, _wave in placed]

    def unplug(self, *sides):
        """These devices disappear. The app has been refused when this returns."""
        with self._changed:
            self.unplugged |= set(sides)
            self._changed.notify_all()
            self._until(lambda: not self.unplugged & set(self._asking))

    def _until(self, condition):
        assert self._changed.wait_for(condition, 10), "the meeting does not listen"

    def _speech(self, text, voice):
        tones = []
        moment = np.arange(round(WORD * SAMPLE_RATE)) / SAMPLE_RATE
        sound_of_voice = sum(0.1 * strength * np.sin(2 * np.pi * hertz * moment)
                             for strength, hertz in zip(voice, VOICE_TONES))
        for word in text.split():
            if word not in self.words:
                self.words.append(word)
            hertz = 400 + STEP * self.words.index(word)
            assert hertz < SAMPLE_RATE / 2, "too many different words for one test"
            tones.append(0.3 * np.sin(2 * np.pi * hertz * moment) + sound_of_voice)
        return np.concatenate(tones).astype(np.float32)

    @staticmethod
    def _noise(seconds):
        return np.random.default_rng(1).uniform(-0.05, 0.05, round(seconds * SAMPLE_RATE)).astype(np.float32)

    # The devices

    def _open(self, side):
        with self._changed:
            self._refuse_unplugged(side)
            self._asking[side] = self._next - 1
            self._changed.notify_all()

    def _refuse_unplugged(self, side):
        if side in self.unplugged:
            raise RuntimeError("Error 0x88890004")  # what the library says when the device is gone

    def _close(self, side):
        with self._changed:
            self._asking.pop(side, None)
            self._heard.discard(side)
            self._changed.notify_all()

    def _record(self, side, frames):
        with self._changed:
            self._refuse_unplugged(side)
            wanted = self._asking[side] = self._asking[side] + 1
            self._changed.notify_all()
            self._until(lambda: not self._together or len(self._asking) == 2)
            second = (side == "microphone") == self.speakers_first  # waits until the app has dealt with the first
            other = "speakers" if side == "microphone" else "microphone"
            self._until(lambda: self._asking.get(other, wanted + 1) >= wanted + second)
            if wanted == self._next:
                self._make_round(frames)
            piece = self._rounds[wanted][0 if side == "speakers" else 1]
            self._heard.add(side)
            self._changed.notify_all()
        return piece[:, None]

    def _make_round(self, frames):
        if not self._tape.size:
            self._changed.wait_for(lambda: self._tape.size, 0.1)  # quiet: three times as fast as real
        if self._next in self._rounds:
            return  # the other side made it meanwhile
        if self.before_last and 0 < self._tape.shape[1] <= frames:
            call, self.before_last = self.before_last, None
            call()
        piece = np.zeros((2, frames), dtype=np.float32)
        now = self._tape[:, :frames]
        piece[:, :now.shape[1]] = now
        self._tape = self._tape[:, frames:]
        self.clock.move(frames / SAMPLE_RATE)
        self._rounds[self._next] = piece
        self._rounds.pop(self._next - 3, None)
        self._next += 1


class _Device:
    def __init__(self, room, side, id, name):  # noqa: A002 - the library's name
        self._room, self._side = room, side
        self.id, self.name = id, name

    def recorder(self, samplerate, channels):
        assert (samplerate, channels) == (SAMPLE_RATE, 1)
        return self

    def __enter__(self):
        if self.id in self._room.blocked:
            raise RuntimeError("Error 0x8889000a")  # what the library says when another program keeps it to itself
        self._room._open(self._side)
        return self

    def __exit__(self, *_error):
        self._room._close(self._side)
        if self._room.fails_to_close:
            raise RuntimeError("Error 0x88890004")

    def record(self, numframes):
        sound = self._room._record(self._side, numframes)
        deaf = self._side == "microphone" and self._room.spoken_into not in (None, self.id)
        return np.zeros_like(sound) if deaf else sound


class SpeechEngine:
    """Lemonade as the app's own speech code sees it: it gets a WAV and answers with the words in it."""

    def __init__(self, room):
        self._room = room
        self.noise = ""  # what it makes up from sound without words
        self.fails = lambda words: False  # whether it has a problem with the piece of sound with these words
        self.hangs = lambda words: False  # whether it does not answer about that piece in time
        self.asked = threading.Event()  # set at every piece of sound
        self.gate = threading.Event()  # clear it to keep the app waiting for the words
        self.gate.set()
        self.pieces = []  # seconds of sound in each piece with sound
        self.wrong = []  # requests the real one would refuse; the fixture fails the test for them
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        asked = f"{request.method} {request.url}"
        if asked == "GET http://127.0.0.1:13305/v1/health":
            return httpx.Response(200, json={"status": "ok"})
        if asked != "POST http://127.0.0.1:13305/v1/audio/transcriptions":
            return self._refuse(404, asked)
        fields = _form(request)
        if fields.get("model", b"").decode() not in (Config.stt_model, Config.hebrew_model, Config.npu_model):
            return self._refuse(404, "unknown model")
        if "file" not in fields:
            return self._refuse(400, f"no file, only {sorted(fields)}")
        with wave.open(io.BytesIO(fields["file"])) as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
                return self._refuse(400, "not 16 kHz, 16-bit, mono")
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16) / 32768
        if not samples.any():
            return httpx.Response(200, json={"text": ""})  # the app loads the model with silence
        self.pieces.append(samples.size / SAMPLE_RATE)
        words = self._words(samples)
        self.asked.set()
        assert self.gate.wait(20)
        if self.hangs(words):
            raise httpx.ReadTimeout("no answer")
        if self.fails(words):
            return httpx.Response(500, text="the model crashed")
        return httpx.Response(200, json={"text": words or self.noise})

    def _refuse(self, status, why):
        self.wrong.append(why)
        return httpx.Response(status, text=why)

    def _words(self, samples):
        size = SAMPLE_RATE // 10  # looks at a tenth of a second at a time, so 10 Hz apart
        loud = np.abs(np.fft.rfft(samples[:samples.size // size * size].reshape(-1, size))) * 2 / size
        heard, before = [], set()
        for moment in loud[:, 40::STEP // 10][:, :len(self._room.words)]:
            now = {self._room.words[i] for i in np.flatnonzero(moment > 0.03)}
            heard += sorted(now - before)
            before = now
        return " ".join(heard)


def _form(request):
    """The fields of a form with files: name -> content."""
    edge = b"--" + request.headers["Content-Type"].partition("boundary=")[2].encode()
    fields = {}
    for part in request.read().split(edge)[1:-1]:
        head, _, content = part.partition(b"\r\n\r\n")
        fields[re.search(rb'name="(.*?)"', head)[1].decode()] = content.removesuffix(b"\r\n")
    return fields


class Mac:
    """LM Studio on the Mac as the app's own code sees it."""

    SERVER, MODEL = "https://mac.test", "small"  # as in the settings of the app under test

    def __init__(self):
        self.on = True
        self.gate = threading.Event()  # clear it to keep the app waiting for notes
        self.gate.set()
        self.notes = "# Launch planning\n\n## Summary\n\nThe launch is on Monday."  # or how to make them from what is asked
        self.asked = []  # the text of every request for notes
        self.questions = []  # the text of every question about meetings
        self.wrong = []  # requests the real one would refuse; the fixture fails the test for them
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request):
        if not self.on:
            raise httpx.ConnectError("the Mac is off")
        asked = f"{request.method} {request.url}"
        if asked == f"GET {self.SERVER}/api/v0/models":
            return httpx.Response(200, json={"data": []})
        body = json.loads(request.content or "{}")
        if asked != f"POST {self.SERVER}/v1/chat/completions" or body.get("model") != self.MODEL \
                or [m["role"] for m in body["messages"]] != ["system", "user"]:
            self.wrong.append(asked)
            return httpx.Response(404, text="wrong address, model or roles")
        system, user = [m["content"] for m in body["messages"]]
        if system == NOTES_SYSTEM:
            self.asked.append(user)
            assert self.gate.wait(20)
        elif "<question>" in user:
            self.questions.append(user)
        text = "ok"
        if system == NOTES_SYSTEM:
            text = self.notes(user) if callable(self.notes) else self.notes
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


class Voices:
    """In place of the `sherpa_onnx` library, which measures how a voice sounds: finds the strengths of `voice()` in
    the sound again. Which voices are the same is still decided by the app."""

    def __init__(self):
        self.fail = False

    def SpeakerEmbeddingExtractorConfig(self, model, num_threads, provider):  # noqa: N802 - the library's names
        return SimpleNamespace(validate=lambda: model.endswith(".onnx") and provider == "cpu")

    def SpeakerEmbeddingExtractor(self, config):  # noqa: N802
        return SimpleNamespace(create_stream=_Stream, compute=self._compute)

    def _compute(self, stream):
        if self.fail:
            raise RuntimeError("the library can't do it")
        moment = np.arange(stream.sound.size) / stream.rate
        return [abs(np.mean(stream.sound * np.exp(-2j * np.pi * hertz * moment))) for hertz in VOICE_TONES]


class _Stream:
    def accept_waveform(self, sample_rate, waveform):
        assert sample_rate == SAMPLE_RATE and waveform.dtype == np.float32 and np.abs(waveform).max() > 0.1
        self.rate, self.sound = sample_rate, waveform

    def input_finished(self): ...


class MicrophoneUse:
    """Windows' list of which app uses the microphone, in place of the `winreg` library, and the time between two
    looks at it. That time only passes in `wait`. It is apart from the clock of the meeting, which goes on by itself
    while a meeting is recorded: the 30-second limit can then be tested to the second."""

    HKEY_CURRENT_USER = "the owner"
    PATH = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"

    def __init__(self):
        self._clock = Clock()
        self._desktop, self._store = {}, {}  # app -> when it last started and stopped; 0: it has not stopped
        self._changed = threading.Condition()
        self._due = None  # when the app looks again; None while it is looking
        self._over = False

    def install(self, monkeypatch, module):
        monkeypatch.setattr(module, "winreg", self)
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=self._clock.monotonic))
        monkeypatch.setattr(module, "threading", SimpleNamespace(
            Thread=threading.Thread, Event=lambda: SimpleNamespace(wait=self._sleep, set=self._end)))

    # What the tests use

    def start(self, app):
        """`app` is the path of a program, or the name of an app from the Microsoft Store."""
        self._set(app, {"LastUsedTimeStart": 2, "LastUsedTimeStop": 0})

    def stop(self, app):
        self._set(app, {"LastUsedTimeStart": 2, "LastUsedTimeStop": 3})

    def wait(self, seconds):
        """Let this time pass. The app has dealt with every look that was due when this returns."""
        with self._changed:
            end = self._clock.monotonic() + seconds
            while True:
                assert self._changed.wait_for(lambda: self._due is not None, 10), "the app does not look for calls"
                if self._due > end:
                    break
                self._clock.move(self._due - self._clock.monotonic())
                self._due = None
                self._changed.notify_all()
            self._clock.move(end - self._clock.monotonic())

    def _set(self, app, times):
        if "\\" in app:
            self._desktop[app.replace("\\", "#")] = times
        else:
            self._store[app] = times

    # What the app uses

    def _sleep(self, seconds):
        with self._changed:
            self._due = self._clock.monotonic() + seconds
            self._changed.notify_all()
            self._changed.wait_for(lambda: self._due is None or self._over)
            return self._over

    def _end(self):
        with self._changed:
            self._over = True
            self._changed.notify_all()

    def OpenKey(self, key, name):  # noqa: N802 - the library's names
        if key == self.HKEY_CURRENT_USER and name == self.PATH:
            return _Key({**self._store, "NonPackaged": self._desktop})
        return _Key(key.inside[name])

    def EnumKey(self, key, index):  # noqa: N802
        names = list(key.inside)
        if index >= len(names):
            raise OSError("no more data")
        return names[index]

    def QueryValueEx(self, key, name):  # noqa: N802
        return key.inside[name], 11


class _Key:
    def __init__(self, inside):
        self.inside = inside

    def __enter__(self):
        return self

    def __exit__(self, *_error): ...


class Meetings:
    """The app with everything a meeting needs, used the way the owner does: buttons on the pill, and the window."""

    def __init__(self, app, clock, room, engine, mac, folder, microphone_use, voices):
        self.app, self.clock, self.room, self.engine, self.mac, self.folder = app, clock, room, engine, mac, folder
        self.microphone_use, self.voices = microphone_use, voices
        self.told = []  # Windows notifications
        self.opened = []  # what the window was opened with
        app.tray.notify = lambda message, title: self.told.append(message)

    def start(self):
        self.app._on_action("meeting")
        assert self.window("state")["live"]["status"] == "recording"

    def stop(self):
        """Stop, and wait until the app says how it ended."""
        count = len(self.told)
        self.app._on_action("stop_meeting")
        wait(lambda: len(self.told) > count, 10)

    def quit(self):
        self.app._quit()

    def end_during_last_word(self, how, *sounds):
        """Play these, and end the meeting (`how` is stop or quit) while the last word is still being said."""
        ending = threading.Thread(target=how, daemon=True)

        def end():
            ending.start()
            assert self.app.meeting._stop.wait(5)  # the recording has been told; nothing the owner sees shows that

        self.room.before_last = end
        self.room.play(*sounds)
        ending.join(20)
        assert not ending.is_alive()

    def window(self, page, **query):
        """What the window gets from the app."""
        reply = httpx.get(f"http://127.0.0.1:{self.app.hub.port}/api/{page}", params=query, trust_env=False,
                          headers={"X-Token": self.app.hub._token})
        assert reply.status_code == 200, reply.text
        return reply.json()

    def name(self, meeting_id, old, new):
        """Give a speaker another name in the window."""
        reply = httpx.post(f"http://127.0.0.1:{self.app.hub.port}/api/meeting/rename", trust_env=False,
                           headers={"X-Token": self.app.hub._token}, json={"id": meeting_id, "from": old, "to": new})
        assert reply.status_code == 200, reply.text

    def write_again(self, meeting_id):
        """The button "Write notes again" of a saved meeting. Returns why it can't be done, or ""."""
        reply = httpx.post(f"http://127.0.0.1:{self.app.hub.port}/api/meeting/notes", trust_env=False,
                           headers={"X-Token": self.app.hub._token}, json={"id": meeting_id})
        assert (reply.status_code == 200) != ("error" in reply.json())
        return reply.json().get("error", "")

    def try_pieces(self, meeting_id):
        """The button "Try again" of a meeting with missing pieces. Returns why it can't be done, or ""."""
        reply = httpx.post(f"http://127.0.0.1:{self.app.hub.port}/api/meeting/pieces", trust_env=False,
                           headers={"X-Token": self.app.hub._token}, json={"id": meeting_id})
        assert (reply.status_code == 200) != ("error" in reply.json())
        return reply.json().get("error", "")

    def ask(self, which, **body):
        """Ask about meetings in the window: `which` is "meeting" (with its id) or "all". The answer is what the Mac
        was sent."""
        reply = httpx.post(f"http://127.0.0.1:{self.app.hub.port}/api/ask/{which}", trust_env=False,
                           headers={"X-Token": self.app.hub._token}, json=body)
        assert reply.status_code == 200, reply.text
        return self.mac.questions[-1]

    def files(self):
        return sorted(self.folder.iterdir()) if self.folder.exists() else []

    def saved(self):
        """The text of the only saved meeting."""
        [path] = self.files()
        return path.read_text(encoding="utf-8")

    def saved_text(self, meeting_id):
        return (self.folder / meeting_id).read_text(encoding="utf-8")

    def lines(self):
        """The transcript in the only saved meeting: (time, who, words)."""
        return re.findall(r"^\*\*\[(.+?)\] (.+?):\*\* (.+)$", self.saved().partition("## Transcript")[2], re.M)

    def pill(self):
        """What the pill showed about meetings, in order."""
        return ["writing" if kwargs.get("writing") else "recording" if args[0] is not None else "over"
                for name, args, kwargs in self.app.overlay.calls if name == "set_meeting"]

    def kept(self):
        """The files with the sound of failed pieces, in the app's data folder."""
        return sorted(pieces.FOLDER.glob("*")) if pieces.FOLDER.exists() else []

    def errors(self):
        """The error messages on the pill."""
        return [args[0] for name, args, _kwargs in self.app.overlay.calls if name == "error"]

    def ignore_offer(self):
        """The offer on the pill runs out without a click."""
        [*_, run_out] = [kwargs["on_expired"] for name, _args, kwargs in self.app.overlay.calls if name == "offer"]
        run_out()
        self.app.overlay.clear_offer()

    def offered(self):
        """The app whose call the pill was told to offer notes of, or "" once the app took that back or a meeting
        started. The owner can see it for less long: the real pill also hides an offer by itself after 20 seconds,
        unless the mouse is on it."""
        app = ""
        for name, args, _kwargs in self.app.overlay.calls:
            if name == "offer":
                app = args[0]
            elif name == "clear_offer" or name == "set_meeting" and args[0] is not None:
                app = ""
        return app
