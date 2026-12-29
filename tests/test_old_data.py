"""Private data is deleted by itself after 90 days: history entries, failed recordings and failed pieces of meetings.
Nothing else is, ever. The whole app runs, with a clock that the test moves."""

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from local_wisper import app as app_module
from local_wisper import old_data, pieces, unfinished
from pretend import TONE, hold, me, settled, wait
from test_failed_pieces import FIRST, LOST, failing, listed, marks
from test_pieces_again import begin, ended, job

NOW = datetime(2026, 3, 2, 10, 0)  # when the pretend clock starts
MINUTE = 1 / 24 / 60
GONE = "1 piece of what was said is not written down, and its sound is gone: such sound is kept for 90 days."


def ago(days):
    return NOW - timedelta(days=days)


def entry(days, words="made up"):
    return json.dumps({"time": ago(days).isoformat(timespec="seconds"), "mode": "dictate", "model": "Mac",
                       "heard": words, "pasted": words}) + "\n"


def recording(days, ask=False):
    return unfinished.save(TONE, ask, ago(days).timestamp())


def piece(days, meeting=FIRST, side="me"):
    code = pieces.code_for(ago(days).timestamp(), side)
    pieces.save(TONE, code, meeting)
    return code


def line(code):
    return f"_[{code[9:11]}:{code[11:13]}:{code[13:15]}] Me: not written down (piece {code})_"


def names(folder):
    return sorted(path.name for path in folder.glob("*"))


class Data:
    """The data folder, as it is before the app starts."""

    def __init__(self, app, meetings, monkeypatch, tmp_path):
        self.history, self.notes = app.history, tmp_path / "Documents" / "Meeting Notes"
        self.looks, self._meetings = [], meetings
        real = app_module.App._delete_old

        def look(app):
            real(app)
            self.looks.append(app)

        monkeypatch.setattr(app_module.App, "_delete_old", look)
        monkeypatch.setattr(old_data, "LOOK_EVERY", 0.02)

    def write(self, *lines):
        self.history.write_bytes(b"".join(line if isinstance(line, bytes) else line.encode() for line in lines))

    def meeting(self, *codes, name=FIRST, said=True):
        self.notes.mkdir(parents=True, exist_ok=True)
        lines = ["**[10:00:01] Me:** good morning"] * said + [line(code) for code in codes]
        (self.notes / name).write_text("# Plans\n\n_2026-03-02 10:00_\n\nBuy tea.\n\n## Transcript\n\n" + "\n\n".join(lines) + "\n",
                                       encoding="utf-8")

    def start(self, **settings):
        self.m = self._meetings(**settings)
        self.look()
        return self.m

    def look(self):
        """Wait until the app has looked for old data, from beginning to end."""
        count = len(self.looks)
        wait(lambda: len(self.looks) >= count + 2, 10)

    def later(self, days):
        """The app stays on, and the clock goes on like the days do."""
        while days > 0:
            self.m.clock.move(min(days, 1) * 86400)
            days -= 1
            self.look()


@pytest.fixture
def data(app, meetings, monkeypatch, tmp_path):
    return Data(app, meetings, monkeypatch, tmp_path)


# --- what is deleted, and when ---


def test_a_start_deletes_what_is_older_than_90_days_and_nothing_younger(data):
    old, young = 90 + MINUTE, 90 - MINUTE
    data.write(entry(200), entry(old), entry(young), entry(1))
    for days in (old, young):
        for ask in (False, True):
            recording(days, ask)
    codes = [piece(days, side=side) for days in (old, young) for side in ("me", "others")]
    data.meeting(*codes)
    before = (data.notes / FIRST).read_bytes()
    m = data.start()
    assert data.history.read_text() == entry(young) + entry(1)
    stamp = f"{ago(young):%Y%m%d-%H%M%S-%f}"
    assert names(unfinished.FOLDER) == [f"{stamp}-ask.wav", f"{stamp}-dictate.wav"]
    assert names(pieces.FOLDER) == sorted(f"{code} {FIRST}.wav" for code in codes[2:])
    assert (data.notes / FIRST).read_bytes() == before
    assert len(m.app._failed) == 2 and listed(m) == {FIRST: 2}


