"""Small wrapper around NVIDIA's hosted models (build.nvidia.com), an OpenAI-compatible API.

The key comes from NVIDIA_API_KEY (config.load_env reads it from .env). The free tier is
rate-limited, so 429s, 5xx errors, timeouts and dropped connections are retried with
exponential backoff. Token usage is logged for every call.
"""

from __future__ import annotations

import logging
import os
import random
import time
from collections.abc import Iterator

import httpx2
import openai

log = logging.getLogger(__name__)

BASE_URL = "https://integrate.api.nvidia.com/v1"
KEY_VAR = "NVIDIA_API_KEY"
# Fast enough for dictation (2-3 s in tests). Larger models such as moonshotai/kimi-k3.1-pro
# took 12-17 s; the app's model comes from config.toml (nvidia_model), this is for direct use.
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
TIMEOUT = 60.0
MAX_TRIES = 5

_client: openai.OpenAI | None = None


class NvidiaError(Exception):
    """A call that failed for good (after any retries). The message is fit to show the user."""


def _get_client() -> openai.OpenAI:
    global _client
    if _client is None:
        key = os.environ.get(KEY_VAR)
        if not key:
            raise NvidiaError(f"No NVIDIA API key found (set {KEY_VAR} in .env)")
        # Bind to IPv4: on networks where IPv6 is advertised but does not route, each new
        # connection otherwise stalls for 21 s. Retries are ours (below), not the SDK's.
        _client = openai.OpenAI(
            base_url=BASE_URL, api_key=key, max_retries=0,
            http_client=openai.DefaultHttpxClient(transport=httpx2.HTTPTransport(local_address="0.0.0.0")),
        )
    return _client


def chat(messages: list[dict], model: str | None = None, max_tokens: int = 1024,
         temperature: float = 0.6, stream: bool = False, *, timeout: float = TIMEOUT,
         max_tries: int = MAX_TRIES, response_format: dict | None = None) -> str | Iterator[str]:
    """Send a chat and return the reply text, or with stream=True an iterator of text pieces.

    Raises NvidiaError. When streaming, only failures before the first piece are retried, and
    `timeout` is how long to wait for each piece rather than for the whole reply.
    """
    model = model or DEFAULT_MODEL
    args: dict = dict(model=model, messages=messages, max_tokens=max_tokens,
                      temperature=temperature, timeout=timeout)
    if response_format:
        args["response_format"] = response_format
    if stream:
        args.update(stream=True, stream_options={"include_usage": True})
    response = _create(args, max_tries)
    if stream:
        return _pieces(response, model)
    _log_usage(model, response.usage)
    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise NvidiaError(f"NVIDIA {model} stopped early (max_tokens)")
    return (choice.message.content or "").strip()


def _create(args: dict, max_tries: int):
    model = args["model"]
    reconnected = False
    for attempt in range(1, max_tries + 1):
        try:
            return _get_client().chat.completions.create(**args)
        except openai.APIConnectionError as exc:
            # The first connection is often reset at once on this network; that costs a fraction
            # of a second, so reconnect right away once even when only one try is allowed.
            if not reconnected and not isinstance(exc, openai.APITimeoutError):
                reconnected = True
                try:
                    return _get_client().chat.completions.create(**args)
                except openai.APIError as again:
                    exc = again
            retryable = isinstance(exc, (openai.RateLimitError, openai.InternalServerError, openai.APIConnectionError))
            if not retryable or attempt == max_tries:
                raise NvidiaError(_describe(exc, model)) from exc
            delay = min(2 ** (attempt - 1), 16) + random.uniform(0, 0.5)
            log.info("%s; retry %d of %d in %.1fs", _describe(exc, model), attempt, max_tries - 1, delay)
            time.sleep(delay)
        except (openai.RateLimitError, openai.InternalServerError, openai.APITimeoutError,
                openai.APIConnectionError) as exc:
            problem = _describe(exc, model)
            if attempt == max_tries:
                raise NvidiaError(problem) from exc
            delay = min(2 ** (attempt - 1), 16) + random.uniform(0, 0.5)
            log.info("%s; retry %d of %d in %.1fs", problem, attempt, max_tries - 1, delay)
            time.sleep(delay)
        except openai.APIError as exc:
            raise NvidiaError(_describe(exc, model)) from exc
    raise NvidiaError("NVIDIA call was not attempted")  # max_tries < 1


def _pieces(response, model: str) -> Iterator[str]:
    finish = None
    try:
        for chunk in response:
            if chunk.usage:
                _log_usage(model, chunk.usage)
            if chunk.choices:
                finish = chunk.choices[0].finish_reason or finish
                piece = chunk.choices[0].delta.content
                if piece:
                    yield piece
    except openai.APIError as exc:
        raise NvidiaError(_describe(exc, model)) from exc
    if finish == "length":
        raise NvidiaError(f"NVIDIA {model} stopped early (max_tokens)")


def _describe(exc: Exception, model: str) -> str:
    if isinstance(exc, openai.APITimeoutError):
        return f"NVIDIA {model} timed out"
    if isinstance(exc, openai.APIConnectionError):
        return "Could not reach the NVIDIA API"
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return "NVIDIA rejected the API key"
    if isinstance(exc, openai.RateLimitError):
        return f"NVIDIA rate limit reached ({model})"
    if isinstance(exc, openai.NotFoundError):
        return (f"NVIDIA has no model {model!r}: copy the exact ID from the model page's "
                "\"View Code\" button on build.nvidia.com instead of guessing")
    if isinstance(exc, openai.APIStatusError):
        if exc.status_code == 410:
            return (f"NVIDIA retired the model {model!r}: pick a current one on build.nvidia.com "
                    "and copy its ID from the \"View Code\" button")
        return f"NVIDIA API error {exc.status_code} ({model}): {str(exc.message)[:200]}"
    return f"NVIDIA call failed ({model}): {exc}"


def _log_usage(model: str, usage) -> None:
    if usage:
        log.info("NVIDIA %s: %s prompt + %s completion tokens", model,
                 usage.prompt_tokens, usage.completion_tokens)
