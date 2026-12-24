"""Entry point.

  local-wisper                 run the tray app
  local-wisper check           verify Lemonade, the speech model, the microphone and the clean-up model
  local-wisper file X.wav      run a 16 kHz WAV through the pipeline and print the result
  local-wisper file X.wav --ask    same, but treat the speech as a request
  local-wisper file X.wav --selection TEXT    treat the speech as an instruction to edit TEXT
  local-wisper file X.wav --app NAME          pretend app NAME is in focus ("Slack", "Microsoft Outlook")
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import LOG_FILE, load_config


def _setup_logging() -> None:
    handlers: list[logging.Handler] = [RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=1,
                                                           encoding="utf-8")]
    if sys.stderr is not None:  # None under pythonw
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    for noisy in ("httpx", "httpx2", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _check(cfg) -> int:
    import sounddevice as sd

    from .brain import Brain
    from .stt import SpeechError, Transcriber

    ok = True
    stt = Transcriber(cfg)
    try:
        stt.ensure_server()
        started = time.monotonic()
        stt.warm_up()
        print(f"[ok]   Lemonade + {cfg.stt_model} ({time.monotonic() - started:.1f}s to load and run)")
    except SpeechError as exc:
        ok = False
        print(f"[FAIL] Speech: {exc}")
    try:
        device = sd.query_devices(kind="input")
        print(f"[ok]   Microphone: {device['name']}")
    except Exception as exc:
        ok = False
        print(f"[FAIL] Microphone: {exc}")
    if not cfg.claude_enabled:
        print("[skip] The language model is off in config.toml; raw transcripts will be pasted")
    else:
        brain = Brain(cfg)
        reply = brain.ask("Reply with the single word: ready")
        if reply:
            print(f"[ok]   {brain.last_provider} replied: {reply}")
        else:
            ok = False
            print(f"[FAIL] Language model: {brain.last_error}")
    return 0 if ok else 1


def _file(cfg, path: Path, ask: bool, app: str, selection: str) -> int:
    import wave

    import numpy as np

    from . import dictionary
    from .audio import SAMPLE_RATE
    from .brain import Brain
    from .stt import Transcriber

    stt = Transcriber(cfg)
    stt.ensure_server()
    started = time.monotonic()
    with wave.open(str(path)) as clip:
        if (clip.getframerate(), clip.getnchannels(), clip.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise SystemExit("The file must be a 16 kHz, 16-bit, mono WAV")
        samples = np.frombuffer(clip.readframes(clip.getnframes()), dtype=np.int16)
    transcript = stt.transcribe_final(samples)
    heard = time.monotonic()
    print(f"heard   ({heard - started:.2f}s): {transcript}")
    brain = Brain(cfg)
    if ask or selection:
        result = brain.ask(transcript, selection=selection, app=app)
    else:
        entries = dictionary.load()
        result = brain.clean(transcript, app, entries["words"], entries["snippets"])
    if brain.last_error:
        print(f"clean-up FAILED: {brain.last_error}")
    print(f"result  ({time.monotonic() - heard:.2f}s): {result}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="local-wisper", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("check")
    file_cmd = sub.add_parser("file")
    file_cmd.add_argument("path", type=Path)
    file_cmd.add_argument("--ask", action="store_true")
    file_cmd.add_argument("--app", default="", help='pretend this app is in focus, e.g. "Slack"')
    file_cmd.add_argument("--selection", default="", help="pretend this text is selected (implies --ask)")
    # Set by the settings page's restart: wait for the previous instance to exit.
    parser.add_argument("--restarted", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    cfg = load_config()
    _setup_logging()
    if args.command == "check":
        return _check(cfg)
    if args.command == "file":
        return _file(cfg, args.path, args.ask, args.app, args.selection)

    from .app import App, already_running

    if already_running(wait=20.0 if args.restarted else 0.0):
        logging.getLogger(__name__).info("Already running; exiting")
        return 0
    App(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
