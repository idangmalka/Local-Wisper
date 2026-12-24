"""Settings: config.toml and .env from the project folder, data under %LOCALAPPDATA%."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LocalWisper"
LOG_FILE = DATA_DIR / "local-wisper.log"
HISTORY_FILE = DATA_DIR / "history.jsonl"
ENV_FILE_KEYS: set[str] = set()  # variables load_env() took from .env (dropped again on restart)


@dataclass(frozen=True)
class Config:
    dictate_hotkey: str = "ctrl+win"
    ask_modifier: str = "alt"
    server: str = "http://localhost:13305/v1"
    stt_model: str = "Whisper-Large-v3-Turbo"
    language: str = "auto"
    vocabulary: str = ""
    claude_enabled: bool = True
    claude_model: str = "claude-haiku-5-5"
    claude_backup: bool = False
    mac_server: str = "https://idans-mac-studio.tail801509.ts.net"
    mac_model: str = "qwen/qwen3.5-35b-a3b"
    ask_uses_clipboard: bool = False
    use_selection: bool = True
    app_aware: bool = True
    sounds: bool = True
    microphone: str = ""  # part of a microphone's name; empty = the Windows default
    keep_mic_open: bool = False
    restore_clipboard: bool = True
    overlay: str = "always"
    live_preview: bool = True
    meeting_folder: str = ""
    meeting_mute_echo: bool = True
    meeting_auto_detect: bool = True
    hebrew_model: str = "Whisper-Large-v3-Turbo-ivrit"
    meeting_engine: str = "gpu"  # "gpu" or "npu"
    npu_model: str = "Whisper-Large-v3-Turbo-NPU"
    meeting_language: str = ""  # empty = same as [speech] language
    meeting_speakers: bool = True


def load_env() -> None:
    """Read KEY=value lines from .env without overriding the real environment."""
    env_file = PROJECT_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip("\"'")
        key = key.strip()
        if value and key not in os.environ:
            os.environ[key] = value
            ENV_FILE_KEYS.add(key)


def load_config() -> Config:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    load_env()
    path = PROJECT_DIR / "config.toml"
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    hotkey, speech = raw.get("hotkey", {}), raw.get("speech", {})
    claude, app, mac = raw.get("claude", {}), raw.get("app", {}), raw.get("mac", {})
    d = Config()
    return Config(
        dictate_hotkey=hotkey.get("dictate", d.dictate_hotkey),
        ask_modifier=hotkey.get("ask_modifier", d.ask_modifier),
        server=speech.get("server", d.server).rstrip("/"),
        stt_model=speech.get("model", d.stt_model),
        language=speech.get("language", d.language),
        vocabulary=speech.get("vocabulary", d.vocabulary),
        claude_enabled=claude.get("enabled", d.claude_enabled),
        claude_model=claude.get("model", d.claude_model),
        claude_backup=claude.get("backup", d.claude_backup),
        mac_server=mac.get("server", d.mac_server).strip(),
        mac_model=mac.get("model", d.mac_model).strip(),
        ask_uses_clipboard=claude.get("ask_uses_clipboard", d.ask_uses_clipboard),
        use_selection=claude.get("use_selection", d.use_selection),
        app_aware=claude.get("app_aware", d.app_aware),
        sounds=app.get("sounds", d.sounds),
        microphone=app.get("microphone", d.microphone),
        keep_mic_open=app.get("keep_mic_open", d.keep_mic_open),
        restore_clipboard=app.get("restore_clipboard", d.restore_clipboard),
        overlay=app.get("overlay", d.overlay),
        live_preview=app.get("live_preview", d.live_preview),
        meeting_folder=raw.get("meeting", {}).get("folder", d.meeting_folder),
        meeting_mute_echo=raw.get("meeting", {}).get("mute_mic_while_others_speak", d.meeting_mute_echo),
        meeting_auto_detect=raw.get("meeting", {}).get("auto_detect", d.meeting_auto_detect),
        hebrew_model=speech.get("hebrew_model", d.hebrew_model),
        meeting_engine=raw.get("meeting", {}).get("engine", d.meeting_engine),
        npu_model=raw.get("meeting", {}).get("npu_model", d.npu_model),
        meeting_language=raw.get("meeting", {}).get("language", d.meeting_language),
        meeting_speakers=raw.get("meeting", {}).get("speakers", d.meeting_speakers),
    )
