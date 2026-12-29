"""A meeting from the click on the pill to the saved file. Only the devices, the speech engine, the Mac, the library
that tells voices apart and the pill are pretended; the clock runs with the pretend sound."""

import importlib
import socket

import pytest

from conftest import HOME, OWNER_DATA, OWNER_NOTES, caught
from local_wisper import config, dictionary
from local_wisper import meeting as meeting_module
from local_wisper import overlay, unfinished
from pretend import me, noise, others, wait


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


def test_long_speech_without_a_pause_loses_no_words(meetings):
    m = meetings()
    m.start()
    # 42 seconds, so cut once, after 22. With 45 seconds the last two words would be lost: known, and not good. What
    # is left after a cut is dropped if it is shorter than about a second.
    said = " ".join(f"word{i}" for i in range(140))
    [began] = m.room.play(me(said))
    m.stop()
    lines = m.lines()
    assert " ".join(text for _time, _who, text in lines) == said
    assert len(lines) == 2 and lines[0][0] == began and all(who == "Me" for _time, who, _text in lines)
    assert max(m.engine.pieces) < 30  # Whisper hears no more than that at once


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
