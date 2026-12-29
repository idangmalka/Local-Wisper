"""The button that writes the notes of a saved meeting again: what is sent, what is in the file after it, and what the
window says. The file must never be worse off."""

import os
import threading
from pathlib import Path

import httpx
import pytest

from local_wisper import app as app_module
from local_wisper import brain as brain_module
from local_wisper import settings
from pretend import me, others, wait

OLD, OTHER = "2025-11-05 0930 meeting.md", "2025-11-06 1400 (2) meeting.md"
GAPS = """\
_"Desk microphone" was recorded, because the microphone chosen in Settings could not be used._

_The speakers were not recorded from 09:31:00, so the other side may be missing after that, or be written down as "Me"._
"""
TRANSCRIPT = """\
## Transcript

**[09:30:10] Speaker 1:** we need a room for Speaker 2

**[09:30:15] Me:** yes we do

**[09:30:20] Dana:** I will  book it
"""
NOTES = "## Summary\n\nSpeaker 1 books a room.\n\n## Action items\n\n- [x] Ask Dana"
NEW = "# Room for the launch\n\n## Summary\n\nSpeaker 1 needs a room. Dana books it."


def meeting(title="Old plans", notes=NOTES, gaps=GAPS, date="_2025-11-05 09:30 · 12 min_", transcript=TRANSCRIPT):
    return "\n\n".join(part.strip("\n") for part in (f"# {title}", date, gaps, notes) if part) + "\n\n" + transcript


def save(m, text=None, name=OLD, newline=None):
    m.folder.mkdir(parents=True, exist_ok=True)
    path = m.folder / name
    path.write_text(meeting() if text is None else text, encoding="utf-8", newline=newline)
    return path


@pytest.fixture
def m(meetings):
    made = meetings()
    made.mac.notes = NEW
    yield made
    made.mac.gate.set()


def job(m):
    return m.window("state")["notesAgain"]


def ended(m):
    wait(lambda: job(m)["status"] != "writing", 10)
    return job(m)


def begin(m, name=OLD):
    """Click, and return once the Mac has been asked and is thinking."""
    m.mac.gate.clear()
    before = len(m.mac.asked)
    assert m.write_again(name) == ""
    wait(lambda: len(m.mac.asked) > before, 10)


def finish(m):
    m.mac.gate.set()
    return ended(m)


def failed(m, because):
    end = ended(m)
    assert (end["status"], end["message"]) == (
        "failed", f"The notes were not written. {because} Nothing was changed.")


NEW_NOTES = NEW.partition("\n\n")[2]


# --- new notes and a new title; the rest stays ---


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_new_notes_and_title_replace_the_old_and_nothing_else_changes(m, newline):
    path = save(m, newline=newline)
    assert m.write_again(OLD) == ""
    assert ended(m) == {"number": 1, "id": OLD, "status": "done", "message": ""}
    expected = meeting(title="Room for the launch", notes=NEW_NOTES)
    assert path.read_bytes() == expected.replace("\n", newline).encode()
    shown = m.window("meeting", id=OLD)
    assert shown["title"] == "Room for the launch" and shown["notes"] == NEW_NOTES and len(shown["missing"]) == 2
    assert m.window("state")["meetings"][0]["title"] == "Room for the launch"
    assert [p.name for p in m.files()] == [OLD]  # nothing is left behind


@pytest.mark.parametrize("before", [
    meeting(title="Meeting", notes=""), meeting(title="Meeting", notes="", gaps=""),
    meeting(title="Meeting in progress", notes="", gaps="", date="_2025-11-05 09:30_"),  # after a crash
    meeting(title="Meeting", notes="", gaps="", date=""),
], ids=["with gaps", "without", "after a crash", "without a date"])
def test_notes_are_filled_in_if_there_were_none(m, before):
    path = save(m, before)
    m.write_again(OLD)
    assert ended(m)["status"] == "done"
    above = before.partition("## Transcript")[0].partition("\n\n")[2]
    assert path.read_text(encoding="utf-8") == f"# Room for the launch\n\n{above}{NEW_NOTES}\n\n{TRANSCRIPT}"


def test_a_meeting_held_while_the_mac_was_off_gets_the_same_notes_as_it_would_have(m):
    m.mac.on = False
    m.start()
    m.room.play(others("good morning shall we begin"), me("yes the launch is on Monday"))
    m.stop()
    [path] = m.files()
    transcript = m.saved().partition("## Transcript\n\n")[2]
    m.mac.on = True  # the app still thinks it is off, for up to a minute
    m.write_again(path.name)
    assert ended(m)["status"] == "done"
    assert m.mac.asked == [f"<transcript>\n{transcript}</transcript>"]
    assert m.saved() == f"# Room for the launch\n\n_2026-03-02 10:00 · 1 min_\n\n{NEW_NOTES}\n\n## Transcript\n\n{transcript}"


