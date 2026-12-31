"""A speech server that has stopped, played by a small one on a spare port. The real one is never touched."""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import numpy as np
import pytest

from local_wisper import stt
from local_wisper.audio import SAMPLE_RATE
from local_wisper.config import Config
from local_wisper.live import LiveTranscript
from local_wisper.stt import GaveWay, NotAnswering, SpeechError, Transcriber

BOOT = 0.2  # seconds until the server listens


class Process:
    """What Popen returns: `code` is None while it runs."""

    code = None

    def poll(self):
        return self.code


class Engine:
    def __init__(self, monkeypatch, tmp_path):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.starts, self.loads, self.requests, self.server, self.process = 0, 0, 0, None, None
        self.boots = True  # a launch leads to a listening server
        self.crashes = False  # it dies as soon as a model is wanted
        self.crashes_on = None  # it dies when this model is asked, however often it is started
        self.answer = None  # model -> what it answers, instead of the usual words
        self.trickles = 0.0  # seconds between the bytes of an answer
        self.refuses = False  # the model fails to load, while the server goes on listening
        self.ends_with = None  # the code a launch ends with at once
        self.healthy = True
        self.loaded = threading.Event()
        self.may_load = threading.Event()
        self.may_load.set()
        self.loading = threading.Lock()
        self.timers, self.threads, self.lives, self.asked = [], [], [], []
        monkeypatch.setattr(stt, "CONNECT_SECONDS", 0.1)  # enough here, and there are many looks
        monkeypatch.setattr(stt, "CONNECT_PATIENTLY", 0.3)
        exe = tmp_path / "LemonadeServer.exe"
        exe.touch()
        monkeypatch.setattr(stt, "_SERVER_EXE", exe)
        monkeypatch.setattr(stt.subprocess, "Popen", self.popen)
        monkeypatch.setattr(Transcriber, "_prompt", lambda self: "")
        self.stt = Transcriber(Config(language="en", server=f"http://localhost:{self.port}/v1"))

    def popen(self, args, **_kwargs):
        assert args[0].endswith("LemonadeServer.exe")
        self.starts += 1
        self.process = Process()
        self.process.code = self.ends_with
        if self.boots:
            self.after(BOOT, self.listen)
        return self.process

    def after(self, seconds, call):
        timer = threading.Timer(seconds, call)
        self.timers.append(timer)
        timer.start()

    def run(self, call, *args):
        thread = threading.Thread(target=call, args=args, daemon=True)
        self.threads.append(thread)
        thread.start()
        return thread

    def live(self, snapshot):
        live = LiveTranscript(self.stt, snapshot)
        self.lives.append(live)
        live.start()
        return live

    def listen(self):
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.reply({"status": "ok"}, 200 if engine.healthy else 503)

            def do_POST(self):
                sent = self.rfile.read(int(self.headers["Content-Length"]))
                model = sent.split(b'name="model"\r\n\r\n')[1].split(b"\r\n")[0].decode()
                engine.requests += 1
                engine.asked.append(model)
                if model == engine.crashes_on:
                    engine.stop(1)
                    self.close_connection = True
                    return
                with engine.loading:
                    if not engine.loaded.is_set():
                        engine.loads += 1
                        if engine.crashes:
                            engine.stop(1)
                            self.close_connection = True
                            return
                        if engine.refuses:
                            return self.reply({"error": "no memory"}, 500)
                        engine.may_load.wait(10)
                        engine.loaded.set()
                self.reply(engine.answer(model) if engine.answer else {"text": " Hello there"})

            def reply(self, body, status=200):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    if engine.trickles and status == 200 and self.command == "POST":
                        for byte in data:
                            self.wfile.write(bytes([byte]))
                            time.sleep(engine.trickles)
                        return
                    self.wfile.write(data)
                except OSError:
                    pass  # nobody waited for it

            def log_message(self, *args): ...

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        self.run(self.server.serve_forever, 0.02)

    def stop(self, code=0):
        if self.process:
            self.process.code = code
        server, self.server = self.server, None
        if server:
            server.shutdown()
            server.server_close()
        self.loaded.clear()

    def close(self):
        """Nothing may be left that could start a server: after this the real launcher is back."""
        self.stt.stop_background()
        self.may_load.set()
        for timer in self.timers:
            timer.cancel()
            timer.join()
        self.stop()
        for live in self.lives:
            live.cancel()
        for thread in (*self.threads, *(live._thread for live in self.lives),
                       *(t for t in threading.enumerate() if t.name in ("speech engine", "speech request"))):
            thread.join(10)
            assert not thread.is_alive()


