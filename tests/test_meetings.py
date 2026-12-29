"""A meeting from the click on the pill to the saved file. Only the devices, the speech engine, the Mac, the library
that tells voices apart and the pill are pretended; the clock runs with the pretend sound."""

import dataclasses
import importlib
import socket
from datetime import datetime

import numpy as np
import pytest

from conftest import HOME, OWNER_DATA, OWNER_NOTES, caught
from local_wisper import config, dictionary
from local_wisper import meeting as meeting_module
from local_wisper import overlay, unfinished
from local_wisper.audio import SAMPLE_RATE
from local_wisper.echo import EchoFilter
from local_wisper.stt import Transcriber
from pretend import full_disk, me, noise, others, wait


def test_a_normal_meeting_from_start_to_saved_file(meetings):
    m = meetings()
    m.start()
    first, second, third = m.room.play(others("good morning shall we begin"), me("yes the launch is on Monday"),
                                       others("then I will tell the team"))
    wait(lambda: "yes the launch is on Monday" in m.saved())  # already on disk, in case of a crash
    m.stop()
    transcript = f"""\
**[{first}] Speaker 1:** good morning shall we begin

**[{second}] Me:** yes the launch is on Monday

**[{third}] Speaker 1:** then I will tell the team
"""
    assert m.saved() == f"""\
# Launch planning

_2026-03-02 10:00 · 1 min_

## Summary

The launch is on Monday.

## Transcript

{transcript}"""
    assert m.told == ["Meeting notes are ready"] and m.pill() == ["recording", "writing", "over"]
    assert m.mac.asked == [f"<transcript>\n{transcript}</transcript>"]  # the notes are made from all of it


def test_a_finished_meeting_is_in_the_window(meetings):
    m = meetings()
    m.start()
    assert m.opened == [""]
    times = m.room.play(others("good morning everyone here"), me("hello and thanks for coming"))
    m.stop()
    state = m.window("state")
    [listed] = state["meetings"]
    assert state["live"] is None and listed["title"] == "Launch planning" and state["lastFinished"] == listed["id"]
    shown = m.window("meeting", id=listed["id"])
    assert shown["notes"] == "## Summary\n\nThe launch is on Monday."
    assert shown["entries"] == [{"clock": times[0], "who": "Speaker 1", "text": "good morning everyone here"},
                                {"clock": times[1], "who": "Me", "text": "hello and thanks for coming"}]


def long_speech(words):
    return " ".join(f"word{i % 150}" for i in range(words))  # there are not enough tones for more different ones


def once(text):
    """A word that is cut in two by the end of a piece is heard in both."""
    words = text.split()
    return " ".join(word for before, word in zip([""] + words, words) if word != before)


# 0.3 seconds a word. Speech without a pause is cut when 22 seconds are waiting, so these end just before, at and after
# the first, second and third cut. 76 words is the case that lost its last two.
@pytest.mark.parametrize("words", [72, 73, 74, 75, 76, 77, 78, 84, 85, 136, 137, 138, 139, 140, 200, 201, 202, 203, 204, 211])
@pytest.mark.parametrize("side", [me, others])
def test_long_speech_without_a_pause_loses_no_words(meetings, words, side):
    m = meetings()
    m.start()
    [began] = m.room.play(side(long_speech(words)))
    m.stop()
    lines = m.lines()
    assert " ".join(text for _time, _who, text in lines) == long_speech(words)
    assert lines[0][0] == began and {who for _time, who, _text in lines} == {"Me" if side is me else "Speaker 1"}
    # Whisper hears no more than 30 seconds at once, makes things up from very short pieces, and must not get many.
    assert max(m.engine.pieces) < 22.5 and min(m.engine.pieces) >= 3
    assert len(m.engine.pieces) <= 1 + words * 0.3 / 19


@pytest.mark.parametrize("words", [5, 73, 74, 75, 76, 77, 137, 140])
@pytest.mark.parametrize("how", ["stop", "quit"])
def test_ending_a_meeting_in_the_middle_of_speech_loses_no_words(meetings, words, how):
    m = meetings()
    m.start()
    m.end_during_last_word(getattr(m, how), me(long_speech(words)))
    assert " ".join(text for _time, _who, text in m.lines()) == long_speech(words)


