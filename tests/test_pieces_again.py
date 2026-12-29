"""The button that has the failed pieces of a meeting written down after all: where their words go, and that nothing is
lost, repeated or changed, whatever happens in between."""

import ctypes
import os
import re
import threading
import time
from pathlib import Path

import httpx
import pytest

from local_wisper import app as app_module
from local_wisper import meeting, pieces, saved_meetings, settings
from pretend import hold, me, others, settled, wait
from test_failed_pieces import FIRST, LOST, MARK, SECOND, failing, listed, marks, talk

SAID = ["good morning shall we begin", "the budget is too high", "then I tell the press", "the launch is on Monday"]
AFTER = " The notes did not change: have them written again to include this."
FIRST_COMES = saved_meetings.MEETING_FIRST


@pytest.fixture
def m(meetings):
    """A meeting with two failed pieces. By now the speech engine works."""
    made = meetings()
    made.times = talk(made)
    made.stop()
    made.engine.fails = lambda words: False
    made.engine.asked.clear()
    yield made
    made.engine.gate.set()
    made.mac.gate.set()


def job(m):
    return m.window("state")["piecesAgain"]


def ended(m):
    wait(lambda: job(m)["status"] == "done", 10)
    return job(m)


def again(m, meeting_id=FIRST):
    assert m.try_pieces(meeting_id) == ""
    return ended(m)["message"]


def begin(m):
    """Click, and return once the speech engine has the first piece and is thinking."""
    m.engine.gate.clear()
    m.engine.asked.clear()
    assert m.try_pieces(FIRST) == ""
    assert m.engine.asked.wait(10)


def finish(m):
    m.engine.gate.set()
    return ended(m)["message"]


def whole(m, meeting_id=FIRST):
    """Everything that was said is there once, in order, and no sound is left."""
    text = (m.folder / meeting_id).read_text(encoding="utf-8")
    assert re.findall(r"^\*\*\[.+?\] .+?:\*\* (.+)$", text, re.M) == SAID
    assert marks(text) == [] and m.kept() == [] and listed(m)[meeting_id] == 0
    return True


# --- where the words go ---


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_the_words_replace_the_line_about_the_piece_and_nothing_else_changes(m, newline):
    path, before = m.folder / FIRST, m.saved()
    path.write_text(before, encoding="utf-8", newline=newline)
    assert again(m) == "2 pieces are now in the transcript." + AFTER
    expected = before
    for words, who in ((SAID[1], "Me"), (SAID[2], "Others")):
        expected = re.sub(MARK, lambda mark, said=f":** {words}", name=who: f"**[{mark[1]}] {name}{said}\n<!-- piece {mark[3]} -->", expected, count=1)  # noqa: B023
    assert path.read_bytes() == expected.replace("\n", newline).encode()
    assert whole(m) and [line[:2] for line in m.lines()] == list(zip(m.times, ["Speaker 1", "Me", "Others", "Me"]))
    shown = m.window("meeting", id=FIRST)
    assert shown["pieces"] == 0 and shown["missing"] == [] and len(m.mac.asked) == 1
    assert job(m) == {"number": 1, "id": FIRST, "status": "done", "total": 2, "at": 2, "left": 0, "message":
                      "2 pieces are now in the transcript." + AFTER}


def test_it_works_after_a_restart_and_the_notes_can_then_be_written_again(m, meetings):
    after = meetings()
    assert "2 pieces" in again(after) and whole(after)
    after.write_again(FIRST)
    wait(lambda: after.window("state")["notesAgain"]["status"] == "done")
    assert all(words in after.mac.asked[-1] for words in SAID) and whole(after)


def test_a_meeting_in_which_every_piece_failed_becomes_whole(meetings):
    m = meetings()
    m.engine.fails = lambda words: True
    m.start()
    m.room.play(others(SAID[0]), me(SAID[1]), others(SAID[2]), me(SAID[3]))
    m.stop()
    m.engine.fails = lambda words: False
    assert m.write_again(FIRST) == "There is no transcript to write notes from."
    assert "4 pieces" in again(m) and whole(m)
    assert m.write_again(FIRST) == ""


