"""Private data is deleted by itself after 90 days: history entries, failed recordings and failed pieces of meetings.
Nothing else is, ever. The whole app runs, with a clock that the test moves."""

import json
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_wisper import app as app_module
from local_wisper import old_data, pieces, unfinished
from local_wisper.audio import to_wav
from local_wisper.stt import Transcriber
from pretend import TONE, hold, me, settled, wait
from test_failed_pieces import FIRST, LOST, failing, listed, marks
from test_pieces_again import begin, dictate, ended, job

NOW = datetime(2026, 3, 2, 10, 0)  # when the pretend clock starts
LIMIT = 90 + 26 / 24  # days: 90, and the most that two time zones can differ
SECOND = 1 / 24 / 3600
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
        self._app, self.m = app, None
        # What the app gives a date gets that of the pretend clock too.
        monkeypatch.setattr(app_module, "time", SimpleNamespace(time=lambda: old_data.time.time(), sleep=time.sleep,
                                                                monotonic=time.monotonic))
        monkeypatch.setattr(app_module, "datetime", old_data.datetime)

    def remember(self, words, pasted="x"):
        """A dictation that worked is added to the history."""
        (self.m.app if self.m else self._app)._remember(False, "Mac", words, pasted)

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

    def later_start(self, days):
        """The app is closed and the PC is off for so many days."""
        self.m.app._quit()
        self.m.clock.move(days * 86400)
        return self.start()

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
    old, young = LIMIT + SECOND, LIMIT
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
    data.write(entry(89.5), entry(0))
    recording(89.5)
    piece(89.5)
    m = data.start()
    data.later(1)
    assert data.history.read_text() == entry(89.5) + entry(0)
    assert len(names(unfinished.FOLDER)) == len(names(pieces.FOLDER)) == 1
    data.later(1)
    assert data.history.read_text() == entry(0) and names(unfinished.FOLDER) == names(pieces.FOLDER) == []
    assert m.app._failed == []
    data.later(90)
    assert data.history.read_text() == ""


def test_the_app_looks_at_least_once_a_day_and_soon_after_sleep():
    assert old_data.LOOK_EVERY <= 3600  # of the time that the PC is on: it looks again within that after sleep


def test_after_a_weekend_of_sleep_it_catches_up(data):
    data.write(entry(89), entry(0))
    m = data.start()
    m.clock.move(2.8 * 86400)
    data.look()
    assert data.history.read_text() == entry(0)


def test_what_the_file_system_says_does_not_count(data):
    data.write(entry(0))
    old, young = recording(92), recording(1)
    old_piece, young_piece = (pieces.FOLDER / f"{piece(days)} {FIRST}.wav" for days in (92, 1))
    for path, days in (old, 1), (young, 400), (old_piece, 1), (young_piece, 400):
        os.utime(path, (ago(days).timestamp(),) * 2)
    data.start()
    assert names(unfinished.FOLDER) == [young.name] and names(pieces.FOLDER) == [young_piece.name]


def test_leftovers_go_too(data):
    """A sound that was not completely saved, a damaged one, a mark, and pieces of which no transcript says anything."""
    data.write(entry(0))
    recording(95).write_bytes(b"damaged")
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
    old, young = piece(92), piece(89)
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
    old_data.CLOCK_FILE.write_text(json.dumps({"last": NOW.timestamp(), "gaps": []}))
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


@pytest.mark.parametrize("name", ["dictate (2)", "other", "ask copy"])
def test_a_copy_of_a_recording_made_by_hand_stays(data, name):
    """The app offers it, because there is sound in it."""
    data.write(entry(100), entry(0))
    path = recording(100).rename(unfinished.FOLDER / f"20250101-100000-000000-{name}.wav")
    m = data.start()
    assert data.history.read_text() == entry(0) and len(m.app._failed) == 1
    assert path.read_bytes() == to_wav(TONE)


@pytest.mark.parametrize("name", ["personal", "20250101-100000-000000-other", "20251399-100000-000000-dictate"])
def test_the_start_leaves_marks_and_halves_of_others_alone(data, tmp_path, name):
    data.write(entry(0))
    unfinished.FOLDER.mkdir()
    pieces.FOLDER.mkdir(parents=True)
    ours = [unfinished.FOLDER / f"{name}.wav", unfinished.FOLDER / f"{name}.gone", unfinished.FOLDER / f"{name} 2.tmp",
            unfinished.FOLDER / f"{name}-x.tmp", pieces.FOLDER / f"{name}.tmp"]
    for path in ours:
        path.write_bytes(to_wav(TONE) + b"x")
    data.start()
    assert all(path.read_bytes() == to_wav(TONE) + b"x" for path in ours)


@pytest.mark.parametrize("name", [f"20250230-100000-000000-me {FIRST}", "20250101-100000-000000-me 2025-02-30 1000 meeting.md",
                                  "20250101-100000-000000-me 2025-01-01 2460 meeting.md"])
def test_the_start_leaves_a_half_piece_with_an_impossible_date_alone(data, name):
    data.write(entry(0))
    pieces.FOLDER.mkdir(parents=True)
    path = pieces.FOLDER / f"{name}.tmp"
    path.write_bytes(b"half")
    data.start()
    assert path.read_bytes() == b"half"


def test_only_pieces_with_the_name_of_a_real_meeting_go(data):
    data.write(entry(0))
    ours = [FIRST, "2026-03-02 1000 (2) meeting.md", "2026-03-02 1000 (12) meeting.md"]
    others = ["personal copy", "2026-03-02 1000 (1) meeting.md", "2026-03-02 1000 (02) meeting.md", f"{FIRST} (2)",
              "2025-13-32 2560 meeting.md", "2025-02-30 1000 meeting.md", "2025-02-28 2460 meeting.md", f"my {FIRST}",
              "2026-03-02 1000 meeting"]
    for name in ours + others:
        pieces.save(TONE, "20250101-100000-000000-me", name)
    data.start()
    assert names(pieces.FOLDER) == sorted(f"20250101-100000-000000-me {name}.wav" for name in others)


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


