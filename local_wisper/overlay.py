"""Floating pill at the edge of the screen: voice bars, live transcript, status.

Frames are drawn with Pillow (see pill_draw) and pushed to a per-pixel-alpha layered window that
is only as large as what it shows. The window never takes focus and is click-through around the
pill, so it cannot disturb the app being typed into. The window and all drawing live on the main
thread; other threads call the public methods, which only enqueue and wake that thread.

Positions are pixels on an imaginary "stage" of fixed size that the pill is anchored to. The real
window is the part of the stage that has something on it.
"""

from __future__ import annotations

import collections
import ctypes
import json
import logging
import math
import queue
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

import numpy as np
from PIL import Image

from . import pill_draw as look
from .config import DATA_DIR

log = logging.getLogger(__name__)

_W, _H = 620, 210  # stage size in logical pixels
_MARGIN = -8  # stage offset above the taskbar; the shadow padding adds 22 on top, so the pill floats 14 up
_POSITION_FILE = DATA_DIR / "pill.json"  # where the user dragged the pill to
_DRAG_START = 4  # pixels the mouse must move with the button down before a press becomes a drag
_PAD, _GAP = 8, 4  # padding inside the pill and between its segments
_IDLE_SIZE = (46, look.IDLE_H)
_BASE_W = 91  # width while listening and while working, so the pill does not resize in between
_TEXT_LIMIT = {"text": 330, "detail": 170}  # widest texts that together still fit the stage
_CARD_GAP = 10  # between the pill and the live text

_FRAME = 1 / 60
_LONGEST_WAIT = 1.0  # Python only sees Ctrl+C in a console between two waits
_SLOW = 0.1  # between redraws of the meeting clock, which can be up for hours
_OPEN, _CLOSE, _SLIDE = 0.18, 0.14, 0.22  # seconds: pill grows, pill shrinks, glide after a drag

_DONE_SECONDS, _ERROR_SECONDS = 0.7, 4.0
_UNSEEN_SECONDS = 0.3  # a message replaced this soon has not been read
_LABEL_AFTER = 1.5  # working only says what it is doing when it takes longer than this
_SILENT_AFTER = 1.5  # recording this long without any sound turns the bars amber
_SIGNAL = 0.005  # level that counts as sound; a muted or dead microphone stays far below it
_ATTACK, _RELEASE = 0.030, 0.120  # how fast a bar follows a rising and a falling voice
_BAR_GAIN = (0.36, 0.56, 0.9, 0.7, 1.0, 0.66, 0.88, 0.5, 0.34)

_NOTICE_ICONS = {"nothing": ("mute", look.MUTED), "copied": ("copied", look.AMBER),
                 "offline": ("offline", look.AMBER), "info": ("info", look.MUTED)}

# --- win32 ------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HANDLE), ("hIcon", wintypes.HANDLE),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class _TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = _LRESULT
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT,
                                wintypes.UINT, wintypes.UINT]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.UpdateLayeredWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                                       ctypes.POINTER(wintypes.SIZE), wintypes.HDC,
                                       ctypes.POINTER(wintypes.POINT), wintypes.DWORD,
                                       ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HANDLE
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HANDLE
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.SetCapture.argtypes = [wintypes.HWND]
user32.MsgWaitForMultipleObjectsEx.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                               wintypes.DWORD, wintypes.DWORD]
user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.LoadCursorW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.SetCursor.argtypes = [wintypes.HANDLE]
user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TRACKMOUSEEVENT)]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.SetEvent.argtypes = [wintypes.HANDLE]
kernel32.CreateWaitableTimerExW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
kernel32.CreateWaitableTimerExW.restype = wintypes.HANDLE
kernel32.SetWaitableTimer.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong), wintypes.LONG,
                                      wintypes.LPVOID, wintypes.LPVOID, wintypes.BOOL]
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
gdi32.CreateDIBSection.restype = wintypes.HANDLE
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
gdi32.SelectObject.restype = wintypes.HANDLE


def _work_area(point: tuple[int, int] | None = None) -> tuple[int, int, int, int]:
    """Work area (excludes the taskbar) of the monitor with `point` (nearest one), or of the
    monitor showing the focused window."""
    info = _MONITORINFO(cbSize=ctypes.sizeof(_MONITORINFO))
    if point is not None:
        monitor = user32.MonitorFromPoint(wintypes.POINT(*point), 2)  # MONITOR_DEFAULTTONEAREST
    else:
        monitor = user32.MonitorFromWindow(user32.GetForegroundWindow(), 1)  # falls back to primary
    user32.GetMonitorInfoW(monitor, ctypes.byref(info))
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def _cursor() -> tuple[int, int]:
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def _scale() -> float:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except OSError:
        pass
    return max(1.0, user32.GetDpiForSystem() / 96.0)


def _animations_on() -> bool:
    """Windows' "Animation effects" setting."""
    on = wintypes.BOOL(True)
    user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)  # SPI_GETCLIENTAREAANIMATION
    return bool(on.value)


SPOTS = ("top-left", "top-centre", "top-right", "bottom-left", "bottom-centre", "bottom-right")