@pytest.fixture
def engine(monkeypatch, tmp_path):
    engine = Engine(monkeypatch, tmp_path)
    yield engine
    engine.close()


def until(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def speech(seconds):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (np.sin(t * 2 * np.pi * 300) * 8000).astype(np.int16)


# --- noticing and starting ---


def test_a_dead_server_is_noticed_quickly(engine, monkeypatch):
    monkeypatch.setattr(stt, "CONNECT_SECONDS", 0.5)
    started = time.monotonic()
    assert not engine.stt.is_up() and not engine.stt._listening()
    with pytest.raises(NotAnswering):
        engine.stt.transcribe(speech(1))
    assert time.monotonic() - started < 1.9  # Windows alone takes 2 s for each


def test_a_server_that_stopped_is_loaded_while_the_user_talks(engine):
    """As the app does: wake at the press, live transcription while talking, finish at the release."""
    samples, talking = speech(3), threading.Event()
    engine.stt.wake()
    live = engine.live(lambda: samples if talking.is_set() else samples[:0])
    until(engine.loaded.is_set)  # nothing was said yet
    talking.set()
    until(lambda: live._latest[2])
    before = engine.requests
    assert live.finish(samples) == "Hello there"
    assert live.reused and engine.requests == before and engine.starts == 1


def test_the_release_only_waits_for_its_own_request(engine):
    engine.listen()
    engine.stt.warm_up()
    started = time.monotonic()
    assert engine.stt.transcribe_final(speech(1)) == "Hello there"
    assert time.monotonic() - started < 1.0


def test_the_watch_starts_a_stopped_server_and_loads_the_model(engine, monkeypatch):
    monkeypatch.setattr(stt, "WATCH_SECONDS", 0.05)
    thread = engine.run(engine.stt.watch)
    until(engine.loaded.is_set)
    until(lambda: not engine.stt._to_load)
    engine.stop()  # and once more
    until(engine.loaded.is_set)
    engine.stt.stop_background()
    thread.join(3)
    assert not thread.is_alive() and engine.starts == 2


def test_a_running_server_is_left_alone(engine):
    engine.listen()
    for _ in range(3):
        engine.stt._wake()
    assert engine.starts == engine.requests == 0


@pytest.mark.parametrize("server, port", [("https://speech.test/v1", 443), ("http://speech.test/v1", 80),
                                          ("https://speech.test:8443/v1", 8443), ("http://localhost:13305/v1", 13305)])
def test_the_port_that_is_looked_at(monkeypatch, server, port):
    asked = []
    monkeypatch.setattr(stt.socket, "create_connection", lambda address, timeout: asked.append(address) or socket.socket())
    assert Transcriber(Config(server=server))._listening()
    assert asked[0][1] == port


# --- only one server ---


def test_everyone_waiting_for_the_server_shares_one_start(engine):
    threads = [engine.run(engine.stt.ensure_server) for _ in range(4)]
    for thread in threads:
        thread.join(5)
    assert engine.stt.is_up() and engine.starts == 1


def test_a_server_that_will_not_start_fails_once_for_all(engine):
    engine.boots, failed = False, []

    def ensure():
        with pytest.raises(SpeechError):
            engine.stt.ensure_server(wait=0.5)
        failed.append(1)

    started = time.monotonic()
    threads = [engine.run(ensure) for _ in range(4)]
    for thread in threads:
        thread.join(8)
    assert len(failed) == 4 and engine.starts == 1 and time.monotonic() - started < 3


def test_a_start_that_fails_while_another_caller_is_still_looking_is_shared(engine, monkeypatch):
    looks = []

    def is_up():  # the other start fails during this look
        looks.append(1)
        engine.stt._start_failed_at = time.monotonic()
        time.sleep(0.02)
        return False

    monkeypatch.setattr(engine.stt, "is_up", is_up)
    with pytest.raises(NotAnswering):
        engine.stt.ensure_server(wait=0.1)
    assert engine.starts == 0 and len(looks) == 1


def test_a_busy_server_gets_no_second_copy(engine):
    engine.healthy = False
    engine.listen()
    with pytest.raises(NotAnswering):
        engine.stt.ensure_server(wait=0.3)
    engine.after(0.3, lambda: setattr(engine, "healthy", True))
    engine.stt.ensure_server(wait=5)
    assert engine.starts == 0


def test_a_server_that_is_still_starting_gets_no_second_copy(engine):
    engine.boots = False
    for _ in range(2):
        with pytest.raises(NotAnswering):
            engine.stt.ensure_server(wait=0.2)
    assert engine.starts == 1
    engine.process.code = 1  # but one that ended does
    engine.boots = True
    engine.stt.ensure_server(wait=5)
    assert engine.starts == 2


def test_a_server_that_ends_while_starting_is_not_waited_for(engine):
    engine.boots = False
    engine.ends_with = 3
    started = time.monotonic()
    with pytest.raises(NotAnswering, match="answering") as caught:
        engine.stt.ensure_server(wait=20)
    assert "code 3" in caught.value.detail and time.monotonic() - started < 8


# --- failing again and again ---


def test_a_server_that_crashes_while_loading_is_started_less_and_less_often(engine, monkeypatch):
    monkeypatch.setattr(stt, "WATCH_SECONDS", 0.05)
    engine.crashes, pauses = True, []
    for _ in range(4):
        engine.stt._wake()
        pauses.append(engine.stt._watch_again_at - time.monotonic())
        until(lambda: engine.server is None)
    assert engine.starts == engine.loads == 4
    assert all(later > 1.5 * sooner for sooner, later in zip(pauses, pauses[1:]))
    monkeypatch.setattr(stt, "WATCH_SECONDS", 20)
    for _ in range(50):
        engine.stt._failed()
    assert 290 < engine.stt._watch_again_at - time.monotonic() <= stt.MOST_WATCH_SECONDS
    engine.run(engine.stt.watch)
    monkeypatch.setattr(stt, "WATCH_SECONDS", 0.01)
    engine.crashes = False  # the hotkey does not wait for that
    engine.stt.wake()
    until(engine.loaded.is_set)
    until(lambda: engine.stt._watch_again_at < 0)


def test_the_watch_keeps_to_the_pause(engine, monkeypatch):
    monkeypatch.setattr(stt, "WATCH_SECONDS", 0.01)
    looks = []
    monkeypatch.setattr(engine.stt, "_wake", lambda: looks.append(1))
    engine.stt._watch_again_at = time.monotonic() + 60
    engine.run(engine.stt.watch)
    time.sleep(0.2)
    assert not looks
    engine.stt._watch_again_at = float("-inf")
    until(lambda: looks)


def test_loading_is_tried_again_when_only_that_failed(engine):
    engine.refuses = True
    engine.stt._wake()
    assert (engine.starts, engine.loads) == (1, 1)
    engine.refuses = False
    engine.stt._wake()
    assert (engine.starts, engine.loads) == (1, 2) and engine.loaded.is_set()
    engine.stt._wake()
    assert engine.requests == 2  # and then it is left alone


def test_a_recovery_ends_the_pause(engine):
    engine.boots = False
    with pytest.raises(SpeechError):
        engine.stt.ensure_server(wait=0.1)
    assert engine.stt._watch_again_at > time.monotonic()
    engine.listen()
    assert engine.stt.transcribe_final(speech(1)) == "Hello there"
    assert engine.stt._watch_again_at < 0 and engine.stt._failures == 0


# --- an engine that hangs ---


def test_loading_in_the_background_holds_up_a_dictation_only_for_a_while(engine, monkeypatch):
    monkeypatch.setattr(stt, "LOAD_SECONDS", 0.5)
    monkeypatch.setattr(stt, "DICTATION_SECONDS", 0.0)  # plus the length of the recording
    engine.may_load.clear()
    engine.stt.wake()
    until(lambda: engine.loads)
    started = time.monotonic()
    with pytest.raises(NotAnswering) as caught:  # so the app keeps the recording
        engine.stt.transcribe_final(speech(1))
    assert time.monotonic() - started < 3 and not caught.value.gone
    turn = engine.stt._lock_for(engine.stt._cfg.stt_model)
    assert turn.acquire(timeout=2)  # it has stopped waiting, although the engine still hangs
    turn.release()
    engine.may_load.set()
    assert engine.stt.transcribe_final(speech(1)) == "Hello there"


def test_a_dictation_does_not_queue_for_ever(engine, monkeypatch):
    monkeypatch.setattr(stt, "DICTATION_SECONDS", 0.0)
    engine.listen()
    started = time.monotonic()
    with engine.stt._lock_for(engine.stt._cfg.stt_model), pytest.raises(NotAnswering):
        engine.stt.transcribe_final(speech(0.5))
    assert time.monotonic() - started < 1.5 and engine.requests == 0


# --- meetings ---


def test_only_a_meeting_and_a_second_try_get_longer_to_connect(monkeypatch, tmp_path):
    made_up = tmp_path / "dictionary.json"  # never the owner's own
    made_up.write_text('{"words": ["Zorvex"]}', encoding="utf-8")
    monkeypatch.setattr(stt.dictionary, "DICTIONARY_FILE", made_up)
    transcriber, limits = Transcriber(Config(language="en")), []

    def post(_path, timeout, **_kwargs):
        limits.append(timeout.connect)
        if len(limits) == 1:
            raise httpx.ConnectTimeout("nobody")
        return httpx.Response(200, json={"text": "Hello"})

    monkeypatch.setattr(transcriber._http, "post", post)
    monkeypatch.setattr(transcriber, "ensure_server", lambda wait=0: None)
    transcriber.transcribe_final(speech(1))
    transcriber.transcribe_meeting(speech(1))
    assert limits == [0.5, 2.0, 2.0]


def test_a_meeting_chunk_survives_a_server_that_is_gone(engine):
    assert engine.stt.transcribe_meeting(speech(1)) == "Hello there"
    assert engine.starts == 1


def test_a_meeting_does_not_wait_for_every_chunk_when_the_server_will_not_start(engine, monkeypatch):
    engine.boots = False
    ensure = engine.stt.ensure_server
    monkeypatch.setattr(engine.stt, "ensure_server", lambda background: ensure(wait=0.2))
    for _ in range(3):
        with pytest.raises(SpeechError):
            engine.stt.transcribe_meeting(speech(1))
    assert engine.starts == 1


# --- quitting ---


def test_nothing_is_started_after_quitting(engine, monkeypatch):
    looking, quit_done = threading.Event(), threading.Event()

    def is_up():  # the app quits while a background check is looking
        looking.set()
        quit_done.wait(5)
        return False

    monkeypatch.setattr(engine.stt, "is_up", is_up)
    thread = engine.run(engine.stt._wake)
    assert looking.wait(5)
    engine.stt.stop_background()
    quit_done.set()
    thread.join(5)
    assert not thread.is_alive() and engine.starts == 0
    engine.stt.wake()
    assert engine.starts == 0


def test_quitting_ends_the_wait_but_a_recording_can_still_be_finished(engine):
    engine.boots = False
    thread = engine.run(engine.stt._wake)
    until(lambda: engine.starts)
    engine.stt.stop_background()
    thread.join(3)
    assert not thread.is_alive()
    engine.after(0.3, engine.listen)  # the copy that was started comes up after all
    assert engine.stt.transcribe_final(speech(1)) == "Hello there"
    assert engine.starts == 1


def test_a_recording_still_starts_the_server_after_quitting(engine):
    engine.stt.stop_background()
    assert engine.stt.transcribe_final(speech(1)) == "Hello there"
    assert engine.starts == 1


# --- one limit for the whole wait ---


def test_a_failed_test_leaves_no_live_thread(monkeypatch, tmp_path):
    engine = Engine(monkeypatch, tmp_path)
    live = engine.live(lambda: speech(0))
    engine.close()
    assert not live._thread.is_alive()


def test_an_answer_that_trickles_in_is_not_waited_for_longer(engine):
    engine.listen()
    engine.trickles = 0.1
    started = time.monotonic()
    with pytest.raises(NotAnswering) as caught:
        engine.stt.transcribe(speech(1), deadline=started + 0.5)
    assert time.monotonic() - started < 1.0 and not caught.value.gone


def test_the_wait_after_the_release_has_one_limit(engine, monkeypatch):
    """The engine hangs on the preview: the release waits for it, and does not get as long again after that."""
    monkeypatch.setattr(stt, "DICTATION_SECONDS", 0.5)
    engine.listen()
    engine.may_load.clear()
    samples = speech(1)
    live = engine.live(lambda: samples)
    until(lambda: engine.requests)
    time.sleep(0.5)
    started = time.monotonic()
    with pytest.raises(NotAnswering) as caught:
        live.finish(np.concatenate([samples, speech(0.5)]))
    assert time.monotonic() - started < 2.6 and not caught.value.gone  # 0.5 s, and 1.5 s of sound
    engine.may_load.set()
    assert live.finish(np.concatenate([samples, speech(0.5)])) == "Hello there"  # Retry


def test_a_start_only_gets_what_is_left_of_the_wait(engine):
    engine.boots = False
    started = time.monotonic()
    with pytest.raises(NotAnswering):
        engine.stt.transcribe_final(speech(1), started + 2.0)
    assert time.monotonic() - started < 3.5


def test_nobody_queues_longer_than_the_wait_for_a_start_that_is_under_way(engine):
    started = time.monotonic()
    with engine.stt._start_lock, pytest.raises(NotAnswering):
        engine.stt.ensure_server(wait=0.5)
    assert time.monotonic() - started < 2.0 and engine.starts == 0


# --- the start of the app ---


def test_loading_at_the_start_of_the_app_is_limited_too(engine, monkeypatch):
    monkeypatch.setattr(stt, "LOAD_SECONDS", 0.3)
    engine.may_load.clear()
    started = time.monotonic()
    engine.stt.prepare()  # nothing to tell the user: it is still loading, and the watch looks again
    assert time.monotonic() - started < 3
    assert engine.stt._to_load and engine.stt._watch_again_at > time.monotonic()


def test_a_start_of_the_app_that_fails_is_told(engine):
    engine.crashes = True
    with pytest.raises(NotAnswering):
        engine.stt.prepare()
    assert engine.stt._failures == 1


# --- crashes that come back ---


def test_an_engine_that_crashes_on_every_meeting_chunk_is_not_started_for_each(engine):
    engine.crashes_on = engine.stt._cfg.stt_model
    for _ in range(4):
        with pytest.raises(SpeechError):
            engine.stt.transcribe_meeting(speech(1))
        until(lambda: engine.server is None)
    assert engine.starts == 1
    assert engine.stt._watch_again_at > time.monotonic()


def test_an_old_failure_does_not_cost_a_meeting_chunk_after_a_recovery(engine, monkeypatch):
    engine.boots = False
    ensure = engine.stt.ensure_server
    monkeypatch.setattr(engine.stt, "ensure_server", lambda background: ensure(wait=0.2))
    with pytest.raises(SpeechError):
        engine.stt.transcribe_meeting(speech(1))
    monkeypatch.setattr(engine.stt, "ensure_server", ensure)
    engine.boots = True
    engine.listen()
    assert engine.stt.transcribe_meeting(speech(1)) == "Hello there"
    engine.stop()  # and it stops once more
    assert engine.stt.transcribe_meeting(speech(1)) == "Hello there"


def test_loading_alone_does_not_make_the_watch_forget_crashes_on_speech(engine):
    engine.stt._wake()
    engine.crashes_on = engine.stt._cfg.stt_model
    with pytest.raises(SpeechError):
        engine.stt.transcribe(speech(1))
    until(lambda: engine.server is None)
    engine.crashes_on = None
    engine.stt._wake()  # silence does not crash it
    assert engine.stt._failures == 1 and engine.stt._watch_again_at < 0
    engine.stt.transcribe(speech(1))
    assert engine.stt._failures == 0


def test_an_extra_model_that_crashes_the_engine_counts_as_a_failure(engine, monkeypatch):
    engine.stt = Transcriber(Config(language="en", meeting_engine="npu", server=f"http://localhost:{engine.port}/v1"))
    engine.crashes_on = engine.stt._cfg.npu_model
    pauses = []
    for _ in range(3):
        engine.stt._wake()
        until(lambda: engine.server is None)
        pauses.append(engine.stt._watch_again_at - time.monotonic())
    assert 30 < pauses[0] < pauses[1] < pauses[2]


def test_any_model_that_answers_ends_the_pause(engine):
    engine.stt = Transcriber(Config(language="he", hebrew_model="hebrew", server=f"http://localhost:{engine.port}/v1"))
    engine.listen()
    engine.stt._failed()
    assert engine.stt.transcribe(speech(1)) == "Hello there"
    assert engine.asked == ["hebrew"] and engine.stt._watch_again_at < 0


@pytest.mark.parametrize("answer", [{}, [], {"error": "busy"}, {"text": 5}])
def test_a_strange_answer_is_an_error_and_not_silence(engine, answer):
    engine.listen()
    engine.answer = lambda model: answer
    with pytest.raises(SpeechError):
        engine.stt.transcribe(speech(1))
    engine.stt._to_load = True
    engine.stt._wake()
    assert engine.stt._failures == 1


def test_a_launch_that_ends_well_with_nobody_listening_is_not_waited_for_long(engine, monkeypatch):
    monkeypatch.setattr(stt, "ENDED_SECONDS", 0.5)
    engine.boots, engine.ends_with = False, 0
    started = time.monotonic()
    with pytest.raises(NotAnswering):
        engine.stt.ensure_server(wait=20)
    assert time.monotonic() - started < 5
    engine.after(0.3, engine.listen)  # but somebody else's copy may still come up
    engine.stt.ensure_server(wait=5)


# --- no words are lost ---


def test_no_words_at_first_and_no_answer_from_the_hebrew_model_is_an_error(engine):
    engine.stt = Transcriber(Config(language="auto", hebrew_model="hebrew", server=f"http://localhost:{engine.port}/v1"))
    engine.listen()
    first = {"text": " ...", "language": "he"}
    engine.answer = lambda model: engine.may_load.wait(10) and {"text": "x"} if model == "hebrew" else first
    engine.stt.transcribe(speech(1))
    engine.may_load.clear()
    with pytest.raises(NotAnswering):  # so the app keeps the recording
        engine.stt.transcribe(speech(1), deadline=time.monotonic() + 0.7)
    first["text"] = " Shalom"  # may be wrong, and the recording can be tried again
    with pytest.raises(NotAnswering):
        engine.stt.transcribe(speech(1), deadline=time.monotonic() + 0.7)


def test_quitting_waits_for_a_launch_that_is_under_way(engine):
    quits = threading.Event()
    with engine.stt._launch_lock:
        thread = engine.run(lambda: (engine.stt.stop_background(), quits.set()))
        assert not quits.wait(0.2)
    thread.join(3)
    assert quits.is_set()


def test_a_request_that_gives_way_frees_the_engine_and_closes_its_connection():
    """With a server that takes one request at a time and works on it until the caller has gone."""
    first, gone, dictating = threading.Event(), threading.Event(), threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as server:
        def serve():
            caller, _address = server.accept()
            with caller:
                caller.settimeout(10)
                first.set()
                try:
                    while caller.recv(65536):
                        pass
                except ConnectionError:
                    pass
                gone.set()
            caller, _address = server.accept()
            with caller:
                caller.settimeout(0.3)
                try:
                    while caller.recv(65536):
                        pass
                except TimeoutError:
                    pass
                caller.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 17\r\n\r\n"
                               b'{"text": "Hello"}')

        threading.Thread(target=serve, daemon=True).start()
        transcriber, ended = Transcriber(Config(server=f"http://127.0.0.1:{server.getsockname()[1]}/v1")), []

        def piece():
            try:
                transcriber.transcribe_meeting(speech(1), give_way=dictating.is_set)
            except GaveWay:
                ended.append("gave way")

        trying = threading.Thread(target=piece, daemon=True)
        trying.start()
        assert first.wait(5)
        dictating.set()
        assert transcriber.transcribe_final(speech(1)) == "Hello" and gone.is_set()
        trying.join(5)
        assert ended == ["gave way"]