@pytest.mark.parametrize("wrong", [12, 30, 400, 36500])
def test_a_clock_that_jumps_ahead_for_a_moment_deletes_nothing(recent, wrong):
    m = recent.start()
    m.clock.change(wrong * 86400, after=0)
    for _ in range(5):
        m.clock.move(3600)
        recent.look()
    recent.remember("hello")
    m.clock.change(-wrong * 86400, after=0)
    recent.look()
    assert all_there(recent)
    recent.later(3)
    assert all_there(recent)
    m.clock.move(LIMIT * 86400)
    recent.look()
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


def test_days_away_do_not_count_for_what_was_made_before_them(recent):
    """After a holiday the same is true as with a wrong clock."""
    recent.start()
    m = recent.later_start(20)
    assert all_there(recent)
    m.clock.move((LIMIT - 80 - 0.1) * 86400)
    recent.look()
    assert all_there(recent)
    m.clock.move(0.2 * 86400)
    recent.look()
    assert recent.history.read_text() == entry(0) and names(unfinished.FOLDER) == names(pieces.FOLDER) == []


def test_a_restart_does_not_prove_a_new_date_but_a_short_time_off_counts(recent):
    recent.start()
    m = recent.later_start(20)
    for _ in range(5):
        m = recent.later_start(2.2)
        assert all_there(recent)
    m.clock.move(0.1 * 86400)
    recent.look()
    assert recent.history.read_text() == entry(0)


def test_the_very_first_start_takes_the_newest_entry_for_the_last_date(data):
    """As at the first start after the update. The days since then do not count."""
    data.write(entry(LIMIT + 5.1), entry(LIMIT + 4.9), entry(5))
    data.start()
    assert data.history.read_text() == entry(LIMIT + 4.9) + entry(5)


def test_days_away_no_longer_matter_once_what_was_before_them_must_be_old(data):
    data.write(entry(0))
    data.start()
    m = data.later_start(20)
    m.clock.move((LIMIT - 0.1) * 86400)
    data.look()
    assert data.history.read_text() == entry(0)
    m.clock.move(0.2 * 86400)
    data.look()
    assert data.history.read_text() == ""


@pytest.mark.parametrize("saved", [True, False], ids=["second change not seen", "second change not saved"])
def test_a_wrong_clock_does_not_prove_itself_with_a_restart(recent, monkeypatch, saved):
    recent.write(entry(85), entry(0))
    recording(85)
    piece(85)
    recent.start()
    m = recent.later_start(5)
    m.clock.move(60)
    recent.look()
    with monkeypatch.context() as patch:
        if saved:  # it comes too late for a look
            m.app._quit()
            time.sleep(0.1)
        else:
            refuse_clock(patch)
        m.clock.change(20 * 86400, after=0)
        if not saved:
            recent.look()
            m.app._quit()
            time.sleep(0.1)
    m = recent.start()
    m.clock.move(3600)
    recent.look()
    assert recent.history.read_text().startswith(entry(85))
    assert len(names(unfinished.FOLDER)) == len(names(pieces.FOLDER)) == 2


def test_two_different_wrong_dates_do_not_prove_each_other(recent):
    m = recent.start()
    for wrong in (200, 300):
        m.app._quit()
        m.clock.change(wrong * 86400, after=0)
        m = recent.start()
        assert all_there(recent)


@pytest.mark.parametrize("first", [5, 0], ids=["after days away", "on a normal day"])
def test_a_second_jump_does_not_prove_the_first(recent, first):
    m = recent.start()
    if first:
        m = recent.later_start(first)
    else:
        m.clock.change(5 * 86400, after=0)
        recent.look()
    m.clock.move(23 * 3600)  # the wait is almost over
    recent.look()
    m.clock.change(20 * 86400, after=0)
    for _ in range(4):
        recent.look()
        m.clock.move(3600)
    recent.later(3)
    assert all_there(recent)
    m.clock.move(LIMIT * 86400)
    recent.look()
    assert not all_there(recent)


def test_small_jumps_while_the_app_runs_do_not_add_up(data):
    data.write(entry(87), entry(0))
    m = data.start()
    for _ in range(3):
        m.clock.change(2 * 86400, after=0)
        data.look()
        m.clock.move(3600)
        data.look()
    assert data.history.read_text() == entry(87) + entry(0)


def test_days_of_sleep_are_not_a_jump(data):
    data.write(entry(80), entry(0))
    m = data.start()
    m.clock.move(20 * 86400)
    data.look()
    assert data.history.read_text() == entry(0)


def refuse_clock(patch):
    real = os.replace

    def replace(source, target):
        if Path(target) == old_data.CLOCK_FILE:
            raise PermissionError(13, "no")
        real(source, target)

    patch.setattr(old_data.os, "replace", replace)


def test_nothing_goes_while_a_gap_cannot_be_saved_but_its_time_goes_on(recent, monkeypatch):
    recent.start()
    with monkeypatch.context() as patch:
        refuse_clock(patch)
        m = recent.later_start(20)
        m.clock.move((LIMIT - 80 + 0.1) * 86400)
        recent.look()
        assert all_there(recent)
    recent.look()
    assert recent.history.read_text() == entry(0)


