"""The other side's voice in the microphone, with made-up voices in a made-up room: closer to speech than the tones of
the pretend meeting, but not a proof for real voices, rooms and speakers."""

import numpy as np
import pytest

from local_wisper.audio import SAMPLE_RATE
from local_wisper.echo import EchoFilter

BLOCK = round(0.3 * SAMPLE_RATE)
QUIET = 0.012
NOW = 1.7e9


def speech(seconds, pitch, seed):
    """Syllables with a gliding pitch and a sound of their own, without pauses."""
    rng = np.random.default_rng(seed)
    parts = []
    while sum(map(len, parts)) < seconds * SAMPLE_RATE:
        moment = np.arange(round(rng.uniform(0.12, 0.25) * SAMPLE_RATE)) / SAMPLE_RATE
        phase = 2 * np.pi * np.cumsum(pitch * rng.uniform(0.8, 1.2) * (1 + rng.uniform(-1, 1) * moment)) / SAMPLE_RATE
        formants = rng.uniform((300, 900, 2200), (800, 2200, 3200))
        syllable = sum(sum(np.exp(-((k * pitch - f) / 150) ** 2) for f in formants) * np.sin(k * phase + rng.uniform(0, 6))
                       for k in range(1, 25))
        parts.append(syllable / np.abs(syllable).max() * (0.3 + 0.7 * np.sin(np.pi * moment / moment[-1])))
    return 0.4 * np.concatenate(parts)[:round(seconds * SAMPLE_RATE)]


def in_room(sound, late, loud=0.3, ring=0.3):
    """What a microphone hears of it: later, softer, and with the walls."""
    rng = np.random.default_rng(5)
    walls = rng.normal(size=round(ring * SAMPLE_RATE)) * 10 ** (-3 * np.linspace(0, 1, round(ring * SAMPLE_RATE)))
    walls *= 0.7 / np.sqrt(np.sum(walls ** 2))
    walls[0] = 1
    return np.concatenate([np.zeros(round(late * SAMPLE_RATE)), loud * np.convolve(sound, walls)])


def at(seconds, sound, length):
    placed = np.zeros(round(length * SAMPLE_RATE))
    start = round(seconds * SAMPLE_RATE)
    placed[start:start + len(sound)] = sound[:len(placed) - start]
    return placed


def filtered(speakers, microphone, behind=0.0, jitter=0.0):
    """Both sides as two devices give them: not in step, `behind` seconds apart, and not exactly on time."""
    rng = np.random.default_rng(3)
    echo, shift = EchoFilter(QUIET), round(behind * SAMPLE_RATE)
    noise = rng.normal(size=len(microphone)) * 0.001
    calls = [(end / SAMPLE_RATE + rng.uniform(0, jitter), mine, sound[end - BLOCK:end].astype(np.float32))
             for mine, sound, first in ((False, speakers, BLOCK), (True, microphone + noise, BLOCK + shift))
             for end in range(first, len(sound) + 1, BLOCK)]
    parts, waits = [], []
    for now, mine, block in sorted(calls, key=lambda call: call[0]):
        if not mine:
            echo.speakers(now, block)
            continue
        decided = echo.microphone(now, now, block)
        parts += decided
        waits += [now - part.start for part in decided]
    echo.speakers_gone()
    parts += echo.rest(wait=True)
    left = np.concatenate([np.zeros(shift), *(part.sound for part in parts)])
    return left, parts, waits


