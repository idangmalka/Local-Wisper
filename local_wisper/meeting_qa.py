"""Questions about meetings, answered from the notes and transcripts only:
about one meeting (live or saved), or across every saved meeting at once."""

from __future__ import annotations

import logging
import re
from datetime import datetime

from .brain import Brain
from .config import Config
from .meeting import failed_pieces, list_meetings, load_meeting, meeting_context

log = logging.getLogger(__name__)

MAX_QUESTION = 2000
MAX_THREAD = 8  # earlier questions and answers sent along with a follow-up
_SOURCES = re.compile(r"^\s*\**SOURCES:?\**\s*(.*?)\s*$", re.IGNORECASE | re.MULTILINE)


def _stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%a %Y-%m-%d %H:%M")


def _thread(raw: object) -> list[tuple[str, str]]:
    """Earlier turns from the window, keeping only complete, well-formed ones."""
    turns = []
    for item in raw if isinstance(raw, list) else []:
        if (isinstance(item, dict) and isinstance(item.get("q"), str) and isinstance(item.get("a"), str)
                and item["q"].strip() and item["a"].strip()):
            turns.append((item["q"][:MAX_QUESTION], item["a"][:20_000]))
    return turns[-MAX_THREAD:]


def ask_one(cfg: Config, meeting: dict, question: str, thread: object = None) -> dict:
    """Answer about one meeting (a load_meeting() or MeetingRecorder.snapshot() dict)."""
    if not cfg.claude_enabled:
        return {"error": "The language model is turned off in Settings"}
    header = f"Title: {meeting['title']}\nStarted: {_stamp(meeting['when'])}\n"
    brain = Brain(cfg)  # one per request: the window may ask several questions at once
    question, turns = question.strip()[:MAX_QUESTION], _thread(thread)
    room = brain.room() - len(header) - len(question)
    while turns and sum(len(q) + len(a) for q, a in turns) > room // 4:
        turns.pop(0)  # the meeting matters more than the oldest questions
    room -= sum(len(q) + len(a) for q, a in turns)
    answer = brain.ask_meeting(header + meeting_context(meeting, room), question, turns)
    return {"answer": answer} if answer else {"error": brain.last_error or "No answer"}


def ask_all(cfg: Config, question: str) -> dict:
    """Answer across saved meetings, newest first, as many as the model can take at once."""
    if not cfg.claude_enabled:
        return {"error": "The language model is turned off in Settings"}
    failed = failed_pieces(cfg)
    summaries = list_meetings(cfg, failed)
    brain = Brain(cfg)
    room = brain.room() - min(len(question), MAX_QUESTION) - 500
    blocks, included, total = [], [], 0
    stopped_at = len(summaries)
    for i, summary in enumerate(summaries):
        meeting = load_meeting(cfg, summary["id"], failed)
        if meeting is None:
            continue
        number = len(included) + 1
        title = meeting["title"].replace('"', "'")
        opening = f'<meeting number="{number}" title="{title}" started="{_stamp(meeting["when"])}">\n'
        # The newest meeting always goes in, shortened if it alone is too long.
        body = meeting_context(meeting, None if included else room - len(opening) - 20)
        block = f"{opening}{body}\n</meeting>"
        if included and total + len(block) > room:
            stopped_at = i
            break
        blocks.append(block)
        included.append(meeting)
        total += len(block) + 2
    if not included:
        return {"answer": "There are no saved meetings to search yet.", "sources": [], "searched": 0, "omitted": 0}

    omitted = summaries[stopped_at:]
    note = ""
    if omitted:
        note = (f"Only the {len(included)} most recent meetings fit in this request. {len(omitted)} older "
                f"meetings, from {_stamp(omitted[0]['when'])} and earlier, were left out, so do not claim "
                "something was never discussed: it may be in those older meetings.")
    answer = brain.ask_meetings("\n\n".join(blocks), question.strip()[:MAX_QUESTION], note)
    if not answer:
        return {"error": brain.last_error or "No answer"}

    numbers: list[int] = []
    if matches := list(_SOURCES.finditer(answer)):
        last = matches[-1]
        numbers = [int(n) for n in re.findall(r"\d+", last[1])]
        answer = (answer[:last.start()] + answer[last.end():]).strip()
    sources = []
    for n in dict.fromkeys(numbers):
        if 1 <= n <= len(included):
            m = included[n - 1]
            sources.append({"id": m["id"], "title": m["title"], "when": m["when"]})
    if omitted:
        older = "1 older meeting was" if len(omitted) == 1 else f"{len(omitted)} older meetings were"
        answer += (f"\n\nSearched the {len(included)} most recent meetings; {older} left out to keep the "
                   f"request a manageable size (from {_stamp(omitted[0]['when'])} and earlier).")
    log.info("Asked across %d meetings (%d chars, %d left out)", len(included), total, len(omitted))
    return {"answer": answer, "sources": sources, "searched": len(included), "omitted": len(omitted)}
