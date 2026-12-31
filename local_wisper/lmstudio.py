"""The language model in LM Studio on the owner's Mac, reached over Tailscale.

LM Studio speaks the OpenAI chat format. Thinking is switched off in every request: it takes seconds
and tidying needs none. If the Mac does not answer, that is remembered for a short while so the next
dictation does not wait for it again; a successful check when a recording starts clears it at once.
"""

from __future__ import annotations

import logging
import os
import threading
import time

import httpx

log = logging.getLogger(__name__)

KEY_VAR = "LM_STUDIO_API_KEY"  # in .env, if LM Studio asks for one
NO_ANSWER = "The clean-up computer isn't answering"
DOWN_SECONDS = 60.0
_WARM_EVERY = 20.0  # also how often a Mac that is down is looked for
LATE_SECONDS = 15.0
REFUSED_SECONDS = 600.0  # after a refused key; saving a new one restarts the app
NO_KEY = "Mac key missing. Add it in Settings"
BAD_KEY = "Mac key refused. Check it in Settings"
_WARM_TIMEOUT = 30.0  # the first answer after hours of quiet took 10 s


class LmStudio:
    def __init__(self, server: str, model: str, transport: httpx.BaseTransport | None = None) -> None:
        self._model = model
        self._http = httpx.Client(
            base_url=server.rstrip("/").removesuffix("/v1"), transport=transport,
            timeout=httpx.Timeout(30.0, connect=2.0), limits=httpx.Limits(keepalive_expiry=120.0))
        self._down_until = 0.0
        self._refused_until = 0.0
        self._key_problem = BAD_KEY
        self._warmed_at = float("-inf")
        self.answers = 0  # good replies so far
        self._lock = threading.Lock()
        self._warming = False
        self._warm_started, self._warm_answers = 0.0, 0
        self._context, self._context_at = 8192, float("-inf")

    @property
    def down(self) -> bool:
        return time.monotonic() < self._down_until

    def waking(self) -> float | None:
        """Seconds the model has been waking up without an answer, or None if it is not. Normally it answers
        in 0.3 s; loading the model takes it 2 to 10 s. Any answer counts: the waking request itself may be stuck
        on a dead connection."""
        with self._lock:
            if not self._warming or self.answers != self._warm_answers:
                return None
            return time.monotonic() - self._warm_started

    def forget(self) -> None:
        """Ask again at once, whatever went wrong before: the user pressed Test."""
        self._down_until = self._refused_until = 0.0

    def mark_down(self, reason: str, answers: int | None = None) -> None:
        """Not if there was a good reply since `answers` were counted: it came late, but the Mac is up."""
        with self._lock:
            if answers is not None and answers != self.answers:
                return
            was_down, self._down_until = self.down, time.monotonic() + DOWN_SECONDS
        if not was_down:
            log.warning("LM Studio: %s; not asking again for %.0f s", reason, DOWN_SECONDS)

    @property
    def known_context(self) -> int:
        """What context() found the last time, without asking."""
        return self._context

    def context(self) -> int:
        """Tokens the loaded model can take at once, question and answer together."""
        if time.monotonic() - self._context_at > 60.0 and not self.down and time.monotonic() >= self._refused_until:
            key = os.environ.get(KEY_VAR)
            try:
                reply = self._http.get("/api/v0/models", timeout=3.0,
                                       headers={"Authorization": f"Bearer {key}"} if key else {})
                for model in reply.json()["data"]:
                    if model["id"] == self._model and model.get("loaded_context_length"):
                        self._context, self._context_at = int(model["loaded_context_length"]), time.monotonic()
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                log.info("LM Studio did not say how much text the model takes; assuming %d tokens", self._context)
        return self._context

    def chat(self, system: str, messages: list[dict], timeout: float, max_tokens: int,
             optional: bool = False) -> tuple[str | None, str]:
        """(reply, "") or (None, a plain message). `optional`: if this fails, the next requests go on as before."""
        if time.monotonic() < self._refused_until:
            return None, self._key_problem
        if self.down:
            return None, NO_ANSWER
        return self._send(system, messages, timeout, max_tokens, optional)

    def _send(self, system: str, messages: list[dict], timeout: float, max_tokens: int,
              optional: bool = False) -> tuple[str | None, str]:
        key, answers = os.environ.get(KEY_VAR), self.answers
        body = {"model": self._model, "messages": [{"role": "system", "content": system}, *messages],
                "temperature": 0, "max_tokens": max_tokens, "reasoning_effort": "none"}
        try:
            response = self._http.post("/v1/chat/completions", json=body,
                                       headers={"Authorization": f"Bearer {key}"} if key else {},
                                       # The caller stops waiting at `timeout`. An answer that comes a little
                                       # later still shows that the Mac is up, which clears the mark below.
                                       timeout=httpx.Timeout(timeout + LATE_SECONDS, connect=2.0))
        except httpx.HTTPError as exc:
            if not optional:
                self.mark_down(type(exc).__name__, answers)
            return None, NO_ANSWER
        if optional and response.status_code != 200:
            log.info("LM Studio did not answer an optional request (%d)", response.status_code)
            return None, NO_ANSWER
        if response.status_code in (401, 403):
            log.warning("LM Studio refused the key (%d)", response.status_code)
            self._refused_until = time.monotonic() + REFUSED_SECONDS
            self._key_problem = BAD_KEY if key else NO_KEY
            return None, self._key_problem
        if response.status_code >= 500:
            self.mark_down(f"error {response.status_code}", answers)
            return None, NO_ANSWER
        # An error reply may repeat what the user said, so log only kinds, not contents.
        try:
            if response.status_code != 200:
                log.warning("LM Studio error %d", response.status_code)
                too_long = "context" in response.text
                return None, "That was too long for the clean-up model" if too_long else "The clean-up model had a problem"
            choice = response.json()["choices"][0]
            text = (choice["message"].get("content") or "").strip()
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            log.warning("LM Studio sent an unexpected reply: %s", type(exc).__name__)
            return None, "The clean-up model had a problem"
        with self._lock:
            self.answers += 1
            self._down_until = 0.0
        if choice.get("finish_reason") == "length":
            return None, "The clean-up model stopped early"
        return (text, "") if text else (None, "The clean-up model returned no text")

    def warm(self, system: str) -> None:
        """In the background, have the model read the system prompt, so it is loaded, connected and
        prepared when the text comes. Also how a Mac that was down is noticed to be back."""
        with self._lock:
            now = time.monotonic()
            if self._warming or now - self._warmed_at < _WARM_EVERY or now < self._refused_until:
                return
            self._warming, self._warm_started, self._warm_answers = True, now, self.answers

        def run() -> None:
            try:
                self._send(system, [{"role": "user", "content": "<transcript>\nok\n</transcript>"}], _WARM_TIMEOUT, 4)
            finally:
                self._warmed_at = time.monotonic()
                self._warming = False

        threading.Thread(target=run, name="warm", daemon=True).start()


_shared: dict[tuple[str, str], LmStudio] = {}
_shared_lock = threading.Lock()


def shared(server: str, model: str) -> LmStudio:
    """One client per server and model, so dictation, meetings and the window share what is known."""
    with _shared_lock:
        return _shared.setdefault((server, model), LmStudio(server, model))