def test_nothing_is_deleted_while_the_file_about_the_clock_cannot_be_written(data, monkeypatch):
    data.write(entry(100), entry(0))
    with monkeypatch.context() as patch:
        refuse_clock(patch)
        data.start()
        assert data.history.read_text() == entry(100) + entry(0)
    data.look()
    assert data.history.read_text() == entry(0)


def waits_for_the_whole_time(data):
    """Nothing is deleted before everything there is now is old for certain."""
    before = data.history.read_text()
    assert before == entry(100) + entry(0)
    data.later(1.1)
    data.m.clock.move((LIMIT - 1.2) * 86400)
    data.look()
    assert data.history.read_text() == before
    data.m.clock.move(0.2 * 86400)
    data.look()
    assert data.history.read_text() == ""


def test_without_any_date_to_go_by_nothing_goes_until_it_must_be_old(data):
    """The clock may have been wrong when these were made."""
    recording(100)
    data.write("{}\n", entry(100).replace("time", "tame"))
    data.start()
    data.later(1.1)
    assert len(names(unfinished.FOLDER)) == 1
    data.m.clock.move(LIMIT * 86400)
    data.look()
    assert names(unfinished.FOLDER) == []


@pytest.mark.parametrize("content", [
    "", "{", "[]", "[" * 200_000, '{"last": 5}', '{"gaps": []}', '{"last": "x", "gaps": []}', '{"last": true, "gaps": []}',
    '{"last": NaN, "gaps": []}', '{"last": Infinity, "gaps": []}', '{"last": 1e999, "gaps": []}', '{"last": -1, "gaps": []}',
    '{"last": 1' + "0" * 400 + ', "gaps": []}', '{"last": NOW, "gaps": 5}', '{"last": NOW, "gaps": [5]}',
    '{"last": NOW, "gaps": [[5]]}', '{"last": NOW, "gaps": [[5, "x"]]}', '{"last": NOW, "gaps": [[NaN, 5]]}',
    '{"last": NOW, "gaps": [[5, -5]]}'])
def test_a_damaged_file_about_the_clock_is_as_good_as_a_wrong_clock(data, content):
    data.write(entry(100), entry(0))
    old_data.CLOCK_FILE.write_text(content.replace("NOW", str(NOW.timestamp())))
    data.start()
    waits_for_the_whole_time(data)


def pretend_days(starts_with):
    """A year of an ordinary PC: on for eight hours each weekday. Every sixth week the Monday is off too, and there are two
    weeks of holiday. Gives (day, whether the app starts now) for every hour that the PC is on."""
    for day in range(starts_with, 364):
        week, weekday = divmod(day, 7)
        if weekday < 5 and not (week % 6 == 5 and weekday == 0) and week not in (30, 31):
            for hour in range(9):
                yield day, hour, hour == 0


@pytest.mark.parametrize("history", ["empty", "a year of it"])
def test_a_year_with_long_weekends_and_a_holiday_costs_little(data, history):
    clock = old_data.time.time.__self__
    data.write(*([entry(days) for days in range(365, 2, -1)] if history != "empty" else []))
    began, now, longest, made = clock.time(), None, 0, []
    for day, hour, starts in pretend_days(0):
        clock.move(began + day * 86400 + hour * 3600 - clock.time())
        if starts:
            made.append(day)
            now = old_data.Clock(data.history)
            old_data.add_entry(data.history, {"time": f"{datetime.fromtimestamp(now.now()):%Y-%m-%dT%H:%M:%S}"})
        if before := now.limit():
            old_data.delete_entries(data.history, before, lambda: False)
        ages = [(clock.time() - old_data._entry_date(line)) / 86400 for line in data.history.read_bytes().splitlines()]
        young = [d for d in made if day - d <= 90]
        assert len([age for age in ages if age <= 90.5]) >= len(young)  # nothing goes too early
        if day > 100:
            longest = max(longest, max(ages))
    # The holiday with its weekends, and the few long weekends of the same 90 days. The file may be a day behind.
    assert longest < 91.1 + 17 + 3 * 3.7


def test_days_away_keep_the_progress_of_a_long_wait(data):
    recording(100)
    m = data.start()  # nothing says what day it was
    m.clock.move(40 * 86400)
    data.look()
    m = data.later_start(14)
    m.clock.move((LIMIT - 40 - 0.1) * 86400)
    data.look()
    assert len(names(unfinished.FOLDER)) == 1
    m.clock.move(0.2 * 86400)
    data.look()
    assert names(unfinished.FOLDER) == []


@pytest.mark.parametrize("ran", [80, 200])
def test_a_clock_can_be_put_right_while_the_app_is_closed(data, ran):
    data.write(entry(0))
    data.start().clock.change(-365 * 86400, after=0)
    data.look()
    data.m.clock.move(ran * 86400)
    data.look()
    put_right_while_closed(data, 365)


def test_a_clock_that_is_a_day_behind_at_a_start_costs_a_day(data):
    data.write(entry(0))
    data.start().app._quit()
    data.m.clock.change(-86400, after=0)
    m = data.start()
    recording(91)
    m.clock.move(1.9 * 86400)  # the clock says that it is 91.9 days old
    data.look()
    assert len(names(unfinished.FOLDER)) == 1
    m.clock.move(0.3 * 86400)
    data.look()
    assert names(unfinished.FOLDER) == []


def test_small_differences_add_up_to_a_jump(data):
    """Each of them is too small to be noticed."""
    clock = data.start().clock
    data.m.app._over.set()
    time.sleep(0.1)
    data.m.app._clock.jumped()
    for _ in range(3):
        assert data.m.app._clock._look(clock.time(), clock.monotonic()) is False
        clock.change(250, after=0)
    assert data.m.app._clock._look(clock.time(), clock.monotonic()) is True


