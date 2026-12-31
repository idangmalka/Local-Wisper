"""Failed recordings of dictations and requests are on disk from the moment they fail until their text has arrived or
they are forgotten. For a crash, a second app starts on the same data without quitting the first."""

import threading
import time
from pathlib import Path

import numpy as np
import pytest

from local_wisper import app as app_module
from local_wisper import unfinished
from local_wisper.audio import to_wav
from local_wisper.deliver import Outcome
from pretend import SILENCE, TONE, hold, settled, wait

NAME = "20260302-100000-000000-dictate"


def files():
    return sorted(path.name for path in unfinished.FOLDER.glob("*"))


def fail(app, ask=False, count=1):
    before = len(app._failed)
    app.stt.fail = count
    for _ in range(count):
        hold(app, ask=ask)
    wait(lambda: len(app._failed) == before + count)
    settled(app)


def after_a_crash(app):
    new = app_module.App(app.cfg)
    new._load_unfinished()
    threading.Thread(target=new._worker, daemon=True).start()
    wait(lambda: new.stt.watched)
    new._looked.set()  # nothing is old
    return new


class Frozen:
    """Stops one step on disk (a method of Path) for ever, before or after it is done, as if the app died there. Only
    in `thread`, so that a second app can go on."""

    def __init__(self, monkeypatch, step, thread, after=False):
        self.reached, self.go_on = threading.Event(), threading.Event()
        real = getattr(Path, step)

        def stop():
            self.reached.set()
            self.go_on.wait(10)

        def frozen(path, *args, **kwargs):
            mine = unfinished.FOLDER in path.parents and path.exists() and threading.current_thread().name == thread
            if mine and not after:
                stop()
            result = real(path, *args, **kwargs)
            if mine and after:
                stop()
            return result

        monkeypatch.setattr(Path, step, frozen)


@pytest.fixture
def frozen(monkeypatch, app):
    """The worker of `app` gets a name, so that only its steps are stopped."""
    made = []

    def freeze(step, thread="first app", **kwargs):
        made.append(Frozen(monkeypatch, step, thread, **kwargs))
        return made[-1]

    [worker] = [t for t in threading.enumerate() if getattr(t, "_target", None) == app._worker]
    worker.name = "first app"
    yield freeze
    for one in made:
        one.go_on.set()


def locked(monkeypatch, until=lambda: False):
    """Another program (a virus scanner, a player) has the sound files open, so Windows does not delete them."""
    real = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.suffix == ".wav" and not until():
            raise PermissionError(13, "used by another process")
        real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)


# --- a crash after the failure ---

@pytest.mark.parametrize("ask", [False, True])
def test_a_failed_recording_is_offered_again_after_a_crash(app, ask):
    fail(app, ask)
    new = after_a_crash(app)
    [job] = new._failed
    assert job.ask == ask and np.array_equal(job.samples, TONE)
    wait(lambda: new.overlay.state == "notice")
    [notice] = [args for name, args, _ in new.overlay.calls if name == "notice"]
    assert notice[1:] == ("1 recording is waiting", "right-click the tray icon")
    new._retry(everything=True)
    wait(lambda: new.deliverer.done)
    settled(new)
    assert new.deliverer.done[0][0] == ("An answer" if ask else "Hello there.") and files() == []


def test_it_is_on_disk_before_the_pill_offers_retry(app):
    on_disk = []
    app.overlay.error = lambda *args, **kwargs: on_disk.append(files())
    fail(app)
    assert len(on_disk) == 1 and len(on_disk[0]) == 1


@pytest.mark.parametrize("problem", ["long selection", "no answer", "unexpected"])
def test_every_kind_of_failure_is_saved(app, monkeypatch, problem):
    if problem == "long selection":
        monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: "x" * (limit + 1))
    elif problem == "no answer":
        app.brain.answer = None
    else:
        monkeypatch.setattr(app.brain, "ask", lambda *a: 1 / 0)
    hold(app, ask=True)
    wait(lambda: app._failed)
    assert [job.ask for job in after_a_crash(app)._failed] == [True]


def test_a_crash_while_it_is_tried_again_does_not_lose_it(app):
    fail(app)
    app.stt.gate.clear()
    app._on_action("retry")
    assert app._failed == [] and len(after_a_crash(app)._failed) == 1
    app.stt.gate.set()


def test_what_worked_never_touches_the_disk(app):
    hold(app)
    hold(app, ask=True)
    wait(lambda: len(app.deliverer.done) == 2)
    settled(app)
    assert not unfinished.FOLDER.exists()