def test_it_goes_on_every_day_without_a_restart(data):
    data.write(entry(88.5), entry(0))
    recording(88.5)
    piece(88.5)
    m = data.start()
    data.later(1)
    assert data.history.read_text() == entry(88.5) + entry(0)
    assert len(names(unfinished.FOLDER)) == len(names(pieces.FOLDER)) == 1
    data.later(1)
    assert data.history.read_text() == entry(0) and names(unfinished.FOLDER) == names(pieces.FOLDER) == []
    assert m.app._failed == []
    data.later(89)
    assert data.history.read_text() == ""


def test_the_app_looks_at_least_once_a_day_and_soon_after_sleep():
    assert old_data.LOOK_EVERY <= 3600  # of the time that the PC is on: it looks again within that after sleep


def test_after_a_weekend_of_sleep_it_catches_up(data):
    data.write(entry(88), entry(0))
    m = data.start()
    m.clock.move(2.8 * 86400)
    data.look()
    assert data.history.read_text() == entry(0)


def test_what_the_file_system_says_does_not_count(data):
    data.write(entry(0))
    old, young = recording(91), recording(1)
    old_piece, young_piece = (pieces.FOLDER / f"{piece(days)} {FIRST}.wav" for days in (91, 1))
    for path, days in (old, 1), (young, 400), (old_piece, 1), (young_piece, 400):
        os.utime(path, (ago(days).timestamp(),) * 2)
    data.start()
    assert names(unfinished.FOLDER) == [young.name] and names(pieces.FOLDER) == [young_piece.name]


def test_leftovers_go_too(data):
    """A sound that was not completely saved, a damaged one, a mark, and pieces of which no transcript says anything."""
    data.write(entry(0))
    recording(91).write_bytes(b"damaged")
    recording(92).with_suffix(".gone").touch()
    old = f"{ago(93):%Y%m%d-%H%M%S-%f}"
    code = piece(94)
    (pieces.FOLDER / f"{old}-me {FIRST}.wav").write_bytes(b"damaged")
    m = data.start()
    # A second app is still writing these, so they come after the start, which clears up such files itself.
    (unfinished.FOLDER / f"{old}-ask.tmp").write_bytes(b"half")
    (pieces.FOLDER / f"{old}-others {FIRST}.tmp").write_bytes(b"half")
    data.look()
    assert names(unfinished.FOLDER) == names(pieces.FOLDER) == [] and code and listed(m) == {}


def test_a_transcript_that_cannot_be_read_changes_nothing_about_the_age_of_a_sound(data):
    """Only the date in the name counts. Otherwise one damaged file would keep old sound for ever."""
    data.write(entry(0))
    old, young = piece(91), piece(89)
    data.meeting(old, young)
    (data.notes / FIRST).write_bytes(b"\xff damaged " + (data.notes / FIRST).read_bytes())
    before = (data.notes / FIRST).read_bytes()
    data.start()
    assert names(pieces.FOLDER) == [f"{young} {FIRST}.wav"] and (data.notes / FIRST).read_bytes() == before and old


# --- what is not ---


def test_history_that_cannot_be_read_stays_as_it_is_and_where_it_is(data):
    old = json.loads(entry(100))
    strange = [b"\xff\xfe not text\r\n", b"\n", b'{"time": "2025-01-01T10:00:00", "heard": "cut o\n', b"[1, 2]\n", b"7\n",
               json.dumps({**old, "time": None}).encode() + b"\n",
               json.dumps({**old, "time": 5}).encode() + b"\n",
               json.dumps({**old, "time": "long ago"}).encode() + b"\n",
               json.dumps({**old, "time": "2025-13-41T10:00:00"}).encode() + b"\n",
               json.dumps({**old, "time": "0001-01-01T00:00:00"}).encode() + b"\n",
               json.dumps({key: old[key] for key in ("heard", "pasted")}).encode() + b"\n",
               entry(-1).encode(), entry(-4000).encode(), b"[" * 200_000 + b"\n", b"\0" * 50 + b"\n",
               '{"time": "2026-03-01T10:00:00", "heard": "a\u2028b", "pasted": "é"}\r\n'.encode()]
    data.write(*(part for line in strange for part in (entry(100), line)), b'{"time": "2025-01-01T10:00:00", "he')
    data.start()
    assert data.history.read_bytes() == b"".join(strange) + b'{"time": "2025-01-01T10:00:00", "he'