def put_right_while_closed(data, days):
    """What was made just before that must stay until it is really old."""
    data.remember("made just now")
    fail_one(data.m)
    data.m.app._quit()
    data.m.clock.change(days * 86400, after=0)
    m = data.start()
    for part in (1.1, 20, 69):
        m.clock.move(part * 86400)
        data.look()
        assert "made just now" in data.history.read_text() and names(unfinished.FOLDER) != []
    m.clock.move(2 * 86400)
    data.look()
    assert data.history.read_text() == "" and names(unfinished.FOLDER) == []


@pytest.mark.parametrize("known", ["date known", "file damaged", "no history"])
def test_a_clock_that_is_put_right_in_parts_costs_nothing(data, known):
    if known != "no history":
        data.write(entry(0))
    if known == "file damaged":
        old_data.CLOCK_FILE.write_text("{")
    m = data.start()
    m.clock.change(-365 * 86400, after=0)
    data.look()
    m.clock.move(3600)
    m.clock.change(4 * 86400, after=0)
    data.look()
    put_right_while_closed(data, 361)


@pytest.mark.parametrize("known", ["date known", "file damaged", "no history"])
def test_a_clock_that_was_behind_from_the_first_start_can_be_put_right_while_closed(data, known):
    if known == "date known":
        data.write(entry(0))
    if known == "file damaged":
        old_data.CLOCK_FILE.write_text("{")
    old_data.time.time.__self__.change(-365 * 86400, after=0)
    data.start().clock.move(5 * 86400)
    data.look()
    put_right_while_closed(data, 365)


@pytest.mark.parametrize("ran", [1, 100])
def test_a_holiday_while_the_clock_is_behind_does_not_hide_that(data, ran):
    data.write(entry(0))
    data.start().clock.change(-365 * 86400, after=0)
    data.look()
    data.m.clock.move(ran * 86400)
    data.look()
    data.later_start(5).clock.move(86400)
    data.look()
    put_right_while_closed(data, 365)


def during_the_first_scan(monkeypatch, do):
    """do(app) as soon as the history was searched for the last date, if the app can be used by then."""
    apps, init, real = [], app_module.App.__init__, old_data._lines
    monkeypatch.setattr(app_module.App, "__init__", lambda self, cfg: (init(self, cfg), apps.append(self))[0])

    def lines(history):
        found = real(history)
        if not old_data.CLOCK_FILE.exists():
            do(*apps)
        return found

    monkeypatch.setattr(old_data, "_lines", lines)


def test_a_dictation_during_the_very_first_look_does_not_hide_a_clock_that_is_behind(data, monkeypatch):
    data.write(entry(0))
    old_data.time.time.__self__.change(-365 * 86400, after=0)
    with monkeypatch.context() as patch:
        during_the_first_scan(patch, lambda app=None: app and app._remember(False, "Mac", "very early", "x"))
        data.start()
    data.remember("very early")
    put_right_while_closed(data, 365)


def test_an_app_that_ends_during_its_very_first_look_leaves_no_wrong_evidence(data, monkeypatch):
    """The clock is a year ahead, and the only trace of that would be the date of a new entry."""
    data.write(entry(1))
    recording(1)
    old_data.time.time.__self__.change(365 * 86400, after=0)

    def crash(app=None):
        if app:
            app._remember(False, "Mac", "very early", "x")
        raise SystemExit

    with monkeypatch.context() as patch:
        during_the_first_scan(patch, crash)
        try:
            data._meetings()
            time.sleep(0.2)
        except SystemExit:
            pass
    data.start()
    assert data.history.read_text().startswith(entry(1)) and len(names(unfinished.FOLDER)) == 1


@pytest.mark.parametrize("seed", range(40))
def test_whatever_the_clock_does_nothing_goes_before_it_is_really_old(data, seed):
    """Two years of random jumps, holidays, restarts and damaged files, next to the time that really goes by."""
    chance, clock = random.Random(seed), old_data.time.time.__self__
    made, really, today = [], 0.0, old_data.Clock(data.history)
    while really < 730:
        days = chance.choice([0.04, 0.4, 1, 2.5, 10, 40])
        what = chance.choice(["runs", "runs", "runs", "off", "off", "jumps", "jumps while off", "damaged"])
        wrong = chance.choice([-400, -100, -20, -1, -0.1, 0.1, 1, 4, 20, 100, 400])
        if what == "jumps while off" and -3 <= wrong <= 3:  # a known limit
            wrong *= 5
        clock.move(days * 86400)
        really += days
        if "jumps" in what:
            clock.change(wrong * 86400, after=0)
        if what == "damaged":
            old_data.CLOCK_FILE.write_text("{")
        if what in ("off", "jumps while off", "damaged"):
            if what == "jumps while off" and 0 < days + wrong <= 3:
                clock.change(4 * 86400, after=0)
            today = old_data.Clock(data.history)
        made.append((today.now(), really))
        limit = today.limit()
        assert all(really - when >= 90 for date, when in made if date < limit)
        made = [(date, when) for date, when in made if date >= limit]
    clock.move(1000 * 86400)
    today.limit()
    clock.move(1000 * 86400)
    assert all(date < today.limit() for date, _ in made if date <= clock.time() - 1500 * 86400)


def test_a_file_about_the_clock_that_cannot_be_read_deletes_nothing(data, monkeypatch):
    data.write(entry(100), entry(0))
    recording(100)
    old_data.CLOCK_FILE.mkdir()
    data.start()
    assert data.history.read_text() == entry(100) + entry(0) and len(names(unfinished.FOLDER)) == 1


# --- things made while the clock is behind get a date that makes them look old ---