def test_names_given_to_speakers_stay_and_are_used(m):
    m.name(FIRST, "Me", "Tom")
    m.name(FIRST, "Speaker 1", "Ann")
    again(m)
    assert whole(m) and [who for _time, who, _text in m.lines()] == ["Ann", "Tom", "Others", "Tom"]


def test_a_rename_while_it_goes_on_counts_too(m):
    begin(m)
    m.name(FIRST, "Me", "Tom")
    finish(m)
    assert whole(m) and [who for _time, who, _text in m.lines()] == ["Speaker 1", "Tom", "Others", "Tom"]


@pytest.mark.parametrize("change", [3600, -3600])
def test_the_words_are_in_place_when_the_clock_was_changed(meetings, change):
    m = meetings()
    m.engine.fails = failing("budget")
    m.start()
    m.room.play(others(SAID[0]), rest=6)
    m.clock.change(change, after=0)
    m.room.play(me(SAID[1]), others(SAID[2]), rest=6)
    m.room.play(me(SAID[3]))
    m.stop()
    m.engine.fails = lambda words: False
    again(m)
    assert whole(m)


def test_a_meeting_file_renamed_by_hand(m):
    other = "2026-02-01 0900 meeting.md"
    (m.folder / FIRST).rename(m.folder / other)
    assert m.try_pieces(FIRST) == "There is no sound of missing pieces any more."
    again(m, other)
    assert whole(m, other) and [line[0] for line in m.lines()] == m.times


@pytest.mark.parametrize("edit", ["typed beside it", "typed time"])
def test_a_transcript_edited_by_hand(m, edit):
    path, before = m.folder / FIRST, m.saved()
    first = re.search(MARK, before)
    path.write_text({"typed beside it": before.replace(first[0], f"Hm. {first[0]} About money!"),
                     "typed time": before.replace(f"[{first[1]}] Me: not", "[23:00:00] Me: not")}[edit], encoding="utf-8")
    again(m)
    assert whole(m) and [line[0] for line in m.lines()] == m.times
    assert m.saved().count("Hm.") == m.saved().count("About money!") == (edit == "typed beside it")


@pytest.mark.parametrize("edit", ["deleted", "moved to the notes", "copied to the notes", "twice"])
def test_words_only_go_where_the_line_with_their_code_is_in_the_transcript(m, edit):
    path, before = m.folder / FIRST, m.saved()
    first = re.search(MARK, before)[0]
    path.write_text({"deleted": before.replace(first, ""),
                     "moved to the notes": before.replace(first, "").replace("## Summary", f"{first}\n\n## Summary"),
                     "copied to the notes": before.replace("## Summary", f"{first}\n\n## Summary"),
                     "twice": before + f"\n{first}\n"}[edit], encoding="utf-8")
    message = again(m)
    notes = m.saved().partition("## Transcript")[0]
    assert SAID[2] in m.saved() and SAID[1] not in notes and notes.count(first) == edit.endswith("the notes")
    if edit == "copied to the notes":
        assert [text for *_when, text in m.lines()] == SAID and m.kept() == []
        return
    assert SAID[1] not in m.saved() and len(m.kept()) == 1
    assert (saved_meetings.NO_PLACE in message) == (edit == "twice") and listed(m) == {FIRST: int(edit == "twice")}
    assert len(m.window("meeting", id=FIRST)["missing"]) == (edit != "twice")  # says that the sound is kept


def test_another_file_under_the_old_name_gets_nothing(m):
    path, other = m.folder / FIRST, "# Budget\n\n## Transcript\n\n**[10:00:01] Me:** something else\n"
    path.rename(m.folder.parent / "elsewhere.md")
    path.write_text(other, encoding="utf-8")
    assert m.try_pieces(FIRST) == "There is no sound of missing pieces any more."
    assert path.read_text(encoding="utf-8") == other and len(m.kept()) == 2
    assert "nothing is filled in" in m.window("meeting", id=FIRST)["missing"][0]


