"""Keeps every test out of the owner's own things, and puts the pretend outside world (pretend.py) around the app."""

import contextlib
import dataclasses
import functools
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

# Before the app is imported, because it decides then where its files are.
OWNER_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LocalWisper"
OWNER_NOTES = Path.home() / "Documents" / "Meeting Notes"
HOME = Path(tempfile.mkdtemp(prefix="local-wisper-tests-"))
os.environ["USERPROFILE"] = str(HOME)
os.environ["LOCALAPPDATA"] = str(HOME / "AppData" / "Local")
for key in ("ANTHROPIC_API_KEY", "LM_STUDIO_API_KEY"):
    os.environ.pop(key, None)

OWNER_PORTS = (13305, 13377)  # the owner's speech engine, and the window of the running app
_forbidden = [os.path.normcase(folder) for folder in (OWNER_DATA, OWNER_NOTES)]
_own_folder = []  # the running test's tmp_path, if it uses one
caught = []  # what a test should not have done


def _private(value) -> bool:
    if not isinstance(value, (str, os.PathLike)):
        return False
    path = os.path.normcase(os.path.abspath(os.fspath(value)))
    if os.path.basename(path) == ".env":
        real = os.path.normcase(os.path.realpath(path))
        if not any(real.startswith(folder + os.sep) for folder in _own_folder):
            return True
    return any(path == folder or path.startswith(folder + os.sep) for folder in _forbidden)


def _guard(event, args):
    """Python calls this before it opens, lists, moves or deletes a file, connects, or imports."""
    if event == "open" or event.startswith(("os.", "shutil.")):
        bad = any(_private(arg) for arg in args)
    elif event in ("socket.connect", "socket.getaddrinfo"):
        host, port = args[1][:2] if event == "socket.connect" else args[:2]
        bad = host not in ("127.0.0.1", "::1", "localhost") or port in OWNER_PORTS
    else:
        bad = event == "import" and args[0] == "soundcard"  # the real microphone and speakers of a meeting
    if bad:
        caught.append(f"{event} {args[1] if event == 'socket.connect' else args[0]}")
        raise PermissionError(f"A test may not do this: {caught[-1]}")


sys.addaudithook(_guard)


@pytest.fixture(autouse=True)
def stays_out_of_the_owners_things(request):
    """The app may survive the refusal, so look at the end as well."""
    if "tmp_path" in request.fixturenames:
        _own_folder.append(os.path.normcase(os.path.realpath(request.getfixturevalue("tmp_path"))))
    yield
    _own_folder.clear()
    found = caught[:]
    caught.clear()
    assert not found


def pytest_unconfigure():
    shutil.rmtree(HOME, ignore_errors=True)


from local_wisper import app as app_module  # noqa: E402
from local_wisper import detect, diarize, lmstudio, old_data, pieces  # noqa: E402
from local_wisper import hub as hub_module  # noqa: E402
from local_wisper import meeting as meeting_module  # noqa: E402
from local_wisper.brain import Brain  # noqa: E402
from local_wisper.config import Config  # noqa: E402
from local_wisper.stt import Transcriber  # noqa: E402
from pretend import (Clock, Jobs, Mac, Meetings, Mic, MicrophoneUse, Model, Paste, Pill, Room,  # noqa: E402
                     Speech, SpeechEngine, Voices, wait)


