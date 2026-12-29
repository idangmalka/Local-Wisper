"""Takes the other side of a meeting out of the microphone, which hears them too when they come out of speakers."""

from __future__ import annotations

import threading

import numpy as np

from .audio import SAMPLE_RATE

_FRAME = SAMPLE_RATE // 50  # 20 ms: what is decided at once
# The microphone may hear the speakers up to this many frames (0.24 s) later or earlier than they are recorded: sound
# takes time to get out of the speakers, above all over Bluetooth, and the two recordings don't run exactly in step.
_NEAR = 12
_DIP = 2  # frames; a shorter quiet moment doesn't end a sound
_RING = 18  # frames (0.36 s) after the speakers in which the walls of a room may still ring
_AFTER = _NEAR + _DIP  # frames after a block that are needed to decide about it
_ALIKE = 0.6  # correlation, 0 to 1, from which a sound in the microphone is that of the speakers
_IN_STEP = SAMPLE_RATE // 20  # a block this close to the end of the one before it follows it directly
_PATIENCE = 2 * SAMPLE_RATE  # after this long without news from the speakers, they are taken to be quiet


class EchoFilter:
    """Goes by when a sound was made, not by which side's sound the app gets first.

    While the speakers play, the microphone is silenced. Just before and after that, what it hears can be the speakers or
    the owner: only what sounds like the speakers is silenced. In doubt it is kept, so that nothing the owner said is lost."""

    def __init__(self, quiet: float) -> None:
        self._quiet = quiet  # peak below this is no sound
        self._lock = threading.Lock()
        self._speakers = _Recording()
        self._microphone = _Recording()
        self._waiting: list[tuple[int, np.ndarray]] = []  # blocks from the microphone not decided yet
        self._gone = threading.Event()

    def speakers(self, now: float, block: np.ndarray) -> None:
        """`block` was just recorded from the speakers; `now` is the time (epoch seconds) of its end."""
        with self._lock:
            self._gone.clear()
            self._speakers.add(now, block)

    def speakers_gone(self) -> None:
        """No more sound will come from the speakers, so do not wait for it."""
        self._gone.set()

    def microphone(self, now: float, block: np.ndarray) -> list[tuple[float, np.ndarray, bool]]:
        """The same for the microphone. Returns the blocks that are decided, mostly one that came a little earlier:
        (time of its start, sound that is left, whether some of that is surely not from the speakers)."""
        with self._lock:
            self._waiting.append((self._microphone.add(now, block), block))
            done = []
            while self._waiting:
                start, block = self._waiting[0]
                needed = start + block.size + _AFTER * _FRAME
                heard = self._microphone.end
                if heard < needed or self._speakers.end < needed and not self._gone.is_set() and heard < needed + _PATIENCE:
                    break
                done.append(self._decide(*self._waiting.pop(0)))
            return done

    def rest(self) -> list[tuple[float, np.ndarray, bool]]:
        """The blocks still waiting, once the recording is over. The speakers stop at about the same time."""
        self._gone.wait(1.0)
        with self._lock:
            done = [self._decide(*block) for block in self._waiting]
            self._waiting.clear()
            return done

    def _decide(self, start: int, block: np.ndarray) -> tuple[float, np.ndarray, bool]:
        begin, end = start - _RING * _FRAME, start + block.size + _AFTER * _FRAME
        microphone = self._microphone.between(begin, end)
        playing = _without_gaps(self._loud(self._speakers.between(begin, end)), _NEAR)
        sound = _without_gaps(self._loud(microphone), _DIP)
        keep = ~playing
        for edge in np.flatnonzero(np.diff(playing)) + 1:
            first = last = edge  # the sound that touches the start or the end of what the speakers play
            if playing[edge]:
                while first > max(0, edge - _NEAR) and sound[first - 1] and not playing[first - 1]:
                    first -= 1
            else:
                while last < min(len(sound), edge + _NEAR) and sound[last] and not playing[last]:
                    last += 1
            if first < last and self._from_speakers(microphone[first * _FRAME:last * _FRAME], begin + first * _FRAME):
                keep[first:last] = False
        near = np.convolve(playing, np.ones(_RING + 1 + _NEAR))[_NEAR:_NEAR + len(playing)] > 0
        inside = slice(_RING, len(keep) - _AFTER)
        left = block * np.repeat(keep[inside], _FRAME)
        return start / SAMPLE_RATE, left, bool((sound & keep & ~near)[inside].any())

    def _loud(self, samples: np.ndarray) -> np.ndarray:
        return np.abs(samples).reshape(-1, _FRAME).max(axis=1) >= self._quiet

    def _from_speakers(self, sound: np.ndarray, start: int) -> bool:
        """Whether the speakers played this very sound a little earlier or later."""
        around = _NEAR * _FRAME
        played = self._speakers.between(start - around, start + sound.size + around)
        power = np.concatenate(([0.0], np.cumsum(played.astype(np.float64) ** 2)))
        power = power[sound.size:] - power[:-sound.size] + 1e-6 * sound.size
        match = np.abs(np.correlate(played, sound, "valid"))
        return bool((match / np.sqrt(power * np.sum(sound.astype(np.float64) ** 2))).max() >= _ALIKE)


class _Recording:
    """The last seconds of one side, by the time they were recorded. Times are in samples since the epoch."""

    def __init__(self) -> None:
        self._blocks: list[tuple[int, np.ndarray]] = []
        self.end = 0

    def add(self, now: float, block: np.ndarray) -> int:
        """Returns when the block started."""
        start = round(now * SAMPLE_RATE) - block.size
        if abs(start - self.end) <= _IN_STEP:
            start = self.end
        self.end = start + block.size
        self._blocks = [(s, b) for s, b in self._blocks if s > start - 2 * _PATIENCE] + [(start, block)]
        return start

    def between(self, begin: int, end: int) -> np.ndarray:
        """Silence where nothing is known."""
        sound = np.zeros(end - begin, dtype=np.float32)
        for start, block in self._blocks:
            first, last = max(begin, start), min(end, start + block.size)
            if first < last:
                sound[first - begin:last - begin] = block[first - start:last - start]
        return sound


def _without_gaps(loud: np.ndarray, longest: int) -> np.ndarray:
    """The same, with True also in every gap of at most `longest` between two that are."""
    filled = loud.copy()
    at = np.flatnonzero(loud)
    for before, after in zip(at[:-1], at[1:]):
        if after - before - 1 <= longest:
            filled[before:after] = True
    return filled
