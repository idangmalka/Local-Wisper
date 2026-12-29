"""Microphone capture as 16 kHz mono PCM, which is what Whisper wants.

Opening a microphone can take anything from 20 ms to seconds (Bluetooth), so Recorder does all device work on one
private thread. Blocks and requests reach that thread through a single queue, which keeps them in order.
"""

from __future__ import annotations

import collections
import functools
import io
import logging
import queue
import sys
import threading
import time
import unicodedata
import wave
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

import numpy as np
import sounddevice as sd

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
_BLOCK = 320  # 20 ms
_SILENT_PEAK = 400  # quieter than this is only faint room noise
_PREROLL = 0.3  # seconds kept from before the press when the mic stays open
_TAIL = 0.15  # seconds recorded after the release, so the last word is whole
_TAIL_CAP = 0.4  # never keep the user waiting longer than this for the tail
_ZEROS_LIVE = 1.5  # a microphone sending only zeros for this long counts as live anyway
_STALL = 1.0  # no block for this long: the microphone is gone
_FIRST_BLOCK = 3.0  # a Bluetooth headset may need longer than _STALL before its first block

_OPEN_FAILED = "The microphone could not be used. Check that it is connected and allowed in Windows settings."
_STOPPED = "The microphone stopped working. What you said until then is kept."
_NO_SOUND = "The microphone is not sending any sound. Try reconnecting it."


def plain_name(name: str) -> str:
    """A microphone's name for comparing: capitals, kinds of spaces and ways to write an accent make no difference.
    The one in Settings is the first with that in its name. Dictation and meetings list the microphones with different
    libraries, so both compare like this."""
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


@functools.cache
def _mm_device_enumerator() -> type:
    """The Windows audio device list as a COM interface. Built on first use because importing comtypes
    initialises COM for the importing thread."""
    from ctypes import HRESULT, POINTER, c_uint, c_void_p, c_wchar_p

    from comtypes import COMMETHOD, GUID, IUnknown

    class Device(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [COMMETHOD([], HRESULT, "Activate"), COMMETHOD([], HRESULT, "OpenPropertyStore"),
                     COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(c_wchar_p), "id"))]

    class Devices(IUnknown):
        _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
        _methods_ = [COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_uint), "count")),
                     COMMETHOD([], HRESULT, "Item", (["in"], c_uint, "index"),
                               (["out"], POINTER(POINTER(Device)), "device"))]

    class Enumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_uint, "flow"), (["in"], c_uint, "state"),
                               (["out"], POINTER(POINTER(Devices)), "devices")),
                     COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_uint, "flow"),
                               (["in"], c_uint, "role"), (["out"], POINTER(POINTER(Device)), "device"))]

    return Enumerator


