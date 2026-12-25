"""Global push-to-talk hotkey (by polling key state, no keyboard hook) and key injection."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes
from typing import Callable

log = logging.getLogger(__name__)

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
# left/right modifier codes, browser/volume/media/launch keys, and the mask key.
_IGNORED = {
    *range(0x00, 0x08), 0x10, 0x11, 0x12, 0x5B, 0x5C, *range(0xA0, 0xB8), VK_MASK, 0xFF,
}
_MODIFIERS = (0x10, 0x11, 0x12, 0x5B, 0x5C)
CANCEL_SECONDS = 1.0  # another key cancels a recording only this early; later it would throw away speech
OWN_KEYS_SECONDS = 0.05  # the hotkey is not looked at while, and just after, we inject keys ourselves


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


_last_sent = float("-inf")  # monotonic time of our latest injected key


def _send(inputs: ctypes.Array) -> bool:
    global _last_sent
    _last_sent = time.monotonic()
    return user32.SendInput(len(inputs), inputs, ctypes.sizeof(_INPUT)) == len(inputs)


def send_keys(*events: tuple[int, bool], gap: float = 0.0) -> bool:
    """Inject key events; each event is (virtual-key code, is_down). Each carries its hardware scan
    code too: remote-desktop clients (Jump Desktop, RDP, ...) forward scan codes and drop keys
    without one. With `gap`, events are sent one at a time that many seconds apart. False if Windows
    refused them, as it does while the screen is locked or an administrator prompt is up."""
    inputs = (_INPUT * len(events))()
    for slot, (vk, is_down) in zip(inputs, events):
        slot.type = 1  # INPUT_KEYBOARD
        scan = user32.MapVirtualKeyW(vk, 0)  # MAPVK_VK_TO_VSC
        slot.ki = _KEYBDINPUT(vk, scan, 0 if is_down else 0x0002, 0, 0)
    if not gap:
        return _send(inputs)
    sent = True
    for one in inputs:
        sent = _send((_INPUT * 1)(one)) and sent  # keep going: a key left down is worse
        time.sleep(gap)
    return sent


def send_character(ch: str) -> bool:
    """Type one character whatever the keyboard layout. Remote desktops drop these: no scan code."""
    units = memoryview(ch.encode("utf-16-le")).cast("H")  # two for an emoji
    events = [(unit, flags) for flags in (0x0004, 0x0004 | 0x0002) for unit in units]  # KEYEVENTF_UNICODE, KEYUP
    inputs = (_INPUT * len(events))()
    for slot, (unit, flags) in zip(inputs, events):
        slot.type = 1  # INPUT_KEYBOARD
        slot.ki = _KEYBDINPUT(0, unit, flags, 0, 0)
    return _send(inputs)


def send_paste(remote: bool = False) -> bool:
    """Ctrl+V with the left Ctrl key (a real key, unlike the generic VK_CONTROL). Remote-desktop
    clients get the keys spaced out so Ctrl is registered on the other side before V."""
    return send_keys((VK_LCONTROL, True), (VK_V, True), (VK_V, False), (VK_LCONTROL, False),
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
        elif ch > "\uffff":  # an emoji is two UTF-16 units, which VkKeyScanExW cannot take
            return None
        else:
            code = user32.VkKeyScanExW(ch, layout)
            if code == -1 or (code >> 8) & 0x6:
                return None
            vk, shift = code & 0xFF, bool((code >> 8) & 1)
        press = [(vk, True), (vk, False)]
        groups.append([(VK_LSHIFT, True), *press, (VK_LSHIFT, False)] if shift else press)
    return groups


def send_copy() -> None:
    send_keys((VK_LCONTROL, True), (VK_C, True), (VK_C, False), (VK_LCONTROL, False))


def modifiers_down() -> bool:
    return any(_down(vk) for vk in _MODIFIERS)


def wait_for_modifiers_released(timeout: float = 3.0) -> bool:
    """Wait until Ctrl/Alt/Shift/Win are physically up, so Ctrl+V arrives clean. False on timeout."""
    deadline = time.monotonic() + timeout
    while modifiers_down():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


# --- push-to-talk ------------------------------------------------------------


class PushToTalk:
    """Calls on_start when the combo goes down and on_stop(ask, cancelled) when it ends.

    `ask` is True if the ask modifier was held at any point during the hold.
    `cancelled` is True if another key was pressed early on, meaning the user was
    typing a different shortcut (Ctrl+Win+D, Ctrl+Win+Left, ...).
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
        # A lone Win or Alt release opens Start or the window's menu.
        self._needs_mask = any(vk in (0x5B, 0x5C, 0xA4, 0xA5) for group in self._combo for vk in group)
        self._may_be_altgr = KEY_NAMES["ctrl"] in self._combo and KEY_NAMES["alt"] in self._combo
        self._on_start, self._on_stop = on_start, on_stop
        self._stop = threading.Event()
        self._active = self._asked = False
        self._blocked = False  # combo still held after a cancel: wait for release
        self._started_at = 0.0

    def start(self) -> None:
        threading.Thread(target=self._run, name="hotkey", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def held(self) -> bool:
        """Whether the hotkey is down, or its release has not been noticed yet. Hold back injected keys
        meanwhile: releasing an injected Ctrl looks the same as the user letting go, and typing hides
        the release (see OWN_KEYS_SECONDS), so the recording would run on until the typing ends."""
        return self._active or self._combo_down()

    def _combo_down(self) -> bool:
        if self._may_be_altgr and _down(0xA5) and not _down(0xA4) and not _down(0xA3):
            return False  # AltGr: Windows reports it as left Ctrl + right Alt
        return all(_group_down(g) for g in self._combo)

    def _other_key_down(self) -> bool:
        return any(_down(vk) for vk in range(0x08, 0xFF) if vk not in _IGNORED and vk not in self._own)

    def _run(self) -> None:
        while not self._stop.wait(0.012):
            try:
                self._poll()
            except Exception:  # a failing callback must not take the hotkey down with it
                log.exception("Hotkey callback failed")
        self._active = False

    def _poll(self) -> None:
        """One look at the keyboard. State is updated before each callback, in case that one raises."""
        now = time.monotonic()
        if now - _last_sent < OWN_KEYS_SECONDS:
            return
        held = self._combo_down()
        if not self._active:
            if not held:
                self._blocked = False
            elif not self._blocked:
                if self._other_key_down():
                    self._blocked = True
                    return
                # Looked at now: after our own keys the next look is 50 ms away, and it may be released by then.
                ask = bool(self._ask) and all(_group_down(g) for g in self._ask)
                self._active, self._asked, self._started_at = True, ask, now
                if self._needs_mask:
                    send_keys((VK_MASK, True), (VK_MASK, False))
                self._on_start()
                if ask and self._on_ask:
                    self._on_ask()
            return
        if not self._asked and self._ask and all(_group_down(g) for g in self._ask):
            self._asked = True
            send_keys((VK_MASK, True), (VK_MASK, False))
            if self._on_ask:
                self._on_ask()
        if now - self._started_at <= CANCEL_SECONDS and self._other_key_down():
            self._active, self._blocked = False, True
            self._on_stop(self._asked, True)
        elif not held:
            self._active = False
            self._on_stop(self._asked, False)