@pytest.mark.parametrize("seconds", [0.3, 0.6])
def test_a_knock_after_long_speech_adds_no_line(meetings, seconds):
    m = meetings()
    m.engine.noise = "Something made up."
    m.start()
    m.room.play(me(long_speech(76)), noise(seconds, at=30), noise(seconds, at=39.9))
    m.stop()
    assert " ".join(text for _time, _who, text in m.lines()) == long_speech(76)


def test_the_transcript_is_in_time_order_when_a_later_remark_is_written_down_first(meetings):
    m = meetings(meeting_mute_echo=False)
    m.room.headphones = True
    m.start()
    story = " ".join(f"story{i}" for i in range(40))  # 12 seconds, so this piece ends last
    long, short = m.room.play(others(story), me("sorry one question please", at=3))
    wait(lambda: m.window("state")["live"]["total"] == 2)
    assert [entry["who"] for entry in m.window("state")["live"]["entries"]] == ["Me", "Speaker 1"]
    m.stop()
    assert m.lines() == [(long, "Speaker 1", story), (short, "Me", "sorry one question please")]
    assert m.mac.asked == [f"<transcript>\n**[{long}] Speaker 1:** {story}\n\n"
                           f"**[{short}] Me:** sorry one question please\n</transcript>"]


# 1.8 and 1.5 seconds. The pretend speech engine writes words that start together in the order of the alphabet.
THEIRS, MINE = "we launch the new shop again", "no not on Monday please"
GAPS = [0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.45, 0.6, 0.85, 1, 1.3, 2]
# Seconds after the speakers' recording that the microphone hears the same. Below 0: before.
LATE = [-0.1, -0.05, 0, 0.05, 0.1, 0.2, 0.4, 0.5]
# If the owner starts before the microphone stops hearing the speakers, or less than this many seconds later, the two can't
# be told apart. Nothing of the owner may be lost, so the end of the other side's last word can then also be in "Me".
APART = 0.061


@pytest.fixture(params=[True, False], ids=["speakers first", "microphone first"])
def talk(meetings, request):
    """Plays several short talks in one meeting through speakers, whichever sound the app gets first. Each is a list of
    sounds, with times from the start of that talk. Gives the lines as (who, words)."""
    def play(late, *talks):
        m = meetings()
        m.room.speakers_first, m.room.echo_late = request.param, late
        m.start()
        # Far enough apart to get lines of their own, and not in step with the pieces the app records.
        m.room.play(*(dataclasses.replace(sound, at=0.35 + 13.13 * i + sound.at)
                      for i, sounds in enumerate(talks) for sound in sounds), rest=0.5)
        m.stop()
        return [(who, text) for _time, who, text in m.lines()]
    return play


@pytest.mark.parametrize("late", LATE)
def test_an_answer_after_any_pause_is_whole_and_in_its_place(talk, late):
    lines = talk(late, *([others(THEIRS, at=0), me(MINE, at=1.8 + gap)] for gap in GAPS))
    assert lines[::2] == [("Speaker 1", THEIRS)] * len(GAPS) and len(lines) == 2 * len(GAPS)
    for gap, line in zip(GAPS, lines[1::2]):
        can_have_both = late > 0 and gap < late + APART
        theirs = {word for word in line[1].split() if word not in MINE.split()}
        assert line[0] == "Me" and [word for word in line[1].split() if word not in theirs] == MINE.split(), gap
        assert theirs <= ({"shop", "again"} if late > 0.3 else {"again"} if can_have_both else set()) and (
            can_have_both or not theirs), gap


@pytest.mark.parametrize("late", LATE)
def test_what_the_owner_says_before_the_other_side_is_whole_and_in_its_place(talk, late):
    lines = talk(late, *([me(MINE, at=0), others(THEIRS, at=1.5 + gap)] for gap in GAPS))
    assert lines[1::2] == [("Speaker 1", THEIRS)] * len(GAPS) and len(lines) == 2 * len(GAPS)
    for gap, line in zip(GAPS, lines[::2]):
        can_have_both = late < 0 and gap < -late + APART  # here with the start of their first word
        assert line == ("Me", MINE) or can_have_both and line == ("Me", MINE + " we"), gap


@pytest.mark.parametrize("late", LATE)
def test_a_quick_answer_between_two_remarks(talk, late):
    lines = talk(late, [others(THEIRS, at=0), me(MINE, at=2.1), others("then we wait for next week", at=3.9)])
    [mine] = [text for who, text in lines if who == "Me"]
    # If the microphone still hears the end of the first remark when the answer begins, that end can be in it, as above.
    assert [word for word in mine.split() if late < 0.3 or word not in ("shop", "again")] == MINE.split()
    assert " ".join(text for who, text in lines if who != "Me") == THEIRS + " then we wait for next week"