@pytest.mark.parametrize("folder, name", [
    ("unfinished", "20251399-100000-000000-dictate.wav"), ("unfinished", "20250101-100000-000000-dictate.wav.bak"),
    ("unfinished", "20250101-100000-000000-other.wav"), ("unfinished", "20250101-100000-dictate.wav"),
    ("unfinished", "20250101-100000-000000-dictate.txt"), ("unfinished", "copy 20250101-100000-000000-dictate.wav"),
    ("unfinished", "20990101-100000-000000-dictate.wav"), ("unfinished", "notes.txt"),
    ("unfinished", "00010101-000000-000000-ask.wav"),
    ("data/unfinished-meetings", f"20251399-100000-000000-me {FIRST}.wav"),
    ("data/unfinished-meetings", "20250101-100000-000000-me.wav"),
    ("data/unfinished-meetings", f"20250101-100000-000000-us {FIRST}.wav"),
    ("data/unfinished-meetings", f"20990101-100000-000000-me {FIRST}.wav"),
    ("data/unfinished-meetings", FIRST)])
def test_a_file_without_a_date_of_the_app_stays(data, tmp_path, folder, name):
    data.write(entry(100), entry(0))
    path = tmp_path / folder / name
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    os.utime(path, (ago(400).timestamp(),) * 2)
    data.start()
    assert path.read_bytes() == b"x" and data.history.read_text() == entry(0)  # it did look


def test_a_folder_with_such_a_name_stays(data):
    data.write(entry(0))
    folder = unfinished.FOLDER / "20250101-100000-000000-dictate.wav"
    folder.mkdir(parents=True)
    data.start()
    assert folder.is_dir()


def test_nothing_else_is_touched(data, tmp_path):
    data.write(entry(100), entry(0))
    data.meeting(piece(100))
    for name in ("2025-01-01 1000 meeting.md", "2025-01-01 1000 (2) meeting.md"):
        data.meeting(name=name)
    others = [data.notes / "20250101-100000-000000-dictate.wav", data.notes / "2025-01-01 1000 meeting.tmp"]
    for folder in (tmp_path, tmp_path / "data"):
        folder.mkdir(exist_ok=True)
        others += [folder / name for name in (
            "2025-01-01 1000 meeting.md", "dictionary.json", "local-wisper.log", "local-wisper.log.1", "config.toml",
            "pill.json", "history.jsonl.bak", "history.tmp", "20250101-100000-000000-dictate.wav",
            f"20250101-100000-000000-me {FIRST}.wav")]
    for path in others:
        path.write_text('{"time": "2025-01-01T10:00:00"}\n')
        os.utime(path, (ago(400).timestamp(),) * 2)
    before = {path: path.read_bytes() for path in [*others, *data.notes.glob("*")]}
    data.start()
    data.later(100)
    assert data.history.read_text() == "" and names(pieces.FOLDER) == []
    assert {path: path.read_bytes() for path in before} == before


# --- a clock that is wrong ---


def all_there(data):
    return (data.history.read_text().startswith(entry(80)) and len(names(unfinished.FOLDER)) == 1
            and len(names(pieces.FOLDER)) == 1)


@pytest.fixture
def recent(data):
    data.write(entry(80), entry(0))
    recording(80)
    piece(80)
    return data


