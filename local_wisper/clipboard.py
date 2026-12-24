"""The Windows clipboard: borrow it for a paste and give back everything that was on it."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Iterator

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   *[ctypes.c_int] * 4, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE,
                                   ctypes.c_void_p]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
user32.GetClipboardOwner.restype = wintypes.HWND
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]

LOCKED_SECONDS = 0.5  # how long to keep trying while another program has the clipboard open
SAVE_SECONDS = 0.3  # reading makes the owner produce its formats; a hung or slow one must not hold up a paste
SAVE_MAX_BYTES = 64 << 20

CF_TEXT, CF_OEMTEXT, CF_DIB, CF_UNICODETEXT, CF_LOCALE, CF_DIBV5 = 1, 7, 8, 13, 16, 17
# Windows makes each of these from the others, so one of each group is enough.
_TEXT_COPIES = {CF_TEXT, CF_OEMTEXT, CF_LOCALE}
_IMAGES = {CF_DIB, CF_DIBV5}
# Not plain memory: bitmap, metafiles, palette, owner-drawn, and the private and GDI ranges.
_HANDLE_FORMATS = {2, 3, 9, 14, *range(0x80, 0x90), *range(0x200, 0x400)}
# Pointers into the program that copied; meaningless once it no longer owns the clipboard.
_OLE_FORMATS = {user32.RegisterClipboardFormatW(name) for name in ("DataObject", "Ole Private Data")}

_NO_MONITORS = user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
_NO_HISTORY = user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
_NO_CLOUD = user32.RegisterClipboardFormatW("CanUploadToCloudClipboard")
_NO = bytes(4)  # DWORD 0


class ClipboardError(Exception):
    """The clipboard could not be opened, read or written."""


class Overtaken(ClipboardError):
    """Something else was copied meanwhile, so the clipboard was left alone."""


@dataclass(frozen=True)
class Snapshot:
    formats: tuple[tuple[int, bytes], ...]  # in the owner's order of preference; empty: nothing was copied
    sequence: int = field(default=0, compare=False)  # the clipboard's number once these were read; 0: unknown


@contextmanager
def _opened() -> Iterator[SimpleNamespace]:
    """The clipboard, opened by this thread. It needs a window of our own: without one, writing can fail.
    Afterwards `written` is the clipboard's number if what is on it is ours, else 0."""
    opened = SimpleNamespace(written=0)
    hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)  # -3: message-only
    if not hwnd:
        raise ClipboardError(f"no window for the clipboard (error {ctypes.get_last_error()})")
    try:
        deadline = time.monotonic() + LOCKED_SECONDS
        while not user32.OpenClipboard(hwnd):
            if time.monotonic() >= deadline:
                raise ClipboardError("another program is using the clipboard")
            time.sleep(0.005)
        try:
            yield opened
        finally:
            user32.CloseClipboard()
            number = sequence_number()
            if user32.GetClipboardOwner() == hwnd:  # so nobody had written by the time the number was read
                opened.written = number
    finally:
        user32.DestroyWindow(hwnd)


def _read(fmt: int, limit: int = SAVE_MAX_BYTES) -> bytes | None:
    """One format's bytes from the open clipboard; None if it has none. Too big raises."""
    handle = user32.GetClipboardData(fmt)
    size = kernel32.GlobalSize(handle) if handle else 0
    if size > limit:
        raise ClipboardError("the clipboard holds too much to keep")
    pointer = kernel32.GlobalLock(handle) if size else None
    if not pointer:
        return None
    try:
        return ctypes.string_at(pointer, size)
    finally:
        kernel32.GlobalUnlock(handle)


def _allocate(data: bytes) -> int:
    handle = kernel32.GlobalAlloc(0x0002, max(1, len(data)))  # GMEM_MOVEABLE
    pointer = kernel32.GlobalLock(handle) if handle else None
    if not pointer:
        raise ClipboardError("not enough memory for the clipboard")
    ctypes.memmove(pointer, data, len(data))
    kernel32.GlobalUnlock(handle)
    return handle


def _replace(formats: list[tuple[int, bytes]], expected: int = 0) -> int:
    """Returns the new sequence number, or 0 if another program has written since. With `expected`, raises if
    the clipboard's number is not that any more: nobody can change it between this look and our write."""
    blocks: list[tuple[int, int]] = []
    try:
        # Allocate before emptying, so that running out of memory leaves the clipboard as it was.
        for fmt, data in formats:
            blocks.append((fmt, _allocate(data)))
        with _opened() as opened:
            if expected and sequence_number() != expected:
                raise Overtaken("something else was copied meanwhile")
            if not user32.EmptyClipboard():
                raise ClipboardError(f"could not empty the clipboard (error {ctypes.get_last_error()})")
            while blocks:
                if not user32.SetClipboardData(*blocks[0]):
                    raise ClipboardError(f"could not write the clipboard (error {ctypes.get_last_error()})")
                blocks.pop(0)  # Windows owns this block now
        return opened.written
    finally:
        for _, handle in blocks:
            kernel32.GlobalFree(handle)


