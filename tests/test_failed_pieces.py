"""Pieces of a meeting that the speech engine could not write down: what is kept of them, where, and what the owner sees."""

import contextlib
import re
import threading
import wave
from pathlib import Path

import pytest

from local_wisper import app as app_module
from local_wisper import meeting as meeting_module
from local_wisper import pieces
from local_wisper.stt import Transcriber
from pretend import me, others, wait

MARK = r"_\[(\d\d:\d\d:\d\d)\] (.+?): not written down \(piece (.+?)\)_"
FIRST, SECOND = "2026-03-02 1000 meeting.md", "2026-03-02 1000 (2) meeting.md"
KEPT = "Meeting notes are ready. {} missing. Open the meeting to try them again"
LOST = "1 piece of what was said is lost: it could not be written down, and there is no sound of it."


def failing(*words):
    """The speech engine has a problem with every piece that has one of these words."""
    return lambda said: any(word in said.split() for word in words)


def marks(text):
    return re.findall(MARK, text)


def listed(m):
    return {meeting["id"]: meeting["pieces"] for meeting in m.window("state")["meetings"]}


def talk(m):
    """A meeting in which the second and the third remark can't be written down. Returns when each began."""
    m.engine.fails = failing("budget", "press")
    m.start()
    times = m.room.play(others("good morning shall we begin"), me("the budget is too high"),
                        others("then I tell the press"), me("the launch is on Monday"))
    return times


def test_a_failed_piece_is_kept_at_once_with_its_meeting_time_and_side(meetings):
    m = meetings()
    times = talk(m)
    wait(lambda: len([path for path in m.kept() if path.suffix == ".wav"]) == 2)
    mine, theirs = m.kept()
    assert mine.name.startswith(f"20260302-{times[1].replace(':', '')}-") and mine.name.endswith(f"-me {FIRST}.wav")
    assert theirs.name.startswith(f"20260302-{times[2].replace(':', '')}-") and theirs.name.endswith(f"-others {FIRST}.wav")
    for path, words in (mine, "the budget is too high"), (theirs, "then I tell the press"):
        with wave.open(str(path)) as wav:
            assert wav.getparams()[:3] == (1, 2, 16000) and wav.getnframes() > len(words.split()) * 0.3 * 16000
    # After a crash: a second app finds the meeting and its pieces.
    after = meetings()
    assert listed(after) == {FIRST: 2} and after.window("meeting", id=FIRST)["pieces"] == 2
    assert [mark[:2] for mark in marks(m.saved())] == [(times[1], "Me"), (times[2], "Others")]


def test_the_saved_meeting_shows_where_a_piece_is_missing(meetings):
    m = meetings()
    times = talk(m)
    wait(lambda: m.window("state")["live"]["pieces"] == 2)
    m.stop()
    assert m.told == [KEPT.format("2 pieces are")]
    transcript = m.saved().partition("## Transcript\n\n")[2].strip().split("\n\n")
    codes = [path.name.partition(" ")[0] for path in m.kept()]
    assert transcript == [
        f"**[{times[0]}] Speaker 1:** good morning shall we begin",
        f"_[{times[1]}] Me: not written down (piece {codes[0]})_",
        f"_[{times[2]}] Others: not written down (piece {codes[1]})_",
        f"**[{times[3]}] Me:** the launch is on Monday"]
    shown = m.window("meeting", id=FIRST)
    assert len(shown["entries"]) == 2 and shown["pieces"] == 2 and shown["missing"] == []
    # The Mac is told that something is missing, without the codes, at the end and when the notes are written again.
    assert m.mac.asked[-1].count(": (not written down)") == 2 and codes[0] not in m.mac.asked[-1]
    m.write_again(FIRST)
    wait(lambda: m.window("state")["notesAgain"]["status"] == "done")
    assert m.mac.asked[-1] == m.mac.asked[-2] and len(marks(m.saved())) == 2 and listed(m) == {FIRST: 2}
    assert "2 of the pieces of what was said are not written down yet." in m.ask("meeting", id=FIRST, question="Budget?")


def test_sound_that_was_written_down_is_not_kept(meetings):
    m = meetings()
    m.start()
    m.room.play(others("good morning shall we begin"), me("the launch is on Monday"))
    m.stop()
    assert m.kept() == [] and m.told == ["Meeting notes are ready"] and listed(m) == {FIRST: 0}


def test_an_unexpected_error_keeps_the_piece_too(meetings, monkeypatch):
    m = meetings()
    with monkeypatch.context() as patch:
        patch.setattr(Transcriber, "transcribe_meeting", lambda *_args: 1 / 0)
        m.start()
        m.room.play(me("the launch is on Monday"))
        m.stop()
    assert len(m.kept()) == 1 and listed(m) == {FIRST: 1}


