"""Takes the other side of a meeting out of the microphone, which hears them too when they come out of speakers."""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import NamedTuple

import numpy as np

from .audio import SAMPLE_RATE

log = logging.getLogger(__name__)

_FRAME = SAMPLE_RATE // 50  # 20 ms: what is decided at once. The numbers below are in frames.
_EARLY, _LATE = 12, 30  # the microphone may hear the speakers up to 0.24 s before or 0.6 s after they are recorded
_BREATH = 12  # a pause of the other side up to this long belongs to their speech
_DOUBT = 50  # for this long after the speakers, a sound may still be theirs: as long as they were always ignored before
_AFTER = _EARLY + 2  # what must be known after a block to decide about it
_BEFORE = _DOUBT + _BREATH  # and before it
_SAMPLE = 50  # length of the other side's speech that is looked for in the microphone
_ALIKE = 0.5  # correlation, 0 to 1, from which that is found
_ALIKE_SHORT = 0.75  # the same for less than 0.3 s of speech, which is more easily like something else
_SAME = 0.6  # correlation from which a moment in the microphone is the speakers' sound
_CLICK = 0.07  # seconds; a sound shorter than this is no speech
_DIP = 0.04  # seconds; a quiet moment up to this long doesn't end a sound
_ANSWER = 25  # what isn't the speakers' sound, nor walls that ring, once it lasts this long
_DRIFT = SAMPLE_RATE // 2000  # samples; two devices don't run at quite the same speed
_CLEAR = 2.5  # times the steady noise of the room: from there a sound stands out
_NOISE = 200  # blocks (a minute) in which the quietest one tells how loud that noise is
_LOUDEST = 2  # times the level that counts as sound: louder noise than this may as well be a voice
_IN_STEP = SAMPLE_RATE // 20  # samples; a block this close to the end of the one before it follows it directly
_MOST_WAITING = 8  # blocks from the microphone: then the oldest is decided, whatever is known of the speakers


class Moment(NamedTuple):
    """When something was said. Sorts by the first, which goes on when the PC's clock is changed."""
    at: float
    shown: float  # by the PC's clock (epoch seconds)


class Heard(NamedTuple):
    start: Moment  # as given with the block
    sound: np.ndarray  # what is left of it
    own: bool = True  # whether some of it is surely not from the speakers
    clear: bool = True  # whether that is more than the steady noise of the room


