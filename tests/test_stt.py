"""A speech server that has stopped, played by a small one on a spare port. The real one is never touched."""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest

from local_wisper import stt
from local_wisper.audio import SAMPLE_RATE
from local_wisper.config import Config
from local_wisper.live import LiveTranscript
from local_wisper.stt import SpeechError, Transcriber

BOOT, LOAD = 0.3, 0.8  # seconds until the server listens, and for the first request on top


class Engine:
    def __init__(self, monkeypatch, tmp_path):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.starts, self.requests, self.broken, self.server, self.loaded = 0, 0, False, None, False
        self.loading = threading.Lock()
        exe = tmp_path / "LemonadeServer.exe"
        exe.touch()
        monkeypatch.setattr(stt, "_SERVER_EXE", exe)
        monkeypatch.setattr(stt.subprocess, "Popen", self.popen)
        monkeypatch.setattr(Transcriber, "_prompt", lambda self: "")
        self.stt = Transcriber(Config(language="en", server=f"http://localhost:{self.port}/v1"))

    def popen(self, args, **_kwargs):
        assert args[0].endswith("LemonadeServer.exe")
        self.starts += 1
        if not self.broken:
            threading.Timer(BOOT, self.listen).start()

    def listen(self):
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.reply({"status": "ok"})

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                with engine.loading:
                    if not engine.loaded:
                        time.sleep(LOAD)
                        engine.loaded = True
                engine.requests += 1
                self.reply({"text": " Hello there"})

            def reply(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args): ...

        server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.server = server

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.server, self.loaded = None, False


@pytest.fixture
def engine(monkeypatch, tmp_path):
    engine = Engine(monkeypatch, tmp_path)
    yield engine
    engine.stop()


def until(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def speech(seconds):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (np.sin(t * 2 * np.pi * 300) * 8000).astype(np.int16)


def test_a_dead_server_is_noticed_quickly(engine):
    started = time.monotonic()
    assert not engine.stt.is_up() and not engine.stt._listening()
    assert time.monotonic() - started < 1.6  # Windows alone takes 2 s for each


def test_a_server_that_stopped_is_ready_again_before_the_release(engine):
    """As the app does: wake at the press, live transcription while talking, finish at the release."""
    samples = speech(3)
    began = time.monotonic()
    engine.stt.wake()
    live = LiveTranscript(engine.stt, lambda: samples[:int((time.monotonic() - began) * SAMPLE_RATE)])
    live.start()
    time.sleep(3)
    released = time.monotonic()
    assert live.finish(samples) == "Hello there"
    assert time.monotonic() - released < 0.5
    assert engine.starts == 1


def test_the_watch_starts_a_stopped_server_and_loads_the_model(engine, monkeypatch):
    monkeypatch.setattr(stt, "WATCH_SECONDS", 0.05)
    quitting = threading.Event()
    thread = threading.Thread(target=engine.stt.watch, args=(quitting,), daemon=True)
    thread.start()
    until(lambda: engine.loaded)
    engine.stop()  # and once more
    until(lambda: engine.loaded)
    quitting.set()
    thread.join(3)
    assert not thread.is_alive() and engine.starts == 2


def test_a_running_server_is_left_alone(engine):
    engine.listen()
    for _ in range(3):
        engine.stt._wake()
    assert engine.starts == engine.requests == 0


def test_everyone_waiting_for_the_server_shares_one_start(engine):
    threads = [threading.Thread(target=engine.stt.ensure_server) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert engine.stt.is_up() and engine.starts == 1


def test_a_server_that_will_not_start_fails_once_for_all(engine, monkeypatch):
    engine.broken, failed = True, []

    def ensure():
        with pytest.raises(SpeechError):
            engine.stt.ensure_server(wait=0.5)
        failed.append(1)

    started = time.monotonic()
    threads = [threading.Thread(target=ensure) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(8)
    assert len(failed) == 4 and engine.starts == 1 and time.monotonic() - started < 3
    monkeypatch.setattr(stt, "WATCH_SECONDS", 0.01)  # the watch does not keep trying
    quitting = threading.Event()
    threading.Timer(0.3, quitting.set).start()
    engine.stt.watch(quitting)
    assert engine.starts == 1
    engine.broken = False  # but the hotkey does
    engine.stt.wake()
    until(lambda: engine.loaded)