class _Microphones:
    """Everything Recorder needs from the machine. Tests replace it. Used on the audio thread only."""

    now = staticmethod(time.monotonic)

    def __init__(self) -> None:
        self._known: tuple[str, ...] | None = None  # the microphones PortAudio's cached list was built from

    def prepare(self) -> None:
        """Set up COM for the calling thread, sharing one apartment as context.py does."""
        if "comtypes" not in sys.modules:
            sys.coinit_flags = 0
        import comtypes
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)

    def _connected(self) -> tuple[str, ...]:
        """Ids of the microphones Windows has right now, the default one first."""
        import comtypes
        capture, active, multimedia = 1, 1, 1
        try:
            enumerator = comtypes.CoCreateInstance(comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
                                                   interface=_mm_device_enumerator())
            found = enumerator.EnumAudioEndpoints(capture, active)
            ids = [found.Item(i).GetId() for i in range(found.GetCount())]
            return (enumerator.GetDefaultAudioEndpoint(capture, multimedia).GetId(), *ids) if ids else ()
        except Exception:  # only costs noticing a new microphone early; dictation goes on
            log.warning("Could not list the microphones", exc_info=True)
            return ()

    def changed(self) -> bool:
        """Whether PortAudio's cached list is out of date. Takes about 2 ms, a refresh about 60-130."""
        return self._connected() != self._known

    def refresh(self) -> None:
        """Make PortAudio look at the devices again. No stream may be open."""
        self._known = self._connected()
        while sd._initialized:
            sd._terminate()
        sd._initialize()

    def open(self, device: str, on_block: Callable[[np.ndarray, float], None]) -> tuple[Any, str]:
        """A running stream and its microphone's name. on_block gets the samples and how many seconds ago
        the last of them was spoken."""
        error: Exception = OSError("no microphone")
        for index, settings in self._choices(device):
            try:
                name = sd.query_devices(index)["name"]  # first: a failure here must not leave a stream running
                return self._open(index, settings, on_block), name
            except Exception as exc:
                log.warning("Could not open microphone %s: %s", index, exc)
                error = exc
        raise error

    def _choices(self, device: str) -> Iterator[tuple[int, Any]]:
        """Devices to try: WASAPI first (opens in 20 ms rather than 90), then the default host API."""
        apis = sd.query_hostapis()
        order = [i for i, api in enumerate(apis) if "WASAPI" in api["name"]]
        order += [i for i in [sd.default.hostapi] if i not in order]
        wanted = plain_name(device)
        full_name = ""
        for api in order:
            index = apis[api]["default_input_device"]
            for i in apis[api]["devices"] if wanted else ():
                info = sd.query_devices(i)
                name = plain_name(info["name"])
                # MME cuts names to 31 characters, so also accept the start of the name found in WASAPI.
                if info["max_input_channels"] and (wanted in name or (full_name and full_name.startswith(name))):
                    index, full_name = i, full_name or name
                    break
            else:
                if wanted:
                    log.warning("Microphone %r is not connected; using the Windows default", device)
            if index >= 0:
                yield index, sd.WasapiSettings(auto_convert=True) if "WASAPI" in apis[api]["name"] else None

    def _open(self, index: int, settings: Any, on_block: Callable[[np.ndarray, float], None]) -> sd.InputStream:
        def callback(indata, frames, times, status) -> None:
            age = times.currentTime - times.inputBufferAdcTime - frames / SAMPLE_RATE
            if times.inputBufferAdcTime <= 0 or not 0 <= age < _TAIL_CAP:  # some drivers report nonsense
                age = stream.latency
            on_block(indata[:, 0].copy(), age)

        stream = sd.InputStream(device=index, samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=_BLOCK,
                                extra_settings=settings, callback=callback)
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        return stream


@dataclass(eq=False)
class _Recording:
    """One press of the hotkey. It takes every block spoken between start_at and end_at."""

    pressed_at: float
    start_at: float
    on_live: Callable[[], None] | None = None
    on_error: Callable[[str], None] | None = None
    on_done: Callable[[np.ndarray], None] | None = None
    end_at: float = float("inf")
    give_up_at: float = float("inf")
    frames: list[np.ndarray] = field(default_factory=list)
    heard: bool = False
    first_block_at: float | None = None
    lost: bool = False  # its microphone failed; frames holds all there will ever be

    def add(self, samples: np.ndarray) -> None:
        self.frames.append(samples)
        self.heard = self.heard or _peak(samples) >= _SILENT_PEAK

    def samples(self) -> np.ndarray:
        return np.concatenate(self.frames) if self.frames else np.zeros(0, dtype=np.int16)


@dataclass
class _Block:
    stream_id: int
    samples: np.ndarray
    arrived_at: float
    spoken_until: float