def fail_one(m):
    """A dictation that can't be written down."""
    count = len(m.app._failed)
    m.engine.fails = lambda words: True
    hold(m.app)
    wait(lambda: len(m.app._failed) == count + 1)
    settled(m.app)


def test_a_short_time_with_a_clock_that_is_behind_costs_nothing(data, monkeypatch):
    """Nobody looks in that minute. The clock is right again at the next look, and after a restart."""
    data.write(entry(0))
    m = data.start()
    m.engine.fails = failing("budget")
    monkeypatch.setattr(old_data, "LOOK_EVERY", 3600)
    time.sleep(0.1)  # the last look is over
    data.m.app._over.set()
    m.app._over = threading.Event()
    m.start()
    m.clock.change(-365 * 86400, after=0)
    m.room.play(me("the budget is too high"), me("the launch is on Monday"), rest=6)
    wait(lambda: [path.suffix for path in m.kept()] == [".wav"])
    data.remember("made just now")
    fail_one(m)
    m.clock.change(365 * 86400, after=0)
    m.stop()
    monkeypatch.setattr(old_data, "LOOK_EVERY", 0.02)
    threading.Thread(target=m.app._delete_old_data, daemon=True).start()
    for days in (0.01, 1.1, 1.1):
        m.clock.move(days * 86400)
        data.look()
        m = data.later_start(0.5)
        assert "made just now" in data.history.read_text()
        [kept], [failed] = m.kept(), names(unfinished.FOLDER)
        assert kept.name.startswith("2025") and failed.startswith("2025")
    m.clock.move(LIMIT * 86400)
    data.look()
    assert data.history.read_text() == "" and m.kept() == [] and names(unfinished.FOLDER) == []


@pytest.mark.parametrize("what", ["entry", "recording", "piece"])
def test_each_thing_that_gets_a_date_notices_it_alone(data, monkeypatch, what):
    data.write(entry(0))
    m = data.start()
    m.app._over.set()
    time.sleep(0.1)
    m.clock.change(-365 * 86400, after=0)
    if what == "piece":
        m.engine.fails = failing("budget")
        m.start()
        m.room.play(me("the budget is too high"), rest=6)
        wait(lambda: [path.suffix for path in m.kept()] == [".wav"])
        m.stop()
    else:
        data.remember("made just now") if what == "entry" else fail_one(m)
    m.clock.change(365 * 86400, after=0)
    m = data.start()
    data.later(1.1)
    if what == "entry":
        assert "made just now" in data.history.read_text()
    else:
        assert len(names(unfinished.FOLDER if what == "recording" else pieces.FOLDER)) == 1


def test_a_clock_that_is_behind_when_the_app_starts_costs_nothing(data):
    data.write(entry(0))
    m = data.start()
    m.app._quit()
    m.clock.change(-365 * 86400, after=0)
    m = data.start()
    fail_one(m)
    data.remember("made just now")
    m.clock.move(60)
    m.clock.change(365 * 86400, after=0)
    data.later(1.1)
    m.app._quit()
    data.start()
    data.later(1.1)
    assert "made just now" in data.history.read_text() and len(names(unfinished.FOLDER)) == 1


def test_a_clock_that_is_behind_at_the_very_first_start_costs_nothing(data):
    """The newest entry says so."""
    data.write(entry(0))
    data.m = data._meetings()
    data.m.app._quit()
    old_data.CLOCK_FILE.unlink(missing_ok=True)
    data.m.clock.change(-365 * 86400, after=0)
    m = data.start()
    data.remember("made just now")
    m.clock.change(365 * 86400, after=0)
    data.later(1.1)
    assert "made just now" in data.history.read_text()


def test_the_wait_begins_again_when_the_clock_is_put_right_late(data):
    """What was made last is not old yet when the first wait is over."""
    data.write(entry(0))
    m = data.start()
    m.clock.change(-365 * 86400, after=0)
    data.look()
    m.clock.move(80 * 86400)
    data.look()
    data.remember("made just now")
    m.clock.change(365 * 86400, after=0)
    data.look()
    m.clock.move(20 * 86400)
    data.look()
    assert "made just now" in data.history.read_text()


def test_a_clock_that_stood_still_while_the_pc_was_off_costs_nothing(data):
    """An empty battery: it goes on from about the last date, until Windows puts it right."""
    data.write(entry(0))
    data.start()
    m = data.later_start(0.5)
    data.remember("made just now")
    fail_one(m)
    m.clock.change(200 * 86400, after=0)
    data.later(3)
    assert "made just now" in data.history.read_text() and len(names(unfinished.FOLDER)) == 1


def test_a_long_wait_is_not_made_shorter_by_the_file_that_could_not_be_read(data):
    data.write(entry(0))
    m = data.start()
    m.app._quit()
    content = old_data.CLOCK_FILE.read_bytes()
    old_data.CLOCK_FILE.unlink()
    old_data.CLOCK_FILE.mkdir()
    m.clock.move(2 * 86400)
    data.m = m = data._meetings()
    m.app._over.set()
    time.sleep(0.1)
    data.remember("made just now")
    old_data.CLOCK_FILE.rmdir()
    old_data.CLOCK_FILE.write_bytes(content)
    assert m.app._clock.limit() < 0
    m.clock.move((LIMIT - 1) * 86400)
    assert m.app._clock.limit() < 0
    m.clock.move(1.01 * 86400)
    assert m.app._clock.limit() > NOW.timestamp()


