"""Meetings record the microphone chosen in Settings, the same one as dictation, or say which one they record instead."""

import re
import threading

import pytest
import sounddevice as sd

from local_wisper import audio
from local_wisper import meeting as meeting_module
from pretend import me, others, wait
from test_lost_side import MIC, beside_the_clock

LAPTOP, HEADSET, DESK = "Microphone (Realtek(R) Audio)", "Microphone (Jabra Evolve2 65 Flex)", "Desk microphone"
CONNECTED = {"laptop": LAPTOP, "headset": HEADSET, "desk": DESK}  # the laptop's is the Windows default
NOT_IT = "not the one you chose"  # behind the name, on the pill
WORDS = "the launch is on Monday"


def sentence(name):
    return f'"{name}" was recorded, because the microphone chosen in Settings could not be used.'


def newest(m):
    return m.window("meeting", id=m.window("state")["meetings"][0]["id"])


def meet(m, spoken_into):
    """A whole meeting in which the owner speaks into this microphone only. Returns what is written down as "Me"."""
    m.room.spoken_into = spoken_into
    m.start()
    m.room.play(others("good morning shall we begin"), me(WORDS))
    m.stop()
    entries = newest(m)["entries"]
    assert [e["text"] for e in entries if e["who"] == "Speaker 1"] == ["good morning shall we begin"]
    return " ".join(e["text"] for e in entries if e["who"] == "Me")


def told_on_pill(m):
    return [(args[0], kwargs.get("detail")) for name, args, kwargs in m.app.overlay.calls if name == "error"]


def dictation_uses(monkeypatch, setting, names):
    """The place in Windows' list of the microphone dictation opens. The library for dictation lists the speakers too."""
    infos = [{"name": "Speakers (Jabra Evolve2 65 Flex)", "max_input_channels": 0},
             *({"name": name, "max_input_channels": 1} for name in names)]
    monkeypatch.setattr(sd, "query_hostapis", lambda: [{"name": "Windows WASAPI", "devices": list(range(len(infos))),
                                                       "default_input_device": 1}])
    monkeypatch.setattr(sd, "query_devices", lambda i: infos[i])
    monkeypatch.setattr(sd, "default", type("Default", (), {"hostapi": 0}))
    opened = []
    monkeypatch.setattr(audio._Microphones, "_open", lambda _self, index, *_rest: opened.append(index - 1))
    audio._Microphones().open(setting, lambda *_: None)
    return opened[0]


@pytest.mark.parametrize("setting, expected", [
    ("Desk", "desk"), (" dESK micro ", "desk"), ("Jabra", "headset"), (HEADSET, "headset"),
    ("Microphone (Jabra Evolve2 65 Fl", "headset"),  # as the oldest list in Windows cuts it
    ("microphone", "laptop"),  # fits all of them: the first
    ("desk  Microphone", "desk"), ("", "laptop"), ("   ", "laptop")])
def test_a_meeting_records_the_same_microphone_as_dictation(meetings, monkeypatch, setting, expected):
    assert list(CONNECTED)[dictation_uses(monkeypatch, setting, CONNECTED.values())] == expected
    m = meetings(microphone=setting)
    m.room.microphones = CONNECTED
    assert meet(m, spoken_into=expected) == WORDS
    assert m.errors() == [] and beside_the_clock(m) == [] and "Settings" not in m.saved()


@pytest.mark.parametrize("dictation, meeting", [
    (HEADSET, HEADSET.upper()), (HEADSET, HEADSET.replace(" ", "  ")), (HEADSET, HEADSET.replace(" ", "\u00a0")),
    (HEADSET.replace(" ", "\u00a0"), HEADSET), ("Casque de Ren\u00e9", "Casque de Rene\u0301")],
    ids=["capitals", "two spaces", "other spaces", "other spaces in dictation", "accents"])
def test_the_two_sound_libraries_may_write_a_name_differently(meetings, monkeypatch, dictation, meeting):
    for setting in (dictation, meeting):
        assert dictation_uses(monkeypatch, setting, [LAPTOP, dictation]) == 1
    m = meetings(microphone=dictation)
    m.room.microphones = {"laptop": LAPTOP, "headset": meeting}
    assert meet(m, spoken_into="headset") == WORDS and m.errors() == []


def test_of_two_with_the_same_name_the_first_is_used_as_in_dictation(meetings, monkeypatch):
    names = [LAPTOP, HEADSET, HEADSET]
    assert dictation_uses(monkeypatch, "Jabra", names) == 1
    m = meetings(microphone="Jabra")
    m.room.microphones = dict(zip(["laptop", "first", "second"], names))
    assert meet(m, spoken_into="first") == WORDS and m.errors() == []