@pytest.fixture
def app(monkeypatch, tmp_path):
    for name, fake in dict(Recorder=Mic, Transcriber=Speech, Brain=Model, Deliverer=Paste, Overlay=Pill).items():
        monkeypatch.setattr(app_module, name, fake)
    monkeypatch.setattr(app_module, "Hub", lambda a: SimpleNamespace(is_open=True, open=lambda *x: None))
    monkeypatch.setattr(app_module.keys, "PushToTalk", lambda *a: SimpleNamespace(held=False, start=lambda: None,
                                                                              stop=lambda: None))
    monkeypatch.setattr(app_module.pystray, "Icon", lambda *a, **k: SimpleNamespace(
        notify=lambda *x: None, run_detached=lambda: None, update_menu=lambda: None, stop=lambda: None))
    monkeypatch.setattr(app_module, "HISTORY_FILE", tmp_path / "history.jsonl")
    monkeypatch.setattr(app_module.unfinished, "FOLDER", tmp_path / "unfinished")
    monkeypatch.setattr(old_data, "CLOCK_FILE", tmp_path / "clock.json")
    monkeypatch.setattr(app_module, "DOUBLE_TAP_GAP", 0.1)
    queues = []

    def make_queue():
        queues.append(Jobs())
        return queues[-1]

    def until_the_end(loop):
        def run(self):
            with contextlib.suppress(Jobs.Ended):
                loop(self)
        return run

    monkeypatch.setattr(app_module, "queue", SimpleNamespace(Queue=make_queue, SimpleQueue=make_queue))
    for name in ("_worker", "_tray_loop"):
        monkeypatch.setattr(app_module.App, name, until_the_end(getattr(app_module.App, name)))
    monkeypatch.setattr(app_module.dictionary, "load", lambda: {"words": [], "snippets": []})
    played = []
    monkeypatch.setattr(app_module.sounds, "play", lambda name, folder=None: played.append(name))
    monkeypatch.setattr(app_module.sounds, "prepare", lambda folder: None)
    monkeypatch.setattr(app_module.context, "warm_up", lambda: None)
    monkeypatch.setattr(app_module.context, "foreground_app", lambda: SimpleNamespace(name="Notepad"))
    monkeypatch.setattr(app_module.context, "in_front", lambda a: True)
    monkeypatch.setattr(app_module.context, "selected_text", lambda a, limit: "")
    made = app_module.App(dataclasses.replace(Config(), meeting_auto_detect=False, mac_server=Mac.SERVER,
                                              mac_model=Mac.MODEL))
    made.played, made.history = played, tmp_path / "history.jsonl"
    threading.Thread(target=made._worker, daemon=True).start()
    yield made
    for jobs in queues:  # of every app the test made
        jobs.put(Jobs.END)


@pytest.fixture
def meetings(app, monkeypatch, tmp_path):
    """The same app, now with its own code for speech, notes and the window, and pretend devices around it.
    `meetings(name=value)` gives the settings that differ from the defaults."""
    clock, made = Clock(), []
    room, mac = Room(clock), Mac()
    engine = SpeechEngine(room)
    folder = tmp_path / "Documents" / "Meeting Notes"  # where they are saved if Settings says nothing

    def speech(cfg):
        transcriber = Transcriber(cfg)
        server = transcriber._http.base_url
        transcriber._client = lambda: httpx.Client(base_url=server, transport=engine.transport)
        transcriber._http = transcriber._client()
        return transcriber

    clock.install(monkeypatch, meeting_module)
    clock.install(monkeypatch, old_data)
    old_data.CLOCK_FILE.unlink(missing_ok=True)  # of the app above, by the real clock
    microphone_use, voices = MicrophoneUse(), Voices()
    microphone_use.install(monkeypatch, detect)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(meeting_module, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(pieces, "FOLDER", tmp_path / "data" / "unfinished-meetings")
    monkeypatch.setattr(hub_module, "HISTORY_FILE", app.history)
    monkeypatch.setattr(hub_module, "_PORT", 0)
    monkeypatch.setattr(hub_module._Server, "serve_forever", functools.partialmethod(
        hub_module._Server.serve_forever, poll_interval=0.02))  # else closing it takes half a second
    monkeypatch.setitem(sys.modules, "soundcard", room)
    monkeypatch.setitem(sys.modules, "sherpa_onnx", voices)
    monkeypatch.setattr(diarize, "ensure_model", lambda: tmp_path / "voices.onnx")
    monkeypatch.setattr(lmstudio, "shared", functools.cache(
        lambda server, model: lmstudio.LmStudio(server, model, mac.transport)))
    monkeypatch.setattr(Transcriber, "_listening", lambda self: True)
    for name, real in dict(Transcriber=speech, Brain=Brain, Hub=hub_module.Hub).items():
        monkeypatch.setattr(app_module, name, real)

    def start(**settings):
        whole = app_module.App(dataclasses.replace(app.cfg, **settings))
        meetings = Meetings(whole, clock, room, engine, mac, folder, microphone_use, voices)
        whole.hub.open = lambda meeting_id="": meetings.opened.append(meeting_id)
        whole.played = app.played
        made.append(whole)
        whole.run()  # as when the owner starts it; it returns because the pretend pill has nothing to draw
        return meetings

    yield start
    for whole in made:
        whole._over.set()
        if whole.detector is not None:
            whole.detector.stop()
        if whole.meeting is not None:  # still going on, or the test failed
            whole.stop_meeting()
            wait(lambda: whole.meeting is None, 10)
        whole.stt.stop_background()
        whole.hub._server.shutdown()
        whole.hub._server.server_close()
    assert not engine.wrong + mac.wrong  # the app may survive a refusal