def test_a_request_that_gives_way_while_connecting_is_never_sent(monkeypatch):
    """Also if the dictation is over by the time the connection is there."""
    connecting, go_on, dictating, real = threading.Event(), threading.Event(), threading.Event(), socket.create_connection

    def slowly(*args, **kwargs):
        connecting.set()
        assert go_on.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", slowly)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(5)
        transcriber, ended = Transcriber(Config(server=f"http://127.0.0.1:{server.getsockname()[1]}/v1")), []

        def piece():
            try:
                transcriber.transcribe_meeting(speech(1), give_way=dictating.is_set)
            except GaveWay:
                ended.append("gave way")

        trying = threading.Thread(target=piece, daemon=True)
        trying.start()
        assert connecting.wait(5)
        dictating.set()
        trying.join(5)
        assert ended == ["gave way"]
        dictating.clear()
        go_on.set()
        caller, _address = server.accept()
        with caller:
            caller.settimeout(5)
            assert caller.recv(65536) == b""  # closed without a word


def test_a_request_that_gave_way_while_it_waited_for_its_turn_is_not_begun(monkeypatch):
    transcriber, dictating = Transcriber(Config(language="en")), threading.Event()
    monkeypatch.setattr(transcriber, "_post", lambda *args, **kwargs: pytest.fail("the engine was asked"))
    lock, ended = transcriber._lock_for(transcriber._cfg.stt_model), []

    def piece():
        with pytest.raises(GaveWay):
            transcriber.transcribe_wav(b"", give_way=dictating.is_set)
        ended.append(True)

    with lock:
        trying = threading.Thread(target=piece, daemon=True)
        trying.start()
        dictating.set()
    trying.join(5)
    assert ended