def test_the_mac_is_told_what_is_missing_and_not_the_old_notes(m):
    save(m)
    m.write_again(OLD)
    ended(m)
    [asked] = m.mac.asked
    gaps = "\n\n".join(line.strip("_") for line in GAPS.splitlines() if line)
    assert asked == f"<transcript>\n{gaps}\n\n{TRANSCRIPT.partition(chr(10) * 2)[2]}</transcript>"


def test_a_gap_noted_inside_the_transcript_stays_there(m):
    """As after a crash."""
    transcript = TRANSCRIPT + "\n" + GAPS
    path = save(m, meeting(title="Meeting in progress", notes="", gaps="", transcript=transcript))
    m.write_again(OLD)
    ended(m)
    assert path.read_text(encoding="utf-8").endswith(transcript)
    assert len(m.window("meeting", id=OLD)["missing"]) == 2


def test_a_very_long_meeting_is_written_in_parts(m, monkeypatch):
    monkeypatch.setattr(brain_module.Brain, "room", lambda self: 2000)
    transcript = "## Transcript\n\n" + "\n\n".join(f"**[10:00:{i:02d}] Me:** {'word ' * 100}{i}" for i in range(20)) + "\n"
    path = save(m, meeting(transcript=transcript))
    m.write_again(OLD)
    assert ended(m)["status"] == "done" and len(m.mac.asked) > 5
    assert path.read_text(encoding="utf-8").endswith(NEW_NOTES + "\n\n" + transcript)


@pytest.mark.parametrize("answer, title, notes", [
    ("## Summary\n\nNo title came.", "Old plans", "## Summary\n\nNo title came."),
    ("# T\n\n## Transcript\n\n**[09:30:10] Me:** made up\n\n## Summary\n\nx", "T",
     "## Transcript\n\n**[09:30:10] Me:** made up\n\n## Summary\n\nx"),
    ("# T\n\n_2020-01-01 10:00_\n\n" + GAPS + "\n## Summary\n\nx", "T", "## Summary\n\nx"),
], ids=["no title", "a transcript of its own", "a date and gaps of its own"])
def test_odd_answers_do_not_harm_the_rest(m, answer, title, notes):
    path = save(m)
    m.mac.notes = answer
    for _ in range(2):  # and the file can still be read the next time
        m.write_again(OLD)
        assert ended(m)["status"] == "done"
        assert path.read_text(encoding="utf-8") == meeting(title=title, notes=notes)
    assert [entry["text"] for entry in m.window("meeting", id=OLD)["entries"]] == [
        "we need a room for Speaker 2", "yes we do", "I will  book it"]
    assert "made up" not in m.mac.asked[-1]


# --- failures leave the file as it was ---


def test_a_mac_that_is_off(m):
    path = save(m)
    before = path.read_bytes()
    m.mac.on = False
    m.write_again(OLD)
    failed(m, "Your Mac isn't answering. Check that it is on, then try again.")
    assert path.read_bytes() == before
    m.mac.on = True
    m.write_again(OLD)  # at once, without waiting for the minute in which the Mac is left alone
    assert ended(m) == {"number": 2, "id": OLD, "status": "done", "message": ""}


def test_an_answer_without_notes(m):
    path = save(m)
    m.mac.notes = "# Only a title"
    m.write_again(OLD)
    failed(m, "The model sent back no notes.")
    assert path.read_text(encoding="utf-8") == meeting()


def test_an_unexpected_error_ends_the_job_too(m, monkeypatch):
    path = save(m)
    with monkeypatch.context() as patch:
        patch.setattr(brain_module.Brain, "meeting_notes", lambda *_args: 1 / 0)
        m.write_again(OLD)
        failed(m, "Something went wrong.")
    assert path.read_text(encoding="utf-8") == meeting()
    m.write_again(OLD)
    assert ended(m)["status"] == "done"


@pytest.mark.parametrize("broken", ["fsync", "replace"])
def test_a_file_that_cannot_be_saved(m, monkeypatch, broken):
    path = save(m)
    begin(m)
    with monkeypatch.context() as patch:
        def refuse(*_args):
            raise OSError("disk full")
        patch.setattr(os, "fsync", refuse) if broken == "fsync" else patch.setattr(Path, "replace", refuse)
        finish(m)
    failed(m, "The file can't be saved. Is the disk full, or the file open in another program?")
    assert path.read_text(encoding="utf-8") == meeting() and m.files() == [path]