def _worth_saving() -> list[int]:
    """The open clipboard's formats, without handles we cannot copy and duplicates Windows makes itself."""
    present, fmt = [], 0
    while fmt := user32.EnumClipboardFormats(fmt):
        present.append(fmt)
    skip = _HANDLE_FORMATS | _OLE_FORMATS
    if CF_UNICODETEXT in present:
        skip |= _TEXT_COPIES
    images = [fmt for fmt in present if fmt in _IMAGES]
    skip.update(images[1:])  # the first one listed is the one the program supplied
    return [fmt for fmt in present if fmt not in skip]


def save() -> Snapshot | None:
    """Everything on the clipboard, only its text if the rest is too big, or None if it could not be saved (locked,
    too big, or too slow)."""
    result: list[Snapshot] = []
    opened, done = threading.Event(), threading.Event()

    def read_all() -> None:
        try:
            with _opened():
                opened.set()
                deadline = time.monotonic() + SAVE_SECONDS
                formats, room = [], SAVE_MAX_BYTES
                wanted = _worth_saving()
                for fmt in wanted:
                    try:
                        data = _read(fmt, room)
                    except ClipboardError:
                        if fmt == CF_UNICODETEXT or CF_UNICODETEXT not in wanted:
                            raise
                        log.info("The clipboard holds too much to keep; keeping its text")
                        text = _read(CF_UNICODETEXT)
                        formats = [(CF_UNICODETEXT, text)] if text else []
                        break
                    if time.monotonic() > deadline:
                        raise ClipboardError("the program that copied is too slow")
                    if data is not None:
                        formats.append((fmt, data))
                        room -= len(data)
                if not formats and user32.EnumClipboardFormats(0):
                    raise ClipboardError("the clipboard holds only things that cannot be copied")
                # Reading can itself raise the number, when the owner only now supplies what it copied.
                sequence = sequence_number()
            result.append(Snapshot(tuple(formats), sequence))
        except ClipboardError as exc:
            log.info("Could not save the clipboard: %s", exc)
        finally:
            opened.set()
            done.set()

    # On its own thread because a read cannot be interrupted while the owner is hung.
    threading.Thread(target=read_all, name="clipboard", daemon=True).start()
    opened.wait(LOCKED_SECONDS + 0.1)
    done.wait(SAVE_SECONDS)
    return result[0] if result else None


def restore(snapshot: Snapshot, expected: int = 0) -> None:
    """Put a snapshot back, if the clipboard's number still is `expected`. It is kept out of the clipboard history, which already has the original."""
    formats = dict(snapshot.formats)
    if formats:
        formats.setdefault(_NO_HISTORY, _NO)
        formats.setdefault(_NO_CLOUD, _NO)
    _replace(list(formats.items()), expected)


def read_text() -> str:
    """The text on the clipboard, "" if there is none. Raises if the program that copied it does not supply it in time."""
    result: list[bytes | None | ClipboardError] = []

    def read() -> None:
        try:
            with _opened():
                result.append(_read(CF_UNICODETEXT))
        except ClipboardError as exc:
            result.append(exc)

    thread = threading.Thread(target=read, name="clipboard", daemon=True)  # see save()
    thread.start()
    thread.join(LOCKED_SECONDS + SAVE_SECONDS)
    data = result[0] if result else ClipboardError("the program that copied is too slow")
    if isinstance(data, ClipboardError):
        raise data
    return _decoded(data)


def _decoded(data: bytes | None) -> str:
    return data.decode("utf-16-le", errors="replace").split("\0", 1)[0] if data else ""


def read_copied(number: int, previous: Snapshot | None) -> str:
    """The text of the copy with this number, and `previous` put back in its place. Raises if something else has
    been copied since, which then stays, or if the text does not come in time. `previous` still returns then, as
    soon as the slow program lets go of the clipboard."""
    result: list[str | ClipboardError] = []
    answered = threading.Event()

    def read() -> None:
        after = number
        try:
            with _opened():
                if sequence_number() != number:
                    raise Overtaken("something else was copied meanwhile")
                try:
                    data = _read(CF_UNICODETEXT)
                finally:
                    after = sequence_number()  # reading can itself raise it, see save()
            result.append(_decoded(data))
        except ClipboardError as exc:
            result.append(exc)
        finally:
            answered.set()
        if previous is None or isinstance(result[0], Overtaken):
            return
        try:
            restore(previous, after)
        except ClipboardError as exc:
            log.warning("Could not bring the old clipboard back: %s", exc)

    thread = threading.Thread(target=read, name="clipboard", daemon=True)  # see save()
    thread.start()
    if not answered.wait(LOCKED_SECONDS + SAVE_SECONDS):
        raise ClipboardError("the program that copied is too slow")
    thread.join(LOCKED_SECONDS + 0.1)
    if isinstance(result[0], ClipboardError):
        raise result[0]
    return result[0]


def write_text(text: str, private: bool = True, expected: int = 0) -> int:
    """Replace the clipboard with `text`, if its number still is `expected` (0: always); returns the new sequence number, or 0 if
    something else was copied right after it. Private text stays out of
    the clipboard history, the cloud clipboard and clipboard managers."""
    formats = [(CF_UNICODETEXT, (text + "\0").encode("utf-16-le", errors="replace"))]
    if private:
        formats += [(_NO_MONITORS, _NO), (_NO_HISTORY, _NO), (_NO_CLOUD, _NO)]
    return _replace(formats, expected)


def sequence_number() -> int:
    """Changes whenever anything is copied; needs no access to the clipboard itself."""
    return user32.GetClipboardSequenceNumber()