@pytest.mark.parametrize("late", LATE)
def test_the_other_side_alone_is_never_me(talk, late):
    talks = [[others(f"a{i} b{i} c{i}", at=i * (0.9 + pause)) for i in range(4)]
             for pause in (0.1, 0.2, 0.3, 0.4, 0.5, 0.8, 1.2, 2)]
    lines = talk(late, *talks)
    assert "Me" not in {who for who, _text in lines}
    assert " ".join(text for _who, text in lines) == " ".join(sound.words for sounds in talks for sound in sounds)


@pytest.mark.parametrize("late", LATE)
def test_when_both_talk_at_once_the_owner_is_kept_from_where_the_other_side_stops(talk, late):
    """The words over the other side are left out, as Settings explains."""
    words = [f"mine{i}" for i in range(10)]
    over = (1, 2, 4, 5)  # words said before the other side stops
    lines = talk(late, *([others(THEIRS, at=0), me(" ".join(words), at=1.8 - 0.3 * n)] for n in over))
    assert lines[::2] == [("Speaker 1", THEIRS)] * len(over)
    for n, (who, text) in zip(over, lines[1::2], strict=True):
        theirs = {word for word in text.split() if word not in words}
        assert (who, [word for word in text.split() if word in words]) == ("Me", words[n:])
        assert theirs <= ({"shop", "again"} if late > 0.3 else {"again"} if late > 0 else set())  # as above


@pytest.mark.parametrize("late", LATE)
def test_when_the_other_side_talks_over_the_owner_the_words_before_that_are_kept(talk, late):
    words = [f"mine{i}" for i in range(12)]
    [mine] = [text for who, text in talk(late, [me(" ".join(words), at=0), others("oh I see", at=1.8)]) if who == "Me"]
    assert [word for word in mine.split() if word in words] == words[:6] + words[9:]
    assert set(mine.split()) - set(words) == ({"I", "see"} if late > 0.3 else {"see"} if late > 0 else {"oh"} if late < 0 else set())


@pytest.mark.parametrize("late", LATE)
@pytest.mark.parametrize("mine, theirs", [(0.2, 1), (1, 0.3), (0.2, 0.5)], ids=["quiet owner", "quiet others", "both"])
def test_nobody_has_to_be_as_loud_as_the_other(talk, late, mine, theirs):
    """The microphone hears a tenth of a second of quiet between the two."""
    lines = talk(late, *([me("I said no", at=0, volume=mine), others(THEIRS, at=1.0 + max(0, -late), volume=theirs),
                          me(MINE, at=2.9 + abs(late), volume=mine)] for _ in range(2)))
    assert [text for who, text in lines if who != "Me"] == [THEIRS] * 2
    assert " ".join(text for who, text in lines if who == "Me") == " ".join(["I said no", MINE] * 2)


@pytest.mark.parametrize("change", [-60, 3600, -3600], ids=["a minute back", "an hour on", "an hour back"])
@pytest.mark.parametrize("after", [1, 2, 3, 6])  # while they talk, just after it, while the owner talks, and in silence
def test_a_change_of_the_clock_loses_nothing_and_adds_nothing(meetings, change, after):
    m = meetings()
    m.start()
    m.room.play(others(THEIRS, at=0.3), me(MINE, at=2.4), rest=6)
    m.clock.change(change, after)
    m.room.play(others(THEIRS, at=0.3), me(MINE, at=2.4), rest=6)
    times = m.room.play(others(THEIRS, at=0.3), me(MINE, at=2.4))  # shown with the new time, as after a sleep
    m.stop()
    lines = m.lines()
    assert sorted((who, text) for _time, who, text in lines) == [("Me", MINE)] * 3 + [("Speaker 1", THEIRS)] * 3
    assert (times[0], "Speaker 1", THEIRS) in lines and (times[1], "Me", MINE) in lines


def test_after_the_clock_went_back_the_lines_stay_in_the_order_they_were_said(meetings):
    m = meetings()
    m.start()
    m.room.play(others(THEIRS, at=0.3), rest=6)
    m.clock.change(-60, 0)
    m.room.play(me(MINE, at=0.3), rest=6)
    m.stop()
    [(asked, *question), (answered, *answer)] = m.lines()
    assert question == ["Speaker 1", THEIRS] and answer == ["Me", MINE]
    assert answered < asked  # the times are still those of the PC's clock
    asked_mac = m.mac.asked[-1]
    assert asked_mac.index(THEIRS) < asked_mac.index(MINE)