def test_a_clock_file_that_cannot_be_read_at_that_moment_costs_nothing(data):
    data.write(entry(0))
    m = data.start()
    m.app._quit()
    content = old_data.CLOCK_FILE.read_bytes()
    old_data.CLOCK_FILE.unlink()
    old_data.CLOCK_FILE.mkdir()
    m.clock.change(-365 * 86400, after=0)
    m = data.start()
    data.remember("made just now")
    m.clock.change(365 * 86400, after=0)
    old_data.CLOCK_FILE.rmdir()
    old_data.CLOCK_FILE.write_bytes(content)
    data.later(1.1)
    assert "made just now" in data.history.read_text()


def test_a_clock_that_is_put_back_deletes_nothing(recent):
    m = recent.start()
    m.clock.change(-9000 * 86400, after=0)
    recent.look()
    assert all_there(recent)
    m.clock.change(9000 * 86400, after=0)
    recent.look()
    assert all_there(recent)
    recent.later(1.1)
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
    data.remember("new words", "New words.")
    assert time.monotonic() - started < 0.5
    go_on.set()
    wait(lambda: "new words" in data.history.read_text() and entry(100) not in data.history.read_text())
    [kept, new] = data.history.read_text().splitlines(keepends=True)
    assert kept == entry(1) and json.loads(new)["pasted"] == "New words."


@pytest.mark.parametrize("last", [entry(1).strip(), '{"time": "2026-03-01T10:00:00", "he'], ids=["whole", "cut off"])
def test_a_new_entry_is_not_glued_to_a_last_line_without_an_end(data, last):
    data.write(entry(2), last)
    data.remember("new words", "New words.")
    data.remember("more words", "More words.")
    lines = data.history.read_text().splitlines()
    assert lines[:2] == [entry(2).strip(), last] and [json.loads(line)["heard"] for line in lines[2:]] == ["new words", "more words"]
    assert b"\r\n\r\n" not in data.history.read_bytes()


def test_no_entry_is_lost_while_many_are_added_and_deleted(data):
    data.write(entry(1))
    data.start()
    for number in range(300):
        data.remember(f"words {number}", "x")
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
            adding.append(threading.Thread(target=data.remember, args=("new words",)))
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
        data.remember("meanwhile", "x")
    wait(lambda: entry(100) not in data.history.read_text(), 5)
    assert data.history.read_text().startswith(entry(1)) and "meanwhile" in data.history.read_text()


# --- what is being used at that moment ---


def test_a_recording_that_is_tried_again_stays_until_that_is_over(data):
    data.write(entry(0))
    path = recording(90.9)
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


def test_a_recording_stays_if_it_is_tried_again_at_the_very_moment(data):
    data.write(entry(0))
    path = recording(80)
    m = data.start()
    m.app._over.set()
    m.engine.gate.clear()
    before = ago(70).timestamp()

    def stop():  # asked right before the deletion
        m.app._retry(everything=True)
        return False

    m.app._delete_old_recordings(before, stop)
    assert path.exists() and [job.file for job in m.app._pending] == [path]
    m.engine.gate.set()
    settled(m.app)


def test_a_recording_that_is_waiting_for_its_turn_stays_too(data):
    data.write(entry(0))
    paths = [recording(90.9), recording(90.8)]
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
    codes = [piece(90.9), piece(90.8)]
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
    recording(90.5)
    recording(1)
    m = data.start()
    assert len(m.app._failed) == 2
    data.later(1)
    assert len(m.app._failed) == 1
    m.quit()
    assert len(names(unfinished.FOLDER)) == 1


@pytest.mark.parametrize("left", [2, 0])
def test_the_message_at_the_start_counts_only_what_is_left(data, monkeypatch, left):
    """The speech engine can be ready sooner than the first look."""
    data.write(entry(0))
    for days in [100, 101, 102, *range(1, left + 1)]:
        recording(days)
    real = app_module.App._delete_old

    def slow(app):
        time.sleep(0.5)
        real(app)

    monkeypatch.setattr(app_module.App, "_delete_old", slow)
    watched = []
    monkeypatch.setattr(Transcriber, "watch", lambda self: watched.append(bool(data.looks)))
    m = data.start()
    wait(lambda: m.app.overlay.state != "working")
    assert watched == [False]  # the speech engine is not left alone meanwhile
    said = [args[1] for name, args, _ in m.app.overlay.calls if name == "notice"]
    assert said == ["2 recordings are waiting"] * bool(left)


def test_one_that_is_only_in_memory_goes_too(data, monkeypatch):
    """The disk could not be written when it failed."""
    data.write(entry(0))
    m = data.start()
    with monkeypatch.context() as patch:
        patch.setattr(unfinished, "save", lambda *_args: 1 / 0)
        m.engine.fails = lambda words: True
        hold(m.app)
        wait(lambda: m.app._failed)
        settled(m.app)
        [job] = m.app._failed
        m.clock.move(90 * 86400)
        data.look()
        assert m.app._failed == [job]
        m.clock.move(2 * 86400)
        data.look()
        assert m.app._failed == [] and "forget_retry" in m.app.overlay.names()
    m.app._keep_on_disk([job])  # the pipeline was just about to save it once more
    m.quit()
    assert names(unfinished.FOLDER) == []


def test_a_meeting_no_longer_offers_deleted_pieces_and_says_that_their_sound_is_gone(data):
    data.write(entry(0))
    old, young = piece(90.5), piece(1)
    data.meeting(old, young)
    m = data.start()
    assert listed(m) == {FIRST: 2} and m.window("meeting", id=FIRST)["missing"] == []
    data.later(1)
    shown = m.window("meeting", id=FIRST)
    assert listed(m) == {FIRST: 1} and shown["pieces"] == 1 and shown["missing"] == [GONE]
    data.later(90)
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


