"""Floating pill at the bottom of the screen: voice bars, live transcript, status.

Frames are drawn with Pillow (anti-aliased, with real transparency and a soft shadow) and
pushed to a per-pixel-alpha layered window. The window never takes focus and is
click-through, so it cannot disturb the app being typed into. The window and all drawing
live on the main thread; other threads call the public methods, which only enqueue.
"""

from __future__ import annotations

import ctypes
import json
import math
import queue
import threading
import time
from ctypes import wintypes
from typing import Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .config import DATA_DIR

try:
    from bidi.algorithm import get_display as _bidi
except ImportError:  # right-to-left text then renders in logical order
    def _bidi(text: str) -> str:
        return text

# --- look -------------------------------------------------------------------

_SURFACE = (17, 17, 20)
_SURFACE_ALPHA = 238
_EDGE = (255, 255, 255, 30)
_TEXT = (245, 245, 247)
_MUTED = (160, 160, 172)
_ACCENT = {"dictate": (255, 255, 255), "ask": (190, 166, 255)}
_RED = (239, 83, 80)
_ERROR_SURFACE = (60, 20, 24)

_BARS = 9
_SS = 3  # supersampling factor for shapes
_W, _H = 620, 210  # window size in logical pixels; content is anchored to the bottom centre
_MARGIN = -8  # window offset above the taskbar; the shadow padding adds 22 on top, so the pill floats 14 up
_SHADOW_PAD = 22
_MAX_LINES = 3
_POSITION_FILE = DATA_DIR / "pill.json"  # where the user dragged the pill to
_DRAG_START = 4  # pixels the mouse must move with the button down before a press becomes a drag
_PAD, _GAP = 8, 4  # padding inside the pill and between its segments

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
user32.LoadCursorW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.SetCursor.argtypes = [wintypes.HANDLE]
user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TRACKMOUSEEVENT)]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HANDLE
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


def _font(name: str, size: float) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(rf"C:\Windows\Fonts\{name}", max(8, round(size)))
    except OSError:
        return ImageFont.load_default(max(8, round(size)))


