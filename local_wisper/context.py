"""The app in focus: its friendly name, and the text selected in it.

Only the app name is ever sent to the model, never the window title (titles hold email
subjects and document names).
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from . import clipboard, keys
from .clipboard import ClipboardError

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
version = ctypes.WinDLL("version", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetClipboardOwner.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumChildWindows.argtypes = [wintypes.HWND, _ENUM_PROC, wintypes.LPARAM]
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                   ctypes.POINTER(wintypes.UINT)]

# Ctrl+C is never injected into these: in a terminal with nothing selected it stops the
# running program, and code editors embed terminals. Compare lowercase executable names.
NO_COPY_PROCESSES = frozenset(name.lower() for name in (
    # terminals and shells
    "WindowsTerminal.exe", "conhost.exe", "OpenConsole.exe", "cmd.exe", "powershell.exe", "pwsh.exe",
    "powershell_ise.exe", "wsl.exe", "wslhost.exe", "bash.exe", "mintty.exe", "git-bash.exe",
    "ConEmu.exe", "ConEmu64.exe", "alacritty.exe", "wezterm-gui.exe", "Hyper.exe", "Tabby.exe",
    "putty.exe", "kitty.exe", "MobaXterm.exe", "Warp.exe", "WaveTerm.exe",
    # code editors and IDEs (they have built-in terminals)
    "Code.exe", "Code - Insiders.exe", "VSCodium.exe", "Cursor.exe", "Windsurf.exe", "malkacode.exe",
    "zed.exe", "devenv.exe", "idea64.exe", "pycharm64.exe", "webstorm64.exe", "rider64.exe",
    "clion64.exe", "goland64.exe", "phpstorm64.exe", "rustrover64.exe", "datagrip64.exe", "studio64.exe",
))
# Remote-desktop clients: they copy the local clipboard to the remote computer in the background,
# so pasting has to wait for that, and the remote clipboard comes back late, so Ctrl+C is not
# used to read a selection either (it would return stale text).
REMOTE_PROCESSES = frozenset(name.lower() for name in (
    "JumpClient.exe", "JumpDesktop.exe", "mstsc.exe", "msrdc.exe", "Windows365.exe", "AnyDesk.exe",
    "TeamViewer.exe", "parsecd.exe", "rustdesk.exe", "vncviewer.exe", "tvnviewer.exe", "RemoteDesktopManager.exe",
    "Splashtop Business.exe", "SRDesktop.exe", "chrome_remote_desktop_host.exe", "Royal TS.exe", "mRemoteNG.exe",
))
NO_COPY_PROCESSES = NO_COPY_PROCESSES | REMOTE_PROCESSES


def is_remote(app: "ForegroundApp | None") -> bool:
    return app is not None and app.exe.lower() in REMOTE_PROCESSES


NO_COPY_WINDOW_CLASSES = frozenset({
    "ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty", "VirtualConsoleClass", "PuTTY",
})


@dataclass(frozen=True)
class ForegroundApp:
    hwnd: int
    pid: int
    exe: str           # executable file name, "" if it could not be read
    name: str          # friendly name for prompts, e.g. "Slack"; "" if unknown
    window_class: str


# --- which app is in front ----------------------------------------------------


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    return buf.value if user32.GetClassNameW(hwnd, buf, 256) else ""


def _process_path(pid: int) -> str:
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        return buf.value if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else ""
    finally:
        kernel32.CloseHandle(handle)


def _hosted_app_pid(hwnd: int, host_pid: int) -> int:
    """Store apps run inside ApplicationFrameHost; the real app owns a child window."""
    found = []

    def visit(child: int, _: int) -> bool:
        pid = _window_pid(child)
        if pid != host_pid:
            found.append(pid)
            return False
        return True

    user32.EnumChildWindows(hwnd, _ENUM_PROC(visit), 0)
    return found[0] if found else 0


@functools.lru_cache(maxsize=128)
def friendly_name(path: str) -> str:
    """The executable's FileDescription ("Microsoft Outlook"), else its file name without .exe."""
    return _file_description(path) or Path(path).stem


