"""A meeting from the click on the pill to the saved file. Only the devices, the speech engine, the Mac, the library
that tells voices apart and the pill are pretended; the clock runs with the pretend sound."""

import importlib
import socket
from datetime import datetime

import pytest

from conftest import HOME, OWNER_DATA, OWNER_NOTES, caught
from local_wisper import config, dictionary
from local_wisper import meeting as meeting_module
from local_wisper import overlay, unfinished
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
    assert state["meetings"] == [{"id": SECOND, "title": "Budget", "when": TEN},
                                 {"id": FIRST, "title": "Launch planning", "when": TEN}]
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
    assert listed[-1] == {"id": old, "title": "Old plans", "when": datetime(2025, 11, 5, 9, 30).timestamp()}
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
