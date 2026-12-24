import wave

import numpy as np
import pytest

from local_wisper import sounds


@pytest.fixture
def played(monkeypatch):
    calls = []
    monkeypatch.setattr(sounds.winsound, "PlaySound", lambda path, flags: calls.append((path, flags)))
    return calls


@pytest.mark.parametrize("name", ["start", "stop", "lock", "done", "nothing", "error", "offer"])
def test_every_sound_is_short_soft_and_starts_and_ends_without_a_click(played, tmp_path, name):
    sounds.play(name, tmp_path)
    path, flags = played[0]
    assert flags == sounds.winsound.SND_FILENAME | sounds.winsound.SND_ASYNC | sounds.winsound.SND_NODEFAULT
    with wave.open(path) as wav:
        rate = wav.getframerate()
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2") / 32768
    assert 0.05 < len(samples) / rate < 0.3
    assert 0.04 < np.abs(samples).max() < 0.15
    assert abs(samples[0]) < 0.001 and abs(samples[-1]) < 0.001
    assert np.abs(np.diff(samples)).max() < 0.03


def test_files_are_made_once(played, tmp_path):
    sounds.prepare(tmp_path / "new" / "folder")
    files = {p: p.stat().st_mtime_ns for p in (tmp_path / "new" / "folder").iterdir()}
    assert len(files) == len(sounds.NAMES)
    sounds.play("start", tmp_path / "new" / "folder")
    assert {p: p.stat().st_mtime_ns for p in (tmp_path / "new" / "folder").iterdir()} == files


def test_trouble_never_reaches_the_caller(monkeypatch, tmp_path):
    def broken(path, flags):
        raise RuntimeError("no sound device")
    monkeypatch.setattr(sounds.winsound, "PlaySound", broken)
    sounds.play("start", tmp_path)
    sounds.play("no such sound", tmp_path)
    blocked = tmp_path / "file"
    blocked.write_text("")
    sounds.play("stop", blocked)
    sounds.prepare(blocked)