def test_a_meeting_in_which_every_piece_failed_is_kept(meetings):
    m = meetings()
    m.engine.fails = lambda words: True
    m.start()
    times = m.room.play(others("good morning shall we begin"), me("the launch is on Monday"))
    m.stop()
    assert m.told == ["Meeting saved, but nothing could be written down. 2 pieces are missing. Open the meeting to try them again"]
    assert [mark[0] for mark in marks(m.saved())] == times and m.mac.asked == []
    shown = m.window("meeting", id=FIRST)
    assert (shown["title"], shown["notes"], shown["entries"], shown["pieces"]) == ("Meeting", "", [], 2)
    assert m.opened == [FIRST] or m.app.last_meeting_id == FIRST


def test_it_works_without_the_model_too(meetings):
    m = meetings(claude_enabled=False)
    talk(m)
    m.stop()
    assert m.told == ["Meeting transcript saved. 2 pieces are missing. Open the meeting to try them again"]


# --- a disk that can't be written ---


def refuse_sound(monkeypatch, m):
    def refuse(_file):
        raise OSError("disk full")
    monkeypatch.setattr(pieces.os, "fsync", refuse)


def test_with_a_full_disk_the_meeting_goes_on_and_the_owner_is_told_once(meetings, monkeypatch):
    m = meetings()
    with monkeypatch.context() as patch:
        refuse_sound(patch, m)
        talk(m)
        wait(lambda: m.window("state")["live"]["lost"].startswith("2 pieces of what was said are lost"))
        assert m.window("state")["live"]["pieces"] == 0
        [(args, options)] = [call[1:] for call in m.app.overlay.calls if call[0] == "error"]
        assert args == ("A piece of the meeting is lost",)
        assert options == {"retry": False, "detail": "its sound can't be saved", "meeting": True}
    m.stop()
    assert m.kept() == [] and [text for _time, _who, text in m.lines()] == [
        "good morning shall we begin", "the launch is on Monday"]
    lost = "2 pieces of what was said are lost: they could not be written down, and there is no sound of them."
    assert m.told == ["Meeting notes are ready. " + lost.rstrip(".")]
    shown = m.window("meeting", id=FIRST)
    assert shown["missing"] == [lost] and shown["pieces"] == 0 and len(marks(m.saved())) == 2


def test_a_virus_scanner_that_has_the_sound_open_loses_nothing(meetings, monkeypatch):
    m, tries = meetings(), []
    real = Path.replace

    def replace(self, target):
        if self.parent == pieces.FOLDER and len(tries) < 3:
            tries.append(1)
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    talk(m)
    m.stop()
    assert len(tries) == 3 and len(m.kept()) == 2 and m.errors() == []


# --- a crash at every step ---


@contextlib.contextmanager
def crash_while_saving(meetings, monkeypatch, step):
    """The app ends while the sound of a piece is saved: before it, half way, or just before it gets its name."""
    m, reached, never = meetings(), threading.Event(), threading.Event()
    real_replace, real_sync, folder = Path.replace, pieces.os.fsync, pieces.FOLDER

    def stop_here(*_args):
        reached.set()
        assert never.wait(20)
        raise OSError("the program is gone")

    def fsync(number):
        if step == "half way" and pieces.os.fstat(number).st_size > 5000:  # the sound, not the line about it
            pieces.os.ftruncate(number, 5000)
            stop_here()
        real_sync(number)

    with monkeypatch.context() as patch:
        if step == "before":
            patch.setattr(pieces, "save", stop_here)
        patch.setattr(pieces.os, "fsync", fsync)
        patch.setattr(Path, "replace", lambda self, target: stop_here() if self.parent == folder
                      else real_replace(self, target))
        m.engine.fails = failing("budget")
        m.start()
        m.room.play(me("the launch is on Monday"), me("the budget is too high"))
        assert reached.wait(10)
        saved, left = m.saved(), {path.name: path.read_bytes() for path in m.kept()}
        try:
            yield saved, left
        finally:
            never.set()
            wait(lambda: m.app.meeting.lost_pieces, 10)