class EchoFilter:
    """Goes by when a sound was made, not by which side's sound the app gets first.

    While the speakers play, the microphone is silenced. For a while after that, and just before, it can hear the
    speakers or the owner: only what is the speakers' sound is silenced. In doubt it is kept, but marked as not sure.

    `now` is the time of a block's end, in seconds, from a clock that never jumps."""

    def __init__(self, quiet: float) -> None:
        self._quiet = quiet  # peak below this is no sound
        self._lock = threading.Lock()
        self._speakers, self._microphone = _Recording(), _Recording()
        self._waiting: deque[tuple[int, Moment, np.ndarray]] = deque()  # not decided yet: (time, start, sound)
        self._late: int | None = None  # samples from the speakers to the microphone, once known
        self._levels: deque[float] = deque(maxlen=_NOISE)  # how loud the quiet moments of each block were
        self._gone = threading.Event()
        self._failed = False

    def speakers(self, now: float, block: np.ndarray) -> None:
        with self._lock:
            if self._failed:
                return
            try:
                self._gone.clear()
                self._speakers.add(now, block)
            except Exception:
                self._give_up()

    def speakers_gone(self) -> None:
        """No more sound will come from the speakers, so do not wait for it."""
        self._gone.set()

    def microphone(self, now: float, start: Moment, block: np.ndarray) -> list[Heard]:
        """Returns the blocks that are decided, mostly one that came a little earlier. `start` comes back with it."""
        with self._lock:
            if self._failed:
                return [Heard(start, block)]
            self._waiting.append((0, start, block))
            try:
                self._waiting[-1] = (self._microphone.add(now, block), start, block)
            except Exception:
                self._give_up()
            return self._decided(rest=False)

    def rest(self, wait: bool) -> list[Heard]:
        """The blocks still waiting, once the microphone's recording is over. `wait`: the speakers' is ending too."""
        if wait:
            self._gone.wait(1.0)
        with self._lock:
            return self._decided(rest=True)

    def _is_known(self) -> bool:
        time, _start, block = self._waiting[0]
        needed = time + block.size + _AFTER * _FRAME
        return (len(self._waiting) > _MOST_WAITING
                or self._microphone.end >= needed and (self._speakers.end >= needed or self._gone.is_set()))

    def _decided(self, rest: bool) -> list[Heard]:
        done = []
        while self._waiting:
            time, start, block = self._waiting[0]
            heard = Heard(start, block)
            if not self._failed:
                try:
                    if not rest and not self._is_known():
                        break
                    heard = Heard(start, *self._decide(time, block))
                except Exception:
                    self._give_up()
            done.append(heard)
            self._waiting.popleft()
        return done

    def _give_up(self) -> None:
        """A recording with the other side in it twice is better than none."""
        self._failed = True
        log.exception("Could not take the speakers out of the microphone; going on without that")

    def _decide(self, time: int, block: np.ndarray) -> tuple[np.ndarray, bool, bool]:
        begin, end = time - _BEFORE * _FRAME, time + block.size + _AFTER * _FRAME
        microphone, speakers = self._microphone.between(begin, end), self._speakers.between(begin, end)
        playing = _joined(self._loud(speakers), _BREATH)
        theirs = np.zeros(len(playing), dtype=bool)
        late = self._find_late()
        if late is not None:
            theirs = self._same(microphone, self._speakers.between(begin - late - _DRIFT, end - late + _DRIFT))
        sound = self._loud(microphone)
        if late is not None and late < 0:
            # What touches the owner's words, just before the speakers play, may still be the owner.
            theirs &= playing | ~_touching(sound & ~playing & ~theirs, theirs)
        near = _spread(playing, _EARLY, _DOUBT)
        inside = slice(_BEFORE, len(playing) - _AFTER)
        # In a noisy room there is always sound. While in doubt, only what stands out from the noise makes a line. That
        # noise is about as loud all the time. But so is a long "mmm", so this never takes any sound out, and loud sound
        # is not taken for noise.
        low, high = np.percentile(_peaks(block), (10, 90))
        if high <= 1.5 * low <= 1.5 * _LOUDEST * self._quiet and not playing[inside].any():
            self._levels.append(float(low))
        noise = min(self._levels, default=0.0)
        needed = self._quiet if noise < self._quiet / 2 else max(self._quiet, _CLEAR * noise)
        clear = loud_frames(microphone, needed)
        gone = playing | theirs | near & ~_spread(sound & ~playing & ~theirs, _BREATH, _BREATH)
        left = sound & ~gone
        rest = microphone * np.repeat(~gone, _FRAME)
        own = left & ~near
        # Before the speakers play, it can only be them if the microphone may hear them early.
        distinct = speech_frames(rest, needed) & ~(near if late is None or late < 0 else _spread(playing, 0, _DOUBT))
        if late is not None:
            distinct |= _lasting(left & clear, 5, _ANSWER)
        return block * np.repeat(~gone[inside], _FRAME), bool((own | distinct)[inside].any()), bool(distinct[inside].any())

    def _loud(self, samples: np.ndarray) -> np.ndarray:
        return loud_frames(samples, self._quiet)

    def _find_late(self) -> int | None:
        """How much later than the speakers the microphone hears them, from what they played last."""
        known = self._microphone.end
        # Best is speech so long ago that the microphone has heard all of it, however late.
        # Little speech is not kept to go by: many delays fit one short vowel.
        late, enough = self._look_for(known - (_LATE + _SAMPLE) * _FRAME, known - _LATE * _FRAME, known)
        if late is not None and enough:
            self._late = late
            return late
        # The delay may have changed since. For now, go by the little there is.
        newest = self._look_for(known - (_LATE + _SAMPLE) * _FRAME, known, known)[0]
        return next((found for found in (newest, late) if found is not None), self._late)

    def _look_for(self, begin: int, end: int, known: int) -> tuple[int | None, bool]:
        """The same from what they played then, and whether that was enough to go by for longer."""
        played = self._speakers.between(begin, end)
        loud = np.flatnonzero(self._loud(played))
        if len(loud) < 4:
            return None, False
        played = played[loud[0] * _FRAME:(loud[-1] + 1) * _FRAME]
        first = begin + loud[0] * _FRAME - _EARLY * _FRAME
        heard = self._microphone.between(first, min(known, first + played.size + (_EARLY + _LATE) * _FRAME))
        if heard.size < played.size:
            return None, False
        size = 2 ** int(np.ceil(np.log2(heard.size)))
        match = np.fft.irfft(np.fft.rfft(heard, size) * np.conj(np.fft.rfft(played, size)), size)
        power = np.concatenate(([0.0], np.cumsum(heard.astype(np.float64) ** 2)))
        power = power[played.size:] - power[:-played.size] + 1e-6 * played.size
        match = np.abs(match[:len(power)]) / np.sqrt(power * np.sum(played.astype(np.float64) ** 2))
        best, enough = int(match.argmax()), len(loud) >= 15
        needed = _ALIKE if enough else _ALIKE_SHORT
        if self._late is not None and not enough:
            usual = max(0, self._late + _EARLY * _FRAME - _DRIFT)
            if match[usual:usual + 2 * _DRIFT + 1].max(initial=0) >= needed:
                return self._late, enough  # it still fits
        return best - _EARLY * _FRAME if match[best] >= needed else None, enough

    def _same(self, microphone: np.ndarray, speakers: np.ndarray) -> np.ndarray:
        """The frames in which the microphone hears the speakers, whose sound is given as late as it hears them, with
        a little more at both ends."""
        loud = self._loud(speakers[_DRIFT:-_DRIFT])
        if not loud.any():
            return loud

        def together(a: np.ndarray, b: np.ndarray) -> np.ndarray:
            return np.convolve((a * b).reshape(-1, _FRAME).sum(axis=1) * loud, np.ones(5), "same")

        same = np.zeros_like(loud)
        for shift in range(2 * _DRIFT + 1):
            shifted = speakers[shift:shift + microphone.size]
            limit = _SAME * np.sqrt(together(microphone, microphone) * together(shifted, shifted) + 1e-12)
            same |= np.abs(together(microphone, shifted)) >= limit
        return loud & same