def _load_position() -> tuple[str, tuple[int, int]] | None:
    """The spot the pill was dropped in and a point on that monitor, if the user moved it."""
    try:
        data = json.loads(_POSITION_FILE.read_text(encoding="utf-8"))
        if data["spot"] in SPOTS:
            return data["spot"], (int(data["x"]), int(data["y"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def spot_for(point: tuple[int, int], area: tuple[int, int, int, int]) -> str:
    """The snap spot for a drop point: left/centre/right by thirds of the screen, top/bottom by halves."""
    left, top, right, bottom = area
    col = ("left", "centre", "right")[min(2, max(0, 3 * (point[0] - left) // max(1, right - left)))]
    return f"{'top' if point[1] < (top + bottom) / 2 else 'bottom'}-{col}"


class _Window:
    """The layered window and what its thread waits on. Knows nothing about what is drawn."""

    def __init__(self, width: int, height: int, on_message: Callable[[int, int, int], int | None]) -> None:
        self._size = width, height  # of the largest frame
        self._on_message = on_message
        self._wndproc = _WNDPROC(self._dispatch)
        self._hand = user32.LoadCursorW(None, 32649)  # IDC_HAND
        self._move_cursor = user32.LoadCursorW(None, 32646)  # IDC_SIZEALL
        instance = kernel32.GetModuleHandleW(None)
        cls = _WNDCLASSW(lpfnWndProc=self._wndproc, hInstance=instance, lpszClassName="LocalWisperOverlay")
        user32.RegisterClassW(ctypes.byref(cls))
        # layered | never activates | no taskbar button | topmost. Fully transparent pixels let
        # clicks through to the app underneath; only the pill itself receives the mouse.
        ex_style = 0x80000 | 0x08000000 | 0x80 | 0x8
        self._hwnd = user32.CreateWindowExW(ex_style, "LocalWisperOverlay", "Local Wisper", 0x80000000,
                                            0, 0, width, height, None, None, instance, None)
        self._screen_dc = user32.GetDC(None)
        self._mem_dc = gdi32.CreateCompatibleDC(self._screen_dc)
        header = _BITMAPINFOHEADER(biSize=ctypes.sizeof(_BITMAPINFOHEADER), biWidth=width,
                                   biHeight=-height, biPlanes=1, biBitCount=32)
        bits = ctypes.c_void_p()
        bitmap = gdi32.CreateDIBSection(self._screen_dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        gdi32.SelectObject(self._mem_dc, bitmap)
        self._pixels = np.ctypeslib.as_array(ctypes.cast(bits, ctypes.POINTER(ctypes.c_uint8)), (height, width, 4))
        self._wake = kernel32.CreateEventW(None, False, False, None)
        # A plain timeout is only as fine as the 15.6 ms system tick, too coarse for 60 frames a second.
        self._timer = (kernel32.CreateWaitableTimerExW(None, None, 0x2, 0x1F0003)  # high resolution
                       or kernel32.CreateWaitableTimerExW(None, None, 0, 0x1F0003))

    def _dispatch(self, hwnd, msg, wparam, lparam):
        answer = self._on_message(msg, wparam, lparam)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam) if answer is None else answer

    def present(self, frame: Image.Image, box: look.Box, opacity: float, at: tuple[int, int] = (0, 0)) -> None:
        """Show the window at `box` (x, y, width, height on the screen). The frame may be only the part
        that changed since the last call; `at` is then its place in the window."""
        x, y, width, height = box
        raw = np.frombuffer(frame.tobytes("raw", "BGRa"), np.uint8).reshape(frame.height, frame.width, 4)
        target = self._pixels[at[1]:at[1] + frame.height, at[0]:at[0] + frame.width]
        target[:] = raw[:target.shape[0], :target.shape[1]]
        width, height = min(width, self._size[0]), min(height, self._size[1])
        position, size, source = wintypes.POINT(x, y), wintypes.SIZE(width, height), wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(0, 0, round(255 * opacity), 1)
        if not user32.UpdateLayeredWindow(self._hwnd, self._screen_dc, ctypes.byref(position), ctypes.byref(size),
                                          self._mem_dc, ctypes.byref(source), 0, ctypes.byref(blend), 2):
            raise ctypes.WinError(ctypes.get_last_error())  # or the screen would keep showing an old state

    def move(self, x: int, y: int) -> None:
        user32.SetWindowPos(self._hwnd, None, x, y, 0, 0, 0x1 | 0x4 | 0x10)  # no size/z-order/activate

    def show(self, visible: bool) -> None:
        user32.ShowWindow(self._hwnd, 4 if visible else 0)  # show without activating

    def raise_to_top(self) -> None:
        user32.SetWindowPos(self._hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10)

    def capture(self, on: bool) -> None:
        user32.SetCapture(self._hwnd) if on else user32.ReleaseCapture()

    def watch_leave(self) -> None:
        track = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), 0x2, self._hwnd, 0)  # TME_LEAVE
        user32.TrackMouseEvent(ctypes.byref(track))

    def set_cursor(self, moving: bool) -> None:
        user32.SetCursor(self._move_cursor if moving else self._hand)

    def wake(self) -> None:
        """End the current wait; the only method other threads may call."""
        kernel32.SetEvent(self._wake)

    def pump(self) -> None:
        msg = wintypes.MSG()
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.DispatchMessageW(ctypes.byref(msg))

    def wait(self, seconds: float) -> None:
        """Sleep until the time is up, wake() is called or Windows has a message (such as the mouse)."""
        if seconds <= 0:
            return
        due = ctypes.c_longlong(-max(1, int(min(seconds, _LONGEST_WAIT) * 1e7)))
        kernel32.SetWaitableTimer(self._timer, ctypes.byref(due), 0, None, None, False)
        handles = (wintypes.HANDLE * 2)(self._wake, self._timer)
        user32.MsgWaitForMultipleObjectsEx(2, handles, 0xFFFFFFFF, 0x04FF, 0x4)  # QS_ALLINPUT, input available

    def close(self) -> None:
        user32.DestroyWindow(self._hwnd)


class _Tween:
    """A number that eases to its target in a fixed time, restarting from wherever it is."""

    def __init__(self, value: float) -> None:
        self.start = self.end = value
        self.begin = self.seconds = 0.0

    def to(self, end: float, now: float, seconds: float, delay: float = 0.0) -> None:
        if end != self.end:
            self.start, self.end, self.seconds = self.at(now), end, seconds
            self.begin = now + delay - _FRAME  # one frame early, so the very first frame already moves

    def at(self, now: float) -> float:
        left = self.begin + self.seconds - now
        if left <= 0 or self.seconds <= 0:
            return self.end
        return self.end + (self.start - self.end) * min(1.0, left / self.seconds) ** 3

    def active(self, now: float) -> bool:
        return now < self.begin + self.seconds

    def shift(self, by: float) -> None:
        self.start, self.end = self.start + by, self.end + by


@dataclass
class _Item:
    """One part of the pill (the bars, a button, a text) while it is shown, slides or fades."""
    seg: tuple
    x: _Tween
    width: float
    alpha: _Tween


class Overlay:
    def __init__(self, mode: str, get_level: Callable[[], float],
                 on_action: Callable[[str], None] = lambda action: None) -> None:
        """mode: "always" (small idle pill), "active" (only while in use) or "off" (no window at all).

        on_action is called (on its own thread) when a pill button is clicked, with one of
        "dictate", "stop", "cancel", "retry", "meeting", "open_meeting", "stop_meeting", and for a
        detected call "take_notes" or "dismiss_offer".
        """
        self._mode = mode
        self._get_level = get_level
        self._on_action = on_action
        self._q: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._quit = threading.Event()
        self._now = time.monotonic()  # the time of the current step; everything is timed by it

        # Mouse and place
        self._mouse: tuple[int, int] | None = None  # position on the stage while hovering
        self._tracking = False
        self._press: tuple[int, int, int, int] | None = None  # cursor and stage origin at mouse-down
        self._pressed = ""  # action of the button the mouse went down on
        self._dragging = False
        self._anchor = _load_position()  # (spot, point on its monitor) if the user moved the pill
        self._glide: tuple[_Tween, _Tween] | None = None  # stage origin on its way to a spot after a drop
        # A pill at the top of the screen has its live text below it; at the side it grows inward.
        self._flip, self._align = _spot_layout(self._anchor[0] if self._anchor else "bottom-centre")

        # What to show
        self._state = "idle"  # idle | arming | recording | working | done | notice | error
        self._since = 0.0  # when this state began
        self._until = math.inf  # when a done, notice or error ends
        self._message: tuple = ()  # segments of the current notice or error
        self._pending: tuple[str, tuple, float] | None = None  # a message that waits for a recording to end
        self._manual = False  # recording hands-free or started by clicking, so show cancel/stop buttons
        self._ask = False
        self._label = ""
        self._label_width = 0.0  # widest the pill has been in this working state
        self._text = ""
        self._fresh_text = True  # the next live text belongs to a new recording
        self._meeting_started: float | None = None
        self._meeting_lost = ""  # the side of the meeting that is not being recorded
        self._meeting_warnings: list[tuple] = []  # segments of the errors that only matter during this meeting
        self._writing = False  # the notes of the last meeting
        self._offer = ""  # the app in a call that is being offered
        self._offer_expired: Callable[[], None] | None = None  # to call when nobody answered it
        self._offer_seconds = 0.0
        self._offer_until = math.inf  # it only runs out while it is on the screen
        self._heard = False  # any sound yet in this recording

        # What is on the screen now
        self._motion = True
        self._view = "idle"
        self._layout_now: tuple | None = None
        self._spans: list[tuple[tuple, float, float]] = []
        self._items: dict[object, _Item] = {}
        self._pill_w, self._pill_h = _Tween(_IDLE_SIZE[0]), _Tween(_IDLE_SIZE[1])
        self._opacity = _Tween(1.0)
        self._card_alpha, self._card_lines = _Tween(0.0), _Tween(1.0)
        self._levels: collections.deque[float] = collections.deque([0.0] * 13, maxlen=13)  # newest first
        self._bars = [0.0] * look.BARS
        self._tint: tuple[float, ...] = (*look.WHITE, 0.4)  # colour and opacity of the bars
        self._shown = False
        self._dirty = True
        self._was_moving = False
        self._hovered = ""  # action of the button under the mouse
        self._due = 0.0  # when the next step is needed
        self._last_step = self._last_draw = 0.0
        self._under: tuple | None = None  # the last frame's text card, its place, and the part behind the pill
        self._frame_box = (0, 0, 0, 0)  # the part of the stage the window covers: x, y, width, height
        self._log_after = 0.0

        self._s = _scale()
        self._w, self._h = round(_W * self._s), round(_H * self._s)
        self._origin = (0, 0)
        self._win = None
        if mode != "off":
            self._motion = _animations_on()
            self._paint = look.Painter(self._s)
            self._paint.warm_up()
            self._card = look.Card(self._paint)
            self._win = _Window(self._w, self._h, self._on_message)
            self._place()

    # --- thread-safe API ---

    def _post(self, change: Callable[[], None]) -> None:
        if self._win is not None:
            self._q.put(change)
            self._win.wake()

    def arming(self, manual: bool = False) -> None:
        """The hotkey is down but the microphone does not deliver sound yet."""
        def apply() -> None:
            self._begin("arming")
            self._manual = manual
        self._post(apply)

    def recording(self, manual: bool = False) -> None:
        def apply() -> None:
            if self._state == "arming":  # the ask key or a lock may already have come in
                self._enter("recording")
                self._manual = self._manual or manual
            else:
                self._begin("recording")
                self._manual = manual
        self._post(apply)

    def hands_free(self) -> None:
        """A held recording was locked on (double tap): show the stop/cancel buttons, keep the text."""
        self._post(lambda: setattr(self, "_manual", True))

    def set_ask(self) -> None:
        self._post(lambda: setattr(self, "_ask", True))

    def working(self, label: str = "") -> None:
        """Dots; the label only appears if this takes a while."""
        def apply() -> None:
            if self._state != "working":
                if self._state in ("notice", "error") and self._now - self._since < _UNSEEN_SECONDS:
                    self._keep(self._state, self._message, self._until - self._now)
                self._enter("working")
                self._label_width = 0.0
            self._label = label
        self._post(apply)

    def done(self) -> None:
        """The text has landed. Ignored while a newer recording or a message is shown, which say more."""
        def apply() -> None:
            if self._state not in ("arming", "recording", "notice", "error"):
                self._enter("done", _DONE_SECONDS)
        self._post(apply)

    def notice(self, kind: str, text: str, detail: str = "", seconds: float = 1.6) -> None:
        """A short message. kind: "nothing" (heard), "copied", "offline" or "info"."""
        segs = (("icon", *_NOTICE_ICONS.get(kind, _NOTICE_ICONS["info"])), ("text", text, look.TEXT))
        if detail:
            segs += (("detail", detail, look.MUTED),)
        self._post(lambda: self._tell("notice", segs, seconds))

    def forget_copied(self) -> None:
        """Ctrl+V would paste something else by now: drop a waiting notice that says to press it."""
        def apply() -> None:
            if self._pending is not None and self._pending[1][0][1:] == _NOTICE_ICONS["copied"]:
                self._pending = None
        self._post(apply)

    def forget_retry(self) -> None:
        """The failed recordings are being tried again or were forgotten: drop the message that offers it."""
        def offers(segs: tuple) -> bool:
            return bool(segs) and segs[-1][:2] == ("button", "retry")

        def apply() -> None:
            if self._pending is not None and offers(self._pending[1]):
                self._pending = None
            if self._state == "error" and offers(self._message):
                self._rest()
        self._post(apply)

    def error(self, message: str, retry: bool = False, detail: str = "", meeting: bool = False) -> None:
        """A failure, shown a little longer and for as long as the mouse is on it. With `meeting` it goes away when
        the meeting is over, also if it is still waiting for a dictation to end."""
        segs = (("icon", "error", look.RED), ("text", message, look.TEXT))
        if detail:
            segs += (("detail", detail, look.MUTED),)
        if retry:
            segs += (("button", "retry", "", "Retry"),)

        def apply() -> None:
            if meeting:
                self._meeting_warnings.append(segs)
            self._tell("error", segs, _ERROR_SECONDS)
        self._post(apply)

    def idle(self) -> None:
        """Nothing is going on any more. A message that is being shown still gets its full time."""
        def apply() -> None:
            if self._until == math.inf:
                self._rest()
        self._post(apply)

    def set_text(self, text: str) -> None:
        self._post(lambda: setattr(self, "_text", text.strip()))

    def set_meeting(self, started: float | None, writing: bool = False) -> None:
        def apply() -> None:
            self._meeting_started = started
            self._meeting_lost = ""
            if self._pending is not None and any(self._pending[1] is segs for segs in self._meeting_warnings):
                self._pending = None
            if self._state == "error" and any(self._message is segs for segs in self._meeting_warnings):
                self._rest()
            self._meeting_warnings.clear()
            self._writing = writing
            if started is not None:
                self._offer = ""
        self._post(apply)

    def meeting_lost(self, text: str) -> None:
        """Say beside the clock, until the meeting ends, which side is not being recorded."""
        self._post(lambda: setattr(self, "_meeting_lost", text))

    def offer(self, app: str, seconds: float = 20.0, on_expired: Callable[[], None] | None = None) -> None:
        """Offer to take notes for a call that was just detected; it hides itself after that many seconds on the
        screen, not while a dictation or a message is shown instead. Then on_expired is called, which must be quick."""
        def apply() -> None:
            if self._state == "idle" and not self._offer:
                self._come_forward()
            self._offer, self._offer_seconds, self._offer_until = app, seconds, math.inf
            self._offer_expired = on_expired
        self._post(apply)

    def clear_offer(self) -> None:
        self._post(lambda: setattr(self, "_offer", ""))

    def reset_position(self) -> None:
        """Put the pill back at the bottom centre of the screen."""
        def apply() -> None:
            self._anchor = self._glide = None
            _POSITION_FILE.unlink(missing_ok=True)
            self._set_spot("bottom-centre")
            self._place()
        self._post(apply)

    def quit(self) -> None:
        self._quit.set()
        if self._win is not None:
            self._win.wake()

    def run(self) -> None:
        """Show the pill until quit(). Call on the thread that created the overlay."""
        if self._win is None:
            while not self._quit.wait(0.5):  # in short waits, so Ctrl+C still works in a console
                pass
            return
        while not self._quit.is_set():
            self._win.pump()
            now = time.monotonic()
            if now >= self._due or not self._q.empty():
                self._due = self._safe_step(now)
            self._win.wait(self._due - time.monotonic())
        self._win.close()

    # --- state ---

    def _enter(self, state: str, seconds: float = math.inf) -> None:
        if self._state == "idle" or state in ("arming", "recording"):
            self._come_forward()
        self._state, self._since, self._until = state, self._now, self._now + seconds
        self._heard = False

    def _begin(self, state: str) -> None:
        """A new recording."""
        self._enter(state)
        self._ask, self._text, self._fresh_text = False, "", True
        self._bars = [0.0] * look.BARS
        self._levels.extend([0.0] * self._levels.maxlen)
        self._tint = (*look.WHITE, 0.4)  # not the amber or the ask colour of the last recording

    def _tell(self, state: str, segs: tuple, seconds: float) -> None:
        """Show a message, or keep it until the live recording (and its text) is through."""
        if self._state in ("arming", "recording"):
            self._keep(state, segs, seconds)
            return
        self._enter(state, seconds)
        self._message = segs

    def _keep(self, state: str, segs: tuple, seconds: float) -> None:
        """For later. A notice does not replace an error."""
        if state == "error" or self._pending is None or self._pending[0] != "error":
            self._pending = state, segs, seconds

    def _rest(self) -> None:
        """Go to a message that was waiting, or back to idle (or the meeting)."""
        self._state, self._since, self._until = "idle", self._now, math.inf
        self._manual = self._ask = False
        self._text = ""
        if self._pending is not None:
            message, self._pending = self._pending, None
            self._tell(*message)

    def _current_view(self) -> str:
        """Dictation takes priority over the meeting clock, and that over an offered call."""
        if self._state != "idle":
            return self._state
        hover = self._hovering()
        if self._writing:
            return "writing_menu" if hover else "writing"
        if self._meeting_started is not None:
            return "meeting_menu" if hover else "meeting"
        if self._offer:
            return "offer"
        return "menu" if hover else "idle"

    # --- place ---

    def _come_forward(self) -> None:
        """Move to the screen in use and above other topmost windows, unless the user is moving the pill."""
        if self._press is None and self._glide is None:
            self._place()
        self._win.raise_to_top()

    def _place(self) -> None:
        if self._anchor is None:
            self._origin = self._spot_origin("bottom-centre", _work_area())
        else:
            self._origin = self._spot_origin(self._anchor[0], _work_area(self._anchor[1]))
        self._dirty = True

    def _set_spot(self, spot: str) -> None:
        before = self._pill_cx()
        self._flip, self._align = _spot_layout(spot)
        for item in self._items.values():  # what is inside moves along with the pill
            item.x.shift(self._pill_cx() - before)
        self._layout_now, self._dirty = None, True

    def _spot_origin(self, spot: str, area: tuple[int, int, int, int]) -> tuple[int, int]:
        """Stage origin that puts the pill in `spot`, 14 px in from the edges of the work area."""
        left, top, right, bottom = area
        pad, gap = self._paint.pad, round(14 * self._s)
        row, col = spot.split("-")
        centre = left + (right - left - self._w) // 2
        x = {"left": left + gap - pad, "right": right - gap + pad - self._w}.get(col, centre)
        y = top + gap - pad if row == "top" else bottom - self._h - round(_MARGIN * self._s)
        return x, y

    def _clamp(self, x: int, y: int) -> tuple[int, int]:
        """Stage origin adjusted so the pill itself stays on the screen it is over."""
        cx, cy = x + self._pill_cx(), y + self._pill_centre_y()
        left, top, right, bottom = _work_area((round(cx), round(cy)))
        margin = 24 * self._s
        cx = min(max(cx, left + margin), right - margin)
        cy = min(max(cy, top + margin), bottom - margin)
        return round(cx - self._pill_cx()), round(cy - self._pill_centre_y())

    def _move(self, origin: tuple[int, int]) -> None:
        self._origin = origin
        self._win.move(origin[0] + self._frame_box[0], origin[1] + self._frame_box[1])

    def _pill_centre_y(self) -> float:
        half = self._pill_h.at(self._now) * self._s / 2
        return self._paint.pad + half if self._flip else self._h - self._paint.pad - half

    def _pill_cx(self, width: float | None = None) -> float:
        """Pill centre on the stage; in a corner spot the pill grows inward from the screen edge."""
        half = (self._pill_w.at(self._now) if width is None else width) * self._s / 2
        pad = self._paint.pad
        return {"left": pad + half, "right": self._w - pad - half}.get(self._align, self._w / 2)

    # --- layout ---

    def _layout(self, view: str) -> tuple[tuple, ...]:
        """The pill's contents, left to right. Segments are ("button", action, icon, text), ("bars",),
        ("text", text, colour), ("detail", text, colour), ("icon", name, colour), ("tick",),
        ("dots",) or ("clock", text)."""
        if view == "menu":
            return ("button", "dictate", "mic", "Dictate"), ("button", "meeting", "rec", "Meeting")
        if view in ("arming", "recording"):
            segs = (("text", "Ask Claude", look.ASK), ("bars",)) if self._ask else (("bars",),)
            if self._manual:
                segs = (("button", "cancel", "x", ""), *segs, ("button", "stop", "stop", ""))
            return segs
        if view == "working":
            late = self._label and self._now - self._since >= _LABEL_AFTER
            return (("dots",), ("text", self._label, look.TEXT)) if late else (("dots",),)
        if view in ("writing", "writing_menu"):
            segs = ("dots",), ("text", "Writing meeting notes", look.TEXT)
            return (*segs, ("button", "dictate", "mic", "Dictate")) if view == "writing_menu" else segs
        if view in ("meeting", "meeting_menu"):
            elapsed = max(0, int(self._now - self._meeting_started))
            clock = ("clock", f"{elapsed // 60:02d}:{elapsed % 60:02d}")
            segs = (clock, ("text", self._meeting_lost, look.AMBER)) if self._meeting_lost else (clock,)
            return segs if view == "meeting" else (*segs, ("button", "open_meeting", "", "Open"),
                                                   ("button", "stop_meeting", "stop", "Stop"))
        if view == "offer":
            return (("text", f"{self._offer} call", look.TEXT), ("button", "take_notes", "rec", "Take notes"),
                    ("button", "dismiss_offer", "x", ""))
        if view == "done":
            return (("tick",),)
        return self._message if view in ("notice", "error") else ()

    def _seg_width(self, seg: tuple) -> float:
        """Width of a segment in logical pixels."""
        measure = lambda text: self._paint.label_font.getlength(text) / self._s  # noqa: E731
        kind = seg[0]
        if kind == "button":
            _, _, icon, text = seg
            return 24 + (20 if icon else 0) + measure(text) if text else 32
        if kind in _TEXT_LIMIT:
            return min(measure(seg[1]), _TEXT_LIMIT[kind]) + (12 if kind == "text" else 6)
        if kind == "clock":
            return measure("0" * (len(seg[1]) - 1) + ":") + 28  # the same every second, so the pill keeps still
        return {"bars": look.BARS_W + 16, "dots": 32, "icon": 20, "tick": 28}[kind]

    def _relayout(self, view: str) -> None:
        """Compare what should be in the pill with what is, and start the moves and fades between them."""
        segs = self._layout(view)
        if (view == "idle", segs) == self._layout_now:
            return
        self._layout_now, self._dirty = (view == "idle", segs), True
        widths = [self._seg_width(seg) for seg in segs]
        content = sum(widths) + _GAP * (len(segs) - 1)
        width, height = content + 2 * _PAD, 30 if view == "meeting" else look.PILL_H
        if view == "idle":
            width, height = _IDLE_SIZE
        elif view == "working":  # one width for all steps; a shorter label must not make the pill shrink
            width = self._label_width = max(_BASE_W, width, self._label_width)
        now, growing = self._now, width > self._pill_w.at(self._now)
        self._pill_w.to(width, now, self._time(_OPEN if growing else _CLOSE))
        self._pill_h.to(height, now, self._time(_OPEN if growing else _CLOSE))

        x = self._pill_cx(width) - content * self._s / 2
        self._spans, keep = [], set()
        for seg, seg_width in zip(segs, widths):
            self._spans.append((seg, x, seg_width * self._s))
            key = seg[0] if seg[0] in ("bars", "dots", "clock", "tick") else seg
            keep.add(key)
            item = self._items.get(key)
            if item is None or item.alpha.at(now) < 0.05:
                item = self._items[key] = _Item(seg, _Tween(x), seg_width, _Tween(0.0))
            item.seg, item.width = seg, seg_width
            item.x.to(x, now, self._time(_OPEN))
            item.alpha.to(1.0, now, self._time(0.09), self._time(0.04))
            x += (seg_width + _GAP) * self._s
        for key, item in self._items.items():
            if key not in keep:
                item.alpha.to(0.0, now, self._time(0.06))

    def _time(self, seconds: float) -> float:
        """How long a movement takes: no time at all when Windows is set to show no animations."""
        return seconds if self._motion else 0.0

    # --- mouse (window procedure, main thread) ---

    def _hovering(self) -> bool:
        """True while the mouse is on or right around the pill (not the transcript card)."""
        if self._mouse is None:
            return False
        mx, my = self._mouse
        reach = self._paint.pad + 52 * self._s
        return (abs(mx - self._pill_cx()) < (self._pill_w.at(self._now) / 2 + 16) * self._s
                and (my < reach if self._flip else my > self._h - reach))

    def _hit(self) -> str:
        """The action of the button under the mouse, or ""."""
        if self._mouse is None:
            return ""
        mx, my = self._mouse
        if abs(my - self._pill_centre_y()) > 22 * self._s:
            return ""
        for seg, x, width in self._spans:
            if seg[0] == "button" and x <= mx <= x + width:
                return seg[1]
        return ""

    def _on_message(self, msg: int, wparam: int, lparam: int) -> int | None:
        """The answer to a window message, or None for the default handling."""
        if msg in (0x0200, 0x02A3, 0x0201, 0x0202, 0x0215):  # mouse: look again, but not faster than a frame
            self._due = min(self._due, self._last_step + _FRAME)
        if msg == 0x0200:  # WM_MOUSEMOVE
            self._mouse = (ctypes.c_short(lparam & 0xFFFF).value + self._frame_box[0],
                           ctypes.c_short((lparam >> 16) & 0xFFFF).value + self._frame_box[1])
            if self._press is not None:
                cx, cy = _cursor()
                dx, dy = cx - self._press[0], cy - self._press[1]
                if not self._dragging and max(abs(dx), abs(dy)) >= _DRAG_START * self._s:
                    self._dragging = True
                if self._dragging:
                    self._move(self._clamp(self._press[2] + dx, self._press[3] + dy))
            elif not self._tracking:
                self._tracking = True
                self._win.watch_leave()
            return 0
        if msg == 0x02A3:  # WM_MOUSELEAVE
            self._mouse, self._tracking = None, False
            return 0
        if msg == 0x0201:  # WM_LBUTTONDOWN: maybe the start of a drag
            if self._hovering() or self._hit():
                self._glide = None
                self._press = (*_cursor(), *self._origin)
                self._pressed, self._dragging = self._hit(), False
                self._win.capture(True)
            return 0
        if msg == 0x0202:  # WM_LBUTTONUP
            pressed, self._pressed = self._pressed, ""
            dragged, self._press, self._dragging = self._dragging, None, False
            self._win.capture(False)
            if dragged:
                self._snap()
                return 0
            action = self._hit()
            if action and action == pressed:  # the buttons may have changed since the mouse went down
                if action == "retry":
                    self._post(self._rest)  # a second click must not start it twice
                threading.Thread(target=self._on_action, args=(action,), daemon=True).start()
            return 0
        if msg == 0x0215 and self._press is not None:  # WM_CAPTURECHANGED: the mouse was taken away mid-press
            self._press, self._pressed, self._dragging = None, "", False
            self._post(self._place)
        if msg == 0x0021:  # WM_MOUSEACTIVATE: a click must never take focus from the app being typed into
            return 3  # MA_NOACTIVATE
        if msg == 0x0020 and (self._dragging or self._hit()):  # WM_SETCURSOR
            self._win.set_cursor(moving=self._dragging)
            return 1
        if msg in (0x007E, 0x001A):  # WM_DISPLAYCHANGE, WM_SETTINGCHANGE: other screens, taskbar or animations
            self._post(self._settings_changed)
        return None

    def _settings_changed(self) -> None:
        self._motion = _animations_on()
        if self._press is None:
            self._glide = None
            self._place()

    def _snap(self) -> None:
        """After a drag: glide to the nearest spot on the screen the pill was dropped on, and remember it."""
        point = _cursor()
        area = _work_area(point)
        spot = spot_for(point, area)
        # Switching spot can move the pill on the stage; shift the stage so it does not jump.
        before = (self._origin[0] + self._pill_cx(), self._origin[1] + self._pill_centre_y())
        self._set_spot(spot)
        self._origin = (round(before[0] - self._pill_cx()), round(before[1] - self._pill_centre_y()))
        self._glide = _Tween(self._origin[0]), _Tween(self._origin[1])
        now = time.monotonic()
        for tween, end in zip(self._glide, self._spot_origin(spot, area)):
            tween.to(end, now, self._time(_SLIDE))
        self._anchor = (spot, point)
        try:
            _POSITION_FILE.write_text(json.dumps({"spot": spot, "x": point[0], "y": point[1]}), encoding="utf-8")
        except OSError:
            pass  # the position just is not remembered

    # --- frame loop ---

    def _safe_step(self, now: float) -> float:
        """A step that cannot end the loop: a pill that misses a frame is better than no pill."""
        try:
            return self._step(now)
        except Exception:
            if now >= self._log_after:  # a lasting fault would otherwise fill the log
                self._log_after = now + 30
                log.exception("Could not draw the pill")
            self._dirty, self._under = True, None
            return now + 0.25

    def _step(self, now: float) -> float:
        """Apply changes, advance the animation and draw if needed. Returns when to call it again."""
        dt, self._last_step, self._now = min(0.1, max(0.0, now - self._last_step)), now, now
        while not self._q.empty():
            self._dirty = True
            self._q.get_nowait()()
        self._expire()
        self._check_mouse()

        self._view = view = self._current_view()
        self._relayout(view)
        visible = view != "idle" or self._mode == "always"
        self._opacity.to(1.0 if visible else 0.0, now, 0.0 if visible else self._time(_CLOSE))
        hovered = self._hit()
        if hovered != self._hovered:
            self._hovered, self._dirty = hovered, True
        self._follow_text(view)
        live = view in ("arming", "recording") or (view == "working" and self._motion)
        if view in ("arming", "recording"):
            self._follow_voice(dt)
        slow = view in ("meeting", "meeting_menu", "writing", "writing_menu") and self._motion

        glide = self._glide if self._press is None else None
        if glide is not None:
            self._origin = round(glide[0].at(now)), round(glide[1].at(now))
        tweens = [self._pill_w, self._pill_h, self._opacity, self._card_alpha, self._card_lines, *(glide or ()),
                  *(tween for item in self._items.values() for tween in (item.x, item.alpha))]
        ticking = view == "done" and now - self._since < 0.25
        moving = ticking or any(t.active(now) for t in tweens) or (self._motion and self._card.fading(now))
        if glide is not None and not moving:
            self._glide = None
        self._items = {k: i for k, i in self._items.items() if i.alpha.end or i.alpha.active(now)}

        if self._shown or visible:
            if (self._dirty or moving or self._was_moving or live
                    or (slow and now - self._last_draw >= _SLOW - _FRAME / 2)):
                self._dirty, self._last_draw = False, now
                self._draw(now)
            if visible != self._shown and (visible or not moving):
                self._shown = visible
                self._win.show(visible)
        self._was_moving = moving
        return self._next_due(now, live or moving, slow)

    def _next_due(self, now: float, live: bool, slow: bool) -> float:
        if live or self._was_moving:
            due = self._due + _FRAME  # keep to the beat, whatever the drawing took
            return due if now < due <= now + _FRAME else now + _FRAME
        due = self._until
        if slow or self._mouse is not None:
            due = min(due, now + _SLOW)
        if self._offer:
            due = min(due, self._offer_until)
        if self._meeting_started is not None:
            due = min(due, now + 1 - (now - self._meeting_started) % 1)
        if self._state == "working" and now - self._since < _LABEL_AFTER:
            due = min(due, self._since + _LABEL_AFTER)
        return max(due, now + 0.001)

    def _expire(self) -> None:
        if self._now >= self._until:
            if self._state == "error" and self._hovering():
                self._until = self._now + 0.5
            else:
                self._rest()
        if self._current_view() != "offer":
            self._offer_until = math.inf  # the owner can't see it: it gets its whole time after this
        elif self._offer_until == math.inf:
            self._offer_until = self._now + self._offer_seconds
        elif self._now >= self._offer_until:
            if self._hovering():
                self._offer_until = self._now + 0.5
            else:
                self._offer = ""
                if self._offer_expired:
                    self._offer_expired()

    def _check_mouse(self) -> None:
        """Forget the mouse when the window shrank away from under it, which Windows does not always report."""
        if self._mouse is None or self._press is not None:
            return
        x, y, width, height = self._frame_box
        cx, cy = _cursor()
        if not (0 <= cx - self._origin[0] - x < width and 0 <= cy - self._origin[1] - y < height):
            self._mouse, self._tracking = None, False

    def _follow_text(self, view: str) -> None:
        show = bool(self._text) and view in ("recording", "working")
        if show:
            if self._fresh_text:
                self._card.clear()
                self._fresh_text = False
            moved = self._card.set_text(self._text, self._now)
            lines = len(self._card.lines)
            if self._card_alpha.at(self._now) < 0.02:
                self._card_lines = _Tween(lines)
            elif self._card_lines.at(self._now) + moved >= look.MAX_LINES:
                self._card_lines.shift(moved)  # lines came or went above what is shown, which must stay still
            self._card_lines.to(lines, self._now, self._time(_CLOSE))
        self._card_alpha.to(1.0 if show else 0.0, self._now, self._time(0.12 if show else 0.09))

    def _follow_voice(self, dt: float) -> None:
        """Bars show the last moments of the voice: the newest in the middle, moving outward."""
        level = self._get_level() if self._view == "recording" else 0.0
        self._heard = self._heard or level >= _SIGNAL
        silent = self._view == "recording" and not self._heard and self._now - self._since >= _SILENT_AFTER
        self._levels.appendleft(loudness(level))
        for i, gain in enumerate(_BAR_GAIN):
            target = self._levels[3 * abs(i - look.BARS // 2)] * gain
            speed = _ATTACK if target > self._bars[i] else _RELEASE
            self._bars[i] += (target - self._bars[i]) * (1 - math.exp(-dt / speed))
        colour = look.AMBER if silent else look.ASK if self._ask else look.WHITE
        target = (*colour, 0.4 if self._view == "arming" else 1.0)
        ease = 1 - math.exp(-dt * 25) if self._motion else 1.0
        self._tint = tuple(a + (b - a) * ease for a, b in zip(self._tint, target))

    # --- drawing ---

    def _draw(self, now: float) -> None:
        """Draw the pill and the live text, and show that part of the stage."""
        paint, pad = self._paint, self._paint.pad
        width, height = round(self._pill_w.at(now) * self._s), round(self._pill_h.at(now) * self._s)
        frame = paint.pill(width, height)
        x = round(self._pill_cx() - width / 2) - pad
        y = 0 if self._flip else self._h - pad - height - pad
        self._draw_items(frame, x, y, height, now)

        alpha, at = self._card_alpha.at(now), (0, 0)
        box = (x, y, *frame.size)
        if alpha > 0.02 and self._card.lines:
            card = self._card.render(self._card_lines.at(now), now, self._motion)
            lift = round((1 - alpha) * 6 * self._s) * (-1 if self._flip else 1)  # settles as it fades in
            gap = round(_CARD_GAP * self._s)
            card_y = (y + pad + height + gap if self._flip else y + pad - gap - (card.height - 2 * pad)) - pad + lift
            card_x = {"left": 0, "right": self._w - card.width}.get(self._align, (self._w - card.width) // 2)
            if alpha < 0.996:
                card = card.copy()
                card.putalpha(look.faded(card.getchannel("A"), alpha))
            left, top = min(x, card_x), min(y, card_y)
            size = (max(x + frame.width, card_x + card.width) - left,
                    max(y + frame.height, card_y + card.height) - top)
            place, pill_at = (card_x, card_y, *box), (x - left, y - top)
            if self._under and self._under[0] is card and self._under[1] == place:
                # Only the pill changed, which is most frames: draw and send just that part.
                part = self._under[2].copy()
                part.alpha_composite(frame)
                frame, at = part, pill_at
            else:
                stage = Image.new("RGBA", size)
                stage.paste(card, (card_x - left, card_y - top))
                behind = stage.crop((*pill_at, pill_at[0] + frame.width, pill_at[1] + frame.height))
                self._under = card, place, behind
                stage.alpha_composite(frame, pill_at)
                frame = stage
            box = (left, top, *size)
        else:
            self._under = None
        self._frame_box = box
        self._win.present(frame, (self._origin[0] + box[0], self._origin[1] + box[1], box[2], box[3]),
                          self._opacity.at(now), at)

    def _draw_items(self, frame: Image.Image, left: int, top: int, height: int, now: float) -> None:
        s, paint = self._s, self._paint
        cy = paint.pad + height / 2
        # Nothing may stick out of a pill that is still growing or already closing.
        inset = paint.pad + round(4 * s)
        clip = (inset, paint.pad, frame.width - inset, paint.pad + height)
        for item in self._items.values():
            seg, kind, x, alpha = item.seg, item.seg[0], item.x.at(now) - left, item.alpha.at(now)
            if kind == "button":
                _, action, icon, text = seg
                hovered = action == self._hovered
                if hovered or action == "retry":  # the only button beside a message, so it needs its own shape
                    shape = paint.blob(round(item.width * s), round(26 * s))
                    look.stamp(frame, shape, x, cy - shape.height / 2, look.WHITE,
                               alpha * (0.2 if hovered else 0.1), clip)
                if icon:
                    colour = look.MUTED if icon == "x" else look.TEXT if icon == "mic" else look.RED
                    mask = paint.icon(icon)
                    look.stamp(frame, mask, x + (10 * s if text else (item.width * s - mask.width) / 2),
                               cy - mask.height / 2, colour, alpha, clip)
                if text:
                    self._draw_label(frame, text, x + (32 if icon else 12) * s, cy, look.TEXT, alpha, clip)
            elif kind == "bars":
                colour = tuple(round(v) for v in self._tint[:3])
                paint.bars(frame, x + 8 * s, cy, self._bars, colour, alpha * self._tint[3], clip)
            elif kind == "dots":
                phase = (now - self._since) * 4.5 if self._motion else math.pi / 2
                paint.dots(frame, x + 4.5 * s, cy, phase, look.ASK if self._ask else look.WHITE, alpha, clip)
            elif kind in _TEXT_LIMIT:
                self._draw_label(frame, seg[1], x + (6 * s if kind == "text" else 0), cy, seg[2], alpha, clip,
                                 _TEXT_LIMIT[kind])
            elif kind == "icon":
                mask = paint.icon(seg[1])
                look.stamp(frame, mask, x + 6 * s, cy - mask.height / 2, seg[2], alpha, clip)
            elif kind == "tick":
                progress = min(1.0, max(0.0, (now - self._since - 0.03) / 0.16)) if self._motion else 1.0
                mask = paint.icon("tick", round(1 - (1 - progress) ** 2, 1))
                look.stamp(frame, mask, x + 6 * s, cy - mask.height / 2, look.GREEN, alpha, clip)
            else:  # clock
                pulse = 0.5 + 0.5 * math.sin(now * 3.0) if self._motion else 1.0
                dot = paint.blob(round(8 * s), round(8 * s))
                look.stamp(frame, dot, x + 6 * s, cy - dot.height / 2, look.RED, alpha * (0.5 + 0.5 * pulse), clip)
                self._draw_label(frame, seg[1], x + 22 * s, cy, look.TEXT, alpha, clip)

    def _draw_label(self, frame: Image.Image, text: str, x: float, cy: float, colour: look.Colour, alpha: float,
                    clip: look.Box, limit: float = 1e6) -> None:
        mask = self._paint.label(text, limit)
        look.stamp(frame, mask, x, cy - mask.height / 2 - self._s, colour, alpha, clip)


def _spot_layout(spot: str) -> tuple[bool, str]:
    """(at the top, left | centre | right) for a snap spot."""
    row, col = spot.split("-")
    return row == "top", col


def loudness(level: float) -> float:
    """A peak level (0..1) as bar height (0..1), by ear: from room noise at -46 dB to a loud voice at -12."""
    return min(1.0, max(0.0, (20 * math.log10(max(level, 1e-6)) + 46) / 34))