def test_after_quit_a_piece_tried_again_does_not_start_the_engine(engine):
    engine.stt.stop_background()
    with pytest.raises(SpeechError):
        engine.stt.transcribe_meeting(speech(1), give_way=lambda: False)
    assert engine.starts == 0


def test_a_meeting_keeps_the_stock_words_when_the_hebrew_model_is_slow(engine, monkeypatch):
    """In a meeting they are better than nothing."""
    monkeypatch.setattr(stt, "MEETING_SECONDS", 0.7)
    engine.stt = Transcriber(Config(language="auto", hebrew_model="hebrew", server=f"http://localhost:{engine.port}/v1"))
    engine.listen()
    engine.answer = lambda model: engine.may_load.wait(10) and {"text": "x"} if model == "hebrew" else {
        "text": " Shalom", "language": "he"}
    engine.stt.transcribe_meeting(speech(1))
    engine.may_load.clear()
    assert engine.stt.transcribe_meeting(speech(1)) == "Shalom"


def test_the_hebrew_pass_only_gets_what_the_first_one_left(monkeypatch):
    transcriber, given = Transcriber(Config(language="auto", hebrew_model="hebrew")), []

    def post(_path, timeout, **_kwargs):
        given.append(timeout.read)
        time.sleep(0.5)
        return httpx.Response(200, json={"text": "Shalom", "language": "he"})

    monkeypatch.setattr(transcriber._http, "post", post)
    monkeypatch.setattr(transcriber, "_prompt", lambda: "")
    assert transcriber.transcribe_final(speech(1)) == "Shalom"
    assert len(given) == 2 and given[1] < given[0] - 0.4