@pytest.mark.parametrize("days, said", [(LIMIT, LOST), (LIMIT + SECOND, GONE)])
def test_the_window_says_that_a_sound_is_gone_from_the_moment_it_is_deleted(data, days, said):
    data.write(entry(0))
    code = piece(days)
    data.meeting(code)
    for path in pieces.FOLDER.glob("*"):
        path.unlink()
    assert data.start().window("meeting", id=FIRST)["missing"] == [said]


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
    data.write(entry(90.9), entry(0))
    m = data.start()
    m.quit()
    time.sleep(0.1)
    m.clock.move(86400)
    time.sleep(0.2)
    assert data.history.read_text() == entry(90.9) + entry(0)


@pytest.mark.parametrize("quit_in, left", [("limit", 3), ("delete_entries", 2), ("_delete_old_recordings", 1)])
def test_quitting_during_a_look_stops_before_the_next_kind(data, monkeypatch, quit_in, left):
    data.write(entry(100), entry(0))
    recording(100)
    piece(100)
    whole = []
    owner = app_module.App if quit_in.startswith("_") else old_data.Clock if quit_in == "limit" else old_data
    real = getattr(owner, quit_in)

    def quitting(*args):
        result = real(*args)
        whole.append(True)
        [thread_app] = apps
        thread_app._over.set()
        return result

    apps = []
    init = app_module.App.__init__
    monkeypatch.setattr(app_module.App, "__init__", lambda self, cfg: (init(self, cfg), apps.append(self))[0])
    monkeypatch.setattr(owner, quit_in, quitting)
    data._meetings()
    wait(lambda: data.looks)
    there = [entry(100) in data.history.read_text(), len(names(unfinished.FOLDER)) == 1, len(names(pieces.FOLDER)) == 1]
    assert there == [False] * (3 - left) + [True] * left


