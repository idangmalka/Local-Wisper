"""Personal dictionary: words Whisper and Claude should spell correctly, and spoken snippets.

Stored in %LOCALAPPDATA%\\LocalWisper\\dictionary.json:
    {"words": ["Anthropic", "Lemonade"],
     "snippets": [{"trigger": "my email", "text": "dana@example.com"}]}
"""

from __future__ import annotations

import json
import logging
import os
import threading

from .config import DATA_DIR

log = logging.getLogger(__name__)

DICTIONARY_FILE = DATA_DIR / "dictionary.json"
MAX_WORDS = 500
MAX_SNIPPETS = 200
_lock = threading.Lock()


def _clean(data: object) -> dict:
    """Normalise untrusted input to the stored shape, dropping anything malformed."""
    data = data if isinstance(data, dict) else {}
    words, seen = [], set()
    for word in data.get("words", []) if isinstance(data.get("words"), list) else []:
        if isinstance(word, str) and (word := " ".join(word.split())[:80]) and word.lower() not in seen:
            seen.add(word.lower())
            words.append(word)
    snippets, triggers = [], set()
    for item in data.get("snippets", []) if isinstance(data.get("snippets"), list) else []:
        if not isinstance(item, dict):
            continue
        trigger = " ".join(str(item.get("trigger", "")).split())[:80]
        text = str(item.get("text", ""))[:4000]
        if trigger and text.strip() and trigger.lower() not in triggers:
            triggers.add(trigger.lower())
            snippets.append({"trigger": trigger, "text": text})
    return {"words": words[:MAX_WORDS], "snippets": snippets[:MAX_SNIPPETS]}


def load() -> dict:
    with _lock:
        try:
            return _clean(json.loads(DICTIONARY_FILE.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return {"words": [], "snippets": []}
        except (OSError, ValueError):
            log.exception("Could not read %s; using an empty dictionary", DICTIONARY_FILE)
            return {"words": [], "snippets": []}


def save(data: object) -> dict:
    """Validate and store; returns what was actually saved."""
    cleaned = _clean(data)
    with _lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DICTIONARY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DICTIONARY_FILE)
    return cleaned