@pytest.mark.parametrize("step, waiting", [("before", 0), ("half way", 0), ("without its name", 1)])
def test_a_crash_while_a_piece_is_saved_is_never_silent(meetings, monkeypatch, tmp_path, step, waiting):
    with crash_while_saving(meetings, monkeypatch, step) as (saved, left):
        assert len(left) == (step != "before")
        # The next app, on what is on the disk at that moment.
        monkeypatch.setattr(pieces, "FOLDER", tmp_path / "copy")
        pieces.FOLDER.mkdir()
        for name, sound in left.items():
            (pieces.FOLDER / name).write_bytes(sound)
        after = meetings()
        shown = after.window("meeting", id=FIRST)
        assert len(marks(saved)) == 1 and shown["pieces"] == waiting
        assert shown["missing"] == ([] if waiting else [LOST])
        assert [path.suffix for path in after.kept()] == [".wav"] * waiting


@pytest.mark.parametrize("damage", ["cut short", "empty", "nonsense"])
def test_a_damaged_file_is_not_used_and_does_not_stop_the_rest(meetings, damage):
    m = meetings()
    talk(m)
    m.stop()
    bad = m.kept()[0]
    bad.write_bytes({"cut short": bad.read_bytes()[:-1000], "empty": b"", "nonsense": b"x" * 90000}[damage])
    shown = m.window("meeting", id=FIRST)
    assert shown["pieces"] == 1 and shown["missing"] == [LOST]


# --- the piece stays with its meeting ---


@pytest.mark.parametrize("change", [3600, -3600])
def test_the_time_and_the_place_are_right_when_the_clock_is_changed(meetings, change):
    m = meetings()
    m.engine.fails = failing("budget")
    m.start()
    m.room.play(others("good morning shall we begin"), rest=6)
    m.clock.change(change, after=0)
    [mine, after] = m.room.play(me("the budget is too high"), others("the launch is on Monday"))
    m.stop()
    kinds = [bool(re.fullmatch(MARK, line)) for line in m.saved().partition("## Transcript\n\n")[2].strip().split("\n\n")]
    assert kinds == [False, True, False] and mine[:2] in ("09", "11")
    assert [mark[0] for mark in marks(m.saved())] == [mine] and mine.replace(":", "") in m.kept()[0].name


def test_two_pieces_that_seem_to_begin_at_the_same_moment_are_both_kept(meetings):
    meetings()
    sound = (pieces.np.ones(16000) * 5000).astype("int16")
    for _ in range(3):
        pieces.save(sound, pieces.code_for(1772445600.5, "Me"), FIRST)
    assert len(pieces.kept()) == 3 and {piece.clock for piece in pieces.kept()} == {pieces.kept()[0].clock}


def test_a_meeting_file_renamed_by_hand_keeps_its_pieces(meetings):
    m = meetings()
    talk(m)
    m.stop()
    other = "2026-03-01 0900 meeting.md"
    (m.folder / FIRST).rename(m.folder / other)
    assert listed(m) == {other: 2} and m.window("meeting", id=other)["pieces"] == 2


def test_a_piece_whose_line_was_deleted_by_hand_is_kept_and_said(meetings):
    m = meetings()
    talk(m)
    m.stop()
    path = m.folder / FIRST
    path.write_text(re.sub(MARK, "", m.saved()), encoding="utf-8")
    assert listed(m) == {FIRST: 0} and len(m.kept()) == 2
    [said] = m.window("meeting", id=FIRST)["missing"]
    assert said.startswith("The sound of 2 pieces was saved for a meeting with this file name") and "It is kept" in said


def test_a_code_in_the_notes_is_not_a_missing_piece(meetings):
    m = meetings()
    talk(m)
    m.stop()
    first = re.search(MARK, m.saved())[0]
    (m.folder / FIRST).write_text(
        m.saved().replace(first + "\n\n", "").replace("## Summary", f"{first}\n\n## Summary"), encoding="utf-8")
    assert listed(m) == {FIRST: 1} and "The sound of 1 piece was saved" in m.window("meeting", id=FIRST)["missing"][0]


def test_a_start_deletes_no_sound_that_waits_whatever_is_beside_it(meetings):
    m = meetings()
    talk(m)
    m.stop()
    sounds = m.kept()
    for sound in sounds:
        sound.with_suffix(".txt").write_text("something else", encoding="utf-8")
    after = meetings()
    assert [path for path in after.kept() if path.suffix == ".wav"] == sounds and listed(after) == {FIRST: 2}


def test_the_line_about_a_piece_is_on_the_disk_before_its_sound(meetings, monkeypatch):
    m, sizes, real = meetings(), [], pieces.os.fsync
    monkeypatch.setattr(pieces.os, "fsync", lambda number: sizes.append(pieces.os.fstat(number).st_size) or real(number))
    m.engine.fails = failing("budget")
    m.start()
    m.room.play(me("the budget is too high"), rest=6)
    wait(lambda: len(sizes) == 2 and [path.suffix for path in m.kept()] == [".wav"])
    assert sizes == [(m.folder / FIRST).stat().st_size, m.kept()[0].stat().st_size]