@pytest.mark.parametrize("kind", ["recording", "piece", "loose"])
def test_quitting_stops_before_the_next_file(data, monkeypatch, kind):
    data.write(entry(0))
    m = data.start()
    make = {"recording": recording, "loose": recording, "piece": piece}[kind]
    m.app._over.set()
    time.sleep(0.1)
    for days in (100, 101, 102):
        make(days)
    folder, real = pieces.FOLDER if kind == "piece" else unfinished.FOLDER, Path.unlink
    if kind == "recording":
        m.app._load_unfinished()
    m.app._over = threading.Event()

    def unlink(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if path.suffix == ".wav":
            m.app._over.set()

    monkeypatch.setattr(Path, "unlink", unlink)
    m.app._delete_old()
    assert len(names(folder)) == 2
    if kind == "recording":
        assert len(m.app._failed) == 2


def stopped(m):
    """No look is under way any more, and the next one is started by the test."""
    m.app._over.set()
    time.sleep(0.1)
    m.app._over = threading.Event()


@pytest.mark.parametrize("why", ["quit", "jump"])
@pytest.mark.parametrize("offered", [True, False])
def test_the_sound_itself_stays_if_the_app_must_stop_after_its_leftovers(data, monkeypatch, why, offered):
    data.write(entry(0))
    m = data.start()
    stopped(m)
    path = recording(100)
    if offered:
        m.app._load_unfinished()
    path.with_suffix(".tmp").write_bytes(b"half")
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        real(self, *args, **kwargs)
        if self.suffix == ".tmp" and self.parent == unfinished.FOLDER:
            m.app._over.set() if why == "quit" else m.clock.change(-365 * 86400, after=0)

    monkeypatch.setattr(Path, "unlink", unlink)
    m.app._delete_old()
    assert names(unfinished.FOLDER) == [path.name]


@pytest.mark.parametrize("why", ["quit", "jump"])
def test_an_old_recording_in_use_is_not_deleted_after_the_app_had_to_stop(data, monkeypatch, why):
    data.write(entry(0))
    m = data.start()
    stopped(m)
    path = recording(100)
    m.app._load_unfinished()
    with path.open("rb"):
        m.app._delete_old()
        m.app._over.set() if why == "quit" else m.clock.change(-365 * 86400, after=0)
        time.sleep(0.2)
    time.sleep(0.3)
    assert names(unfinished.FOLDER) == [path.name]  # and no mark, or the next start would delete it


def test_quitting_does_not_stop_a_deletion_that_the_owner_asked_for(data):
    data.write(entry(0))
    recording(1)
    m = data.start()
    with next(unfinished.FOLDER.glob("*.wav")).open("rb"):
        threading.Timer(0.3, m.app._over.set).start()
        asked = threading.Thread(target=m.app._forget_failed)
        asked.start()
        time.sleep(0.6)
    asked.join(10)
    assert names(unfinished.FOLDER) == []


FOREIGN = "".join(chr(0x660 + int(digit)) if digit.isdigit() else digit for digit in "20250101-100000-000000")


@pytest.mark.parametrize("name", [f"{FOREIGN}-dictate.wav", f"{FOREIGN}-ask.tmp", f"{FOREIGN}-dictate.gone",
                                  f"{FOREIGN}-me {FIRST}.wav", f"{FOREIGN}-me {FIRST}.tmp",
                                  "20250101-100000-000000-me 2025-01-0\u0661 1000 meeting.md.wav",
                                  "20250101-100000-000000-me 2025-01-01 1000 (1\u0661) meeting.md.tmp"])
def test_a_name_with_other_digits_is_not_one_of_the_app(data, name):
    data.write(entry(0))
    folder = pieces.FOLDER if "meeting" in name else unfinished.FOLDER
    folder.mkdir(parents=True)
    (folder / name).write_bytes(b"of someone else")
    data.start()
    assert names(folder) == [name]


def test_a_written_piece_whose_name_the_app_cannot_have_given_stays(data):
    data.write(entry(0))
    good = piece(1)
    path = pieces.FOLDER / f"20250230-100000-000000-me {FIRST}.wav"
    path.write_bytes((pieces.FOLDER / f"{good} {FIRST}.wav").read_bytes())
    data.meeting()
    with (data.notes / FIRST).open("a") as file:
        for code in (good, path.name.split()[0]):
            file.write(f"\n**[10:00:02] Me:** good evening <!-- piece {code} -->\n")
    data.start()
    assert names(pieces.FOLDER) == [path.name]


def test_quitting_stops_right_before_the_history_is_replaced(data, monkeypatch):
    data.write(entry(100), entry(1))
    monkeypatch.setattr(old_data, "LOOK_EVERY", 3600)
    m = data._meetings
    apps, real, init = [], os.fsync, app_module.App.__init__
    monkeypatch.setattr(app_module.App, "__init__", lambda self, cfg: (init(self, cfg), apps.append(self))[0])

    def fsync(number):
        real(number)
        apps[0]._over.set()

    monkeypatch.setattr(old_data.os, "fsync", fsync)
    m()
    wait(lambda: data.looks)
    assert data.history.read_text() == entry(100) + entry(1) and not data.history.with_name("history.jsonl.tmp").exists()


@pytest.mark.parametrize("kind", ["recording", "loose", "piece", "history"])
def test_a_jump_during_a_look_stops_it(data, monkeypatch, kind):
    """Its limit comes from the clock before the jump."""
    data.write(entry(0))
    m = data.start()
    m.app._over.set()
    time.sleep(0.1)
    m.app._over = threading.Event()
    make = {"recording": recording, "loose": recording, "piece": piece}.get(kind)
    for days in (100, 101, 102) if make else ():
        make(days)
    if kind == "recording":
        m.app._load_unfinished()
    if kind == "history":
        data.write(entry(100), entry(0))
    real, sync, jumped = Path.unlink, os.fsync, []

    def jump():
        if not jumped:
            jumped.append(m.clock.change(-365 * 86400, after=0))

    def unlink(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if path.suffix == ".wav":
            jump()

    def fsync(number):
        sync(number)
        if kind == "history":
            jump()

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(old_data.os, "fsync", fsync)
    m.app._delete_old()
    assert jumped
    if kind == "history":
        assert data.history.read_text() == entry(100) + entry(0)
    else:
        assert len(names(pieces.FOLDER if kind == "piece" else unfinished.FOLDER)) == 2


def test_quitting_while_a_new_entry_is_copied_leaves_the_old_history(data, monkeypatch):
    data.write(entry(100), entry(1))
    over, real, count = [], os.fsync, []

    def fsync(number):
        real(number)
        count.append(number)
        if len(count) == 1:
            old_data.add_entry(data.history, {"heard": "new words"})
        else:
            over.append(True)

    monkeypatch.setattr(old_data.os, "fsync", fsync)
    assert old_data.delete_entries(data.history, ago(91).timestamp(), lambda: bool(over)) == 0
    assert len(count) == 2 and data.history.read_text().startswith(entry(100)) and "new words" in data.history.read_text()


@pytest.mark.parametrize("problem", ["nested", "unexpected"])
def test_no_problem_with_the_clock_file_costs_a_dictation(data, monkeypatch, problem):
    data.write(entry(0))
    old_data.CLOCK_FILE.write_text("[" * 200_000 if problem == "nested" else '{"last": 5, "gaps": []}')
    if problem == "unexpected":
        monkeypatch.setattr(old_data, "_is_time", lambda *_args: 1 / 0)
    m = data._meetings()
    dictate(m, "hello there")
    assert m.errors() == [] and "hello there" in data.history.read_text()
    fail_one(m)
    assert len(names(unfinished.FOLDER)) == 1


def test_the_last_date_is_saved_before_anything_can_get_a_new_one(data, monkeypatch):
    """Also if nothing says what it was. No dictation has to wait for a long history then: the app has not started yet."""
    data.write(entry(1))
    saved = []
    init = app_module.unfinished.load
    monkeypatch.setattr(app_module.unfinished, "load", lambda: (saved.append(json.loads(old_data.CLOCK_FILE.read_text())), init())[1])
    data.start()
    assert saved == [{"last": NOW.timestamp(), "gaps": []}]


def test_a_date_does_not_wait_while_the_file_about_the_clock_is_written(data, monkeypatch):
    """The sound that comes in gets its date from the same clock."""
    data.write(entry(0))
    m = data.start()
    busy, go_on, real = threading.Event(), threading.Event(), os.replace

    def slow(source, target):
        if Path(target) == old_data.CLOCK_FILE:
            busy.set()
            go_on.wait(10)
        real(source, target)

    monkeypatch.setattr(old_data.os, "replace", slow)
    assert busy.wait(5)
    asked = threading.Thread(target=m.app._clock.now, daemon=True)
    asked.start()
    asked.join(1)
    waited = asked.is_alive()
    go_on.set()
    assert not waited


def test_the_window_shows_the_history_around_damaged_lines(data):
    data.write(entry(1, "first"), b'{"heard": "caf\xc3\n', b"[1]\n", b"7\n", b"[" * 200_000 + b"\n", entry(0, "a\u2028b"))
    assert [item["heard"] for item in data.start().window("history")] == ["a\u2028b", "first"]


def test_a_new_failed_piece_is_kept_while_it_looks(data):
    data.write(entry(0))
    m = data.start()
    m.engine.fails = failing("budget")
    m.start()
    m.room.play(me("the budget is too high"), me("the launch is on Monday"))
    m.stop()
    data.look()
    assert len(m.kept()) == 1 and re.search("not written down", m.saved())
