"""Editing settings from the window: config.toml, the keys in .env, Lemonade's speech backend,
and restarting the app so new settings take effect.

config.toml is updated in place with tomlkit, so the user's comments and layout survive.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Callable

import tomlkit

from . import config
from .keys import KEY_NAMES
from .lmstudio import KEY_VAR

log = logging.getLogger(__name__)

# (field id, toml section, toml key, type, default). Defaults match config.py's Config.
FIELDS: list[tuple[str, str, str, type, object]] = [
    ("dictate", "hotkey", "dictate", str, "ctrl+win"),
    ("ask_modifier", "hotkey", "ask_modifier", str, "alt"),
    ("language", "speech", "language", str, "auto"),
    ("hebrew_model", "speech", "hebrew_model", str, "Whisper-Large-v3-Turbo-ivrit"),
    ("microphone", "app", "microphone", str, ""),
    ("sounds", "app", "sounds", bool, True),
    ("keep_mic_open", "app", "keep_mic_open", bool, False),
    ("restore_clipboard", "app", "restore_clipboard", bool, True),
    ("overlay", "app", "overlay", str, "always"),
    ("live_preview", "app", "live_preview", bool, True),
    ("claude_enabled", "claude", "enabled", bool, True),
    ("claude_model", "claude", "model", str, "claude-haiku-5-5"),
    ("claude_backup", "claude", "backup", bool, False),
    ("mac_server", "mac", "server", str, config.Config.mac_server),
    ("mac_model", "mac", "model", str, config.Config.mac_model),
    ("use_selection", "claude", "use_selection", bool, True),
    ("app_aware", "claude", "app_aware", bool, True),
    ("ask_uses_clipboard", "claude", "ask_uses_clipboard", bool, False),
    ("meeting_folder", "meeting", "folder", str, ""),
    ("mute_mic_while_others_speak", "meeting", "mute_mic_while_others_speak", bool, True),
    ("auto_detect", "meeting", "auto_detect", bool, True),
    ("meeting_speakers", "meeting", "speakers", bool, True),
    ("meeting_language", "meeting", "language", str, ""),
    ("meeting_engine", "meeting", "engine", str, "gpu"),
]
OVERLAY_MODES = ("always", "active", "off")
MEETING_ENGINES = ("gpu", "npu")
_LANGUAGE = re.compile(r"^(auto|[a-z]{2,3})$")
_MODEL = re.compile(r"^[a-z0-9][a-z0-9._-]{1,79}$")


def config_path() -> Path:
    return config.PROJECT_DIR / "config.toml"


def env_path() -> Path:
    return config.PROJECT_DIR / ".env"


# --- config.toml ---------------------------------------------------------------


def read_values(path: Path | None = None) -> dict:
    """Current settings from config.toml, with defaults for missing keys."""
    path = path or config_path()
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    values = {}
    for field, section, key, kind, default in FIELDS:
        value = raw.get(section, {}).get(key, default)
        values[field] = value if isinstance(value, kind) else default
    return values


def _combo(value: str) -> list[str]:
    return [part for part in value.lower().replace(" ", "").split("+") if part]


def validate(data: object) -> tuple[dict, dict]:
    """Return (clean values, {field: error message}). Missing fields are errors."""
    if not isinstance(data, dict):
        return {}, {"_": "Expected a JSON object of settings."}
    values, errors = {}, {}
    for field, _section, _key, kind, _default in FIELDS:
        if field not in data:
            errors[field] = "Missing."
            continue
        value = data[field]
        if kind is bool:
            if not isinstance(value, bool):
                errors[field] = "Must be on or off."
                continue
        elif not isinstance(value, str):
            errors[field] = "Must be text."
            continue
        else:
            value = value.strip()
        values[field] = value

    known = ", ".join(k for k in KEY_NAMES if not re.fullmatch(r"f\d+", k)) + ", f1 to f24"
    for field in ("dictate", "ask_modifier"):
        if field not in values:
            continue
        parts = _combo(values[field])
        unknown = [p for p in parts if p not in KEY_NAMES]
        if unknown:
            errors[field] = f"Unknown key {unknown[0]!r}. Use: {known}."
        elif len(parts) != len(set(parts)):
            errors[field] = "A key is listed twice."
        elif field == "dictate" and not parts:
            errors[field] = "Choose at least one key."
        else:
            values[field] = "+".join(parts)
    if "dictate" not in errors and "ask_modifier" not in errors and values.get("ask_modifier"):
        dictate_vks = {vk for p in _combo(values.get("dictate", "")) for vk in KEY_NAMES[p]}
        if any(set(KEY_NAMES[p]) & dictate_vks for p in _combo(values["ask_modifier"])):
            errors["ask_modifier"] = "Must use keys that are not part of the dictate hotkey."
    if "language" in values:
        values["language"] = values["language"].lower()
        if not _LANGUAGE.match(values["language"]):
            errors["language"] = 'Use "auto" or a language code such as "en" or "he".'
    if "meeting_language" in values:
        values["meeting_language"] = values["meeting_language"].lower()
        if values["meeting_language"] and not _LANGUAGE.match(values["meeting_language"]):
            errors["meeting_language"] = 'Leave empty, or use "auto" or a code such as "en".'
    if "meeting_engine" in values and values["meeting_engine"] not in MEETING_ENGINES:
        errors["meeting_engine"] = f"Choose one of: {', '.join(MEETING_ENGINES)}."
    if values.get("hebrew_model") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,99}", values["hebrew_model"]):
        errors["hebrew_model"] = "Use a Lemonade model name, or leave empty to turn it off."
    if "overlay" in values and values["overlay"] not in OVERLAY_MODES:
        errors["overlay"] = f"Choose one of: {', '.join(OVERLAY_MODES)}."
    if "claude_model" in values and not _MODEL.match(values["claude_model"]):
        errors["claude_model"] = "Use a model id such as claude-haiku-5-5."
    if values.get("mac_server") and not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?(/v1)?/?", values["mac_server"]):
        errors["mac_server"] = "Use an address such as https://my-mac.example.ts.net, or leave empty."
    if values.get("mac_server") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@/-]{0,150}", values.get("mac_model", "")):
        errors["mac_model"] = "Use the model name LM Studio shows, such as qwen/qwen3.5-35b-a3b."
    if len(values.get("microphone", "")) > 100:
        errors["microphone"] = "Use part of the microphone's name."
    if "meeting_folder" in values:
        folder = values["meeting_folder"]
        if len(folder) > 260 or any(c in folder for c in '\0\r\n<>"|?*'):
            errors["meeting_folder"] = "Not a valid folder path."
        elif folder and not Path(folder).expanduser().is_absolute():
            errors["meeting_folder"] = r"Use a full path such as D:\Notes, or leave empty."
    return values, errors


def write_values(values: dict, path: Path | None = None) -> bool:
    """Write validated values into config.toml, keeping comments. True if anything changed."""
    path = path or config_path()
    text = path.read_bytes().decode("utf-8") if path.exists() else ""
    doc = tomlkit.parse(text)
    changed = False
    for field, section, key, _kind, default in FIELDS:
        value = values[field]
        table = doc.get(section)
        current = table.get(key) if table is not None else None
        if current is not None:
            plain = current.unwrap() if hasattr(current, "unwrap") else current
            if type(plain) is type(value) and plain == value:
                continue
            table[key] = value
        elif value == default:
            continue  # absent and at its default: leave the file alone
        else:
            if table is None:
                table = tomlkit.table()
                doc[section] = table
            table[key] = value
        changed = True
    if changed:
        _atomic_write(path, tomlkit.dumps(doc).encode("utf-8"))
    return changed


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# --- keys in .env -------------------------------------------------------------

KEYS = {  # which key -> (variable in .env, pattern, what is wrong when it does not match)
    "claude": ("ANTHROPIC_API_KEY", re.compile(r"sk-ant-[A-Za-z0-9_-]{10,300}"),
               "That does not look like an Anthropic API key (it starts with sk-ant-)."),
    "mac": (KEY_VAR, re.compile(r"[A-Za-z0-9._:~+/=-]{8,300}"), "That does not look like an LM Studio key."),
}


def _env_file_has_key(path: Path, var: str) -> bool:
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.strip() == var and value.strip().strip("\"'"):
            return True
    return False


def api_key_status(which: str = "claude", path: Path | None = None) -> dict:
    """Whether a key is configured and where it comes from. Never includes the key."""
    path, var = path or env_path(), KEYS[which][0]
    in_file = _env_file_has_key(path, var)
    in_env = bool(os.environ.get(var))
    from_system = in_env and var not in config.ENV_FILE_KEYS
    return {"configured": in_env or in_file,
            "source": "environment" if from_system else ".env" if in_file or in_env else ""}


def validate_api_key(key: object, which: str = "claude") -> str | None:
    if not isinstance(key, str) or not key.strip():
        return "Paste a key."
    _var, pattern, problem = KEYS[which]
    if not pattern.fullmatch(key.strip()):
        return problem
    return None


def write_api_key(key: str, which: str = "claude", path: Path | None = None) -> None:
    """Set a key in .env, keeping every other line."""
    path, var = path or env_path(), KEYS[which][0]
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        name, sep, _ = line.strip().partition("=")
        if sep and name.strip() == var:
            if not done:
                out.append(f"{var}={key.strip()}")
                done = True
            continue  # drop duplicates
        out.append(line)
    if not done:
        out.append(f"{var}={key.strip()}")
    _atomic_write(path, ("\n".join(out) + "\n").encode("utf-8"))


# --- Lemonade speech backend -------------------------------------------------------

BACKENDS = ("vulkan", "npu")
_LEMONADE = Path(os.environ.get("LOCALAPPDATA", "")) / "lemonade_server" / "bin" / "lemonade.exe"
_BACKEND_LINE = re.compile(r"^\s*whispercpp\.backend\s+(\S+)\s*$", re.M)
Runner = Callable[..., subprocess.CompletedProcess]


class EngineError(Exception):
    pass


def _lemonade() -> str:
    if _LEMONADE.is_file():
        return str(_LEMONADE)
    found = shutil.which("lemonade")
    if not found:
        raise EngineError("The lemonade command was not found.")
    return found


def _run(args: list[str], run: Runner) -> str:
    try:
        result = run(args, capture_output=True, text=True, timeout=30,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        raise EngineError(f"Could not run lemonade: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise EngineError(f"lemonade failed: {detail[-1] if detail else f'exit code {result.returncode}'}")
    return result.stdout or ""


def parse_backend(output: str) -> str | None:
    match = _BACKEND_LINE.search(output)
    return match.group(1) if match else None


def get_backend(run: Runner = subprocess.run) -> str | None:
    """Lemonade's whispercpp.backend: "vulkan", "npu", "auto", ... or None if not listed."""
    return parse_backend(_run([_lemonade(), "config"], run))


def set_backend(backend: str, run: Runner = subprocess.run) -> None:
    """Switch Whisper between GPU (vulkan) and NPU, and unload it so the next request reloads."""
    if backend not in BACKENDS:
        raise EngineError(f"Unknown backend {backend!r}.")
    exe = _lemonade()
    _run([exe, "config", "set", f"whispercpp.backend={backend}"], run)
    _run([exe, "unload"], run)


# --- restarting --------------------------------------------------------------------

RESTART_FLAG = "--restarted"


def restart_command() -> list[str]:
    """Start a fresh copy of the app without a console window, from the same environment."""
    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    return [str(windowless if windowless.is_file() else exe), "-m", "local_wisper", RESTART_FLAG]


def restart_env() -> dict:
    """The current environment minus what came from .env, so a changed .env is read again."""
    env = dict(os.environ)
    for key in config.ENV_FILE_KEYS:
        env.pop(key, None)
    return env


def spawn_replacement(popen: Callable[..., object] = subprocess.Popen) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    popen(restart_command(), cwd=str(config.PROJECT_DIR), env=restart_env(), close_fds=True,
          creationflags=flags)