def _file_description(path: str) -> str:
    size = version.GetFileVersionInfoSizeW(path, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(path, 0, size, data):
        return ""
    ptr, length = ctypes.c_void_p(), wintypes.UINT()
    languages = []
    if version.VerQueryValueW(data, r"\VarFileInfo\Translation", ctypes.byref(ptr), ctypes.byref(length)):
        words = ctypes.cast(ptr, ctypes.POINTER(wintypes.WORD))
        languages = [(words[i], words[i + 1]) for i in range(0, length.value // 2 - 1, 2)]
    languages += [(0x0409, 0x04B0), (0x0409, 0x04E4)]
    for lang, codepage in languages:
        key = rf"\StringFileInfo\{lang:04x}{codepage:04x}\FileDescription"
        if version.VerQueryValueW(data, key, ctypes.byref(ptr), ctypes.byref(length)) and length.value:
            text = " ".join(ctypes.wstring_at(ptr.value, length.value).replace("\0", " ").split())
            if text:
                return text[:80]
    return ""


def foreground_app() -> ForegroundApp | None:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = _window_pid(hwnd)
    path = _process_path(pid)
    if Path(path).name.lower() == "applicationframehost.exe":
        if hosted := _hosted_app_pid(hwnd, pid):
            pid, path = hosted, _process_path(hosted)
    try:
        name = friendly_name(path) if path else ""
    except OSError:
        name = Path(path).stem
    return ForegroundApp(hwnd, pid, Path(path).name if path else "", name, _class_name(hwnd))


def in_front(app: ForegroundApp) -> bool:
    """Whether the app's window, or a popup belonging to it, is the one in front."""
    owner = user32.GetAncestor(app.hwnd, 3)  # GA_ROOTOWNER
    return bool(owner) and owner == user32.GetAncestor(user32.GetForegroundWindow(), 3)


# --- administrator windows -----------------------------------------------------


def _integrity(pid: int) -> int:
    """The process's integrity level. PermissionError if Windows refuses, other OSError if it is gone."""
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            raise ctypes.WinError(ctypes.get_last_error())
        label = (ctypes.c_void_p * 16)()  # TOKEN_MANDATORY_LABEL: a pointer to the SID, then the SID itself
        if not advapi32.GetTokenInformation(token, 25, label, ctypes.sizeof(label),  # TokenIntegrityLevel
                                            ctypes.byref(wintypes.DWORD())):
            raise ctypes.WinError(ctypes.get_last_error())
        last = advapi32.GetSidSubAuthorityCount(label[0])[0] - 1
        return advapi32.GetSidSubAuthority(label[0], last)[0]
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(handle)


@functools.lru_cache(maxsize=1)
def _own_integrity() -> int:
    return _integrity(os.getpid())


def is_elevated(app: ForegroundApp) -> bool:
    """Whether the app runs above our own level: Windows silently drops keys we send to it."""
    try:
        return _integrity(app.pid) > _own_integrity()
    except PermissionError:
        return True
    except OSError:
        return False


def copy_fallback_allowed(app: ForegroundApp) -> tuple[bool, str]:
    """Whether Ctrl+C may be injected into this app, and why not."""
    if not app.exe:
        return False, "the foreground process could not be identified"
    if app.exe.lower() in NO_COPY_PROCESSES:
        return False, f"{app.exe} is a {'remote desktop' if is_remote(app) else 'terminal or code editor'}"
    if app.window_class in NO_COPY_WINDOW_CLASSES:
        return False, f"window class {app.window_class} is a terminal"
    if app.pid == os.getpid():
        return False, "it is Local Wisper itself"
    return True, ""


# --- reading the selection through UI Automation -------------------------------


@dataclass(frozen=True)
class UiaSelection:
    text: str | None   # None: UI Automation could not tell whether anything is selected
    terminal: bool     # the focused element looks like a terminal (xterm.js in an Electron app)


_executor: ThreadPoolExecutor | None = None
_automation = None
_uia_module = None
_executor_lock = threading.Lock()


def _com_init() -> None:
    # comtypes initializes COM on the thread that first imports it, using sys.coinit_flags;
    # UI Automation clients should run in the multithreaded apartment.
    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0  # COINIT_MULTITHREADED
        import comtypes  # noqa: F401
    else:
        import comtypes

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            log.debug("COM was already initialized on the UI Automation thread")


def _uia():
    """The IUIAutomation object, created on the UIA thread."""
    global _automation, _uia_module
    if _automation is None:
        import comtypes.client

        _uia_module = comtypes.client.GetModule("UIAutomationCore.dll")
        _automation = comtypes.client.CreateObject(_uia_module.CUIAutomation8, interface=_uia_module.IUIAutomation2)
        # A hung app must not stall the pipeline.
        _automation.ConnectionTimeout = 1000
        _automation.TransactionTimeout = 1500
    return _automation, _uia_module


def _submit(fn):
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="uia", initializer=_com_init)
    return _executor.submit(fn)


def _run_on_uia_thread(fn, timeout: float):
    return _submit(fn).result(timeout=timeout)


def warm_up() -> None:
    """Create the UI Automation client in the background (the first run generates COM wrappers)."""
    def create() -> None:
        try:
            _uia()
        except Exception:
            log.warning("UI Automation is not available; selections will be copied with Ctrl+C", exc_info=True)

    _submit(create)


def _selection_of(element, limit: int) -> str | None:
    """The selection in the element or its nearest ancestor with a text pattern (up to `limit` chars)."""
    from comtypes import COMError

    uia, mod = _uia()
    walker = uia.ControlViewWalker
    for _ in range(4):
        if not element:
            return None
        try:
            unknown = element.GetCurrentPattern(mod.UIA_TextPatternId)
            if unknown:
                pattern = unknown.QueryInterface(mod.IUIAutomationTextPattern)
                ranges = pattern.GetSelection()
                parts = [ranges.GetElement(i).GetText(limit) for i in range(ranges.Length if ranges else 0)]
                return "\n".join(part for part in parts if part)[:limit]
            element = walker.GetParentElement(element)
        except COMError:
            return None
    return None


def uia_selection(limit: int, timeout: float = 2.5) -> UiaSelection:
    """Read the selection in the focused element, without sending any keys.

    The caller checks that the intended app is still in front. The focused element's process can differ
    from the app's own (WebView2 and Electron apps render in child processes).
    """
    def read() -> UiaSelection:
        uia, _ = _uia()
        focused = uia.GetFocusedElement()
        if not focused:
            return UiaSelection(None, False)
        terminal = "xterm" in (focused.CurrentClassName or "").lower()
        return UiaSelection(_selection_of(focused, limit), terminal)

    try:
        return _run_on_uia_thread(read, timeout)
    except FutureTimeout:
        log.warning("UI Automation did not answer within %.1fs", timeout)
    except Exception:
        log.warning("UI Automation failed", exc_info=True)
    return UiaSelection(None, False)


def uia_selection_in_window(hwnd: int, limit: int, timeout: float = 2.5) -> str | None:
    """The selection in a given window's first text control. For tests and diagnostics."""
    def read() -> str | None:
        uia, mod = _uia()
        root = uia.ElementFromHandle(hwnd)
        condition = uia.CreatePropertyCondition(mod.UIA_IsTextPatternAvailablePropertyId, True)
        element = root.FindFirst(mod.TreeScope_Subtree, condition)
        return _selection_of(element, limit) if element else None

    return _run_on_uia_thread(read, timeout)


# --- fallback: Ctrl+C ------------------------------------------------------------


def copy_selection(app: ForegroundApp, wait: float = 0.5) -> str | None:
    """Inject Ctrl+C and read what it copied; the clipboard is restored. None if nothing was copied."""
    allowed, reason = copy_fallback_allowed(app)
    if not allowed:
        log.info("Not sending Ctrl+C to read the selection: %s", reason)
        return None
    before_save = clipboard.sequence_number()
    previous = clipboard.save()  # can take a moment, so before the checks: Ctrl+C in a terminal stops programs
    if not keys.wait_for_modifiers_released():
        log.info("Not sending Ctrl+C: modifier keys are still held")
        return None
    if user32.GetForegroundWindow() != app.hwnd:
        log.info("Not sending Ctrl+C: the window in front changed")
        return None
    if previous is None:
        log.warning("The clipboard could not be saved, so reading the selection replaces it")
    sequence = clipboard.sequence_number()
    if sequence != (previous and previous.sequence or before_save):
        log.info("Not sending Ctrl+C: something was copied just now, which it would replace")
        return None
    keys.send_copy()
    deadline = time.monotonic() + wait
    while (first := clipboard.sequence_number()) == sequence:
        if time.monotonic() > deadline:
            return None  # nothing selected: the app copied nothing, the clipboard is untouched
        time.sleep(0.01)
    time.sleep(0.03)  # some apps put several formats on the clipboard one after another
    copied = clipboard.sequence_number()
    owner = _copied_by(app)
    # A second change may be the app adding formats, but only if the clipboard is known to be the app's.
    ours = in_front(app) and (owner is True or (owner is None and copied == first))
    try:
        text = clipboard.read_text() if ours else ""
        if clipboard.sequence_number() != copied:
            ours = False  # something else was copied while we read
        if not ours:
            log.info("Something else was copied at the same moment; not using it as the selection")
        return text or None if ours else None
    except ClipboardError:
        log.warning("Could not read the copied selection", exc_info=True)
        return None
    finally:
        if previous is not None and ours and clipboard.sequence_number() == copied:
            try:
                clipboard.restore(previous, copied)
            except ClipboardError:
                log.warning("Could not bring the old clipboard back", exc_info=True)


def _copied_by(app: ForegroundApp) -> bool | None:
    """Whether the clipboard's contents come from the app; None if that cannot be told for sure (no owner, or
    another process of the same program)."""
    owner = user32.GetClipboardOwner()
    pid = _window_pid(owner) if owner else 0
    if not pid:
        return None
    if pid == app.pid:
        return True
    exe = Path(_process_path(pid)).name.lower()
    return None if not exe or not app.exe or exe == app.exe.lower() else False


def selected_text(app: ForegroundApp | None, max_chars: int) -> str:
    """The text selected in the app, "" if none. Longer than max_chars means it was too long to read."""
    if app is None:
        return ""
    found = uia_selection(max_chars + 1)
    if found.text is not None:
        source = "UI Automation"
        text = found.text
    elif found.terminal:
        log.info("Focused element looks like a terminal; not reading the selection")
        return ""
    else:
        source = "Ctrl+C"
        text = copy_selection(app) or ""
    if text.strip():
        log.info("Read %s%d selected chars from %s via %s",
                 "more than " if len(text) > max_chars else "", min(len(text), max_chars), app.exe, source)
        return text
    return ""
