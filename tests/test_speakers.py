"""Speaker names, from pretend voices in the speakers to the saved file. The app's own code decides which voices are the
same. This doesn't prove that real voices are told apart."""

import httpx
import pytest

from local_wisper import diarize
from pretend import me, others, voice, wait

ANN, BEN, CAM = voice(0), voice(90), (0.0, 0.0, 1.0)
# The first two times Ann speaks she sounds like two people. The third is close enough to the first to show, once the
# meeting is over, that all three are one voice.
ANN_AT_FIRST, ANN_LATER, ANN_IN_BETWEEN = voice(0), voice(65), voice(30)
SPLIT = [(ANN_AT_FIRST, "good morning shall we begin"), (ANN_LATER, "the launch is on Monday"),
         (ANN_IN_BETWEEN, "and we tell the press")]


def say(m, *turns):
    """Everybody in turn, far enough apart that each gets a line of their own. Returns when all lines are there."""
    before = m.window("state")["live"]["total"]
    m.room.play(*(others(words, at=6 * i, voice=who) for i, (who, words) in enumerate(turns)), rest=6)
    wait(lambda: m.window("state")["live"]["total"] == before + len(turns), 10)


def live(m, since=0):
    """The lines in one answer to the window during a meeting: (who, words), with the names in that same answer. The
    window asks only for the lines after those it has: `since`."""
    state = m.window("state", since=since)["live"]
    return [(state["aliases"].get(entry["who"], entry["who"]), entry["text"]) for entry in state["entries"]]


def said(m):
    return [(who, text) for _time, who, text in m.lines()]


def test_voices_are_numbered_in_order_of_appearance(meetings):
    m = meetings()
    m.start()
    say(m, (ANN, "good morning shall we begin"), (BEN, "yes we are all here"), (CAM, "sorry I am late today"),
        (BEN, "no problem at all Cam"), (ANN, "then let us start now"))
    m.room.play(me("the launch is on Monday"))
    m.stop()
    assert said(m) == [
        ("Speaker 1", "good morning shall we begin"), ("Speaker 2", "yes we are all here"),
        ("Speaker 3", "sorry I am late today"), ("Speaker 2", "no problem at all Cam"),
        ("Speaker 1", "then let us start now"), ("Me", "the launch is on Monday")]
    assert not diarize.model_dir().exists()  # where the real model would be downloaded to


def test_a_voice_that_was_split_in_two_is_merged_at_the_end(meetings):
    m = meetings()
    m.start()
    say(m, *SPLIT, (CAM, "I will write to them"))
    assert [who for who, _text in live(m)] == ["Speaker 1", "Speaker 2", "Speaker 1", "Speaker 3"]
    m.stop()
    assert said(m) == [("Speaker 1", text) for _who, text in SPLIT] + [("Speaker 2", "I will write to them")]


def test_a_name_given_during_the_meeting_is_on_later_lines_and_in_the_saved_file(meetings):
    m = meetings()
    m.start()
    say(m, (ANN, "good morning shall we begin"), (BEN, "yes we are all here"))
    m.name(m.window("state")["live"]["id"], "Speaker 2", "Ben")
    answer = m.window("state", since=2)["live"]
    assert answer["entries"] == [] and answer["aliases"] == {"Speaker 2": "Ben"}  # for the lines it has already
    say(m, (BEN, "the launch is on Monday"), (ANN, "then I tell the press"))
    expected = [("Speaker 1", "good morning shall we begin"), ("Ben", "yes we are all here"),
                ("Ben", "the launch is on Monday"), ("Speaker 1", "then I tell the press")]
    assert live(m, since=2) == expected[2:] and live(m) == expected
    wait(lambda: "Ben:** the launch is on Monday" in m.saved())  # already on disk, in case of a crash
    m.stop()
    assert said(m) == expected
    assert "Ben:** the launch is on Monday" in m.mac.asked[-1]  # so the notes can use the name


@pytest.mark.parametrize("names, kept", [
    ({"Speaker 1": "Ann"}, "Ann"), ({"Speaker 2": "Ann"}, "Ann"), ({"Speaker 1": "Ann", "Speaker 2": "Eve"}, "Ann"),
], ids=["the voice that stays", "the voice that is merged into it", "both: the first stays"])
def test_a_name_survives_merging(meetings, names, kept):
    m = meetings()
    m.start()
    say(m, *SPLIT, (CAM, "I will write to them"))
    for old, new in {**names, "Speaker 3": "Cam"}.items():
        m.name(m.window("state")["live"]["id"], old, new)
    m.stop()
    assert said(m) == [(kept, text) for _who, text in SPLIT] + [("Cam", "I will write to them")]


def test_a_speaker_can_be_renamed_in_a_saved_meeting(meetings):
    m = meetings()
    m.mac.notes = "# Launch planning\n\n## Action items\n\n- Speaker 2 tells the press.\n- Speaker 1 books a room."
    m.start()
    say(m, (ANN, "good morning Speaker 2 is here"), (BEN, "then I tell the press"))
    m.stop()
    before = m.saved()
    [listed] = m.window("state")["meetings"]
    m.name(listed["id"], "Speaker 2", "Ben")
    # Only the name changes, also in the notes. What was said stays as it was said.
    assert m.saved() == before.replace("- Speaker 2", "- Ben").replace("Speaker 2:**", "Ben:**")
    shown = m.window("meeting", id=listed["id"])
    assert [entry["who"] for entry in shown["entries"]] == ["Speaker 1", "Ben"]


def no_model():
    raise httpx.ConnectError("no internet")


@pytest.mark.parametrize("problem", ["no model", "library fails", "turned off", "too short"])
def test_voices_that_cannot_be_told_apart_are_others(meetings, monkeypatch, problem):
    m = meetings(meeting_speakers=problem != "turned off")
    if problem == "no model":
        monkeypatch.setattr(diarize, "ensure_model", no_model)
    m.voices.fail = problem == "library fails"
    turns = [(ANN, "launch on Monday"), (BEN, "no on Tuesday")]  # 0.9 seconds each
    if problem != "too short":
        turns = [(who, words + " if we can") for who, words in turns]
    m.start()
    say(m, *turns)
    m.stop()
    assert said(m) == [("Others", words) for _who, words in turns]
    assert m.told == ["Meeting notes are ready"] and m.saved().startswith("# Launch planning\n")
