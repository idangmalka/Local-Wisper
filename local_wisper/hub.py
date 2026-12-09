"""The Local Wisper window: live meeting transcript and summary, past meetings, dictation history.

A small web page served only on 127.0.0.1 and opened as a chromeless app window. Every API
call needs a per-run token that is embedded in the page, and the Host header must be local,
so other websites open in the browser cannot read transcripts or start a recording.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from .config import HISTORY_FILE
from .meeting import list_meetings, load_meeting
from .meeting_qa import ask_all, ask_one

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

_PAGE = Path(__file__).with_name("hub.html")
_PORT = 13377
_EDGE = [Path(os.environ.get(var, "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
         for var in ("ProgramFiles(x86)", "ProgramFiles")]


class Hub:
    def __init__(self, app: App) -> None:
        self._app = app
        self._token = secrets.token_urlsafe(24)
        self._last_poll = 0.0
        self._server: ThreadingHTTPServer | None = None
        self.port = _PORT

    def start(self) -> None:
        handler = self._make_handler()
        try:
            self._server = ThreadingHTTPServer(("127.0.0.1", _PORT), handler)
        except OSError:  # port taken: let the system pick one
            self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, name="hub", daemon=True).start()

    @property
    def is_open(self) -> bool:
        """True if a page has polled within the last few seconds."""
        return time.monotonic() - self._last_poll < 4.0

    def open(self, meeting_id: str = "") -> None:
        url = f"http://127.0.0.1:{self.port}/" + (f"#{meeting_id}" if meeting_id else "")
        for edge in _EDGE:
            if edge.is_file():
                subprocess.Popen([str(edge), f"--app={url}", "--window-size=1180,780"], close_fds=True)
                return
        webbrowser.open(url)

    # --- API ---

    def _state(self, since: int) -> dict:
        self._last_poll = time.monotonic()
        meeting = self._app.meeting
        live = None
        if meeting is not None:
            entries = meeting.entries[since:]
            live = {
                "id": meeting.id,
                "started": meeting.started.timestamp(),
                "status": meeting.status,
                "total": since + len(entries),
                "entries": [{"when": when, "who": who, "text": text} for when, who, text in entries],
                "notes": meeting.notes,
            }
        return {"live": live, "meetings": list_meetings(self._app.cfg),
                "claude": self._app.cfg.claude_enabled, "lastFinished": self._app.last_meeting_id}

    @staticmethod
    def _history() -> list[dict]:
        if not HISTORY_FILE.exists():
            return []
        items = []
        for line in HISTORY_FILE.read_text(encoding="utf-8").splitlines()[-300:]:
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return items[::-1]

    def _ask(self, path: str, body: dict) -> tuple[dict, int]:
        """POST /api/ask/meeting {id, question, thread: [{q, a}]} or /api/ask/all {question}.
        Blocks until Claude answers; the server is threaded, so polling carries on meanwhile."""
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            return {"error": "Type a question first"}, 400
        cfg = self._app.cfg
        if path == "/api/ask/all":
            result = ask_all(cfg, question)
        else:
            meeting_id, live = str(body.get("id", "")), self._app.meeting
            meeting = live.snapshot() if live is not None and live.id == meeting_id else load_meeting(cfg, meeting_id)
            if meeting is None:
                return {"error": "Meeting not found"}, 404
            result = ask_one(cfg, meeting, question, body.get("thread"))
        return result, 200 if "answer" in result else 502

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # keep the app log quiet
                pass

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, data, status: int = 200) -> None:
                self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

            def _allowed(self) -> bool:
                host = (self.headers.get("Host") or "").split(":")[0]
                return host in ("127.0.0.1", "localhost")

            def _authorised(self) -> bool:
                return self._allowed() and secrets.compare_digest(self.headers.get("X-Token") or "", hub._token)

            def do_GET(self) -> None:
                url = urlparse(self.path)
                query = parse_qs(url.query)
                if url.path == "/":
                    if not self._allowed():
                        return self._send(403, b"", "text/plain")
                    page = _PAGE.read_text(encoding="utf-8").replace("__TOKEN__", hub._token)
                    return self._send(200, page.encode(), "text/html; charset=utf-8")
                if not self._authorised():
                    return self._json({"error": "forbidden"}, 403)
                if url.path == "/api/state":
                    return self._json(hub._state(int(query.get("since", ["0"])[0])))
                if url.path == "/api/meeting":
                    meeting = load_meeting(hub._app.cfg, query.get("id", [""])[0])
                    return self._json(meeting or {"error": "not found"}, 200 if meeting else 404)
                if url.path == "/api/history":
                    return self._json(hub._history())
                self._json({"error": "not found"}, 404)

            def do_POST(self) -> None:
                if not self._authorised():
                    return self._json({"error": "forbidden"}, 403)
                url = urlparse(self.path)
                if url.path == "/api/meeting/start":
                    return self._json({"ok": hub._app.start_meeting()})
                if url.path == "/api/meeting/stop":
                    hub._app.stop_meeting()
                    return self._json({"ok": True})
                if url.path == "/api/open":
                    meeting = load_meeting(hub._app.cfg, parse_qs(url.query).get("id", [""])[0])
                    if meeting:
                        os.startfile(meeting["path"])
                    return self._json({"ok": bool(meeting)})
                if url.path in ("/api/ask/meeting", "/api/ask/all"):
                    return self._json(*hub._ask(url.path, self._ask_body()))
                self._json({"error": "not found"}, 404)

            def _ask_body(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if not 0 < length <= 400_000:
                        return {}
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    return {}
                return body if isinstance(body, dict) else {}

        return Handler