def loud_seconds(sound):
    return np.sum(np.abs(sound[:len(sound) // 320 * 320]).reshape(-1, 320).max(axis=1) >= QUIET) * 0.02


@pytest.mark.parametrize("late", [0, 0.05, 0.1, 0.2])
@pytest.mark.parametrize("behind", [0, 0.07, 0.29])
def test_answers_are_kept_and_the_other_side_is_not(late, behind):
    for seed, gap in enumerate([0, 0.05, 0.1, 0.2, 0.3, 0.5, 1, 2]):
        theirs, mine = speech(2.5, 110, seed), speech(1.5, 190, 50 + seed)
        begin = 0.5 + 2.5 + gap
        answer = at(begin, mine, 7)
        heard = at(0.5, in_room(theirs, late), 7) + answer
        left, _parts, _waits = filtered(at(0.5, theirs, 7), heard, behind, jitter=0.03)
        begin = round(begin * SAMPLE_RATE)
        said = np.abs(answer[begin:begin + len(mine)]) >= QUIET
        assert np.mean(left[begin:begin + len(mine)][said] == 0) < 0.02, gap
        assert loud_seconds(left[:round(2.9 * SAMPLE_RATE)]) == 0, gap  # while they talk
        if gap >= 0.3:  # the end of their last word is gone too
            assert loud_seconds(left[round(3.0 * SAMPLE_RATE):begin]) <= 0.1, gap


@pytest.mark.parametrize("late", [0, 0.05, 0.2, 0.4, 0.5])
def test_the_other_side_alone_leaves_nothing_that_is_surely_the_owner(late):
    theirs = np.concatenate([part for i, pause in enumerate((0.1, 0.2, 0.3, 0.5, 0.8, 1.5))
                             for part in (speech(1.5, 110, i), np.zeros(round(pause * SAMPLE_RATE)))])
    length = len(theirs) / SAMPLE_RATE + 1
    # The walls can still ring a little in a pause. That is not sent to the speech engine without something surer.
    left, parts, _waits = filtered(at(0, theirs, length), at(0, in_room(theirs, late), length))
    assert loud_seconds(left) < 0.9 and not any(part.own for part in parts)


@pytest.mark.parametrize("behind", [0, 0.07, 0.29])
def test_the_microphone_waits_less_than_a_second(behind):
    sound = speech(6, 190, 1)
    _left, parts, waits = filtered(np.zeros(len(sound)), sound, behind, jitter=0.03)
    assert max(waits) < 0.65 and all(part.own for part in parts[1:-1])


@pytest.mark.parametrize("gone, behind", [(False, 8), (True, 1)], ids=["silent", "gone"])
def test_the_microphone_does_not_wait_long_for_speakers_that_give_nothing(gone, behind):
    echo = EchoFilter(QUIET)
    if gone:
        echo.speakers_gone()
    sound = speech(6, 190, 1).astype(np.float32)
    parts = [part for end in range(BLOCK, len(sound) + 1, BLOCK)
             for part in echo.microphone(end / SAMPLE_RATE, NOW, sound[end - BLOCK:end])]
    assert len(parts) == 20 - behind
    echo.speakers_gone()
    parts += echo.rest(wait=True)
    assert np.array_equal(np.concatenate([part.sound for part in parts]), sound)


@pytest.mark.parametrize("late", [0.05, 0.2, 0.4])
@pytest.mark.parametrize("volume", [0.12, 1, 2])
def test_a_quiet_or_loud_owner_right_beside_the_other_side(late, volume):
    """Their voice as the microphone hears it ends just before the owner's begins, and the reverse at the start."""
    before, theirs, after = speech(0.9, 190, 7), speech(2.5, 110, 8), speech(1.5, 190, 9)
    own = volume * (at(1.0, before, 8) + at(4.5 + late, after, 8))
    left, _parts, _waits = filtered(at(1.95, theirs, 8), own + at(1.95, in_room(theirs, late, loud=0.6, ring=0.05), 8))
    said = np.abs(own[:len(left)]) >= QUIET
    assert np.mean(left[said] == 0) < 0.03


def test_a_very_short_word_that_the_microphone_hears_late_is_not_the_owners():
    """It is over before the microphone hears it, so the two don't touch. And the devices have drifted a little apart
    since the app learned how late that is."""
    word, before = at(3, speech(0.12, 110, 4), 9), at(0.3, speech(1.5, 110, 5), 9)
    mine = at(3.5, speech(1.5, 190, 6), 9)
    left, _parts, _waits = filtered(word + before, at(0, in_room(before, 0.2, ring=0.05), 9)
                                    + at(0, in_room(word, 0.2004, ring=0.05), 9) + mine)
    assert loud_seconds(left[:round(3.5 * SAMPLE_RATE)]) <= 0.04
    assert np.mean(left[np.abs(mine[:len(left)]) >= QUIET] == 0) < 0.02


@pytest.mark.parametrize("times", ["stands still", "goes back", "jumps on", "random"])
def test_whatever_the_times_say_little_waits_and_nothing_is_lost(times):
    rng, echo, given, back = np.random.default_rng(2), EchoFilter(QUIET), [], []
    for i in range(200):
        now = {"stands still": 5.0, "goes back": 1e4 - i, "jumps on": 3600.0 * i, "random": rng.uniform(0, 1e5)}[times]
        echo.speakers(now + 50, np.zeros(BLOCK, dtype=np.float32))
        given.append(rng.uniform(-0.1, 0.1, BLOCK).astype(np.float32))
        back += echo.microphone(now, i, given[-1])
        assert i + 1 - len(back) <= 8
    back += echo.rest(wait=False)
    assert [part.start for part in back] == list(range(200))
    assert all(np.array_equal(part.sound, block) for part, block in zip(back, given))


@pytest.mark.parametrize("late", [0, 0.2, 0.5])
def test_the_noise_of_the_room_is_not_the_owner_but_an_answer_in_it_is(late):
    theirs = np.concatenate([part for i in range(5) for part in (speech(1.5, 110, i), np.zeros(round(0.8 * SAMPLE_RATE)))])
    room = np.random.default_rng(4).normal(size=16 * SAMPLE_RATE) * 0.006  # always louder than what counts as sound
    heard = at(0.3, in_room(theirs, late), 16) + room
    _left, parts, _waits = filtered(at(0.3, theirs, 16), heard)
    until = 0.3 + 5 * 2.3 - 0.8  # then the microphone is theirs for one more second
    assert not any(part.own for part in parts if 0.4 < part.start < until + 0.9)  # the first block came before
    answer = at(until + max(0.1, late), speech(1.5, 190, 9), 16)
    left, parts, _waits = filtered(at(0.3, theirs, 16), heard + answer)
    assert np.mean(left[np.abs(answer[:len(left)]) >= 0.1] == 0) < 0.02
    assert late > 0.2 or any(part.own for part in parts if until < part.start < until + 0.9)


def test_the_owners_last_sound_is_kept_when_the_microphone_hears_the_speakers_early():
    """The two overlap. That can't be told apart, so it stays."""
    theirs = at(1, speech(2, 110, 1), 9) + at(5, speech(2, 110, 2), 9)
    heard = in_room(theirs, 0, loud=0.6)
    heard = np.append(heard[round(0.1 * SAMPLE_RATE):], np.zeros(round(0.1 * SAMPLE_RATE)))[:theirs.size]
    mine = 0.12 * at(4, speech(1, 190, 3), 9)
    left, _parts, _waits = filtered(theirs, heard + mine)
    assert np.mean(left[np.abs(mine[:len(left)]) >= QUIET] == 0) < 0.02


def held(seconds, pitch, rng):
    """A long "mmm": as loud and as high all the time."""
    moment = np.arange(round(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return 0.4 * sum(np.sin(2 * np.pi * k * pitch * moment + rng.uniform(0, 6)) / k ** 2 for k in range(1, 6))


def test_no_sound_is_lost_that_ignoring_the_microphone_while_they_talk_would_keep():
    """Random meetings, against the simplest rule: no microphone from their first sound until a second after the last."""
    lost, kept = {}, 0
    for seed in range(60):
        rng = np.random.default_rng(seed)
        length = 12
        sides, turn, now = np.zeros((2, length * SAMPLE_RATE)), int(rng.integers(2)), rng.choice([0, rng.uniform(0, 1)])
        loudness = np.exp(rng.uniform(np.log(0.05), 0))
        while now < length - 0.3:
            seconds = min(length - now, rng.choice([rng.uniform(0.15, 0.6), rng.uniform(0.6, 5)]))
            make = held if rng.random() < 0.35 else speech
            sound = make(seconds, (110, 190)[turn], rng if make is held else int(rng.integers(1000)))
            volume = max(0.05, loudness * rng.choice([1, 0.3])) if turn else rng.uniform(0.2, 1)
            sides[turn] += at(now, volume * sound, length)
            now += seconds + rng.choice([0, rng.uniform(0, 0.5), rng.uniform(0.5, 3)])
            turn = turn if rng.random() < 0.25 else 1 - turn
        theirs, mine = sides
        heard = mine + rng.choice([0, 0.3, 0.6]) * at(rng.choice([0, 0.1, 0.4]), theirs, length)
        steady = rng.normal(size=heard.size) * rng.choice([0, 0.006, 0.015])  # a noise that begins or stops
        steady[slice(None, heard.size // 2) if rng.random() < 0.5 else slice(heard.size // 2, None)] = 0
        left, _parts, _waits = filtered(theirs, heard + steady)
        ends = np.flatnonzero(np.abs(theirs).reshape(-1, BLOCK).max(axis=1) >= QUIET)
        ignored = np.array([any(0 <= (block - end) * 0.3 < 1 for end in ends) for block in range(theirs.size // BLOCK)])
        wanted = loud_moments(mine) & ~np.repeat(ignored, BLOCK // 320)
        kept += wanted.sum()
        if (missing := np.flatnonzero(wanted & ~left.reshape(-1, 320).any(axis=1))).size:
            lost[seed] = missing * 0.02
    assert lost == {} and kept > 5000


def loud_moments(sound):
    return np.abs(sound).reshape(-1, 320).max(axis=1) >= QUIET