class _Recording:
    """The last seconds of one side, by the time they were recorded. Times are in samples."""

    def __init__(self) -> None:
        self._blocks: deque[tuple[int, np.ndarray]] = deque(maxlen=24)
        self.end = 0

    def add(self, now: float, block: np.ndarray) -> int:
        """Returns when the block started."""
        start = round(now * SAMPLE_RATE) - block.size
        if abs(start - self.end) <= _IN_STEP:
            start = self.end
        self.end = start + block.size
        self._blocks.append((start, block))
        return start

    def between(self, begin: int, end: int) -> np.ndarray:
        """Silence where nothing is known."""
        sound = np.zeros(end - begin, dtype=np.float32)
        for start, block in self._blocks:
            first, last = max(begin, start), min(end, start + block.size)
            if first < last:
                sound[first - begin:last - begin] = block[first - start:last - start]
        return sound


def _peaks(samples: np.ndarray) -> np.ndarray:
    return np.abs(samples).reshape(-1, _FRAME).max(axis=1)


def loud_frames(samples: np.ndarray, quiet: float) -> np.ndarray:
    return _peaks(samples) >= quiet


def speech_frames(samples: np.ndarray, quiet: float) -> np.ndarray:
    """The frames with some of a sound that lasts longer than a click, measured from its first to its last moment."""
    frames = np.zeros(samples.size // _FRAME, dtype=bool)
    at = np.flatnonzero(np.abs(samples) >= quiet)
    if at.size:
        ends = np.flatnonzero(np.diff(at) > _DIP * SAMPLE_RATE)
        for first, last in zip(at[np.append(0, ends + 1)], at[np.append(ends, -1)]):
            if last - first >= _CLICK * SAMPLE_RATE:
                frames[first // _FRAME:last // _FRAME + 1] = True
    return frames


def _joined(loud: np.ndarray, longest: int) -> np.ndarray:
    """The same, with True also in every gap of at most `longest` between two that are."""
    filled = loud.copy()
    at = np.flatnonzero(loud)
    for before, after in zip(at[:-1], at[1:]):
        if after - before - 1 <= longest:
            filled[before:after] = True
    return filled


def _spread(mask: np.ndarray, before: int, after: int) -> np.ndarray:
    """The same, with True also that many frames before and after each that is."""
    return np.convolve(mask, np.ones(before + 1 + after))[before:before + len(mask)] > 0


def _touching(sound: np.ndarray, later: np.ndarray) -> np.ndarray:
    """The parts of `later` that begin where `sound` ends, or at most 2 frames after that."""
    touching = np.zeros_like(later)
    edges = np.flatnonzero(np.diff(np.concatenate(([False], later, [False]))))
    for first, last in zip(edges[::2], edges[1::2]):
        touching[first:last] = sound[max(0, first - 3):first].any()
    return touching


def _lasting(loud: np.ndarray, gap: int, shortest: int) -> np.ndarray:
    """Without the sounds that are shorter than `shortest`. A gap of at most `gap` doesn't end a sound."""
    joined = _joined(loud, gap)
    edges = np.flatnonzero(np.diff(np.concatenate(([False], joined, [False]))))
    for first, last in zip(edges[::2], edges[1::2]):
        if loud[first:last].sum() < shortest:
            joined[first:last] = False
    return joined & loud