@pytest.mark.parametrize("problem", ["not connected", "does not open"])
def test_the_owner_is_told_which_microphone_is_recorded_instead(meetings, problem):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"laptop": LAPTOP, "desk": DESK} if problem == "not connected" else CONNECTED
    m.room.blocked, m.room.spoken_into = {"headset"}, "laptop"
    m.start()
    wait(lambda: told_on_pill(m) == [(f"Recording {LAPTOP}", NOT_IT)] and beside_the_clock(m) == ["Other microphone"])
    assert m.app.played == ["start", "error"] and m.told == []
    names = m.app.overlay.names()
    assert names.index("set_meeting") < names.index("error")  # starting the clock would take it away
    assert m.window("state")["live"]["missing"] == [sentence(LAPTOP)]
    wait(lambda: f"_{sentence(LAPTOP)}_" in m.saved())  # on disk at once, in case of a crash
    [path] = m.files()
    assert m.window("meeting", id=path.name)["missing"] == [sentence(LAPTOP)]

    m.room.play(others("good morning shall we begin"), me(WORDS))
    assert m.pill() == ["recording"]
    m.stop()
    assert [(who, text) for _time, who, text in m.lines()] == [("Speaker 1", "good morning shall we begin"), ("Me", WORDS)]
    head = m.saved().partition("## Summary")[0]
    assert re.fullmatch(rf"# Launch planning\n\n_2026-03-02 10:00 · \d min_\n\n_{re.escape(sentence(LAPTOP))}_\n\n", head)
    shown = m.window("meeting", id=path.name)
    assert shown["missing"] == [sentence(LAPTOP)] and shown["notes"] == "## Summary\n\nThe launch is on Monday."
    assert len(m.errors()) == 1 and m.told == ["Meeting notes are ready"]


def test_renaming_a_speaker_leaves_the_name_of_the_microphone_alone(meetings):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"it": "Speaker 1 microphone_"}
    m.start()
    m.room.play(others(WORDS))
    m.stop()
    [path] = m.files()
    m.name(path.name, "Speaker 1", "Ann")
    shown = m.window("meeting", id=path.name)
    assert shown["missing"] == [sentence("Speaker 1 microphone_")] and shown["entries"][0]["who"] == "Ann"


def test_without_the_pill_windows_tells_it(meetings):
    m = meetings(microphone="Jabra", overlay="off")
    m.room.microphones = {"laptop": LAPTOP}
    m.start()
    wait(lambda: m.told == [f"Recording {LAPTOP}, {NOT_IT}"])


def test_a_meeting_without_speech_says_which_microphone_it_was(meetings):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"laptop": LAPTOP}
    m.start()
    m.stop()
    assert m.told == [f"Meeting ended: no speech was captured. {sentence(LAPTOP)}"] and m.files() == []


def test_a_microphone_that_comes_back_is_used_in_the_next_meeting(meetings):
    m = meetings(microphone="Jabra")
    m.room.microphones, m.room.spoken_into = {"laptop": LAPTOP}, "laptop"
    m.start()
    wait(lambda: beside_the_clock(m) == ["Other microphone"])
    m.room.microphones = CONNECTED  # connected during the meeting, which stays with the one it has
    m.room.play(me(WORDS))
    assert m.window("state")["live"]["missing"] == [sentence(LAPTOP)]
    m.stop()
    assert m.lines()[0][1:] == ("Me", WORDS)
    assert meet(m, spoken_into="headset") == WORDS
    assert len(m.errors()) == 1 and newest(m)["missing"] == []


@pytest.mark.parametrize("microphones, blocked", [({}, set()), ({"headset": HEADSET}, {"headset"}),
                                                  (CONNECTED, {"headset", "laptop"})],
                         ids=["none at all", "it is the default too", "the default does not open either"])
def test_without_any_other_the_microphone_is_lost_as_before(meetings, microphones, blocked):
    m = meetings(microphone="Jabra")
    m.room.microphones, m.room.blocked = microphones, blocked
    m.start()
    wait(lambda: beside_the_clock(m) == ["No microphone"])
    assert m.errors() == ["Your microphone isn't being recorded"]
    [said] = m.window("state")["live"]["missing"]
    assert said.startswith(MIC.partition("{}")[0])


def test_the_chosen_one_is_never_named_as_the_one_used_instead(meetings, monkeypatch):
    """It is the Windows default too, and would open the second time."""
    m = meetings(microphone="Jabra")
    m.room.microphones, m.room.blocked = {"headset": HEADSET}, {"headset"}
    default = m.room.default_microphone

    def later():
        m.room.blocked = set()
        return default()

    monkeypatch.setattr(m.room, "default_microphone", later)
    m.start()
    wait(lambda: m.errors() == ["Your microphone isn't being recorded"])