@pytest.mark.parametrize("wrong", [4, 30, 400, 36500])
def test_a_clock_that_jumps_ahead_for_a_moment_deletes_nothing(recent, wrong):
    m = recent.start()
    m.clock.change(wrong * 86400, after=0)
    for _ in range(5):
        m.clock.move(3600)
        recent.look()
    app_module.App._remember(False, "Mac", "hello", "hello")
    m.clock.change(-wrong * 86400, after=0)
    recent.look()
    assert all_there(recent)
    recent.later(3)
    assert all_there(recent)
    recent.later(9)
    assert not all_there(recent)  # at last


@pytest.mark.parametrize("before", [True, False], ids=["next start", "very first start"])
def test_a_clock_that_is_wrong_when_the_app_starts_deletes_nothing(recent, monkeypatch, before):
    """An empty battery. At the very first start only the history can say what day it was."""
    if before:
        recent.start().app._quit()
    right = old_data.time.time
    with monkeypatch.context() as patch:
        patch.setattr(old_data.time, "time", lambda: right() + 400 * 86400)
        m = recent.start()
        with recent.history.open("a") as file:  # a dictation meanwhile gets the wrong date, and does not prove it
            file.write(entry(-400))
        recent.look()
        assert all_there(recent)
    recent.look()
    recent.later(3)
    assert all_there(recent) and m.app._failed


def test_an_entry_from_an_even_later_wrong_date_does_not_prove_a_wrong_clock(recent, monkeypatch):
    recent.write(entry(80), entry(0), entry(-4000))
    right = old_data.time.time
    monkeypatch.setattr(old_data.time, "time", lambda: right() + 400 * 86400)
    recent.start()
    assert all_there(recent)


def test_a_new_date_is_believed_after_a_day(recent):
    """After a holiday the same is true as with a wrong clock, so the app waits a day."""
    m = recent.start()
    m.clock.move(20 * 86400)
    recent.look()
    assert all_there(recent)
    m.clock.move(86400 - 60)
    recent.look()
    assert all_there(recent)
    m.clock.move(120)
    recent.look()
    assert recent.history.read_text() == entry(0) and names(unfinished.FOLDER) == names(pieces.FOLDER) == []


def test_a_new_date_is_believed_after_a_restart_too(recent):
    m = recent.start()
    m.clock.move(20 * 86400)
    recent.look()
    m.app._quit()
    m.clock.move(5 * 86400)  # only used now and then
    recent.start()
    assert recent.history.read_text() == entry(0)


def test_two_different_wrong_dates_do_not_prove_each_other(recent):
    m = recent.start()
    m.clock.change(200 * 86400, after=0)
    recent.look()
    m.clock.change(300 * 86400, after=0)
    recent.look()
    assert all_there(recent)


def test_without_any_date_to_go_by_it_waits_a_day(data):
    recording(100)
    data.start()
    assert len(names(unfinished.FOLDER)) == 1
    data.later(1.1)
    assert names(unfinished.FOLDER) == []


@pytest.mark.parametrize("content", ["", "{", "[]", '{"seen": "x"}', '{"seen": NaN, "new": null}', '{"seen": 5}',
                                     '{"seen": 5, "new": NaN}', '{"seen": true, "new": null}'])
def test_a_damaged_file_about_the_clock_deletes_nothing_that_day(data, content):
    data.write(entry(100), entry(0))
    old_data.CLOCK_FILE.write_text(content)
    data.start()
    assert data.history.read_text() == entry(100) + entry(0)
    data.later(1.1)
    assert data.history.read_text() == entry(0)


def test_a_file_about_the_clock_that_cannot_be_read_deletes_nothing(data, monkeypatch):
    data.write(entry(100), entry(0))
    recording(100)
    old_data.CLOCK_FILE.mkdir()
    data.start()
    assert data.history.read_text() == entry(100) + entry(0) and len(names(unfinished.FOLDER)) == 1


def test_a_clock_that_is_put_back_deletes_nothing(recent):
    m = recent.start()
    m.clock.change(-9000 * 86400, after=0)
    recent.look()
    assert all_there(recent)
    m.clock.change(9000 * 86400, after=0)
    recent.look()
    assert all_there(recent)