def test_pieces_of_a_deleted_meeting_do_not_end_up_in_another(meetings):
    m = meetings()
    talk(m)
    m.stop()
    saved = m.saved()
    (m.folder / FIRST).unlink()
    assert listed(m) == {} and len(m.kept()) == 2  # nothing is thrown away
    m.engine.fails = lambda words: False
    m.start()  # in the same minute
    m.room.play(me("the launch is on Monday"))
    m.stop()
    assert listed(m) == {SECOND: 0}
    (m.folder / FIRST).write_text(saved, encoding="utf-8")  # back from the recycle bin
    assert listed(m) == {FIRST: 2, SECOND: 0}


def test_a_new_name_for_the_owner_is_used_for_the_missing_piece_too(meetings):
    m = meetings()
    talk(m)
    m.room.play(others("good bye"), rest=4)
    wait(lambda: "on Monday" in m.saved())
    m.name(FIRST, "Me", "Tom")
    m.stop()
    assert [mark[1] for mark in marks(m.saved())] == ["Tom", "Others"]
    m.name(FIRST, "Tom", "Ann")
    assert [mark[1] for mark in marks(m.saved())] == ["Ann", "Others"] and listed(m) == {FIRST: 2}


def test_when_the_notes_folder_is_gone_the_back_up_names_the_pieces(meetings, tmp_path):
    m = meetings()
    m.engine.fails = lambda words: True
    m.start()
    m.room.play(me("the launch is on Monday"))
    m.folder.rename(tmp_path / "unplugged")
    m.folder.write_text("in the way")
    m.stop()
    assert len(marks((tmp_path / "data" / FIRST).read_text(encoding="utf-8"))) == 1 and len(m.kept()) == 1
    m.folder.unlink()


def test_the_sound_is_in_the_data_folder_and_nothing_said_is_in_the_log(meetings, tmp_path, caplog):
    m = meetings()
    talk(m)
    m.stop()
    assert app_module.DATA_DIR in Path(pieces.DATA_DIR / "x").parents
    assert all(tmp_path / "data" in path.parents for path in m.kept())
    assert [path.name for path in m.folder.iterdir()] == [FIRST]
    for private in ("budget", "press", "launch"):
        assert private not in caplog.text


def test_dictations_are_not_mixed_up_with_pieces(meetings):
    m = meetings()
    talk(m)
    m.stop()
    after = meetings()
    assert after.app._failed == []


def test_a_folder_that_cannot_be_read_does_not_stop_a_meeting(meetings, monkeypatch):
    m = meetings()

    real = pieces.os.scandir

    def refuse(folder):
        if folder == pieces.FOLDER:
            raise PermissionError("no rights")
        return real(folder)

    monkeypatch.setattr(pieces.os, "scandir", refuse)
    m.start()
    m.room.play(me("the launch is on Monday"))
    m.stop()
    assert listed(m) == {FIRST: None} and len(m.lines()) == 1


def test_sound_that_cannot_be_reached_is_not_called_lost(meetings, monkeypatch):
    m = meetings()
    talk(m)
    m.stop()
    real = pieces.os.scandir

    def refuse(folder):
        if folder == pieces.FOLDER:
            raise PermissionError("no rights")
        return real(folder)

    with monkeypatch.context() as patch:
        patch.setattr(pieces.os, "scandir", refuse)
        shown = m.window("meeting", id=FIRST)
        assert shown["missing"] == ["Some pieces are not written down, and their sound can't be reached just now."]
        assert shown["pieces"] is None and listed(m) == {FIRST: None}
        assert m.try_pieces(FIRST) == "The sound can't be reached just now. Try again in a moment."
    assert m.window("meeting", id=FIRST)["missing"] == [] and listed(m) == {FIRST: 2}


def test_the_pieces_are_listed_once_for_a_question_about_all_meetings(meetings, monkeypatch):
    m = meetings()
    talk(m)
    m.stop()
    for minute in range(10, 40):
        (m.folder / f"2026-03-01 09{minute} meeting.md").write_text(m.saved_text(FIRST), encoding="utf-8")
    calls, real = [], pieces.kept
    monkeypatch.setattr(pieces, "kept", lambda: calls.append(1) or real())
    m.ask("all", question="Budget?")
    assert len(calls) == 1
    m.window("meeting", id=FIRST)
    assert len(calls) == 2