class Recorder:
    """Records while the hotkey is held. Every method returns at once; callbacks run on the audio thread, so they
    should be short."""

    def __init__(self, keep_open: bool = False, device: str = "", *, microphones: Any = None) -> None:
        self.level = 0.0  # peak of the latest block, 0..1 (drives the overlay bars)
        self.mic_name = ""
        self.open_seconds = 0.0  # press to first block
        self._keep_open = keep_open
        self._device = device
        self._mics = microphones or _Microphones()
        self._inbox: queue.Queue[_Block | None] = queue.Queue()  # None only wakes the audio thread
        self._lock = threading.Lock()  # guards the fields down to _closing
        self._current: _Recording | None = None
        self._latest: _Recording | None = None  # still answers `heard` after stop
        self._ending: list[_Recording] = []  # released, waiting for their tail
        self._recent: collections.deque[_Block] = collections.deque(maxlen=50)  # preroll, with room for latency
        self._last_end = float("-inf")
        self._closing = False
        # The rest belongs to the audio thread.
        self._stream: Any = None
        self._stream_id = 0
        self._opened_at = 0.0
        self._delivering = False  # the open stream has sent at least one block
        self._stalls_at = float("inf")  # when to give up on the stream unless a block comes
        self._spoken_until = float("-inf")
        self._tidy_due = True
        self._thread = threading.Thread(target=self._run, name="audio", daemon=True)
        self._thread.start()

    @property
    def heard(self) -> bool:
        """Whether the current recording (or the last one) has anything louder than faint room noise."""
        return self._latest is not None and self._latest.heard

    def start(self, on_live: Callable[[], None] | None = None, on_error: Callable[[str], None] | None = None) -> None:
        """Begin a recording. on_live fires when sound really arrives, on_error with a message for the user."""
        with self._lock:
            now = self._mics.now()
            # The preroll must not repeat what already went into the previous recording.
            start_at = max(now - _PREROLL, min(now, self._last_end)) if self._keep_open else now
            recording = _Recording(now, start_at, on_live, on_error)
            for block in self._recent:
                if block.spoken_until > start_at:
                    recording.add(block.samples)
            self._current = self._latest = recording
            self.level = self.open_seconds = 0.0
        self._inbox.put(None)

    def stop(self, on_done: Callable[[np.ndarray], None]) -> None:
        """End the recording; on_done gets it as 1-D int16 once the last word is in."""
        with self._lock:
            now = self._mics.now()
            if self._current:
                self._last_end = now + _TAIL
            recording = self._current or _Recording(now, now, lost=True)
            recording.on_done = on_done
            recording.end_at, recording.give_up_at = now + _TAIL, now + _TAIL_CAP
            self._ending.append(recording)
            self._current = None
            self.level = 0.0
        self._inbox.put(None)

    def cancel(self) -> None:
        """Drop the current recording. Earlier ones still waiting for their tail are kept."""
        with self._lock:
            if self._current:
                self._last_end = self._mics.now()
            self._current = None
            self.level = 0.0
        self._inbox.put(None)

    def snapshot(self) -> np.ndarray:
        """What has been recorded so far, without stopping."""
        with self._lock:
            return self._current.samples() if self._current else np.zeros(0, dtype=np.int16)

    def close(self) -> None:
        """Let go of the microphone. Recordings waiting for their tail are handed over as they are."""
        with self._lock:
            self._closing = True
            self._current = None
            self.level = 0.0
        self._inbox.put(None)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)

    # --- audio thread ---

    def _run(self) -> None:
        try:
            self._mics.prepare()
        except Exception:
            log.exception("Could not prepare the audio thread")
        self._guarded(self._advance)
        while not self._closing:
            try:
                block = self._inbox.get(timeout=self._patience())
            except queue.Empty:
                self._guarded(self._advance)
                continue
            if block is not None:
                self._guarded(self._take, block)
            self._guarded(self._advance)
            self._inbox.task_done()
        with self._lock:
            for recording in self._ending:
                recording.lost = True
        self._guarded(self._finish)
        self._guarded(self._close_stream)

    def _guarded(self, action: Callable | None, *args: Any) -> None:
        """Run something that must not take the audio thread down with it."""
        try:
            if action:
                action(*args)
        except Exception:
            log.exception("Audio thread: %s failed", getattr(action, "__name__", action))

    def _active(self) -> list[_Recording]:
        """Recordings that still want sound."""
        with self._lock:
            return [r for r in (self._current, *self._ending) if r and not r.lost]

    def _patience(self) -> float | None:
        """Seconds until something must happen even if no block arrives; None sleeps until woken."""
        with self._lock:
            times = [r.give_up_at for r in self._ending]
        if self._stream is not None:
            times.append(self._stalls_at)
        return max(0.005, min(times) - self._mics.now()) if times else None

    def _advance(self) -> None:
        """Do whatever is due now: open, give up on, or let go of the microphone, and hand over recordings."""
        active = self._active()
        if active and self._stream is None:
            self._open_for(active)
        # With blocks still queued it is this thread that is late, not the microphone.
        elif self._stream is not None and self._mics.now() >= self._stalls_at and self._inbox.empty():
            log.warning("No sound from %s for a while; closing it", self.mic_name)
            self._lose(active, _STOPPED if self._delivering else _NO_SOUND)
            self._close_stream()
            # An idle microphone that never sent a thing is left alone until the next press, not reopened forever.
            self._tidy_due = bool(active) or self._delivering
        self._finish()
        if (self._tidy_due or (self._stream is not None and not self._keep_open)) and not self._active():
            self._tidy()

    def _open_for(self, recordings: list[_Recording]) -> None:
        for retry in (False, True):
            try:
                if retry or self._mics.changed():
                    self._mics.refresh()
                self._open_stream()
                return
            except Exception:
                log.warning("Could not open the microphone%s", " again" if retry else "", exc_info=True)
        self._lose(recordings, _OPEN_FAILED)

    def _open_stream(self) -> None:
        self._stream_id += 1
        self._opened_at = self._mics.now()
        self._delivering, self.mic_name = False, ""
        self._stream, self.mic_name = self._mics.open(self._device, functools.partial(self._on_block, self._stream_id))
        self._stalls_at = self._mics.now() + _FIRST_BLOCK  # opening itself may take seconds, so count from here

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        self._stream_id += 1  # blocks of the old stream still in the queue are ignored from here on
        with self._lock:
            self._recent.clear()
        if stream is not None:
            self._guarded(stream.abort)  # everything wanted has arrived; stop() would wait for the driver to drain
            self._guarded(stream.close)

    def _lose(self, recordings: list[_Recording], message: str) -> None:
        """The microphone failed. What was captured stays until stop() asks for it."""
        with self._lock:
            for recording in recordings:
                recording.lost = True
            self.level = 0.0
            wanted = [r for r in recordings if r is self._current or r in self._ending]
        self._tidy_due = True
        for recording in wanted:
            self._guarded(recording.on_error, message)

    def _finish(self) -> None:
        """Hand over the released recordings whose tail is in."""
        late = self._inbox.empty()
        with self._lock:
            now = self._mics.now()
            done = [r for r in self._ending
                    if r.lost or self._spoken_until >= r.end_at or (late and now >= r.give_up_at)]
            self._ending = [r for r in self._ending if r not in done]
        for recording in done:
            self._tidy_due = True
            self._guarded(recording.on_done, recording.samples())

    def _tidy(self) -> None:
        """Between recordings: let go of the microphone and catch up with devices that came or went."""
        changed = self._mics.changed()
        if self._active():  # pressed in the meantime: keep the stream, tidy after that recording
            return
        self._tidy_due = False
        if self._stream is not None and (changed or not self._keep_open):
            self._close_stream()
        if self._stream is None:
            if changed:
                self._mics.refresh()
            if self._keep_open:
                self._open_stream()

    def _on_block(self, stream_id: int, samples: np.ndarray, age: float) -> None:
        """Called by the driver's thread, which must never wait."""
        now = self._mics.now()
        self._inbox.put(_Block(stream_id, samples, now, now - age))

    def _take(self, block: _Block) -> None:
        if block.stream_id != self._stream_id:
            return
        self._delivering, self._stalls_at = True, block.arrived_at + _STALL
        seconds = block.samples.size / SAMPLE_RATE
        # Drivers report jumpy delays. Sound is never older than the stream or than the block before it; without
        # this, single blocks would drop out of the middle of a recording.
        block.spoken_until = self._spoken_until = max(block.spoken_until, self._spoken_until, self._opened_at + seconds)
        with self._lock:
            if self._keep_open:
                self._recent.append(block)
            for recording in self._ending:
                if block.spoken_until > recording.start_at and block.spoken_until - seconds < recording.end_at:
                    recording.add(block.samples)
            current = self._current
            if current is None or current.lost or block.spoken_until <= current.start_at:
                return
            current.add(block.samples)
            self.level = _peak(block.samples) / 32768
            if current.first_block_at is None:
                current.first_block_at = block.arrived_at
                self.open_seconds = block.arrived_at - current.pressed_at
            on_live = None
            if self.level > 0 or block.arrived_at - current.first_block_at >= _ZEROS_LIVE:
                on_live, current.on_live = current.on_live, None
        self._guarded(on_live)


def _peak(samples: np.ndarray) -> int:
    return int(np.abs(samples.astype(np.int32)).max(initial=0))


def to_wav(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.astype(np.int16).tobytes())
    return buf.getvalue()


def is_silent(samples: np.ndarray) -> bool:
    """True when nothing louder than faint room noise was captured."""
    return _peak(samples) < _SILENT_PEAK