@pytest.mark.parametrize("heading", ["", "## Transkript"])
def test_without_the_heading_of_the_transcript_nothing_is_guessed(m, heading):
    path, text = m.folder / FIRST, m.saved()
    path.write_text(text.replace("## Transcript", heading), encoding="utf-8")
    before = path.read_bytes()
    assert m.try_pieces(FIRST) == "There is no sound of missing pieces any more."
    assert path.read_bytes() == before and len(m.kept()) == 2 and m.window("meeting", id=FIRST)["missing"]
    path.write_text(text, encoding="utf-8")
    again(m)
    assert whole(m)


def test_when_it_is_unclear_where_the_transcript_starts_it_says_what_to_do(m):
    path = m.folder / FIRST
    path.write_text(m.saved().replace("## Summary", "## Transcript\n\nFrom 9:30 on\n\n## Summary"), encoding="utf-8")
    before = path.read_bytes()
    assert again(m) == f"2 pieces are still not written down. {saved_meetings.UNCLEAR} The sound is kept."
    assert path.read_bytes() == before and listed(m) == {FIRST: 2}


def test_the_sound_stays_until_a_copy_of_the_meeting_is_whole_too(m):
    copy = COPY
    (m.folder / copy).write_text(m.saved(), encoding="utf-8")
    again(m)
    assert listed(m) == {FIRST: 0, copy: 2} and len(m.kept()) == 2
    again(m, copy)
    assert whole(m, copy) and whole(m)


# --- pieces that fail again, or hold nothing ---


def test_a_piece_that_fails_again_stays_and_the_others_are_saved(m):
    m.engine.fails = failing("budget")
    message = again(m)
    assert message == ("1 piece is now in the transcript. 1 piece is still not written down. Speech engine had a problem. "
                       "The sound is kept." + AFTER)
    assert SAID[2] in m.saved() and SAID[1] not in m.saved()
    assert job(m)["left"] == 1 and listed(m) == {FIRST: 1} and len(m.kept()) == 1
    m.engine.fails = lambda words: False
    assert again(m).startswith("1 piece is now") and whole(m)


@pytest.mark.parametrize("made_up", ["", "Thank you."])
def test_a_piece_without_speech_is_cleared(m, monkeypatch, made_up):
    monkeypatch.setattr(m.app.stt, "transcribe_meeting", lambda sound, give_way: made_up)
    assert again(m) == "2 pieces are without speech, so nothing is missing there."
    assert m.kept() == [] and marks(m.saved()) == [] and [text for *_when, text in m.lines()] == [SAID[0], SAID[3]]
    assert m.window("meeting", id=FIRST)["missing"] == []


def test_an_engine_that_does_not_answer_is_not_asked_for_every_piece(meetings):
    m = meetings()
    m.engine.fails = lambda words: True
    m.start()
    m.room.play(others(SAID[0]), me(SAID[1]), others(SAID[2]), me(SAID[3]))
    m.stop()
    m.engine.pieces.clear()
    m.engine.hangs = lambda words: True
    assert again(m) == "4 pieces are still not written down. Speech engine isn't answering. The sound is kept."
    assert len(m.engine.pieces) == 2 and listed(m) == {FIRST: 4}


def test_an_engine_that_answers_with_errors_does_not_get_every_piece(m):
    sound, line, extra = pieces.sound(pieces.kept()[0]), re.search(MARK, m.saved())[0], []
    for number in range(20):
        code = pieces.code_for(1772445700.0 + number, "Me")
        pieces.save(sound, code, FIRST)
        extra.append(re.sub(r"piece \S+\)", f"piece {code})", line))
    (m.folder / FIRST).write_text(m.saved() + "\n" + "\n\n".join(extra) + "\n", encoding="utf-8")
    m.engine.pieces.clear()
    m.engine.fails = lambda words: True
    assert again(m) == "22 pieces are still not written down. Speech engine had a problem. The sound is kept."
    assert len(m.engine.pieces) == 3 and listed(m) == {FIRST: 22}


