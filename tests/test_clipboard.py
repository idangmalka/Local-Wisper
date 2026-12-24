"""The real clipboard code, run in a child process on a private window station with its own clipboard."""

import subprocess
import sys
from pathlib import Path

PRELUDE = r'''
import ctypes, struct, threading, time
from ctypes import wintypes
V = ctypes.c_void_p
u, k = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
for fn in (u.CreateWindowStationW, u.CreateDesktopW, u.GetProcessWindowStation, k.CreateMutexW):
    fn.restype = V
u.SetProcessWindowStation.argtypes = u.SetThreadDesktop.argtypes = [V]
u.GetUserObjectInformationW.argtypes = [V, ctypes.c_int, V, wintypes.DWORD, V]
k.WaitForSingleObject.argtypes = [V, wintypes.DWORD]
# Test runs at the same time would get the same station.
k.WaitForSingleObject(k.CreateMutexW(None, False, "LocalWisperClipboardTests"), 30000)
assert u.SetProcessWindowStation(u.CreateWindowStationW(None, 0, 0x37F, None))
name = ctypes.create_unicode_buffer(64)
u.GetUserObjectInformationW(u.GetProcessWindowStation(), 2, name, 128, None)
assert name.value and name.value != "WinSta0", "refusing to touch the real clipboard"
desktop = u.CreateDesktopW("lwtest", None, None, 0, 0x1FF, None)
assert u.SetThreadDesktop(desktop)
run = threading.Thread.run
threading.Thread.run = lambda self: (u.SetThreadDesktop(desktop), run(self))

from local_wisper import clipboard as c
fmt = c.user32.RegisterClipboardFormatW
def raises(fn, *args):
    try:
        fn(*args)
    except c.ClipboardError:
        return True
    return False
c._replace([])
'''


def private(code: str) -> None:
    done = subprocess.run([sys.executable, "-c", PRELUDE + code], capture_output=True, text=True, timeout=60,
                          cwd=Path(__file__).parents[1])
    assert done.returncode == 0, done.stderr


def test_everything_copied_comes_back():
    private(r'''
text = "abc שלום 😀\0".encode("utf-16-le")
drop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + "C:\\a.txt\0\0".encode("utf-16-le")
dib = struct.pack("<IiiHHIIiiII", 40, 64, 64, 1, 32, 0, 64 * 64 * 4, 0, 0, 0, 0) + b"\x11\x22\x33\x44" * 4096
cases = {
    "text and html": [(13, text), (fmt("HTML Format"), b"<b>abc</b>")],
    "files": [(15, drop), (fmt("Preferred DropEffect"), b"\2\0\0\0")],
    "image": [(8, dib), (fmt("PNG"), b"p" * 5000)],
}
for name, items in cases.items():
    c._replace(items)
    saved = c.save()
    assert [f for f, _ in saved.formats] == [f for f, _ in items], (name, saved.formats)
    c.write_text("dictated")
    assert c.read_text() == "dictated"
    c.restore(saved)
    back = dict(c.save().formats)
    assert all(back[f][:len(data)] == data for f, data in items), name
''')


def test_an_empty_clipboard_is_restored_to_empty():
    private(r'''
saved = c.save()
assert saved == c.Snapshot(())
c.write_text("dictated")
c.restore(saved)
assert c.save() == c.Snapshot(()) and c.read_text() == ""
''')


def test_private_text_is_kept_out_of_the_history():
    private(r'''
names = ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")
c.write_text("secret")
assert all(dict(c.save().formats)[fmt(n)] == bytes(4) for n in names)
c.write_text("open", private=False)
assert [f for f, _ in c.save().formats] == [13]
''')


def test_the_sequence_number_only_moves_on_a_write():
    private(r'''
ours = c.write_text("one")
c.read_text(); c.save(); time.sleep(0.05)
assert c.sequence_number() == ours
assert c.write_text("one") != ours
''')


def test_a_locked_clipboard_is_retried_then_reported():
    private(r'''
c.write_text("before")
def hold(seconds, ready):
    with c._opened():
        ready.set(); time.sleep(seconds)
def locked(seconds):
    ready = threading.Event()
    thread = threading.Thread(target=hold, args=(seconds, ready)); thread.start(); ready.wait()
    return thread
thread = locked(0.15)
c.write_text("after")          # waits for the other program to finish
assert c.read_text() == "after"
thread.join()
thread = locked(2.2)
assert c.save() is None
assert raises(c.write_text, "x") and raises(c.read_text)
thread.join()
assert c.read_text() == "after"
''')