# --- the history is always whole ---


def test_a_crash_at_any_moment_leaves_the_old_or_the_new_history(data, monkeypatch):
    """What is on the disk is looked at right before and right after each step."""
    data.write(entry(100), entry(1))
    seen = []
    for name in ("fsync", "replace"):
        def step(*args, _real=getattr(os, name), _name=name):
            seen.append((_name, data.history.read_text()))
            result = _real(*args)
            seen.append((_name, data.history.read_text()))
            return result
        monkeypatch.setattr(old_data.os, name, step)
    data.start()
    old, new = entry(100) + entry(1), entry(1)
    ours = [step for step in seen if step != ("replace", new)]
    assert ("fsync", old) in seen and {text for _name, text in seen} == {old, new}
    assert ours.index(("fsync", old)) < len(ours) and seen[-1][1] == new


def test_a_half_written_new_history_is_cleared_up_at_the_next_start(data):
    data.write(entry(1))
    left = data.history.with_name("history.jsonl.tmp")
    left.write_text(entry(100)[:40])
    data.start()
    assert not left.exists() and data.history.read_text() == entry(1)


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_full_disk_leaves_the_history_whole_and_the_rest_goes_on(data, monkeypatch, step):
    data.write(entry(100), entry(1))
    recording(100)
    real = getattr(os, step)

    def refuse(what, *args):
        if step == "fsync" or Path(what).name.startswith("history"):
            raise OSError(28, "No space left on device")
        return real(what, *args)

    with monkeypatch.context() as patch:
        patch.setattr(old_data.os, step, refuse)
        data.start()
        assert data.history.read_text() == entry(100) + entry(1) and names(unfinished.FOLDER) == []
        assert not data.history.with_name("history.jsonl.tmp").exists()
    data.look()
    assert data.history.read_text() == entry(1)


def test_an_entry_added_at_that_moment_is_not_lost_and_does_not_wait(data, monkeypatch):
    data.write(entry(100), entry(1))
    busy, go_on, real = threading.Event(), threading.Event(), os.fsync

    def slow(number):
        real(number)
        if threading.current_thread() is not threading.main_thread() and not busy.is_set():
            busy.set()
            assert go_on.wait(10)

    monkeypatch.setattr(old_data.os, "fsync", slow)
    threading.Thread(target=data._meetings, daemon=True).start()
    assert busy.wait(10)
    started = time.monotonic()
    app_module.App._remember(False, "Mac", "new words", "New words.")
    assert time.monotonic() - started < 0.5
    go_on.set()
    wait(lambda: "new words" in data.history.read_text() and entry(100) not in data.history.read_text())
    [kept, new] = data.history.read_text().splitlines(keepends=True)
    assert kept == entry(1) and json.loads(new)["pasted"] == "New words."


def test_no_entry_is_lost_while_many_are_added_and_deleted(data):
    data.write(entry(1))
    data.start()
    for number in range(300):
        app_module.App._remember(False, "Mac", f"words {number}", "x")
        with old_data.history_lock, data.history.open("a") as file:
            file.write(entry(100))
    data.look()
    assert [json.loads(line)["heard"] for line in data.history.read_text().splitlines()] == \
        ["made up", *(f"words {number}" for number in range(300))]


def test_an_entry_added_at_the_very_moment_of_replacing_is_not_lost(data, monkeypatch):
    data.write(entry(100), entry(1))
    real, adding = os.replace, []

    def replace(source, target):
        if Path(target) == data.history and not adding:
            adding.append(threading.Thread(target=app_module.App._remember, args=(False, "Mac", "new words", "x")))
            adding[0].start()
            adding[0].join(0.3)
        real(source, target)

    monkeypatch.setattr(old_data.os, "replace", replace)
    data.start()
    adding[0].join(5)
    assert data.history.read_text().startswith(entry(1)) and "new words" in data.history.read_text()