def test_silence_is_not_saved(app):
    app.recorder.samples = SILENCE
    hold(app)
    settled(app)
    app.stt.fail = 1
    app._quit()
    assert files() == [] and app._failed == []


# --- a crash at an awkward moment ---

def test_a_crash_before_the_sound_has_its_name_does_not_lose_it(app, frozen):
    """The name says when it was made and whether it was a request, so it is the entry of the sound."""
    moment = frozen("replace")
    app.stt.fail = 1
    hold(app, ask=True)
    assert moment.reached.wait(3)
    assert [Path(name).suffix for name in files()] == [".tmp"]
    new = after_a_crash(app)
    [job] = new._failed
    assert job.ask and np.array_equal(job.samples, TONE)
    new._forget_failed()
    assert files() == []


def test_the_app_goes_on_if_a_second_one_gave_the_sound_its_name(app, frozen):
    moment = frozen("replace")
    app.stt.fail = 1
    hold(app)
    assert moment.reached.wait(3)
    second = after_a_crash(app)
    moment.go_on.set()
    wait(lambda: app._failed)
    app._stop_working()
    assert len(files()) == 1 and len(second._failed) == 1
    app._forget_failed()
    assert files() == []


@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
def test_a_crash_during_the_delete_pastes_nothing_twice(app, frozen, after):
    fail(app)
    moment = frozen("unlink", after=after)
    app._on_action("retry")
    assert moment.reached.wait(3) and len(app.deliverer.done) == 1
    new = after_a_crash(app)
    assert len(new._failed) == (0 if after else 1)
    new._on_action("retry")  # the pill does not mean this one
    hold(new)  # a normal dictation brings only itself
    wait(lambda: new.deliverer.done)
    settled(new)
    assert len(new.deliverer.done) == 1
    new._forget_failed()
    assert files() == []


def test_a_crash_half_way_through_forgetting_leaves_only_the_rest(app, frozen):
    fail(app, count=3)
    moment = frozen("unlink", thread="tray", after=True)
    threading.Thread(target=app._forget_failed, name="tray", daemon=True).start()
    assert moment.reached.wait(3)
    assert len(after_a_crash(app)._failed) == 2


def test_a_crash_while_text_is_being_pasted_does_not_paste_it_again_by_itself(app):
    fail(app)
    app.deliverer.slow = True
    app._on_action("retry")
    assert app.deliverer.started.wait(3)
    new = after_a_crash(app)
    app.deliverer.stop()
    assert len(new._failed) == 1  # offered, because nobody knows whether the text arrived
    new._on_action("retry")  # the pill does not mean this one
    hold(new)
    wait(lambda: new.deliverer.done)
    settled(new)
    assert len(new.deliverer.done) == 1 and len(new._failed) == 1


@pytest.mark.parametrize("problem", ["half", "raises"])
def test_text_that_may_have_been_pasted_is_kept_but_not_pasted_again_by_itself(app, monkeypatch, problem):
    if problem == "raises":
        monkeypatch.setattr(app.deliverer, "deliver", lambda *a: 1 / 0)
    else:
        app.deliverer.outcome = Outcome("copied", "half")
    hold(app)
    wait(lambda: app._failed)
    settled(app)
    new = after_a_crash(app)
    for each in (app, new):
        count = len(each.deliverer.done)
        each._on_action("retry")
        settled(each)
        assert len(each.deliverer.done) == count and len(each._failed) == 1


# --- what a crash left behind ---

def test_the_part_that_was_written_is_offered(app):
    unfinished.FOLDER.mkdir()
    whole = to_wav(TONE)
    (unfinished.FOLDER / f"{NAME}.tmp").write_bytes(whole[:44 + 20_001])
    [job] = after_a_crash(app)._failed
    assert np.array_equal(job.samples, TONE[:10_000]) and files() == [f"{NAME}.wav"]
    # An older version refuses a file that ends half way a sample.
    assert (unfinished.FOLDER / f"{NAME}.wav").stat().st_size == 44 + 20_000


@pytest.mark.parametrize("content", [b"", b"RIFF", bytes(5000), to_wav(TONE)[:44], to_wav(SILENCE)],
                         ids=["empty", "cut off", "zeros", "no sound", "silence"])
def test_a_rest_without_sound_is_deleted(app, content):
    unfinished.FOLDER.mkdir()
    (unfinished.FOLDER / f"{NAME}.tmp").write_bytes(content)
    assert after_a_crash(app)._failed == [] and files() == []