def test_what_is_too_big_or_uncopyable_is_not_saved_but_its_text_is():
    private(r'''
c.SAVE_MAX_BYTES = 1000
text, png = (13, "a\0".encode("utf-16-le")), (fmt("PNG"), b"p" * 5000)
for formats in ([text, png], [png, text]):
    c._replace(formats)
    assert [f for f, _ in c.save().formats] == [13]
c._replace([png])
assert c.save() is None
c._replace([(0x81, b"display text")])    # only a format that is skipped
assert c.save() is None
c.write_text("x")
c._read = lambda fmt, limit: None        # listed, but the owner is gone and nothing can be read
assert c.save() is None
''')


def test_a_hung_owner_does_not_hold_up_a_save():
    private(r'''
ready = threading.Event()
def owner():                                  # promises text, then never answers
    hwnd = c.user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
    c.user32.OpenClipboard(hwnd); c.user32.EmptyClipboard()
    c.user32.SetClipboardData(13, None); c.user32.CloseClipboard()
    ready.set(); time.sleep(60)
threading.Thread(target=owner, daemon=True).start(); ready.wait()
started = time.monotonic()
assert c.save() is None
took = time.monotonic() - started
assert 0.2 < took < 0.8, took
import os; os._exit(0)
''')


def test_reading_text_from_a_hung_owner_ends(tmp_path):
    private("""
c._read = lambda fmt: time.sleep(30)
started = time.monotonic()
assert raises(c.read_text) and time.monotonic() - started < 3
""")


def test_a_write_knows_its_own_number_and_nobody_elses():
    private("""
assert c.write_text("mine") == c.sequence_number() != 0
close = c.user32.CloseClipboard
class User32:
    raced = False
    def __getattr__(self, name): return getattr(real, name)
    def CloseClipboard(self):
        real.CloseClipboard()
        if not User32.raced:  # another program is quicker than our look at the number
            User32.raced = True
            c.user32 = real; c._replace([(13, "other\\0".encode("utf-16-le"))]); c.user32 = self
real = c.user32
c.user32 = User32()
assert c.write_text("mine") == 0 and c.read_text() == "other"
""")


def test_a_restore_does_not_undo_a_newer_copy():
    private("""
old = c.save()
ours = c.write_text("ours")
c.write_text("newer")
assert raises(c.restore, old, ours) and c.read_text() == "newer"
assert raises(lambda: c.write_text("dictated", expected=ours)) and c.read_text() == "newer"
c.restore(old, c.sequence_number())
assert c.read_text() == ""
assert c.write_text("dictated", expected=c.sequence_number()) and c.read_text() == "dictated"
""")


def test_reading_a_copy_brings_the_old_clipboard_back_even_if_that_takes_long():
    private("""
def text(): return c.read_text()
c.write_text("old"); old = c.save()
assert c.read_copied(c.write_text("copied"), old) == "copied" and text() == "old"

number = c.write_text("copied"); c.write_text("newer")
assert raises(c.read_copied, number, old) and text() == "newer"

read = c._read
def slow(fmt, limit=c.SAVE_MAX_BYTES):
    time.sleep(1.5); return read(fmt, limit)
number = c.write_text("copied"); c._read = slow
assert raises(c.read_copied, number, old)
c._read = read; time.sleep(1.5)
assert text() == "old"
""")


def test_text_that_is_only_supplied_when_read_is_not_a_new_copy():
    private("""
from ctypes import wintypes as w
Proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
u.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]; u.DefWindowProcW.restype = ctypes.c_ssize_t
u.SetWindowLongPtrW.argtypes = [w.HWND, ctypes.c_int, V]; u.SetWindowLongPtrW.restype = V
def answer(hwnd, message, wparam, lparam):
    if message == 0x0305:  # WM_RENDERFORMAT
        c.user32.SetClipboardData(13, c._allocate("copied\\0".encode("utf-16-le"))); return 0
    return u.DefWindowProcW(hwnd, message, wparam, lparam)
proc, ready = Proc(answer), threading.Event()
def owner():
    hwnd = c.user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
    u.SetWindowLongPtrW(hwnd, -4, ctypes.cast(proc, V))
    c.user32.OpenClipboard(hwnd); c.user32.EmptyClipboard()
    c.user32.SetClipboardData(13, None); c.user32.CloseClipboard()
    ready.set(); message = w.MSG()
    while u.GetMessageW(ctypes.byref(message), None, 0, 0) > 0: u.DispatchMessageW(ctypes.byref(message))
c.write_text("old"); old = c.save()
threading.Thread(target=owner, daemon=True).start(); ready.wait()
assert c.read_copied(c.sequence_number(), old) == "copied" and c.read_text() == "old"
import os; os._exit(0)
""")
