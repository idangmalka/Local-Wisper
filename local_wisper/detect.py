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
from dataclasses import dataclass, field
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


@dataclass
class Call:
    id: int
    app: str
    last_seen: float
    users: set[str] = field(default_factory=set)
    settled: bool = False  # it was offered, or is being recorded already: never offer it (again)


class CallTracker:
    """Turns successive mic_users() snapshots into call start and end events.

    A call starts when a meeting app begins using the mic while no call is going on, and
    ends once no meeting app has used it for end_after seconds, so a brief release (rejoining,
    switching devices) stays the same call. Only another app that takes over is a new call at once, unless a meeting is
    being recorded: that recording must not end for it. Pure logic; the clock is passed in.
    """

    def __init__(self, end_after: float = 30.0) -> None:
        self.end_after = end_after
        self.call: Call | None = None
        self._replaced: list[Call] = []  # calls another app took over from less than end_after ago
        self._next_id = 0

    def update(self, users: set[str], now: float, recording: bool = False) -> tuple[Call | None, Call | None]:
        """Feed one snapshot. Returns (call that just started, call that just ended)."""
        apps = {user: name for user in users if (name := meeting_app(user))}
        ended = None
        if self.call is not None:
            if not apps:
                if now - self.call.last_seen >= self.end_after:
                    ended, self.call = self.call, None
                return None, ended
            if recording or self._same_app(self.call, apps):
                self._go_on(self.call, apps, now)
                return None, None
            ended, self.call = self.call, None
            self._replaced.append(ended)
        if not apps:
            return None, None
        self._replaced = [call for call in self._replaced if now - call.last_seen < self.end_after]
        for call in self._replaced:
            if self._same_app(call, apps):  # the other app only used the microphone for a moment
                self._replaced.remove(call)
                self.call = call
                self._go_on(call, apps, now)
                return None, ended
        self._next_id += 1
        # Prefer a dedicated meeting app over a browser that also happens to use the mic.
        names = sorted(set(apps.values()), key=lambda n: (n in ("Edge", "Chrome", "Firefox", "Brave", "Arc"), n))
        self.call = Call(self._next_id, names[0], now, set(apps))
        return self.call, ended

    @staticmethod
    def _same_app(call: Call, apps: dict[str, str]) -> bool:
        return not {meeting_app(user) for user in call.users}.isdisjoint(apps.values())

    @staticmethod
    def _go_on(call: Call, apps: dict[str, str], now: float) -> None:
        call.last_seen = now
        call.users |= set(apps)


class MeetingDetector:
    """Polls the microphone users on a background thread and reports calls."""

    def __init__(self, on_start: Callable[[Call], bool], on_end: Callable[[Call], None],
                 recording: Callable[[], bool] = lambda: False,
                 interval: float = 3.0, end_after: float = 30.0,
                 probe: Callable[[], set[str]] = mic_users) -> None:
        """on_start(call) returns False if the call can't be offered yet. It is then called again at every look at which
        the call is still going on. recording() tells whether a meeting is being recorded."""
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
                started, ended = self.tracker.update(self._probe(), now, self._recording())
                if ended:
                    log.info("Call ended: %s", ended.app)
                    self._on_end(ended)
                if started:
                    log.info("Call detected: %s (%s)", started.app, ", ".join(sorted(started.users)))
                call = self.tracker.call
                if call and not call.settled and call.last_seen == now:
                    call.settled = self._on_start(call)
            except Exception:
                log.exception("Meeting detection failed")