def test_pieces_that_bring_the_engine_down_do_not_keep_it_from_the_others(meetings):
    m = meetings()
    m.engine.fails = lambda words: True
    m.start()
    m.room.play(others(SAID[0]), me(SAID[1]), others(SAID[2]), me(SAID[3]))
    m.stop()
    m.engine.fails, m.engine.hangs = lambda words: False, failing("morning", "budget")
    assert again(m).startswith("4 pieces are still")
    assert again(m).startswith("2 pieces are now") and SAID[2] in m.saved() and SAID[3] in m.saved()
    assert listed(m) == {FIRST: 2}


def test_a_damaged_sound_does_not_stop_the_rest(m, monkeypatch):
    bad = m.kept()[0]
    real = pieces.sound
    monkeypatch.setattr(pieces, "sound", lambda piece: 1 / 0 if piece.path == bad else real(piece))
    assert "1 piece is now" in again(m) and m.kept() == [bad]
    bad.write_bytes(b"RIFF")
    assert m.window("meeting", id=FIRST)["missing"] == [LOST] and m.window("meeting", id=FIRST)["pieces"] == 0
    assert m.try_pieces(FIRST) == "There is no sound of missing pieces any more."


# --- a disk or a file that does not cooperate ---


def test_a_full_disk_changes_nothing(m, monkeypatch):
    before, sounds = m.saved(), m.kept()
    with monkeypatch.context() as patch:
        def refuse(_file):
            raise OSError("disk full")
        patch.setattr(saved_meetings.pieces.os, "fsync", refuse)
        assert again(m) == f"2 pieces are still not written down. {saved_meetings.UNSAVED} The sound is kept."
    assert m.saved() == before and [path for path in m.kept() if path.suffix == ".wav"] == sounds
    again(m)
    assert whole(m)


def test_a_sound_that_is_in_use_is_deleted_later_and_not_offered_again(m, meetings):
    with m.kept()[0].open("rb"):
        assert "2 pieces are now" in again(m)
        assert len([path for path in m.kept() if path.suffix == ".wav"]) == 1 and listed(m) == {FIRST: 0}
    assert whole(meetings())


def test_a_deleted_meeting_does_not_come_back_and_its_sound_stays(m):
    begin(m)
    text = m.saved()
    (m.folder / FIRST).unlink()
    assert finish(m) == f"2 pieces are still not written down. {saved_meetings.GONE} The sound is kept."
    assert m.files() == [] and len([path for path in m.kept() if path.suffix == ".wav"]) == 2
    (m.folder / FIRST).write_text(text, encoding="utf-8")
    again(m)
    assert whole(m)


def test_a_correction_typed_at_the_moment_of_saving_stays(m, monkeypatch):
    path, tries, real = m.folder / FIRST, [], Path.replace

    def replace(self, target):
        if target == path and not tries:
            tries.append(1)
            path.write_text(path.read_text(encoding="utf-8").replace("# Launch planning", "# My own title"), encoding="utf-8")
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    again(m)
    assert m.saved().startswith("# My own title\n") and whole(m)


# --- a crash at every step ---


@pytest.mark.parametrize("edit", ["renamed and corrected", "file renamed", "proof removed"])
def test_after_a_crash_the_code_says_whether_the_words_were_saved(m, meetings, monkeypatch, edit):
    with monkeypatch.context() as patch:
        patch.setattr(pieces, "forget", lambda piece: None)
        again(m)
    assert len(m.kept()) == 2 and marks(m.saved()) == []
    path = m.folder / FIRST
    if edit == "renamed and corrected":
        m.name(FIRST, "Me", "Tom")
        path.write_text(m.saved().replace(SAID[1], "the budget is far too high"), encoding="utf-8")
    elif edit == "file renamed":
        path = path.rename(m.folder / "2026-02-01 0900 meeting.md")
    else:
        path.write_text(re.sub("<!--.*?-->", "", m.saved()), encoding="utf-8")
    before, after = m.saved(), meetings()
    assert m.saved() == before and before.count("budget") == 1
    uncertain = edit == "proof removed"
    assert len(after.kept()) == 2 * uncertain
    if uncertain:
        assert "The sound of 2 pieces" in after.window("meeting", id=FIRST)["missing"][0]