def test_a_file_that_is_not_ours_is_left_alone(app):
    unfinished.FOLDER.mkdir()
    for name in ("notes.tmp", "my own.wav"):
        (unfinished.FOLDER / name).write_bytes(to_wav(TONE))
    assert after_a_crash(app)._failed == [] and files() == ["my own.wav", "notes.tmp"]


def test_a_file_another_app_is_still_writing_is_left_to_it(app):
    unfinished.FOLDER.mkdir()
    with (unfinished.FOLDER / f"{NAME}.tmp").open("wb") as writing:
        writing.write(to_wav(TONE)[:20_000])
        writing.flush()
        assert after_a_crash(app)._failed == []
    assert files() == [f"{NAME}.tmp"]


def test_the_files_are_the_same_as_in_older_versions(app):
    """An older version must find what this one saved, and the other way round."""
    path = unfinished.save(TONE, False, 1772442000.25)
    assert path.name.endswith("-250000-dictate.wav") and path.read_bytes() == to_wav(TONE)
    assert unfinished.save(TONE, True, 1772442000.25).name.endswith("-250000-ask.wav")


# --- two apps on the same data ---

def test_two_apps_on_the_same_data_do_not_disturb_each_other(app):
    fail(app)
    second = after_a_crash(app)
    app.stt.fail = second.stt.fail = 1
    hold(app)
    hold(second)
    wait(lambda: len(app._failed) == len(second._failed) == 2)
    assert len(files()) == 3
    second._forget_failed()
    assert len(files()) == 1 and app.deliverer.done == second.deliverer.done == []
    app._stop_working()  # does not bring back what was forgotten
    assert len(files()) == 1


# --- gone means gone ---

def test_the_sound_is_deleted_once_its_text_has_arrived(app):
    fail(app)
    assert len(files()) == 1
    app._on_action("retry")
    wait(lambda: app.deliverer.done)
    settled(app)
    assert files() == [] and after_a_crash(app)._failed == []


def test_forgetting_deletes_what_failed_now_and_before_a_crash(app):
    fail(app, count=2)
    new = after_a_crash(app)
    fail(new)
    assert len(files()) == 3
    new._forget_failed()
    assert files() == [] and new._failed == []
    new._stop_working()
    assert files() == []


def test_forgetting_while_another_one_is_being_saved(app, frozen):
    """The first could not be saved. It is forgotten just while the app tries to save it once more."""
    unfinished.FOLDER.write_text("")  # a file where the folder should be
    fail(app)
    unfinished.FOLDER.unlink()
    moment = frozen("replace")
    app.stt.fail = 1
    hold(app)
    assert moment.reached.wait(3)
    forgetting = threading.Thread(target=app._forget_failed, daemon=True)
    forgetting.start()
    wait(lambda: app._failed == [])
    moment.go_on.set()
    forgetting.join(3)
    wait(lambda: len(app._failed) == 1)
    settled(app)
    assert len(files()) == 1  # only the one that failed after "Forget"


def test_a_file_in_use_is_deleted_as_soon_as_it_is_free(app, monkeypatch):
    fail(app)
    free = threading.Event()
    locked(monkeypatch, free.is_set)
    app._on_action("retry")
    wait(lambda: app.deliverer.done)
    settled(app)
    started = time.monotonic()
    hold(app)  # and it does not hold up the next one
    wait(lambda: len(app.deliverer.done) == 2)
    assert time.monotonic() - started < 0.5 and [Path(name).suffix for name in files()] == [".gone", ".wav"]
    free.set()
    wait(lambda: files() == [])


def test_forgetting_says_so_if_a_file_could_not_be_deleted(app, monkeypatch):
    fail(app, count=2)
    with monkeypatch.context() as patch:
        patch.setattr(app_module, "FORGET_WAIT", 0.1)
        locked(patch)
        app._forget_failed()
    assert len(app._failed) == 2 and len(files()) == 2
    assert app.overlay.calls[-1][0] != "error" and app.overlay.state == "error"
    app._forget_failed()
    assert app._failed == [] and files() == []