def test_a_file_that_is_being_read_just_then_is_saved_a_moment_later(m):
    path = save(m)
    begin(m)
    with path.open(encoding="utf-8"):  # Windows then refuses to replace it
        m.mac.gate.set()
        threading.Event().wait(0.3)
        assert job(m)["status"] == "writing"
    assert ended(m)["status"] == "done" and m.window("meeting", id=OLD)["notes"] == NEW_NOTES


@pytest.mark.parametrize("name, text, because", [
    (OTHER, None, "This meeting's file can't be read."),
    ("..\\" + OLD, None, "This meeting's file can't be read."),
    (OLD, meeting(transcript="## Transcript\n"), "There is no transcript to write notes from."),
], ids=["not there", "another folder", "nothing said"])
def test_what_cannot_be_done_is_said_at_once(m, name, text, because):
    path = save(m, text)
    before = path.read_bytes()
    assert m.write_again(name) == because
    assert job(m) is None and m.mac.asked == [] and path.read_bytes() == before


# --- one click, one job ---


def test_a_second_click_does_not_start_it_twice(m):
    save(m), save(m, name=OTHER)
    begin(m)
    assert job(m) == {"number": 1, "id": OLD, "status": "writing", "message": ""}
    assert m.write_again(OLD) == ""
    assert m.write_again(OTHER) == "The notes of another meeting are being written. Try again when they are done."
    assert finish(m)["number"] == 1 and len(m.mac.asked) == 1
    m.write_again(OTHER)
    assert ended(m) == {"number": 2, "id": OTHER, "status": "done", "message": ""}


def test_many_clicks_at_the_same_moment_are_one_job(m):
    save(m)
    m.mac.gate.clear()
    clicks = [threading.Thread(target=m.write_again, args=(OLD,)) for _ in range(8)]
    for click in clicks:
        click.start()
    for click in clicks:
        click.join()
    assert finish(m)["number"] == 1 and len(m.mac.asked) == 1


# --- changes made while the notes are being written ---


def test_a_speaker_renamed_meanwhile_keeps_the_new_name(m):
    path = save(m)
    m.mac.notes = "# Speaker 1 needs a room\n\n## Summary\n\nSpeaker 1 asks Dana. Me agrees. Not Speaker 10."
    begin(m)
    m.name(OLD, "Speaker 1", "Ann")
    m.name(OLD, "Ann", "Anna")  # a second thought
    m.name(OLD, "Dana", "Speaker 1")
    m.name(OLD, "Me", "Idan")
    assert finish(m)["status"] == "done"
    names = TRANSCRIPT.replace("Speaker 1:", "Anna:").replace("Dana:", "Speaker 1:").replace("Me:", "Idan:")
    assert path.read_text(encoding="utf-8") == meeting(
        title="Anna needs a room", notes="## Summary\n\nAnna asks Speaker 1. Me agrees. Not Speaker 10.", transcript=names)


def test_a_speaker_renamed_in_another_meeting_changes_nothing_here(m):
    path = save(m)
    save(m, name=OTHER)
    begin(m)
    m.name(OTHER, "Speaker 1", "Eve")
    finish(m)
    assert path.read_text(encoding="utf-8") == meeting(title="Room for the launch", notes=NEW_NOTES)


def test_a_name_given_before_is_not_used_the_next_time(m):
    save(m)
    begin(m)
    m.name(OLD, "Speaker 1", "Ann")
    finish(m)
    m.write_again(OLD)  # the pretend Mac still says "Speaker 1", now about somebody else
    ended(m)
    assert m.window("meeting", id=OLD)["notes"] == NEW_NOTES


def test_a_rename_while_the_mac_fails_stays(m):
    path = save(m)
    begin(m)
    m.name(OLD, "Speaker 1", "Ann")
    m.mac.notes = ""
    m.mac.gate.set()
    assert ended(m)["status"] == "failed"
    assert path.read_text(encoding="utf-8") == meeting(notes=NOTES.replace("Speaker 1", "Ann"),
                                                       transcript=TRANSCRIPT.replace("Speaker 1:", "Ann:"))


def test_a_title_typed_in_the_file_meanwhile_stays(m):
    path = save(m)
    begin(m)
    save(m, meeting(title="My own title"))
    assert finish(m)["status"] == "done"
    assert path.read_text(encoding="utf-8") == meeting(title="My own title", notes=NEW_NOTES)


@pytest.mark.parametrize("change", [("books a room", "books two rooms"), ("yes we do", "yes we did")],
                         ids=["notes", "transcript"])