def test_notes_written_again_keep_the_order_after_the_clock_went_back(meetings):
    m = meetings()
    m.mac.on = False
    m.start()
    m.room.play(others(THEIRS, at=0.3), rest=6)
    m.clock.change(-60, 0)
    m.room.play(me(MINE, at=0.3), rest=6)
    m.stop()
    lines = m.lines()
    m.mac.on = True
    assert m.write_again(m.files()[0].name) == ""
    wait(lambda: m.window("state")["notesAgain"]["status"] == "done", 10)
    assert m.lines() == lines and [who for _time, who, _text in lines] == ["Speaker 1", "Me"]
    assert m.mac.asked[-1].index(THEIRS) < m.mac.asked[-1].index(MINE)


def test_a_quick_answer_is_kept_with_the_microphone_that_replaces_the_chosen_one(meetings):
    m = meetings(microphone="Headset")
    m.room.microphones = {"microphone": "Laptop microphone", "headset": "Headset"}
    m.room.blocked = {"headset"}
    m.room.echo_late = 0.1
    m.start()
    m.room.play(others(THEIRS, at=0.35), me(MINE, at=0.35 + 1.8 + 0.2))
    m.stop()
    assert [(who, text) for _time, who, text in m.lines()] == [("Speaker 1", THEIRS), ("Me", MINE)]
    assert "Laptop microphone" in m.saved()


@pytest.mark.parametrize("seconds", [5.1, 8.1, 15, 30])
@pytest.mark.parametrize("volume", [0.2, 0.7, 1])
def test_long_speech_is_not_taken_for_the_noise_of_the_room(talk, seconds, volume):
    """The microphone hears one side without a pause, and then a word that is quieter or comes quickly."""
    long = long_speech(round(seconds / 0.3))
    length = 0.3 * len(long.split())
    lines = talk(0.05, [others(long, at=0), me(MINE, at=length + 0.3, volume=volume)])
    assert " ".join(text for who, text in lines if who == "Me") == MINE
    assert once(" ".join(text for who, text in lines if who != "Me")) == long


@pytest.mark.parametrize("seconds", [5.1, 8.1, 15, 30])
def test_the_quieter_end_of_the_owners_long_speech_is_kept_when_the_other_side_starts_at_once(talk, seconds):
    long = long_speech(round(seconds / 0.3))
    length = 0.3 * len(long.split())
    lines = talk(0, [me(long, at=0), me("cancel", at=length, volume=0.2), others(THEIRS, at=length + 0.3)])
    assert once(" ".join(text for who, text in lines if who == "Me")) == long + " cancel"


@pytest.mark.parametrize("seconds", [5.1, 15, 30])
@pytest.mark.parametrize("volume", [0.15, 0.3])
def test_a_quiet_end_is_kept_when_the_recording_began_with_a_held_sound(meetings, seconds, volume):
    """Pretend words are as steady as a long "mmm", and here no quiet moment comes before them."""
    long = long_speech(round(seconds / 0.3))
    length = 0.3 * len(long.split())
    m = meetings()
    m.room.already_plays(me(long, at=0), me("no", at=length + 0.25, volume=volume, length=0.2),
                         others(THEIRS, at=length + 0.45))
    m.start()
    m.room.play(others("bye now", at=3))
    m.stop()
    assert once(" ".join(text for _time, who, text in m.lines() if who == "Me")) == long + " no"