def test_a_history_changed_by_hand_at_that_moment_stays(data, monkeypatch):
    data.write(entry(100), entry(1))
    real, changed = os.fsync, []

    def fsync(number):
        real(number)
        if not changed:
            changed.append(True)
            data.write(entry(100), entry(1, "corrected"))

    monkeypatch.setattr(old_data.os, "fsync", fsync)
    data.start()
    assert changed and data.history.read_text() == entry(1, "corrected")


def test_a_history_that_is_being_read_is_done_soon_after(data, monkeypatch):
    monkeypatch.setattr(old_data, "LOOK_EVERY", 3600)
    data.write(entry(100), entry(1))
    with data.history.open("rb") as reader:  # Windows replaces no file that is open
        m = data._meetings()
        data.m = m
        time.sleep(0.3)
        assert reader.read() == (entry(100) + entry(1)).encode()
        app_module.App._remember(False, "Mac", "meanwhile", "x")
    wait(lambda: entry(100) not in data.history.read_text(), 5)
    assert data.history.read_text().startswith(entry(1)) and "meanwhile" in data.history.read_text()


# --- what is being used at that moment ---


def test_a_recording_that_is_tried_again_stays_until_that_is_over(data):
    data.write(entry(0))
    path = recording(89.9)
    m = data.start()
    m.engine.gate.clear()
    m.engine.asked.clear()
    m.app._retry(everything=True)
    assert m.engine.asked.wait(10)
    data.later(1)
    assert path.exists() and m.app._pending
    m.engine.fails = lambda words: True
    m.engine.gate.set()
    settled(m.app)
    data.look()
    assert not path.exists() and m.app._failed == []


def test_a_recording_that_is_waiting_for_its_turn_stays_too(data):
    data.write(entry(0))
    paths = [recording(89.9), recording(89.8)]
    m = data.start()
    m.engine.gate.clear()
    m.app._retry(everything=True)
    data.later(1)
    assert all(path.exists() for path in paths)
    m.engine.gate.set()
    settled(m.app)
    assert m.app.jobs.empty()


def test_pieces_that_are_tried_again_stay_until_that_is_over(data):
    data.write(entry(0))
    codes = [piece(89.9), piece(89.8)]
    data.meeting(*codes)
    m = data.start()
    begin(m)
    data.later(1)
    assert len(m.kept()) == 2
    m.engine.fails = lambda words: True
    m.engine.gate.set()
    ended(m)
    data.look()
    assert m.kept() == [] and marks(m.saved()) != []
    assert job(m)["message"] == "" and job(m)["left"] == 0  # it said that the sound is kept


def test_a_file_that_is_in_use_is_deleted_later(data):
    data.write(entry(0))
    paths = [recording(100), pieces.FOLDER / f"{piece(100)} {FIRST}.wav"]
    with paths[0].open("rb"), paths[1].open("rb"):
        m = data.start()
        assert all(path.exists() for path in paths) and m.app._failed == []
    wait(lambda: not any(path.exists() for path in paths), 10)


# --- what the owner sees ---


def test_a_deleted_recording_is_not_offered_any_more_and_does_not_come_back(data):
    data.write(entry(0))
    recording(89.5)
    recording(1)
    m = data.start()
    assert len(m.app._failed) == 2
    data.later(1)
    assert len(m.app._failed) == 1
    m.quit()
    assert len(names(unfinished.FOLDER)) == 1


def test_one_that_is_only_in_memory_goes_too(data, monkeypatch):
    """The disk could not be written when it failed."""
    data.write(entry(0))
    with monkeypatch.context() as patch:
        patch.setattr(app_module, "time", type("T", (), {**{name: staticmethod(getattr(time, name)) for name in (
            "monotonic", "sleep")}, "time": staticmethod(lambda: ago(89.9).timestamp())}))
        patch.setattr(unfinished, "save", lambda *_args: 1 / 0)
        m = data.start()
        m.engine.fails = lambda words: True
        hold(m.app)
        wait(lambda: m.app._failed)
        settled(m.app)
        [job] = m.app._failed
        data.later(1)
        assert m.app._failed == [] and m.app.overlay.names()[-1] != "error" and "forget_retry" in m.app.overlay.names()
    m.app._keep_on_disk([job])  # the pipeline was just about to save it once more
    m.quit()
    assert names(unfinished.FOLDER) == []