def test_other_changes_in_the_file_meanwhile_are_not_written_over(m, change):
    path = save(m)
    begin(m)
    save(m, meeting().replace(*change))
    finish(m)
    failed(m, "The meeting's file was changed in the meantime. Try again.")
    assert path.read_text(encoding="utf-8") == meeting().replace(*change)


def test_a_meeting_deleted_meanwhile_does_not_come_back(m):
    path = save(m)
    begin(m)
    path.unlink()
    finish(m)
    failed(m, "The meeting's file was deleted or moved.")
    assert m.files() == []


def test_a_new_meeting_meanwhile_is_recorded_as_always(m):
    path = save(m)
    begin(m)
    m.start()
    live = m.window("state")["live"]["id"]
    assert m.write_again(live) == "This meeting isn't finished yet. Its notes are written when it is."
    m.room.play(me("the launch is on Monday"))
    assert finish(m)["status"] == "done"
    assert m.window("state")["live"]["status"] == "recording"
    m.stop()
    assert m.told[-1] == "Meeting notes are ready"
    assert "the launch is on Monday" in (m.folder / live).read_text(encoding="utf-8")
    assert path.read_text(encoding="utf-8") == meeting(title="Room for the launch", notes=NEW_NOTES)


def test_with_the_window_closed_it_goes_on_and_windows_says_how_it_ended(m):
    path = save(m)
    begin(m)
    m.app.hub._last_poll = -100.0  # closed a while ago
    m.mac.gate.set()
    wait(lambda: m.told)
    assert m.told == ["The new meeting notes are ready"]
    assert path.read_text(encoding="utf-8") == meeting(title="Room for the launch", notes=NEW_NOTES)
    assert job(m)["status"] == "done"  # for when it is opened again
    begin(m)
    m.window("state")  # open
    assert finish(m)["status"] == "done"
    assert len(m.told) == 1


def test_quitting_meanwhile_leaves_the_old_notes(m):
    path = save(m)
    begin(m)
    m.quit()  # does not wait for the Mac
    [writer] = [thread for thread in threading.enumerate() if thread.name == "notes again"]
    m.mac.gate.set()
    writer.join(10)
    assert path.read_text(encoding="utf-8") == meeting() and m.files() == [path]


def test_saving_settings_waits_until_the_notes_are_there(m, monkeypatch):
    saved = []
    monkeypatch.setattr(settings, "validate", lambda values: (values, {}))
    monkeypatch.setattr(settings, "write_values", lambda values: saved.append(values) or True)
    monkeypatch.setattr(settings, "write_api_key", lambda *args: saved.append(args))
    monkeypatch.setattr(settings, "spawn_replacement", lambda: saved.append("restart"))
    monkeypatch.setattr(app_module.threading, "Timer", lambda *_args: threading.Thread())

    def post(page, body):
        return httpx.post(f"http://127.0.0.1:{m.app.hub.port}/api/{page}", json=body, trust_env=False,
                          headers={"X-Token": m.app.hub._token})

    save(m)
    begin(m)
    for page, body in (("settings", {"values": {}}), ("apikey", {"which": "mac", "key": "made-up-key-0123456789"})):
        reply = post(page, body)
        assert reply.status_code == 409 and "Meeting notes are being written" in reply.json()["error"]
    assert "Meeting notes are being written" in m.app.restart() and saved == []
    finish(m)
    assert post("settings", {"values": {}}).json() == {"ok": True, "restarting": True} and saved == [{}, "restart"]


# --- where the text goes ---


@pytest.mark.parametrize("backup", [False, True])
def test_claude_is_only_asked_if_the_owner_turned_it_on(meetings, monkeypatch, backup):
    asked = []
    monkeypatch.setattr(brain_module.Brain, "_claude_call",
                        lambda self, system, messages, **_more: asked.append(messages[0]["content"]) or (NEW, ""))
    m = meetings(claude_backup=backup)
    m.mac.on = False
    path = save(m)
    m.write_again(OLD)
    assert ended(m)["status"] == ("done" if backup else "failed")
    assert len(asked) == backup and (path.read_text(encoding="utf-8") == meeting()) != backup


def test_nothing_is_sent_with_the_model_turned_off(meetings):
    m = meetings(claude_enabled=False, claude_backup=True)
    path = save(m)
    assert m.write_again(OLD) == 'Turn on "Tidy the text" in Settings first. The same model writes the notes.'
    assert m.mac.asked == [] and path.read_text(encoding="utf-8") == meeting()


def test_nothing_said_or_written_reaches_the_log(m, caplog):
    caplog.set_level("INFO")
    save(m)
    for m.mac.on in (True, False):
        m.write_again(OLD)
        ended(m)
    m.quit()
    for private in ("room", "Dana", "Old plans", "launch"):
        assert private not in caplog.text