@pytest.fixture
def scanner(monkeypatch):
    """A virus scanner that opens a sound file as soon as it is written, so Windows neither renames nor deletes it."""
    held, real = [], Path.replace

    def replace(path, target):
        if not held:
            held.append(path.open("rb"))
        return real(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    yield held
    for handle in held:
        handle.close()


@pytest.mark.parametrize("way", ["forget", "retry"])
def test_a_half_saved_file_that_was_in_use_is_deleted_too(app, scanner, way):
    fail(app)
    assert [Path(name).suffix for name in files()] == [".tmp"]
    scanner[0].close()
    if way == "forget":
        app._forget_failed()
    else:
        app._on_action("retry")
        settled(app)
        assert len(app.deliverer.done) == 1
    assert files() == [] and app._failed == []


def test_forgetting_a_half_saved_file_still_in_use_says_so(app, scanner, monkeypatch):
    monkeypatch.setattr(app_module, "FORGET_WAIT", 0.1)
    fail(app)
    app._forget_failed()
    assert len(app._failed) == 1 and app.overlay.state == "error"
    scanner[0].close()
    app._forget_failed()
    assert app._failed == [] and files() == []


@pytest.mark.parametrize("half_saved", [False, True])
def test_what_arrived_is_not_offered_after_a_restart_if_its_file_was_in_use(app, scanner, half_saved):
    if not half_saved:
        scanner.append((unfinished.FOLDER.parent / "other").open("wb"))  # it is busy elsewhere
    fail(app)
    if not half_saved:
        scanner.append((unfinished.FOLDER / files()[0]).open("rb"))
    app._on_action("retry")
    settled(app)
    assert len(app.deliverer.done) == 1 and len(files()) == 2  # the sound, and a marker
    app._quit()
    assert after_a_crash(app)._failed == [] and len(files()) == 2  # still in use at the next start
    scanner[-1].close()
    assert after_a_crash(app)._failed == [] and files() == []


def test_a_marker_without_its_sound_is_deleted_at_start(app):
    unfinished.FOLDER.mkdir()
    (unfinished.FOLDER / f"{NAME}.gone").touch()
    assert after_a_crash(app)._failed == [] and files() == []


@pytest.mark.parametrize("suffix", [".wav", ".tmp"])
def test_a_damaged_file_does_not_stop_the_app_from_starting(app, suffix):
    unfinished.FOLDER.mkdir()
    damaged = bytearray(to_wav(TONE))
    damaged[16:20] = b"\xff\xff\xff\x7f"  # the size of the first part
    (unfinished.FOLDER / f"{NAME}{suffix}").write_bytes(damaged)
    unfinished.save(TONE, False, 1000.0)
    assert [job.made_at for job in after_a_crash(app)._failed] == [1000.0]
    assert len(files()) == 2  # skipped, not deleted


# --- saving never gets in the way ---

def test_dictation_goes_on_if_the_disk_cannot_be_written(app):
    unfinished.FOLDER.write_text("")  # a file where the folder should be
    fail(app)
    hold(app)
    wait(lambda: app.deliverer.done)
    settled(app)
    app._on_action("retry")
    wait(lambda: len(app.deliverer.done) == 2)
    settled(app)
    assert app._failed == []


def test_an_unexpected_problem_with_saving_does_not_stop_dictation(app, monkeypatch):
    monkeypatch.setattr(unfinished, "save", lambda *a: 1 / 0)
    fail(app)
    hold(app)
    wait(lambda: app.deliverer.done)
    assert len(app._failed) == 1


@pytest.mark.parametrize("then", ["another failure", "quit"])
def test_what_could_not_be_saved_is_saved_later(app, then):
    unfinished.FOLDER.write_text("")
    fail(app)
    unfinished.FOLDER.unlink()
    if then == "quit":
        app._quit()
    else:
        fail(app)
    assert len(files()) == len(app._failed) == (1 if then == "quit" else 2)


def test_a_full_disk_leaves_no_half_file(app, monkeypatch):
    def full(_descriptor):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(unfinished.os, "fsync", full)
    fail(app)
    assert files() == [] and len(app._failed) == 1


def test_a_slow_disk_does_not_hold_up_the_hotkey(app, frozen):
    moment = frozen("replace")
    app.stt.fail = 1
    hold(app)
    assert moment.reached.wait(3)
    started = time.monotonic()
    app._on_start()
    assert time.monotonic() - started < 0.5 and app._recording_id
    app._on_stop(False, True)


def test_quitting_while_it_is_being_saved_saves_it_once(app, frozen, monkeypatch):
    monkeypatch.setattr(app_module, "QUIT_WAIT", 0.0)
    moment = frozen("replace")
    app.stt.fail = 1
    hold(app)
    assert moment.reached.wait(3)
    quitting = threading.Thread(target=app._quit, daemon=True)
    quitting.start()
    time.sleep(0.05)
    moment.go_on.set()
    quitting.join(3)
    assert not quitting.is_alive() and len(files()) == 1