def test_without_any_microphone_or_speakers_no_meeting_starts(meetings, monkeypatch):
    m = meetings(microphone="Jabra")
    m.room.microphones = {}
    monkeypatch.setattr(m.room, "default_speaker", lambda: 1 / 0)
    m.app._on_action("meeting")
    assert m.errors() == ["Couldn't start the meeting recording"] and m.files() == []


def test_nothing_is_added_to_a_meeting_that_is_already_saved(meetings, monkeypatch):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"laptop": LAPTOP}
    disk, added, append = threading.Event(), threading.Event(), meeting_module.MeetingRecorder._append

    def stalled(self, text):
        if "Settings" in text:
            disk.wait(0.5)  # until the meeting is saved, if that does not wait
        append(self, text)
        if "Settings" in text:
            added.set()

    monkeypatch.setattr(meeting_module.MeetingRecorder, "_append", stalled)
    m.start()
    m.room.play(me("yes"))
    m.stop()
    disk.set()
    assert added.wait(5)
    assert m.files() == []  # "yes" alone is too short to be written down, so there is no meeting to keep


def test_one_that_disappears_while_the_list_is_read_does_not_hide_the_chosen_one(meetings, monkeypatch):
    m = meetings(microphone="Desk")
    m.room.microphones = CONNECTED

    class Gone:
        id = "gone"
        name = property(lambda self: 1 / 0)

    real = m.room.all_microphones
    monkeypatch.setattr(m.room, "all_microphones", lambda: [Gone(), *real()])
    assert meet(m, spoken_into="desk") == WORDS and m.errors() == []


def test_a_stalled_disk_does_not_hold_up_the_warning_or_the_sound(meetings, monkeypatch):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"laptop": LAPTOP}
    disk, append = threading.Event(), meeting_module.MeetingRecorder._append

    def stalled(self, text):
        if "Settings" in text:
            assert disk.wait(10)
        append(self, text)

    monkeypatch.setattr(meeting_module.MeetingRecorder, "_append", stalled)
    monkeypatch.setattr(meeting_module.log, "warning", lambda *_args: disk.wait(10))
    try:
        m.start()
        wait(lambda: beside_the_clock(m) == ["Other microphone"])
        m.room.play(me(WORDS))
    finally:
        disk.set()
    m.stop()
    assert m.lines()[0][2] == WORDS and newest(m)["missing"] == [sentence(LAPTOP)]


def test_if_the_microphones_cannot_be_listed_the_default_is_used_and_told(meetings, monkeypatch):
    m = meetings(microphone="Jabra")
    m.room.microphones = CONNECTED
    monkeypatch.setattr(m.room, "default_microphone", lambda real=m.room.all_microphones: real()[0])
    monkeypatch.setattr(m.room, "all_microphones", lambda: 1 / 0)
    assert meet(m, spoken_into="laptop") == WORDS
    assert told_on_pill(m) == [(f"Recording {LAPTOP}", NOT_IT)] and newest(m)["missing"] == [sentence(LAPTOP)]


@pytest.mark.parametrize("problem", ["another microphone", "a lost side"])
def test_the_pill_knows_which_warnings_belong_to_the_meeting(meetings, problem):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"laptop": LAPTOP} if problem == "another microphone" else CONNECTED
    m.start()
    if problem == "a lost side":
        m.room.unplug("speakers")
    wait(lambda: m.errors())
    assert [kwargs["meeting"] for name, _args, kwargs in m.app.overlay.calls if name == "error"] == [True]


def test_a_chosen_microphone_that_stops_is_told_as_before(meetings):
    m = meetings(microphone="Jabra")
    m.room.microphones = CONNECTED
    m.start()
    m.room.play(me(WORDS))
    m.room.unplug("microphone")
    wait(lambda: beside_the_clock(m) == ["No microphone"] and m.errors() == ["Your microphone isn't being recorded"])


def test_another_microphone_and_then_a_lost_side_are_both_told(meetings):
    m = meetings(microphone="Jabra")
    m.room.microphones = {"laptop": LAPTOP}
    m.start()
    wait(lambda: beside_the_clock(m) == ["Other microphone"])
    m.room.unplug("speakers")
    wait(lambda: beside_the_clock(m)[-1] == "No speakers, other microphone")
    m.room.unplug("microphone")
    wait(lambda: m.window("state")["live"] is None, 10)
    assert m.errors()[-1] == "The recording stopped: no microphone or speakers"


def test_without_speakers_from_the_start_the_other_microphone_is_still_told(meetings):
    m = meetings(microphone="Jabra")
    m.room.microphones, m.room.unplugged = {"laptop": LAPTOP}, {"speakers"}
    m.start()
    wait(lambda: len(m.errors()) == 2 and beside_the_clock(m)[-1] == "No speakers, other microphone")
    assert len(m.window("state")["live"]["missing"]) == 2