class Overlay:
    def __init__(self, mode: str, get_level: Callable[[], float],
                 on_action: Callable[[str], None] = lambda action: None) -> None:
        """mode: "always" (small idle pill), "active" (only while in use) or "off".

        on_action is called (on its own thread) when a pill button is clicked, with one of
        "dictate", "stop", "cancel", "meeting", "open_meeting", "stop_meeting", and for a
        detected call "take_notes" or "dismiss_offer".
        """
        self._mode = mode
        self._get_level = get_level
        self._on_action = on_action
        self._mouse: tuple[int, int] | None = None  # position inside the window while hovering
        self._tracking = False
        self._press: tuple[int, int, int, int] | None = None  # cursor and window origin at mouse-down
        self._dragging = False
        self._anchor = _load_position()  # (spot, point on its monitor) if the user moved the pill
        self._glide: tuple[int, int] | None = None  # window origin the pill is gliding to after a drop
        spot = self._anchor[0] if self._anchor else "bottom-centre"
        self._flip = spot.startswith("top")  # pill at the top of the window, live text below it
        self._align = spot.split("-")[1]  # where in the window the pill sits: left | centre | right
        self._manual = False  # recording was started by clicking, so show cancel/stop buttons
        self._view: tuple[str, str] = ("idle", "")
        self._q: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._quit = False

        # What to show
        self._state = "idle"  # idle | recording | working | error
        self._kind = "dictate"  # dictate | ask
        self._label = ""
        self._text = ""
        self._error_until = 0.0
        self._meeting_started: float | None = None
        self._meeting_writing = False
        self._offer = ""  # "Zoom call · Take notes?" while a detected call is being offered
        self._offer_until = 0.0

        # Animated values (logical pixels / 0..1), eased toward their targets every frame
        self._pill_w, self._pill_h = 46.0, 9.0
        self._content = 0.0  # opacity of what is inside the pill
        self._bubble_alpha = 0.0
        self._level = 0.0
        self._shown = False
        self._last_frame = time.monotonic()
        self._last_key: tuple | None = None
        self._bubble_cache: tuple[str, Image.Image] | None = None

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except OSError:
            pass
        self._s = max(1.0, user32.GetDpiForSystem() / 96.0)
        self._w, self._h = round(_W * self._s), round(_H * self._s)
        self._f_label = _font("seguisb.ttf", 13 * self._s)
        self._f_text = _font("segoeui.ttf", 15.5 * self._s)
        self._create_window()

    # --- thread-safe API ---

    def recording(self, manual: bool = False) -> None:
        def apply() -> None:
            self._manual = manual
            self._set("recording", "dictate")
        self._q.put(apply)

    def hands_free(self) -> None:
        """A held recording was locked on (double tap): show the stop/cancel buttons, keep the text."""
        self._q.put(lambda: setattr(self, "_manual", True))

    def set_ask(self) -> None:
        self._q.put(lambda: setattr(self, "_kind", "ask"))

    def working(self, label: str) -> None:
        self._q.put(lambda: self._set("working", self._kind, label))

    def idle(self) -> None:
        self._q.put(lambda: self._set("idle", "dictate"))

    def error(self, message: str) -> None:
        def apply() -> None:
            self._set("error", self._kind, message)
            self._error_until = time.monotonic() + 3.5
        self._q.put(apply)

    def set_text(self, text: str) -> None:
        self._q.put(lambda: setattr(self, "_text", text))

    def set_meeting(self, started: float | None, writing: bool = False) -> None:
        def apply() -> None:
            self._meeting_started, self._meeting_writing = started, writing
            if started is not None:
                self._offer = ""
        self._q.put(apply)

    def offer(self, app: str, seconds: float = 20.0) -> None:
        """Offer to take notes for a call that was just detected; it hides itself after a while."""
        def apply() -> None:
            if self._state == "idle" and not self._offer:
                self._place()
                user32.SetWindowPos(self._hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10)
            self._offer, self._offer_until = f"{app} call · Take notes?", time.monotonic() + seconds
        self._q.put(apply)

    def clear_offer(self) -> None:
        self._q.put(lambda: setattr(self, "_offer", ""))

    def reset_position(self) -> None:
        """Put the pill back at the bottom centre of the screen."""
        def apply() -> None:
            self._anchor = None
            _POSITION_FILE.unlink(missing_ok=True)
            self._set_spot("bottom-centre")
            self._glide = None
            self._place()
            self._last_key = None  # redraw at the new place
        self._q.put(apply)

    def quit(self) -> None:
        self._q.put(lambda: setattr(self, "_quit", True))

    def run(self) -> None:
        msg = wintypes.MSG()
        while not self._quit:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                user32.DispatchMessageW(ctypes.byref(msg))
            animating = self._tick()
            time.sleep(1 / 60 if animating or self._mouse is not None else 0.05)
        user32.DestroyWindow(self._hwnd)

    # --- window ---

    def _create_window(self) -> None:
        self._wndproc = _WNDPROC(self._on_message)
        self._hand = user32.LoadCursorW(None, 32649)  # IDC_HAND
        self._move_cursor = user32.LoadCursorW(None, 32646)  # IDC_SIZEALL
        instance = kernel32.GetModuleHandleW(None)
        cls = _WNDCLASSW(lpfnWndProc=self._wndproc, hInstance=instance, lpszClassName="LocalWisperOverlay")
        user32.RegisterClassW(ctypes.byref(cls))
        # layered | never activates | no taskbar button | topmost. Fully transparent pixels let
        # clicks through to the app underneath; only the pill itself receives the mouse.
        ex_style = 0x80000 | 0x08000000 | 0x80 | 0x8
        self._hwnd = user32.CreateWindowExW(ex_style, "LocalWisperOverlay", "Local Wisper", 0x80000000,
                                            0, 0, self._w, self._h, None, None, instance, None)
        self._screen_dc = user32.GetDC(None)
        self._mem_dc = gdi32.CreateCompatibleDC(self._screen_dc)
        header = _BITMAPINFOHEADER(biSize=ctypes.sizeof(_BITMAPINFOHEADER), biWidth=self._w,
                                   biHeight=-self._h, biPlanes=1, biBitCount=32)
        self._bits = ctypes.c_void_p()
        bitmap = gdi32.CreateDIBSection(self._screen_dc, ctypes.byref(header), 0,
                                        ctypes.byref(self._bits), None, 0)
        gdi32.SelectObject(self._mem_dc, bitmap)
        self._origin = (0, 0)
        self._place()

    def _place(self) -> None:
        if self._anchor is None:
            self._origin = self._spot_origin("bottom-centre", _work_area())
        else:
            self._origin = self._spot_origin(self._anchor[0], _work_area(self._anchor[1]))

    def _set_spot(self, spot: str) -> None:
        self._flip, self._align = spot.startswith("top"), spot.split("-")[1]

    def _spot_origin(self, spot: str, area: tuple[int, int, int, int]) -> tuple[int, int]:
        """Window origin that puts the pill in `spot`, 14 px in from the edges of the work area."""
        left, top, right, bottom = area
        pad, gap = round(_SHADOW_PAD * self._s), round(14 * self._s)
        row, col = spot.split("-")
        x = {"left": left + gap - pad, "right": right - gap + pad - self._w}.get(col, left + (right - left - self._w) // 2)
        y = top + gap - pad if row == "top" else bottom - self._h - round(_MARGIN * self._s)
        return x, y

    def _clamp(self, x: int, y: int) -> tuple[int, int]:
        """Window origin adjusted so the pill itself stays on the screen it is over."""
        cx, cy = x + self._pill_cx(), y + self._pill_centre_y()
        left, top, right, bottom = _work_area((round(cx), round(cy)))
        margin = 24 * self._s
        cx = min(max(cx, left + margin), right - margin)
        cy = min(max(cy, top + margin), bottom - margin)
        return round(cx - self._pill_cx()), round(cy - self._pill_centre_y())

    def _move(self, origin: tuple[int, int]) -> None:
        self._origin = origin
        user32.SetWindowPos(self._hwnd, None, origin[0], origin[1], 0, 0, 0x1 | 0x4 | 0x10)  # no size/z-order/activate

    def _present(self, frame: Image.Image) -> None:
        rgba = np.asarray(frame, dtype=np.uint8)
        alpha = rgba[..., 3:4].astype(np.uint16)
        out = np.empty_like(rgba)
        out[..., :3] = (rgba[..., 2::-1].astype(np.uint16) * alpha // 255).astype(np.uint8)  # premultiplied BGR
        out[..., 3] = rgba[..., 3]
        ctypes.memmove(self._bits, out.ctypes.data, out.nbytes)
        position, size, source = wintypes.POINT(*self._origin), wintypes.SIZE(self._w, self._h), wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(0, 0, 255, 1)
        user32.UpdateLayeredWindow(self._hwnd, self._screen_dc, ctypes.byref(position), ctypes.byref(size),
                                   self._mem_dc, ctypes.byref(source), 0, ctypes.byref(blend), 2)

    # --- state ---

    def _set(self, state: str, kind: str, label: str = "") -> None:
        if state in ("recording", "idle", "error"):
            self._text = ""
        if self._state == "idle" and state != "idle":
            self._place()
            user32.SetWindowPos(self._hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10)  # stay topmost
        self._state, self._kind, self._label = state, kind, label

    def _status(self, now: float) -> tuple[str, str]:
        """What the pill shows: (view, label). Dictation takes priority over the meeting clock."""
        if self._state != "idle":
            return self._state, self._label
        if self._meeting_writing:
            return "working", "Writing meeting notes"
        hover = self._hovering()
        if self._meeting_started is not None:
            elapsed = int(now - self._meeting_started)
            return ("meeting_menu" if hover else "meeting"), f"{elapsed // 60:02d}:{elapsed % 60:02d}"
        if self._offer:
            return "offer", self._offer
        return ("menu" if hover else "idle"), ""

    # --- layout ---

    def _layout(self, view: str, label: str) -> list[tuple]:
        """The pill's contents, left to right. Segments are ("button", action, icon, text),
        ("bars",), ("text", text, colour), ("dots",) or ("clock", text)."""
        if view == "menu":
            return [("button", "dictate", "mic", "Dictate"), ("button", "meeting", "rec", "Meeting")]
        if view == "recording":
            if self._manual:
                return [("button", "cancel", "x", ""), ("bars",), ("button", "stop", "stop", "")]
            return ([("text", "Ask Claude", _ACCENT["ask"])] if self._kind == "ask" else []) + [("bars",)]
        if view == "meeting":
            return [("clock", label)]
        if view == "meeting_menu":
            return [("clock", label), ("button", "open_meeting", "", "Open"),
                    ("button", "stop_meeting", "stop", "Stop")]
        if view == "offer":
            return [("text", label, _TEXT), ("button", "take_notes", "rec", "Take notes"),
                    ("button", "dismiss_offer", "x", "")]
        if view == "working":
            return [("dots",), ("text", label, _TEXT)]
        if view == "error":
            return [("text", label, (255, 214, 214))]
        return []

    def _seg_width(self, seg: tuple) -> float:
        """Width of a segment in logical pixels."""
        measure = lambda text: self._f_label.getlength(text) / self._s  # noqa: E731
        kind = seg[0]
        if kind == "button":
            _, _, icon, text = seg
            return 24 + (20 if icon else 0) + measure(text) if text else 32
        if kind == "bars":
            return _BARS * 3 + (_BARS - 1) * 4 + 16
        if kind == "text":
            return min(measure(seg[1]), _W - 140) + 12
        if kind == "dots":
            return 24
        return measure(seg[1]) + 28  # clock

    def _targets(self, view: str, label: str) -> tuple[float, float]:
        """Pill size in logical pixels for a view."""
        if view == "idle":
            return 46, 9
        segs = self._layout(view, label)
        width = sum(self._seg_width(seg) for seg in segs) + _GAP * (len(segs) - 1) + 2 * _PAD
        return width, 30 if view == "meeting" else 40

    def _spans(self, view: str, label: str) -> list[tuple[tuple, float, float]]:
        """Each segment with its left edge and width in window pixels, at the pill's final size."""
        segs = self._layout(view, label)
        widths = [self._seg_width(seg) for seg in segs]
        x = self._pill_cx(self._targets(view, label)[0]) - (sum(widths) + _GAP * (len(segs) - 1)) * self._s / 2
        spans = []
        for seg, width in zip(segs, widths):
            spans.append((seg, x, width * self._s))
            x += (width + _GAP) * self._s
        return spans

    def _pill_centre_y(self) -> float:
        pad = round(_SHADOW_PAD * self._s)
        return pad + self._pill_h * self._s / 2 if self._flip else self._h - pad - self._pill_h * self._s / 2

    def _pill_cx(self, width: float | None = None) -> float:
        """Pill centre in window pixels; in a corner spot the pill grows inward from the screen edge."""
        half = (self._pill_w if width is None else width) * self._s / 2
        pad = round(_SHADOW_PAD * self._s)
        return {"left": pad + half, "right": self._w - pad - half}.get(self._align, self._w / 2)

    def _hovering(self) -> bool:
        """True while the mouse is on or right around the pill (not the transcript card)."""
        if self._mouse is None:
            return False
        mx, my = self._mouse
        reach = round(_SHADOW_PAD * self._s) + 52 * self._s
        return (abs(mx - self._pill_cx()) < (self._pill_w / 2 + 16) * self._s
                and (my < reach if self._flip else my > self._h - reach))

    def _hit(self) -> str:
        """The action of the button under the mouse, or ""."""
        if self._mouse is None:
            return ""
        mx, my = self._mouse
        if abs(my - self._pill_centre_y()) > 22 * self._s:
            return ""
        for seg, x, width in self._spans(*self._view):
            if seg[0] == "button" and x <= mx <= x + width:
                return seg[1]
        return ""

    # --- mouse (window procedure, main thread) ---

    def _on_message(self, hwnd, msg, wparam, lparam):
        if msg == 0x0200:  # WM_MOUSEMOVE
            self._mouse = (ctypes.c_short(lparam & 0xFFFF).value, ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            if self._press is not None:
                cx, cy = _cursor()
                dx, dy = cx - self._press[0], cy - self._press[1]
                if not self._dragging and max(abs(dx), abs(dy)) >= _DRAG_START * self._s:
                    self._dragging = True
                if self._dragging:
                    self._move(self._clamp(self._press[2] + dx, self._press[3] + dy))
                return 0
            if not self._tracking:
                self._tracking = True
                track = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), 0x2, hwnd, 0)  # TME_LEAVE
                user32.TrackMouseEvent(ctypes.byref(track))
            return 0
        if msg == 0x02A3:  # WM_MOUSELEAVE
            self._mouse, self._tracking = None, False
            return 0
        if msg == 0x0201:  # WM_LBUTTONDOWN: maybe the start of a drag
            if self._hovering() or self._hit():
                self._glide = None
                self._press = (*_cursor(), *self._origin)
                self._dragging = False
                user32.SetCapture(hwnd)
            return 0
        if msg == 0x0202:  # WM_LBUTTONUP
            dragged, self._press, self._dragging = self._dragging, None, False
            user32.ReleaseCapture()
            if dragged:
                self._snap()
                return 0
            action = self._hit()
            if action:
                threading.Thread(target=self._on_action, args=(action,), daemon=True).start()
            return 0
        if msg == 0x001F:  # WM_CANCELMODE
            self._press, self._dragging = None, False
        if msg == 0x0021:  # WM_MOUSEACTIVATE: a click must never take focus from the app being typed into
            return 3  # MA_NOACTIVATE
        if msg == 0x0020 and self._dragging:  # WM_SETCURSOR while dragging: the move cursor
            user32.SetCursor(self._move_cursor)
            return 1
        if msg == 0x0020 and self._hit():  # WM_SETCURSOR
            user32.SetCursor(self._hand)
            return 1
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _snap(self) -> None:
        """After a drag: glide to the nearest spot on the screen the pill was dropped on, and remember it."""
        point = _cursor()
        area = _work_area(point)
        spot = spot_for(point, area)
        # Switching spot can move the pill inside the window; shift the window so it does not jump.
        before = (self._origin[0] + self._pill_cx(), self._origin[1] + self._pill_centre_y())
        self._set_spot(spot)
        self._move((round(before[0] - self._pill_cx()), round(before[1] - self._pill_centre_y())))
        self._last_key = None  # redraw with the new layout
        self._glide = self._spot_origin(spot, area)
        self._anchor = (spot, point)
        try:
            _POSITION_FILE.write_text(json.dumps({"spot": spot, "x": point[0], "y": point[1]}), encoding="utf-8")
        except OSError:
            pass  # the position just is not remembered

    # --- frame loop ---

    def _tick(self) -> bool:
        """Advance the animation and draw if needed. Returns True while things are moving."""
        while True:
            try:
                self._q.get_nowait()()
            except queue.Empty:
                break
        now = time.monotonic()
        dt, self._last_frame = min(0.1, now - self._last_frame), now
        if self._glide is not None and self._press is None:
            ease = 1 - math.exp(-dt * 18)
            (x, y), (tx, ty) = self._origin, self._glide
            if abs(tx - x) <= 2 and abs(ty - y) <= 2:
                self._move(self._glide)
                self._glide = None
            else:  # ease in, but always at least a pixel per frame so rounding cannot stall it
                step = lambda a, b: a + (round((b - a) * ease) or (1 if b > a else -1 if b < a else 0))
                self._move((step(x, tx), step(y, ty)))
        if self._state == "error" and now > self._error_until:
            self._set("idle", "dictate")
        if self._offer and now > self._offer_until and not self._hovering():
            self._offer = ""

        view, label = self._view = self._status(now)
        visible = self._mode != "off" and (view != "idle" or self._mode == "always")
        target_w, target_h = self._targets(view, label)
        if not visible:
            target_w, target_h = 46, 9

        ease = 1 - math.exp(-dt * 16)
        self._pill_w += (target_w - self._pill_w) * ease
        self._pill_h += (target_h - self._pill_h) * ease
        settled = abs(target_w - self._pill_w) < 0.5 and abs(target_h - self._pill_h) < 0.5
        # Content fades in once the pill has nearly reached its size, and out immediately.
        content_target = 1.0 if view != "idle" and abs(target_w - self._pill_w) < 12 else 0.0
        self._content += (content_target - self._content) * (1 - math.exp(-dt * 20))
        want_bubble = bool(self._text) and view in ("recording", "working")
        self._bubble_alpha += ((1.0 if want_bubble else 0.0) - self._bubble_alpha) * (1 - math.exp(-dt * 14))
        level = min(1.0, (self._get_level() ** 0.5) * 2.0) if view == "recording" else 0.0
        self._level += (level - self._level) * (1 - math.exp(-dt * (30 if level > self._level else 9)))

        if visible != self._shown and (visible or settled):
            self._shown = visible
            user32.ShowWindow(self._hwnd, 4 if visible else 0)  # show without activating
        if not self._shown:
            return False

        animated = view in ("recording", "working", "meeting", "meeting_menu")
        moving = (self._glide is not None or not settled or animated or abs(content_target - self._content) > 0.01
                  or abs((1.0 if want_bubble else 0.0) - self._bubble_alpha) > 0.01)
        key = (view, label, self._kind, self._hit(), self._text if want_bubble else "", round(self._pill_w, 1),
               round(self._pill_h, 1), round(self._content, 2), round(self._bubble_alpha, 2),
               int(now * 30) if animated else 0)
        if key != self._last_key:
            self._last_key = key
            self._present(self._render(view, label, now))
        return moving

    # --- drawing ---

    def _surface(self, width: float, height: float, radius: float, fill: tuple[int, int, int],
                 edge: tuple[int, int, int, int] = _EDGE, alpha: int = _SURFACE_ALPHA) -> Image.Image:
        """A rounded, softly shadowed surface, padded by _SHADOW_PAD on every side."""
        s, pad = self._s, round(_SHADOW_PAD * self._s)
        w, h = max(2, round(width * s)), max(2, round(height * s))
        out = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
        shadow = Image.new("L", out.size, 0)
        offset = round(4 * s)
        ImageDraw.Draw(shadow).rounded_rectangle((pad, pad + offset, pad + w, pad + h + offset),
                                                 radius=radius * s, fill=110)
        out.putalpha(shadow.filter(ImageFilter.GaussianBlur(7 * s)))
        big = Image.new("RGBA", (w * _SS, h * _SS), (0, 0, 0, 0))
        draw = ImageDraw.Draw(big)
        r = radius * s * _SS
        draw.rounded_rectangle((0, 0, w * _SS - 1, h * _SS - 1), radius=r, fill=(*fill, alpha))
        draw.rounded_rectangle((0, 0, w * _SS - 1, h * _SS - 1), radius=r, outline=edge,
                               width=max(1, round(s * _SS)))
        out.alpha_composite(big.reduce(_SS), (pad, pad))
        return out

    def _wrap(self, text: str, max_width: float) -> list[str]:
        lines, line = [], ""
        for word in text.split():
            candidate = f"{line} {word}".strip()
            if line and self._f_text.getlength(candidate) > max_width:
                lines.append(line)
                line = word
            else:
                line = candidate
        if line:
            lines.append(line)
        return lines

    def _bubble(self, text: str) -> Image.Image:
        """The transcript card: the last few lines, the oldest one dimmed when text is cut."""
        if self._bubble_cache and self._bubble_cache[0] == text:
            return self._bubble_cache[1]
        s = self._s
        lines = self._wrap(text, (_W - 110) * s)
        cut = len(lines) > _MAX_LINES
        lines = lines[-_MAX_LINES:]
        line_h = round(23 * s)
        text_w = max(self._f_text.getlength(line) for line in lines)
        pad_x, pad_y = 18 * s, 12 * s
        width, height = text_w + 2 * pad_x, line_h * len(lines) + 2 * pad_y
        card = self._surface(width / s, height / s, 18, _SURFACE)
        layer = Image.new("RGBA", card.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        pad = round(_SHADOW_PAD * s)
        for i, line in enumerate(lines):
            color = (*_MUTED, 255) if cut and i == 0 else (*_TEXT, 255)
            draw.text((card.width / 2, pad + pad_y + i * line_h + line_h / 2), _bidi(line),
                      font=self._f_text, fill=color, anchor="mm")
        card.alpha_composite(layer)
        self._bubble_cache = (text, card)
        return card

    def _render(self, view: str, label: str, now: float) -> Image.Image:
        s = self._s
        frame = Image.new("RGBA", (self._w, self._h), (0, 0, 0, 0))
        pad = round(_SHADOW_PAD * s)
        pw, ph = self._pill_w, self._pill_h
        resting = ph < 12
        fill = _ERROR_SURFACE if view == "error" else _SURFACE
        edge = (*_RED, 150) if view == "error" else (255, 255, 255, 70) if resting else _EDGE
        pill = self._surface(pw, ph, ph / 2, fill, edge, alpha=170 if resting else _SURFACE_ALPHA)
        left = round(self._pill_cx() - pill.width / 2)
        top = 0 if self._flip else self._h - pill.height  # the shadow padding doubles as the margin
        frame.alpha_composite(pill, (left, top))

        if self._content > 0.02 and view != "idle":
            layer = Image.new("RGBA", frame.size, (0, 0, 0, 0))
            self._draw_content(ImageDraw.Draw(layer), view, label, now)
            if self._content < 0.99:
                layer.putalpha(layer.getchannel("A").point(lambda a: int(a * self._content)))
            frame.alpha_composite(layer)

        if self._bubble_alpha > 0.02 and self._text:
            card = self._bubble(self._text)
            if self._bubble_alpha < 0.99:
                card = card.copy()
                card.putalpha(card.getchannel("A").point(lambda a: int(a * self._bubble_alpha)))
            lift = round((1 - self._bubble_alpha) * 8 * s)  # slides into place as it fades in
            if self._flip:  # pill at the top of the screen: the text goes below it
                y = min(self._h - card.height, top + round(ph * s) + round(10 * s) - lift)
            else:
                y = max(0, top + pad - round(10 * s) - (card.height - pad) + lift)
            x = {"left": 0, "right": self._w - card.width}.get(self._align, (self._w - card.width) // 2)
            frame.alpha_composite(card, (x, y))
        return frame

    def _draw_content(self, draw: ImageDraw.ImageDraw, view: str, label: str, now: float) -> None:
        s, cy = self._s, self._pill_centre_y()
        accent = _ACCENT[self._kind]
        hovered = self._hit()
        for seg, x, width in self._spans(view, label):
            kind = seg[0]
            if kind == "button":
                _, action, icon, text = seg
                if action == hovered:
                    draw.rounded_rectangle((x, cy - 15 * s, x + width, cy + 15 * s), radius=15 * s,
                                           fill=(255, 255, 255, 36))
                ix = x + (12 * s if text else width / 2 - 6 * s)  # left edge of a 12 px icon box
                mid = ix + 6 * s
                if icon == "mic":
                    draw.rounded_rectangle((mid - 3 * s, cy - 7 * s, mid + 3 * s, cy + 2 * s), radius=3 * s,
                                           fill=(*_TEXT, 255))
                    draw.arc((mid - 6 * s, cy - 5 * s, mid + 6 * s, cy + 5.5 * s), start=20, end=160,
                             fill=(*_TEXT, 255), width=max(1, round(1.5 * s)))
                    draw.line((mid, cy + 5.5 * s, mid, cy + 8 * s), fill=(*_TEXT, 255), width=max(1, round(1.5 * s)))
                elif icon == "rec":
                    draw.ellipse((mid - 5 * s, cy - 5 * s, mid + 5 * s, cy + 5 * s), fill=(*_RED, 255))
                elif icon == "stop":
                    draw.rounded_rectangle((mid - 5 * s, cy - 5 * s, mid + 5 * s, cy + 5 * s), radius=2.5 * s,
                                           fill=(*_RED, 255))
                elif icon == "x":
                    line = max(1, round(1.8 * s))
                    draw.line((mid - 4 * s, cy - 4 * s, mid + 4 * s, cy + 4 * s), fill=(*_MUTED, 255), width=line)
                    draw.line((mid - 4 * s, cy + 4 * s, mid + 4 * s, cy - 4 * s), fill=(*_MUTED, 255), width=line)
                if text:
                    draw.text((x + (32 if icon else 12) * s, cy - s), text, font=self._f_label,
                              fill=(*_TEXT, 255), anchor="lm")
            elif kind == "bars":
                bar_w, gap = 3 * s, 4 * s
                bx = x + (width - (_BARS * bar_w + (_BARS - 1) * gap)) / 2
                for i in range(_BARS):
                    # Bars in the middle swing widest; each one moves at its own pace.
                    envelope = 0.45 + 0.55 * math.sin(math.pi * (i + 0.5) / _BARS)
                    wobble = 0.6 + 0.4 * math.sin(now * (7.0 + i * 1.3) + i * 1.7)
                    half = (2.0 + self._level * 11.5 * envelope * wobble) * s
                    draw.rounded_rectangle((bx, cy - half, bx + bar_w, cy + half), radius=bar_w / 2,
                                           fill=(*accent, 255))
                    bx += bar_w + gap
            elif kind == "text":
                text = seg[1]
                while len(text) > 4 and self._f_label.getlength(text) > width - 10 * s:
                    text = text[:-4] + "…"
                draw.text((x + 6 * s, cy - s), text, font=self._f_label, fill=(*seg[2], 255), anchor="lm")
            elif kind == "dots":
                for i in range(3):
                    pulse = 0.5 + 0.5 * math.sin(now * 6.0 - i * 0.9)
                    r = (2.0 + 0.9 * pulse) * s
                    dot_x = x + 5 * s + i * 7 * s
                    draw.ellipse((dot_x - r, cy - r, dot_x + r, cy + r), fill=(*accent, int(110 + 145 * pulse)))
            else:  # clock
                pulse = 0.5 + 0.5 * math.sin(now * 3.0)
                r = 4 * s
                draw.ellipse((x + 6 * s, cy - r, x + 6 * s + 2 * r, cy + r), fill=(*_RED, int(120 + 135 * pulse)))
                draw.text((x + 22 * s, cy - s), seg[1], font=self._f_label, fill=(*_TEXT, 255), anchor="lm")
