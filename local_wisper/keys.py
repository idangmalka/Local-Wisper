"""Global push-to-talk hotkey (by polling key state, no keyboard hook) and key injection."""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Callable

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

# Each name maps to the virtual-key codes that count as "that key is down".
KEY_NAMES: dict[str, tuple[int, ...]] = {
    "ctrl": (0xA2, 0xA3),
    "lctrl": (0xA2,),
    "rctrl": (0xA3,),
    "win": (0x5B, 0x5C),
    "alt": (0xA4, 0xA5),
    "lalt": (0xA4,),
    "ralt": (0xA5,),
    "shift": (0xA0, 0xA1),
    "capslock": (0x14,),
    **{f"f{n}": (0x6F + n,) for n in range(1, 25)},
}

VK_CONTROL, VK_C, VK_V = 0x11, 0x43, 0x56
VK_MASK = 0xE8  # unassigned key: tapping it stops a lone Win release opening Start
# Never treated as "another key was pressed": mouse buttons, generic and
# left/right modifier codes, and the mask key.
_IGNORED = {
    *range(0x00, 0x08), 0x10, 0x11, 0x12, 0x5B, 0x5C, *range(0xA0, 0xA6), VK_MASK, 0xFF,
}


def parse_combo(combo: str) -> list[tuple[int, ...]]:
    groups = []
    for name in combo.lower().replace(" ", "").split("+"):
        if not name:
            continue
        if name not in KEY_NAMES:
            raise ValueError(f"Unknown key {name!r} in hotkey {combo!r}. Known: {', '.join(KEY_NAMES)}")
        groups.append(KEY_NAMES[name])
    return groups


def _down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def _group_down(group: tuple[int, ...]) -> bool:
    return any(_down(vk) for vk in group)


# --- key injection -----------------------------------------------------------

_ULONG_PTR = ctypes.c_size_t


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", _ULONG_PTR)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", _ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT


user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
VK_LCONTROL = 0xA2


def send_keys(*events: tuple[int, bool], gap: float = 0.0) -> None:
    """Inject key events; each event is (virtual-key code, is_down). Each carries its hardware scan
    code too: remote-desktop clients (Jump Desktop, RDP, ...) forward scan codes and drop keys
    without one. With `gap`, events are sent one at a time that many seconds apart."""
    inputs = (_INPUT * len(events))()
    for slot, (vk, is_down) in zip(inputs, events):
        slot.type = 1  # INPUT_KEYBOARD
        scan = user32.MapVirtualKeyW(vk, 0)  # MAPVK_VK_TO_VSC
        slot.ki = _KEYBDINPUT(vk, scan, 0 if is_down else 0x0002, 0, 0)
    if not gap:
        user32.SendInput(len(events), inputs, ctypes.sizeof(_INPUT))
        return
    for i in range(len(events)):
        user32.SendInput(1, ctypes.byref(inputs[i]), ctypes.sizeof(_INPUT))
        time.sleep(gap)


def send_paste(remote: bool = False) -> None:
    """Ctrl+V with the left Ctrl key (a real key, unlike the generic VK_CONTROL). Remote-desktop
    clients get the keys spaced out so Ctrl is registered on the other side before V."""
    send_keys((VK_LCONTROL, True), (VK_V, True), (VK_V, False), (VK_LCONTROL, False),
              gap=0.03 if remote else 0.0)


user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, ctypes.c_void_p]
user32.VkKeyScanExW.restype = ctypes.c_short
user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
VK_LSHIFT, VK_RETURN = 0xA0, 0x0D


def keystrokes_for(text: str, hwnd: int) -> list[list[tuple[int, bool]]] | None:
    """Key presses that type `text` on the keyboard layout of window `hwnd`, one group per
    character, or None if a character is not on that layout (or needs Ctrl/AltGr). Newlines become
    Shift+Enter so chat apps add a line instead of sending the message."""
    layout = user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(hwnd, None))
    groups = []
    for ch in text.replace("\r\n", "\n").replace("\t", " "):
        if ch == "\n":
            vk, shift = VK_RETURN, True
        else:
            code = user32.VkKeyScanExW(ch, layout)
            if code == -1 or (code >> 8) & 0x6:
                return None
            vk, shift = code & 0xFF, bool((code >> 8) & 1)
        press = [(vk, True), (vk, False)]
        groups.append([(VK_LSHIFT, True), *press, (VK_LSHIFT, False)] if shift else press)
    return groups


def type_keys(groups: list[list[tuple[int, bool]]], per_char: float = 0.004) -> None:
    """Type character by character, pausing between them so a remote-desktop link keeps up."""
    for group in groups:
        send_keys(*group)
        time.sleep(per_char)


def send_copy() -> None:
    send_keys((VK_LCONTROL, True), (VK_C, True), (VK_C, False), (VK_LCONTROL, False))


def wait_for_modifiers_released(timeout: float = 3.0) -> bool:
    """Wait until Ctrl/Alt/Shift/Win are physically up, so Ctrl+V arrives clean. False on timeout."""
    modifiers = (0x10, 0x11, 0x12, 0x5B, 0x5C)
    deadline = time.monotonic() + timeout
    while any(_down(vk) for vk in modifiers):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


# --- push-to-talk ------------------------------------------------------------


class PushToTalk:
    """Calls on_start when the combo goes down and on_stop(ask, cancelled) when it ends.

    `ask` is True if the ask modifier was held at any point during the hold.
    `cancelled` is True if another key was pressed, meaning the user was typing
    a different shortcut (Ctrl+Win+D, Ctrl+Win+Left, ...).
    """

    def __init__(self, combo: str, ask_modifier: str,
                 on_start: Callable[[], None], on_stop: Callable[[bool, bool], None],
                 on_ask: Callable[[], None] | None = None) -> None:
        self._on_ask = on_ask
        self._combo = parse_combo(combo)
        self._ask = parse_combo(ask_modifier)
        if not self._combo:
            raise ValueError("The dictate hotkey is empty.")
        self._own = {vk for group in self._combo + self._ask for vk in group}
        self._uses_win = any(vk in (0x5B, 0x5C) for vk in self._own)
        self._on_start, self._on_stop = on_start, on_stop
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="hotkey", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _other_key_down(self) -> bool:
        return any(_down(vk) for vk in range(0x08, 0xFF) if vk not in _IGNORED and vk not in self._own)

    def _run(self) -> None:
        active = ask = False
        blocked = False  # combo still held after a cancel: wait for release
        while not self._stop.wait(0.012):
            held = all(_group_down(g) for g in self._combo)
            if not active:
                if not held:
                    blocked = False
                elif not blocked:
                    if self._other_key_down():
                        blocked = True
                        continue
                    active, ask = True, False
                    if self._uses_win:
                        send_keys((VK_MASK, True), (VK_MASK, False))
                    self._on_start()
                continue
            if not ask and self._ask and all(_group_down(g) for g in self._ask):
                ask = True
                if self._on_ask:
                    self._on_ask()
            if self._other_key_down():
                active, blocked = False, True
                self._on_stop(ask, True)
            elif not held:
                active = False
                self._on_stop(ask, False)