@pytest.fixture
def locked():
    """locked(path): another program has the file open and lets nobody else in, until the function it returns is called."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    handles = []

    def unlock():
        while handles:
            kernel.CloseHandle(ctypes.c_void_p(handles.pop()))

    def lock(path):
        handles.append(kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None))
        with pytest.raises(PermissionError):
            path.read_bytes()
        return unlock

    yield lock
    unlock()


COPY = "2026-03-02 1001 meeting.md"


def test_no_sound_is_deleted_while_a_transcript_cannot_be_read(m, meetings, locked):
    (m.folder / COPY).write_text(m.saved(), encoding="utf-8")
    unlock = locked(m.folder / COPY)
    again(m)
    assert marks(m.saved_text(FIRST)) == [] and len(m.kept()) == 2
    assert m.window("meeting", id=FIRST)["missing"] == []
    after = meetings()  # the clean-up at the start
    assert len(after.kept()) == 2
    unlock()
    assert "2 pieces are now" in again(after, COPY) and whole(after, COPY) and whole(after)


def test_a_file_put_back_with_the_same_time_keeps_its_sound(m, meetings):
    copy = m.folder / COPY
    before = m.saved()
    copy.write_text(before, encoding="utf-8")
    again(m, COPY)
    assert listed(m) == {FIRST: 2, COPY: 0}
    saved = copy.stat().st_mtime_ns
    copy.write_text(before, encoding="utf-8")
    os.utime(copy, ns=(saved, saved))
    again(m)
    assert len(m.kept()) == 2
    meeting._codes_in.cache_clear()  # as a restart does
    assert "2 pieces are now" in again(meetings(), COPY) and whole(m, COPY)


def test_a_line_put_back_beside_the_proof_does_not_bring_the_words_twice(m, monkeypatch):
    line = re.search(MARK, m.saved())[0]
    with monkeypatch.context() as patch:
        patch.setattr(pieces, "forget", lambda piece: None)
        again(m)
    path = m.folder / FIRST
    path.write_text(m.saved().replace(f"{SAID[1]}\n", f"{SAID[1]}\n{line}\n"), encoding="utf-8")
    before = m.saved()
    assert again(m) == f"1 piece is still not written down. {saved_meetings.NO_PLACE} The sound is kept."
    assert m.saved() == before and before.count(SAID[1]) == 1


def test_another_line_of_the_same_second_is_no_proof(m, meetings):
    path = m.folder / FIRST
    path.write_text(re.sub(MARK, lambda mark: f"**[{mark[1]}] {mark[2]}:** typed by hand", m.saved()), encoding="utf-8")
    assert len(meetings().kept()) == 2


def test_nobody_sees_the_codes_under_another_heading_either(m):
    again(m)
    (m.folder / FIRST).write_text(m.saved().replace("## Transcript", "## Transkript"), encoding="utf-8")
    shown = m.window("meeting", id=FIRST)
    assert SAID[1] in shown["notes"] and "<!--" not in str(shown)
    asked = m.ask("meeting", id=FIRST, question="Budget?") + m.ask("all", question="Budget?")
    assert SAID[1] in asked and "<!--" not in asked and "<!--" in m.saved()


def test_nobody_sees_the_code_of_a_piece_that_was_written_down(m):
    again(m)
    code = re.search(r"<!-- piece (.+?) -->", m.saved())[1]
    shown = m.window("meeting", id=FIRST)
    assert code not in str(shown) and [entry["text"] for entry in shown["entries"]] == SAID
    assert code not in m.ask("meeting", id=FIRST, question="Budget?") + m.ask("all", question="Budget?")
    m.name(FIRST, "Me", "Tom")
    assert code in m.saved() and whole(m)
    m.write_again(FIRST)
    wait(lambda: m.window("state")["notesAgain"]["status"] == "done")
    assert "<!--" not in m.mac.asked[-1] and code in m.saved() and whole(m)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # that is the crash
@pytest.mark.parametrize("step", ["before the transcript", "after the transcript", "after the sound"])
@pytest.mark.parametrize("which", [0, 1], ids=["first piece", "second piece"])
def test_a_crash_neither_loses_a_piece_nor_writes_one_twice(m, meetings, monkeypatch, step, which):
    """The disk stops changing at that step. A second app starts on what is there."""
    crashed, count, real_replace, real_unlink = threading.Event(), [], Path.replace, Path.unlink

    def crash():
        crashed.set()
        raise SystemExit  # ends the thread that does it, and nothing after it is done

    def replace(self, target):
        if step == "before the transcript":
            count.append(1)
            if len(count) == which + 1:
                crash()
        return real_replace(self, target)

    def unlink(self, missing_ok=False):
        if self.parent == pieces.FOLDER and step.startswith("after"):
            count.append(1)
            if len(count) == which + 1:
                if step == "after the sound":
                    real_unlink(self, missing_ok=missing_ok)
                crash()
        return real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace)
        patch.setattr(Path, "unlink", unlink)
        assert m.try_pieces(FIRST) == ""
        assert crashed.wait(10)
        time.sleep(0.05)
    after = meetings()
    in_transcript = which + step.startswith("after")
    assert listed(after) == {FIRST: 2 - in_transcript}
    assert len(marks((m.folder / FIRST).read_text(encoding="utf-8"))) == 2 - in_transcript
    assert len(after.kept()) == 2 - in_transcript
    if in_transcript < 2:
        again(after)
    assert whole(after)


def test_quitting_halfway_leaves_everything_whole(m, meetings):
    m.engine.fails = lambda words: False
    begin(m)
    before = m.saved()
    m.quit()  # does not wait for the speech engine
    [worker] = [thread for thread in threading.enumerate() if thread.name == "pieces again"]
    m.engine.gate.set()
    worker.join(10)
    assert not worker.is_alive() and m.saved() == before and len(m.kept()) == 2
    after = meetings()
    again(after)
    assert whole(after)


# --- one at a time, and after what comes first ---


def test_two_clicks_are_one_job(m):
    begin(m)
    assert m.try_pieces(FIRST) == "" and job(m)["status"] == "trying" and (job(m)["at"], job(m)["total"]) == (1, 2)
    finish(m)
    assert job(m)["number"] == 1 and whole(m)


def test_many_clicks_at_the_same_moment_are_one_job(m):
    m.engine.gate.clear()
    clicks = [threading.Thread(target=m.try_pieces, args=(FIRST,)) for _ in range(8)]
    for click in clicks:
        click.start()
    for click in clicks:
        click.join()
    finish(m)
    assert job(m)["number"] == 1 and whole(m)


def test_a_retry_and_new_notes_of_one_meeting_take_turns(m):
    m.mac.gate.clear()
    m.write_again(FIRST)
    assert m.try_pieces(FIRST) == "The notes of this meeting are being written. Try again when they are done."
    m.mac.gate.set()
    wait(lambda: m.window("state")["notesAgain"]["status"] == "done")
    begin(m)
    assert m.write_again(FIRST) == ("The missing pieces of this meeting are being tried again. Write the notes when that "
                                    "is done.")
    finish(m)
    assert whole(m) and m.window("meeting", id=FIRST)["notes"] == "## Summary\n\nThe launch is on Monday."


def test_a_meeting_being_recorded_comes_first(m):
    m.start()
    assert m.try_pieces(FIRST) == FIRST_COMES and m.try_pieces(SECOND) == FIRST_COMES
    m.stop()
    begin(m)
    m.start()  # while the first piece is with the engine
    message = ended(m)["message"]  # it does not wait for that piece
    m.engine.gate.set()
    assert message == f"2 pieces are still not written down. {FIRST_COMES} The sound is kept."
    m.room.play(me("we can start"), rest=1)
    m.stop()
    again(m)
    assert whole(m)


def dictate(m, words):
    """Hold the hotkey, say this, and return how long it took from the release until it was pasted."""
    before = len(m.app.deliverer.done)
    m.app.recorder.samples = (m.room._speech(words, ()) * 32767).astype("int16")
    hold(m.app)
    released = time.monotonic()
    wait(lambda: len(m.app.deliverer.done) > before, 10)
    return time.monotonic() - released


@pytest.mark.parametrize("engine", ["slow", "hangs"])
def test_a_dictation_does_not_wait_behind_a_piece_that_takes_long(m, engine):
    """With the app's own lock for the speech engine. The piece is tried again after it."""
    go_on, asked = threading.Event(), []

    def slow(words):
        if "budget" in words or "press" in words:
            asked.append(words)
            assert go_on.wait(20)
        return False

    m.engine.fails = slow
    assert m.try_pieces(FIRST) == ""
    wait(lambda: asked)
    assert dictate(m, "hello there") < 2 and m.errors() == []
    wait(lambda: len(asked) == 2)  # the same piece once more, now that nobody dictates
    assert asked[0] == asked[1] and job(m)["status"] == "trying"
    if engine == "slow":
        go_on.set()
        ended(m)
        assert whole(m)
    else:
        assert dictate(m, "and once more") < 2
        m.quit()
        go_on.set()
        assert len(m.kept()) == 2 and len(marks(m.saved())) == 2