def test_a_meeting_no_longer_offers_deleted_pieces_and_says_that_their_sound_is_gone(data):
    data.write(entry(0))
    old, young = piece(89.5), piece(1)
    data.meeting(old, young)
    m = data.start()
    assert listed(m) == {FIRST: 2} and m.window("meeting", id=FIRST)["missing"] == []
    data.later(1)
    shown = m.window("meeting", id=FIRST)
    assert listed(m) == {FIRST: 1} and shown["pieces"] == 1 and shown["missing"] == [GONE]
    data.later(89)
    shown = m.window("meeting", id=FIRST)
    assert listed(m) == {FIRST: 0} and shown["missing"] == [
        "2 pieces of what was said are not written down, and their sound is gone: such sound is kept for 90 days."]
    assert m.try_pieces(FIRST) == "There is no sound of missing pieces any more."
    assert len(marks(m.saved())) == 2 and shown["notes"] == "Buy tea." and len(shown["entries"]) == 1


def test_sound_that_was_lost_is_still_called_lost(data):
    data.write(entry(0))
    old, young = piece(100), piece(1)
    data.meeting(old, young)
    (pieces.FOLDER / f"{young} {FIRST}.wav").unlink()
    m = data.start()
    assert m.window("meeting", id=FIRST)["missing"] == [LOST, GONE]


def test_only_numbers_are_in_the_log(data, caplog):
    caplog.set_level("INFO")
    data.write(entry(100, "a private word"), entry(0))
    recording(100)
    piece(100)
    data.start()
    assert "private" not in caplog.text and "meeting.md" not in caplog.text
    said = [record.getMessage() for record in caplog.records if "90 days" in record.getMessage()]
    assert said == ["Deleted after 90 days: 1 of the history", "Deleted after 90 days: 1 of the failed recordings",
                    "Deleted after 90 days: 1 of the failed pieces of meetings"]


# --- it stays out of the way ---


def test_the_start_and_a_dictation_do_not_wait_for_it(data, monkeypatch):
    data.write(entry(100), entry(0))
    go_on, busy = threading.Event(), threading.Event()
    real = app_module.App._delete_old

    def slow(app):
        busy.set()
        go_on.wait(10)
        real(app)

    monkeypatch.setattr(app_module.App, "_delete_old", slow)
    started = time.monotonic()
    m = data._meetings()
    assert busy.wait(5) and time.monotonic() - started < 2
    hold(m.app)
    settled(m.app)
    assert not go_on.is_set()
    go_on.set()


def test_what_cannot_be_listed_is_left_for_later_and_the_rest_goes_on(data, monkeypatch):
    data.write(entry(100), entry(0))
    recording(100)
    piece(100)
    real = Path.iterdir

    def iterdir(path):
        if path == unfinished.FOLDER:
            raise PermissionError(13, "no")
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", iterdir)
        m = data.start()
        assert len(names(unfinished.FOLDER)) == 1 and names(pieces.FOLDER) == [] and data.history.read_text() == entry(0)
    data.look()
    assert names(unfinished.FOLDER) == [] and m.app._failed == []


def test_nothing_is_deleted_once_the_app_is_closing(data):
    data.write(entry(89.9), entry(0))
    m = data.start()
    m.quit()
    time.sleep(0.1)
    m.clock.move(86400)
    time.sleep(0.2)
    assert data.history.read_text() == entry(89.9) + entry(0)


def test_a_new_failed_piece_is_kept_while_it_looks(data):
    data.write(entry(0))
    m = data.start()
    m.engine.fails = failing("budget")
    m.start()
    m.room.play(me("the budget is too high"), me("the launch is on Monday"))
    m.stop()
    data.look()
    assert len(m.kept()) == 1 and re.search("not written down", m.saved())