@pytest.mark.parametrize("change", [-3600, 3600])
def test_the_length_of_a_meeting_does_not_follow_the_clock(meetings, change):
    m = meetings()
    m.start()
    m.room.play(me(MINE, at=0.3), rest=60)
    m.clock.change(change, 0)
    m.room.play(me(MINE, at=0.3), rest=57)
    assert 115 < m.window("state")["live"]["seconds"] < 125
    m.stop()
    assert " · 2 min_" in m.files()[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("late", [0.2, 0.3, 0.4, 0.5])
def test_a_short_word_after_the_delay_of_the_speakers_changed_is_not_the_owners(meetings, late):
    m = meetings()
    m.room.echo_late = 0.03
    m.start()
    m.room.play(others(THEIRS, at=0.3), me("fine", at=3), rest=6)
    m.room.echo_late = late
    m.room.play(others("Friday", at=0.3, length=0.2), me("no I prefer next week", at=1.5), rest=6)
    m.stop()
    assert [text for _time, who, text in m.lines() if who == "Me"] == ["no I prefer next week"]


@pytest.mark.parametrize("filtered", [True, False], ids=["speakers", "headphones"])
@pytest.mark.parametrize("count, length, every", [(3, 0.05, 0.4), (8, 0.035, 0.09), (20, 0.05, 0.1), (12, 0.06, 0.3)])
@pytest.mark.parametrize("begin", [0.3, 0.307, 0.315])
def test_short_noises_are_no_line_however_many(meetings, filtered, count, length, every, begin):
    m = meetings(meeting_mute_echo=filtered)
    m.engine.noise = "Something made up."
    m.start()
    m.room.play(*(noise(length, at=begin + every * i) for i in range(count)))
    m.stop()
    assert m.files() == []


@pytest.mark.parametrize("filtered", [True, False], ids=["speakers", "headphones"])
@pytest.mark.parametrize("volume", [0.2, 1])
def test_a_short_answer_is_no_short_noise(meetings, filtered, volume):
    m = meetings(meeting_mute_echo=filtered)
    m.start()
    m.room.play(me("oh no", at=0.5, volume=volume))
    m.stop()
    assert [(who, text) for _time, who, text in m.lines()] == [("Me", "oh no")]


@pytest.mark.parametrize("filtered", [True, False], ids=["speakers", "headphones"])
def test_a_soft_word_with_only_short_loud_moments_is_kept(meetings, filtered):
    m = meetings(meeting_mute_echo=filtered)
    m.engine.noise = "yes"
    m.start()
    m.room.play(me("yes yes", at=0.55, volume=0.03), *(noise(0.045, at=at) for at in (0.55, 0.75, 0.95)))
    m.stop()
    assert len(m.lines()) == 1


def test_an_error_while_closing_the_devices_loses_nothing(meetings):
    m = meetings()
    m.room.fails_to_close = True
    m.start()
    m.room.play(others(THEIRS, at=0.3), me(MINE, at=2.4))
    m.stop()
    assert [(who, text) for _time, who, text in m.lines()] == [("Speaker 1", THEIRS), ("Me", MINE)]
    assert m.told == ["Meeting notes are ready"]


@pytest.mark.parametrize("part", ["_decide", "_is_known", "_find_late"])
def test_the_microphone_goes_on_when_the_filter_fails(meetings, monkeypatch, part):
    m = meetings()
    m.start()
    m.room.play(me("the first remark is long", at=0.3), rest=6)

    def fail(*_args):
        raise ValueError("made up")

    monkeypatch.setattr(EchoFilter, part, fail)
    m.room.play(me("and this is the second", at=0.3), rest=6)
    m.room.play(me("then comes the third", at=0.3))
    m.stop()
    assert [text for _time, who, text in m.lines()] == [
        "the first remark is long", "and this is the second", "then comes the third"]
    assert m.app.meeting is None and m.told == ["Meeting notes are ready"]


def test_what_stays_for_the_next_piece_is_not_more_sure_than_before(meetings, monkeypatch):
    """The first 19 seconds are the owner's. The rest may be from the speakers, and is no line of its own."""
    given = []

    class Unsure(EchoFilter):
        def _decide(self, time, block):
            given.append(np.abs(block).max() > 0.012)
            return block, 0 < sum(given) <= 60, 0 < sum(given) <= 60

    monkeypatch.setattr(meeting_module, "EchoFilter", Unsure)
    m = meetings()
    m.engine.noise = "Something made up."
    m.start()
    m.room.play(noise(22.8, at=0.3))
    m.stop()
    assert len(m.lines()) == 1


@pytest.mark.parametrize("before", [[], [others(THEIRS, at=0)]], ids=["alone", "after the other side"])
@pytest.mark.parametrize("filtered", [True, False], ids=["speakers", "headphones"])
def test_key_clicks_are_no_line(meetings, before, filtered):
    m = meetings(meeting_mute_echo=filtered)
    m.room.headphones = not filtered
    m.engine.noise = "Something made up."
    m.start()
    m.room.play(*before, others("one two three four", at=12), *(noise(0.035, at=1.9 + 0.31 * i) for i in range(21)))
    m.stop()
    assert "Me" not in [who for _time, who, _text in m.lines()]


def test_walls_that_ring_after_the_other_side_are_no_line_and_not_the_start_of_an_answer(meetings):
    """A short noise right after each remark doesn't sound like the speakers, so it is kept, but only for an answer."""
    m = meetings()
    m.engine.noise = "Something made up."
    m.start()
    remarks = [others(f"a{i}", at=1.2 * i) for i in range(12)]
    ringing = [noise(0.3, at=1.2 * i + 0.3) for i in range(12)]
    *_others, began = m.room.play(*remarks, *ringing, me(MINE, at=15.6))  # 1.8 seconds after the last ringing
    m.stop()
    assert [(time, text) for time, who, text in m.lines() if who == "Me"] == [(began, MINE)]


def test_answers_are_sent_to_the_speech_engine_in_as_few_pieces_as_before(talk, meetings, monkeypatch):
    sizes = []
    send = Transcriber.transcribe_meeting
    monkeypatch.setattr(Transcriber, "transcribe_meeting", lambda self, sound: sizes.append(sound.size) or send(self, sound))
    talk(0.1, *([others(THEIRS, at=0), me(MINE, at=2.1)] for _ in range(8)))
    assert len(sizes) == 16 and sorted(sizes)[2] >= 5 * SAMPLE_RATE  # one for each remark; stopping ends the last two


def test_the_microphone_goes_on_when_the_speakers_cannot_be_recorded(meetings):
    m = meetings()
    m.room.unplugged.add("speakers")
    m.start()
    m.room.play(me(MINE))
    m.stop()
    assert [(who, text) for _time, who, text in m.lines()] == [("Me", MINE)]


def test_the_microphone_is_ignored_while_the_speakers_play(meetings):
    m = meetings()
    m.start()
    theirs, _over_them, mine = m.room.play(
        others("we will move the launch to next week"), me("no that is wrong", at=0.6),
        me("fine then next week it is", at=5.1))
    m.stop()
    # Not twice, although the microphone heard it too, and without what was said over it, as Settings explains.
    assert m.lines() == [(theirs, "Speaker 1", "we will move the launch to next week"),
                         (mine, "Me", "fine then next week it is")]


def test_without_that_setting_and_without_headphones_the_other_side_is_heard_twice(meetings):
    """Shows that the pretend microphone really hears the speakers, so that the test above proves something."""
    m = meetings(meeting_mute_echo=False)
    m.start()
    m.room.play(others("we will move the launch"))
    m.stop()
    assert sorted((who, text) for _time, who, text in m.lines()) == [
        ("Me", "we will move the launch"), ("Speaker 1", "we will move the launch")]


@pytest.mark.parametrize("sound, made_up", [(None, ""), (noise(0.6), "Thank you."), (noise(3), ""),
                                            (noise(3), "Thank you.")],
                         ids=["silence", "a knock", "noise", "noise that Whisper takes for words"])
def test_a_meeting_without_speech_leaves_no_file(meetings, sound, made_up):
    m = meetings()
    m.engine.noise = made_up
    m.start()
    if sound:
        m.room.play(sound)
    m.stop()
    assert m.told == ["Meeting ended: no speech was captured"] and m.files() == []
    assert m.window("state")["meetings"] == [] and m.pill()[-1] == "over" and m.mac.asked == []
    m.start()  # and the next one works
    m.room.play(me("now we do say something"))
    m.stop()
    assert [text for _time, _who, text in m.lines()] == ["now we do say something"]


def test_a_meeting_while_the_mac_is_off_keeps_the_transcript(meetings):
    m = meetings()
    m.mac.on = False
    m.start()
    [mine] = m.room.play(me("the launch is on Monday"))
    m.stop()
    assert m.told == ["Transcript saved, but the notes failed: The clean-up computer isn't answering"]
    assert m.lines() == [(mine, "Me", "the launch is on Monday")]
    [listed] = m.window("state")["meetings"]
    shown = m.window("meeting", id=listed["id"])
    assert listed["title"] == "Meeting" and shown["notes"] == "" and len(shown["entries"]) == 1


def test_quitting_during_a_meeting_still_saves_it(meetings):
    m = meetings()
    m.start()
    times = m.room.play(others("one last thing before we go"), me("the launch is on Monday"))
    m.quit()
    # The program ends here, so everything must be done by now.
    assert m.lines() == [(times[0], "Speaker 1", "one last thing before we go"),
                         (times[1], "Me", "the launch is on Monday")]
    assert m.saved().startswith("# Launch planning\n")


TEN = datetime(2026, 3, 2, 10, 0).timestamp()  # when the pretend clock starts
FIRST, SECOND = "2026-03-02 1000 meeting.md", "2026-03-02 1000 (2) meeting.md"


def hold_meeting(m, *sounds):
    m.start()
    if sounds:
        m.room.play(*sounds)
    m.stop()


def test_two_meetings_in_the_same_minute_both_stay(meetings):
    m = meetings()
    hold_meeting(m, others("the launch is on Monday"))
    before = m.saved()
    m.mac.notes = "# Budget\n\n## Summary\n\nIt is too high."
    hold_meeting(m, others("the budget is too high"))
    assert m.clock.time() < TEN + 60 and m.told == ["Meeting notes are ready"] * 2
    assert [path.name for path in m.files()] == sorted([FIRST, SECOND])
    assert (m.folder / FIRST).read_text(encoding="utf-8") == before

    state = m.window("state")
    for listed in state["meetings"]:
        assert listed.pop("saved")
    assert state["meetings"] == [{"id": SECOND, "title": "Budget", "when": TEN, "pieces": 0},
                                 {"id": FIRST, "title": "Launch planning", "when": TEN, "pieces": 0}]
    assert state["lastFinished"] == SECOND
    for name, title, words in ((FIRST, "Launch planning", "the launch is on Monday"),
                               (SECOND, "Budget", "the budget is too high")):
        shown = m.window("meeting", id=name)
        assert (shown["title"], shown["when"]) == (title, TEN)
        assert [entry["text"] for entry in shown["entries"]] == [words]
        asked = m.ask("meeting", id=name, question="What was said?")
        assert words in asked and "Mon 2026-03-02 10:00" in asked
    asked = m.ask("all", question="What was said?")
    assert "the launch is on Monday" in asked and "the budget is too high" in asked

    m.name(SECOND, "Speaker 1", "Ben")
    assert m.window("meeting", id=SECOND)["entries"][0]["who"] == "Ben"
    assert (m.folder / FIRST).read_text(encoding="utf-8") == before


def test_a_meeting_without_speech_does_not_take_another_ones_file_away(meetings):
    m = meetings()
    hold_meeting(m, me("the launch is on Monday"))
    before = m.saved()
    hold_meeting(m)
    assert m.told[-1] == "Meeting ended: no speech was captured" and m.saved() == before


def test_a_meeting_that_cannot_start_leaves_no_file(meetings, monkeypatch):
    m = meetings()
    hold_meeting(m, me("the launch is on Monday"))
    before = m.saved()
    monkeypatch.setattr(m.room, "default_microphone", lambda: 1 / 0)
    monkeypatch.setattr(m.room, "default_speaker", lambda: 1 / 0)
    m.app._on_action("meeting")
    assert m.window("state")["live"] is None and m.saved() == before
    assert ("error", ("Couldn't start the meeting recording",), {"retry": False}) in m.app.overlay.calls


@pytest.mark.parametrize("room", [0, 10], ids=["nothing written", "a few letters written"])
def test_a_meeting_whose_file_cannot_be_written_leaves_none(meetings, monkeypatch, room):
    m = meetings()
    with monkeypatch.context() as patch:
        full_disk(patch, room)
        m.app._on_action("meeting")
    assert m.errors() == ["Couldn't start the meeting recording"]
    assert m.files() == [] and m.window("state")["meetings"] == []


def test_the_back_up_place_never_loses_a_meeting_either(meetings, tmp_path):
    m = meetings()
    data = tmp_path / "data"
    for i, words in enumerate(("the launch is on Monday", "the budget is too high"), 1):
        m.start()
        m.room.play(me(words))
        m.folder.rename(tmp_path / f"unplugged {i}")
        m.folder.write_text("in the way")  # so the folder can't be made again either
        m.stop()
        m.folder.unlink()
    assert m.clock.time() < TEN + 60
    assert m.told == [f"The notes folder can't be written. The transcript is in {data / name}"
                      for name in (FIRST, SECOND)]
    assert "the launch is on Monday" in (data / FIRST).read_text(encoding="utf-8")
    assert "the budget is too high" in (data / SECOND).read_text(encoding="utf-8")
    assert sorted(path.name for path in data.glob("*meeting*")) == sorted([FIRST, SECOND])


def test_a_back_up_that_is_cut_short_is_kept(meetings, monkeypatch, tmp_path):
    m = meetings()
    m.start()
    m.room.play(others("the launch is on Monday"), me("then I tell the press"))
    m.folder.rename(tmp_path / "unplugged")
    m.folder.write_text("in the way")
    full_disk(monkeypatch, room=110)  # the first line fits, the second does not
    m.stop()
    kept = tmp_path / "data" / FIRST
    assert m.told == [f"The meeting could not be saved whole. The first part of the transcript is in {kept}"]
    assert "the launch is on Monday" in kept.read_text(encoding="utf-8")


OLD = """\
# Old plans

_2025-11-05 09:30 · 12 min_

## Summary

Speaker 1 books a room.

## Transcript

**[09:30:10] Speaker 1:** we need a room

**[09:30:15] Me:** yes we do
"""


def test_meetings_from_before_keep_working(meetings):
    m = meetings()
    m.folder.mkdir(parents=True)
    old, newer = "2025-11-05 0930 meeting.md", "2026-03-02 0959 meeting.md"
    for name in (old, newer, FIRST):
        (m.folder / name).write_text(OLD, encoding="utf-8")
    hold_meeting(m, me("the launch is on Monday"))  # in the same minute as the last of them
    assert [path.read_text(encoding="utf-8") for path in m.files() if path.name != SECOND] == [OLD] * 3
    listed = m.window("state")["meetings"]
    assert [meeting["id"] for meeting in listed] == [SECOND, FIRST, newer, old]
    assert listed[-1].pop("saved")
    assert listed[-1] == {"id": old, "title": "Old plans", "when": datetime(2025, 11, 5, 9, 30).timestamp(), "pieces": 0}
    assert "we need a room" in m.ask("meeting", id=old, question="What was said?")
    assert m.ask("all", question="What was said?").count("we need a room") == 3
    m.name(old, "Speaker 1", "Ann")
    assert (m.folder / old).read_text(encoding="utf-8") == OLD.replace("Speaker 1", "Ann")


def test_many_meetings_in_one_minute_are_listed_newest_first(meetings):
    m = meetings()
    m.folder.mkdir(parents=True)
    names = [FIRST, *(f"2026-03-02 1000 ({i}) meeting.md" for i in range(2, 12))]
    for name in names:
        (m.folder / name).write_text(OLD, encoding="utf-8")
    (m.folder / "2026-03-02 1000 (x) meeting.md").write_text(OLD, encoding="utf-8")  # not one of ours
    assert [meeting["id"] for meeting in m.window("state")["meetings"]] == names[::-1]


def test_everything_is_kept_in_the_pretend_home(meetings, tmp_path):
    for path in (config.DATA_DIR, config.HISTORY_FILE, config.LOG_FILE, dictionary.DICTIONARY_FILE, unfinished.FOLDER,
                 overlay._POSITION_FILE):
        assert HOME in path.parents or tmp_path in path.parents
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))
    m.stop()
    [path] = m.files()
    assert tmp_path in path.parents and meeting_module.notes_folder(m.app.cfg) == path.parent