def test_a_dictation_goes_first(m):
    hold_on = threading.Event()
    real = m.app.stt.transcribe_final
    m.app.stt.transcribe_final = lambda *args, **more: hold_on.wait(10) and "hello there"
    m.app._on_start()  # the hotkey goes down
    m.engine.asked.clear()
    assert m.try_pieces(FIRST) == ""
    time.sleep(0.3)
    assert job(m)["status"] == "trying" and not m.engine.asked.is_set()
    m.app._pressed_at -= 1.2
    m.app._on_stop(False, False)  # and up: now it is written down
    time.sleep(0.3)
    assert not m.engine.asked.is_set() and m.app._busy
    hold_on.set()
    ended(m)
    m.app.stt.transcribe_final = real
    assert whole(m) and len(m.app.deliverer.done) == 1


def test_settings_wait_until_it_is_done(m, monkeypatch):
    monkeypatch.setattr(settings, "validate", lambda values: (values, {}))
    monkeypatch.setattr(settings, "write_values", lambda values: True)
    monkeypatch.setattr(settings, "spawn_replacement", lambda: None)
    monkeypatch.setattr(app_module.threading, "Timer", lambda *_args: threading.Thread())

    def save():
        return httpx.post(f"http://127.0.0.1:{m.app.hub.port}/api/settings", json={"values": {}}, trust_env=False,
                          headers={"X-Token": m.app.hub._token})

    begin(m)
    assert save().json() == {"error": "Pieces of a meeting are being tried again. Wait until that is done, then save."}
    assert "are being tried again" in m.app.restart()
    finish(m)
    assert save().status_code == 200
    assert m.try_pieces(FIRST) == "Local Wisper is about to restart. Try again in a moment."


def test_with_the_window_closed_windows_says_how_it_ended(m):
    begin(m)
    m.app.hub._last_poll = -100.0
    m.engine.gate.set()
    wait(lambda: len(m.told) == 2)
    assert m.told[-1] == "2 pieces are now in the transcript." + AFTER


def test_what_was_said_is_not_in_the_log(m, caplog):
    caplog.set_level("DEBUG")
    m.engine.fails = failing("budget")
    again(m)
    for private in ("budget", "press", "Launch"):
        assert private not in caplog.text


def test_a_meeting_from_before_has_nothing_to_try(m):
    old = "2025-11-05 0930 meeting.md"
    text = "# Old plans\n\n## Transcript\n\n**[09:30:10] Speaker 1:** we need a room\n"
    (m.folder / old).write_text(text, encoding="utf-8")
    assert listed(m) == {FIRST: 2, old: 0} and m.try_pieces(old) == "There is no sound of missing pieces any more."
    assert m.try_pieces("..\\" + old) != "" and (m.folder / old).read_text(encoding="utf-8") == text
    again(m)
    assert (m.folder / old).read_text(encoding="utf-8") == text
