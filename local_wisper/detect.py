"""Notice calls: which apps are using the microphone right now, and when a meeting app
starts or stops using it.

Windows records microphone use per app under the CapabilityAccessManager consent store
(the same data behind the mic-in-use icon in the taskbar). An app is using the mic right
now when its LastUsedTimeStart is set and its LastUsedTimeStop is 0. Packaged (Store) apps
are direct subkeys named by package family; desktop apps live under NonPackaged, named by
their exe path with "\\" written as "#".
"""

from __future__ import annotations

import logging
import sys
import threading
import time
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

_STORE = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"

# Desktop apps by exe name (lower case) -> name shown in the offer.
MEETING_EXES: dict[str, str] = {
    "zoom.exe": "Zoom",
    "ms-teams.exe": "Teams",  # new Teams
    "teams.exe": "Teams",  # classic Teams
    "webex.exe": "Webex",
    "ciscocollabhost.exe": "Webex",
    "webexmta.exe": "Webex",
    "atmgr.exe": "Webex",
    "slack.exe": "Slack",
    "discord.exe": "Discord",
    # Browsers: Google Meet and other web calls
    "msedge.exe": "Edge",
    "chrome.exe": "Chrome",
    "firefox.exe": "Firefox",
    "brave.exe": "Brave",
    "arc.exe": "Arc",
}
# Store apps by a fragment of the package family name (lower case) -> name shown.
MEETING_PACKAGES: dict[str, str] = {
    "msteams": "Teams",
    "microsoftteams": "Teams",
    "zoom": "Zoom",
    "webex": "Webex",
    "slack": "Slack",
    "discord": "Discord",
    "thebrowsercompany.arc": "Arc",
}


def _own_executables() -> set[str]:
    """This process's interpreter paths, as the registry spells them. A venv's python.exe
    is a launcher, so the base interpreter is the one Windows sees opening the mic."""
    paths = {sys.executable, getattr(sys, "_base_executable", sys.executable)}
    own = set()
    for path in paths:
        folder = Path(path).resolve().parent
        for name in ("python.exe", "pythonw.exe"):
            own.add(str(folder / name).replace("\\", "#").lower())
    return own


_OWN = _own_executables()


def _in_use(key) -> bool:
    try:
        start, _ = winreg.QueryValueEx(key, "LastUsedTimeStart")
        stop, _ = winreg.QueryValueEx(key, "LastUsedTimeStop")
    except OSError:
        return False
    return bool(start) and stop == 0


def _subkeys(key) -> list[str]:
    names, i = [], 0
    while True:
        try:
            names.append(winreg.EnumKey(key, i))
        except OSError:
            return names
        i += 1


def mic_users() -> set[str]:
    """Registry names of the apps using the microphone right now, excluding this app."""
    users: set[str] = set()
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STORE)
    except OSError:
        return users
    with root:
        for name in _subkeys(root):
            with winreg.OpenKey(root, name) as sub:
                if name != "NonPackaged":
                    if _in_use(sub):
                        users.add(name)
                    continue
                for exe in _subkeys(sub):
                    if exe.lower() in _OWN:
                        continue
                    with winreg.OpenKey(sub, exe) as app:
                        if _in_use(app):
                            users.add(exe)
    return users


def meeting_app(user: str) -> str | None:
    """The meeting app's display name for a registry name from mic_users(), else None."""
    lowered = user.lower()
    if "#" in lowered:  # desktop app: exe path with '#' for '\'
        return MEETING_EXES.get(lowered.rsplit("#", 1)[-1])
    family = lowered.split("_", 1)[0]
    for fragment, name in MEETING_PACKAGES.items():
        if fragment in family:
            return name
    return None


@dataclass(eq=False)
class Call:
    app: str
    last_seen: float  # when its app was last seen using the microphone
    settled: bool = False  # it was offered, or an app in a recorded meeting: never offer it (again)
    passed: bool = False  # turned down, ignored or recorded: one that was never offered goes before it


class CallTracker:
    """Turns successive mic_users() snapshots into call start and end events.

    Every call app that uses the mic has a call of its own, remembered until end_after seconds after it was last seen, so
    a brief release (rejoining, switching devices) stays the same call. One of them is `call`, the one the owner is told
    about. While its app uses the mic the others wait; once it lets go, one that still uses the mic takes its place. If
    it was turned down, ignored or recorded, one that was never offered takes its place at once. Pure logic; the clock is passed in.
    """

    def __init__(self, end_after: float = 30.0) -> None:
        self.end_after = end_after
        self.call: Call | None = None
        self._calls: dict[str, Call] = {}  # app -> its call

    def update(self, users: set[str], now: float, recording: bool = False) -> tuple[Call | None, Call | None]:
        """Feed one snapshot. Returns (call that took the place of `call`, call that ended or lost that place)."""
        apps = {name for user in users if (name := meeting_app(user))}
        before = self.call
        for name in apps:
            call = self._calls.setdefault(name, Call(name, now))
            call.last_seen = now
            if recording:
                call.settled = call.passed = True
        # After that: like the current one, a call that is back at this very look goes on.
        self._calls = {name: call for name, call in self._calls.items() if now - call.last_seen < self.end_after}
        if not apps:
            if before is None or before.app in self._calls:
                return None, None
            self.call = None
            return None, before
        if before is not None and before.app in apps and not (
                before.passed and any(not self._calls[name].settled for name in apps)):
            return None, None
        # Prefer one not dealt with yet, then a dedicated meeting app over a browser that also happens to use the mic.
        self.call = min((self._calls[name] for name in apps), key=lambda call: (
            call.settled, call.app in ("Edge", "Chrome", "Firefox", "Brave", "Arc"), call.app))
        return self.call, before


class MeetingDetector:
    """Polls the microphone users on a background thread and reports calls."""

    def __init__(self, on_start: Callable[[Call], bool], on_end: Callable[[Call, bool], None],
                 recording: Callable[[], bool] = lambda: False,
                 interval: float = 3.0, end_after: float = 30.0,
                 probe: Callable[[], set[str]] = mic_users) -> None:
        """on_start(call) returns False if the call can't be offered yet. It is then called again at every look at which
        the call is still going on. on_end(call, over) gets False if another call app still uses the microphone, so that
        only the offer of this one is out of date. recording() tells whether a meeting is being recorded."""
        self._on_start, self._on_end, self._recording = on_start, on_end, recording
        self._interval, self._probe = interval, probe
        self.tracker = CallTracker(end_after)
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="detect", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                now = time.monotonic()
                started, ended = self.tracker.update(users := self._probe(), now, self._recording())
                if ended:
                    log.info("Call ended: %s", ended.app)
                    self._on_end(ended, started is None)
                if started:
                    log.info("Call detected: %s (%s)", started.app, ", ".join(sorted(filter(meeting_app, users))))
                call = self.tracker.call
                if call and not call.settled and call.last_seen == now:
                    call.settled = self._on_start(call)
            except Exception:
                log.exception("Meeting detection failed")