@pytest.mark.parametrize("folder, name", [(OWNER_DATA, "made up.txt"), (OWNER_NOTES, "made up.txt"),
                                          (config.PROJECT_DIR, ".env"), (HOME.parent, ".env")],
                         ids=["data", "notes", "keys", "keys in a copy under Temp"])
def test_the_owners_own_folders_are_out_of_reach(folder, name):
    """The guard in conftest.py watches every test. It refuses before Windows is asked."""
    made_up = folder / "no such folder" / name
    for attempt in (made_up.read_text, lambda: made_up.write_text("x"), made_up.unlink, made_up.mkdir,
                    lambda: list(made_up.iterdir())):
        with pytest.raises(PermissionError, match="A test may not"):
            attempt()
    assert len(caught) == 5
    caught.clear()


def test_the_network_the_running_app_and_the_real_microphone_are_out_of_reach():
    for attempt in (lambda: socket.create_connection(("mac.example", 443), 1),
                    lambda: socket.create_connection(("192.0.2.1", 443), 1),
                    lambda: socket.create_connection(("127.0.0.1", 13305), 1),  # the owner's speech engine
                    lambda: socket.create_connection(("127.0.0.1", 13377), 1),  # the owner's running app
                    lambda: importlib.import_module("soundcard")):
        with pytest.raises(PermissionError, match="A test may not"):
            attempt()
    assert len(caught) == 5
    caught.clear()
