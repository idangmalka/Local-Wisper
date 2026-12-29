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
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from . import dictionary, lmstudio, settings
from .brain import Brain
from .config import HISTORY_FILE
from .keys import KEY_NAMES
from .meeting import check_speaker_name, list_meetings, load_meeting, lost_pieces
from .meeting_qa import ask_all, ask_one
from .saved_meetings import Busy

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

_PAGE = Path(__file__).with_name("hub.html")
_PORT = 13377
_MAX_BODY = 256 * 1024


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port that is already in use, so a
    # second instance would silently share 13377 instead of falling back to a free port.
    allow_reuse_address = False
    daemon_threads = True
_EDGE = [Path(os.environ.get(var, "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
         for var in ("ProgramFiles(x86)", "ProgramFiles")]


def _check_dictionary(data: object) -> str | None:
    """Explain what is wrong with a dictionary from the page, instead of silently dropping it."""
    if not isinstance(data, dict) or not isinstance(data.get("words"), list) \
            or not isinstance(data.get("snippets"), list):
        return 'Expected {"words": [...], "snippets": [...]}.'
    words, snippets = data["words"], data["snippets"]
    if len(words) > dictionary.MAX_WORDS:
        return f"At most {dictionary.MAX_WORDS} words."
    if len(snippets) > dictionary.MAX_SNIPPETS:
        return f"At most {dictionary.MAX_SNIPPETS} snippets."
    seen = set()
    for word in words:
        if not isinstance(word, str) or not word.strip():
            return "Words must be non-empty text."
        if len(" ".join(word.split())) > 80:
            return f"{word[:40]!r}… is longer than 80 characters."
        if word.strip().lower() in seen:
            return f"{word.strip()!r} is listed twice."
        seen.add(word.strip().lower())
    seen = set()
    for item in snippets:
        if not isinstance(item, dict) or not isinstance(item.get("trigger"), str) \
                or not isinstance(item.get("text"), str):
            return "Each snippet needs a trigger and a text."
        trigger = " ".join(item["trigger"].split())
        if not trigger or not item["text"].strip():
            return "Each snippet needs a trigger and a text."
        if len(trigger) > 80:
            return f"The trigger {trigger[:40]!r}… is longer than 80 characters."
        if len(item["text"]) > 4000:
            return f"The text for {trigger!r} is longer than 4000 characters."
        if trigger.lower() in seen:
            return f"The trigger {trigger!r} is used twice."
        seen.add(trigger.lower())
    return None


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
            self._server = _Server(("127.0.0.1", _PORT), handler)
        except OSError:  # port taken: let the system pick one
            self._server = _Server(("127.0.0.1", 0), handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, name="hub", daemon=True).start()

    @property
    def is_open(self) -> bool:
        """True if a page has polled within the last few seconds."""
        return time.monotonic() - self._last_poll < 4.0

    def asked_since(self, moment: float) -> bool:
        """Whether a page asked how things are after this moment (of time.monotonic())."""
        return self._last_poll > moment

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
        saved = self._app.saved_meetings  # before the list: if a job is done, the list has what came of it
        notes_again, pieces_again = saved.job, saved.pieces_job
        live = None
        if meeting is not None:
            entries = meeting.entries[since:]
            live = {
                "id": meeting.id,
                "seconds": meeting.seconds,
                "status": meeting.status,
                "total": since + len(entries),
                "entries": [{"when": when.shown, "who": who, "text": text} for when, who, text in entries],
                "notes": meeting.notes,
                "missing": meeting.missing,
                "pieces": meeting.kept_pieces,
                "lost": lost_pieces(meeting.lost_pieces) if meeting.lost_pieces else "",
                "aliases": dict(meeting.aliases),
            }
        return {"live": live, "meetings": list_meetings(self._app.cfg),
                "claude": self._app.cfg.claude_enabled, "notesAgain": notes_again, "piecesAgain": pieces_again,
                "lastFinished": self._app.last_meeting_id}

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

    # --- settings and dictionary pages ---

    def _settings_api(self, method: str, path: str, body) -> tuple[int, dict] | None:
        """Endpoints of the Settings and Dictionary pages; None if `path` is not one of them."""
        if method == "GET" and path == "/api/settings":
            return 200, {"values": settings.read_values(), "keyNames": list(KEY_NAMES),
                         "overlayModes": list(settings.OVERLAY_MODES),
                         "apiKey": settings.api_key_status(),
                         "macKey": settings.api_key_status("mac"), "meeting": self._app.meeting is not None}
        if method == "POST" and path == "/api/settings":
            values, errors = settings.validate(body.get("values") if isinstance(body, dict) else None)
            if errors:
                return 400, {"error": "Some settings need fixing.", "errors": errors}
            try:
                changed, error = self._app.save_and_restart(lambda: settings.write_values(values))
            except Busy as busy:
                return 409, {"error": f"{busy}, then save."}
            except (OSError, ValueError) as exc:
                log.exception("Could not save config.toml")
                return 500, {"error": f"Could not save config.toml: {exc}"}
            if not changed:
                return 200, {"ok": True, "restarting": False}
            if error:
                return 500, {"error": f"Saved, but {error[0].lower()}{error[1:]}"}
            return 200, {"ok": True, "restarting": True}
        if method == "POST" and path == "/api/apikey":
            key = body.get("key") if isinstance(body, dict) else None
            which = body.get("which", "claude") if isinstance(body, dict) else ""
            if which not in settings.KEYS:
                return 400, {"error": "Unknown key."}
            problem = settings.validate_api_key(key, which)
            if problem:
                return 400, {"error": problem}
            try:
                _changed, error = self._app.save_and_restart(lambda: settings.write_api_key(key, which) or True)
            except Busy as busy:
                return 409, {"error": f"{busy}, then save the key."}
            except OSError as exc:
                return 500, {"error": f"Could not write .env: {exc}"}
            if error:
                return 500, {"error": f"Saved, but {error[0].lower()}{error[1:]}"}
            return 200, {"ok": True, "restarting": True}
        if method == "POST" and path == "/api/apikey/test":
            # Only the one asked about: otherwise the Mac would answer for a broken Claude key.
            claude = isinstance(body, dict) and body.get("which") == "claude"
            change = {"mac_server": "", "claude_backup": True} if claude else {"claude_backup": False}
            if not claude:
                lmstudio.shared(self._app.cfg.mac_server, self._app.cfg.mac_model).forget()
            brain = Brain(replace(self._app.cfg, claude_enabled=True, **change))
            reply = brain.ask("Reply with the single word: ready")
            return 200, {"ok": bool(reply), "error": "" if reply else (brain.last_error or "No reply")}
        if method == "GET" and path == "/api/engine":
            try:
                return 200, {"backend": settings.get_backend()}
            except settings.EngineError as exc:
                return 200, {"backend": None, "error": str(exc)}
        if method == "POST" and path == "/api/engine":
            backend = body.get("backend") if isinstance(body, dict) else None
            if backend not in settings.BACKENDS:
                return 400, {"error": f"Choose one of: {', '.join(settings.BACKENDS)}."}
            if self._app.meeting is not None:
                return 409, {"error": "A meeting is being recorded. Stop the meeting first."}
            try:
                settings.set_backend(backend)
                return 200, {"ok": True, "backend": settings.get_backend()}
            except settings.EngineError as exc:
                return 500, {"error": str(exc)}
        if method == "GET" and path == "/api/dictionary":
            return 200, dictionary.load()
        if method == "POST" and path == "/api/dictionary":
            problem = _check_dictionary(body)
            if problem:
                return 400, {"error": problem}
            try:
                return 200, dictionary.save(body)
            except OSError as exc:
                return 500, {"error": f"Could not save the dictionary: {exc}"}
        return None

    def _rename(self, body) -> tuple[dict, int]:
        """POST /api/meeting/rename {id, from, to}: rename a speaker in a live or saved meeting."""
        if not isinstance(body, dict) or not isinstance(body.get("from"), str):
            return {"error": "Expected {id, from, to}."}, 400
        meeting_id, old, new = str(body.get("id", "")), body["from"], body.get("to")
        problem = check_speaker_name(new)
        if problem:
            return {"error": problem}, 400
        live = self._app.meeting
        if live is not None and live.id == meeting_id:
            error = live.rename(old, new)
        else:
            try:
                error = self._app.saved_meetings.rename(meeting_id, old, new)
            except OSError as exc:
                log.exception("Could not rename a speaker")
                error = f"Could not save the meeting file: {exc}"
        return ({"error": error}, 400) if error else ({"ok": True, "name": new.strip()}, 200)

    def _write_notes(self, body) -> tuple[dict, int]:
        """POST /api/meeting/notes {id}: start writing the notes of a saved meeting again. /api/state says how it goes."""
        meeting_id, live = str(body.get("id", "")) if isinstance(body, dict) else "", self._app.meeting
        if live is not None and live.id == meeting_id:
            return {"error": "This meeting isn't finished yet. Its notes are written when it is."}, 409
        error = self._app.saved_meetings.write_notes(meeting_id)
        return ({"error": error}, 409) if error else ({"ok": True}, 200)

    def _try_pieces(self, body) -> tuple[dict, int]:
        """POST /api/meeting/pieces {id}: start writing down the failed pieces of a saved meeting. /api/state says how
        it goes."""
        error = self._app.saved_meetings.try_pieces(str(body.get("id", "")) if isinstance(body, dict) else "")
        return ({"error": error}, 409) if error else ({"ok": True}, 200)

    # --- questions about meetings ---

    def _ask(self, path: str, body: dict) -> tuple[dict, int]:
        """POST /api/ask/meeting {id, question, thread: [{q, a}]} or /api/ask/all {question}.
        Blocks until the model answers; the server is threaded, so polling carries on meanwhile."""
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
                handled = hub._settings_api("GET", url.path, None)
                if handled:
                    return self._json(handled[1], handled[0])
                self._json({"error": "not found"}, 404)

            def _body(self):
                """The JSON request body, or raises ValueError with a message for the page."""
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    raise ValueError("Bad Content-Length.") from None
                if length > _MAX_BODY:
                    raise ValueError("Request too large.")
                if length <= 0:
                    return None
                try:
                    return json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ValueError("Request body is not valid JSON.") from None

            def do_POST(self) -> None:
                if not self._authorised():
                    return self._json({"error": "forbidden"}, 403)
                url = urlparse(self.path)
                try:
                    body = self._body()
                except ValueError as exc:
                    self.close_connection = True  # an unread body must not be parsed as the next request
                    return self._json({"error": str(exc)}, 413 if "large" in str(exc) else 400)
                handled = hub._settings_api("POST", url.path, body)
                if handled:
                    return self._json(handled[1], handled[0])
                if url.path == "/api/meeting/rename":
                    return self._json(*hub._rename(body))
                if url.path == "/api/meeting/notes":
                    return self._json(*hub._write_notes(body))
                if url.path == "/api/meeting/pieces":
                    return self._json(*hub._try_pieces(body))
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
                    return self._json(*hub._ask(url.path, body if isinstance(body, dict) else {}))
                self._json({"error": "not found"}, 404)

        return Handler
