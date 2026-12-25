"""The hotkey, driven one poll at a time with a pretend keyboard and clock."""

from types import SimpleNamespace

import pytest

from local_wisper import keys

LCTRL, RCTRL, LALT, RALT, LWIN, DEL, KEY_4 = 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x2E, 0x34


class Hotkey:
    def __init__(self, monkeypatch, combo="ctrl+alt", ask="win"):
        self.now, self.down, self.sent, self.calls = 100.0, set(), [], []
        monkeypatch.setattr(keys, "_last_sent", float("-inf"))
        monkeypatch.setattr(keys, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(keys, "_down", lambda vk: vk in self.down)
        monkeypatch.setattr(keys, "send_keys", lambda *events: self.sent.extend(events))
        self.ptt = keys.PushToTalk(combo, ask, lambda: self.calls.append("start"),
                                   lambda ask, cancelled: self.calls.append(("stop", ask, cancelled)),
                                   lambda: self.calls.append("ask"))

    def hold(self, *vks, seconds=0.1):
        """Change which keys are down, let time pass, and let the hotkey look twice."""
        self.down = set(vks)
        for _ in range(2):
            self.now += seconds / 2
            self.ptt._poll()
        return self.calls


@pytest.fixture
def hotkey(monkeypatch):
    return Hotkey(monkeypatch)


@pytest.mark.parametrize("combo", [(LCTRL, LALT), (RCTRL, LALT), (RCTRL, RALT), (LCTRL, RCTRL, RALT)])
def test_real_ctrl_alt_records(hotkey, combo):
    hotkey.hold(*combo)
    assert hotkey.ptt.held
    assert hotkey.hold() == ["start", ("stop", False, False)]
    assert not hotkey.ptt.held


def test_altgr_does_not_record(hotkey):
    hotkey.hold(LCTRL, RALT)
    assert not hotkey.ptt.held
    assert hotkey.hold(LCTRL, RALT, KEY_4) == []


def test_an_explicit_left_ctrl_right_alt_hotkey_still_works(monkeypatch):
    assert Hotkey(monkeypatch, "lctrl+ralt").hold(LCTRL, RALT) == ["start"]


def test_another_key_early_on_cancels_until_everything_is_released(hotkey):
    hotkey.hold(LCTRL, LALT)
    hotkey.hold(LCTRL, LALT, DEL)
    assert hotkey.hold(LCTRL, LALT) == ["start", ("stop", False, True)]
    hotkey.hold()
    assert hotkey.hold(LCTRL, LALT)[-1] == "start"


def test_a_stray_key_later_does_not_lose_the_speech(hotkey):
    hotkey.hold(LCTRL, LALT, seconds=2.5)
    hotkey.hold(LCTRL, LALT, KEY_4)
    assert hotkey.hold() == ["start", ("stop", False, False)]


def test_a_key_already_down_prevents_the_start(hotkey):
    hotkey.hold(KEY_4)
    hotkey.hold(KEY_4, LCTRL, LALT)
    assert hotkey.hold(LCTRL, LALT) == []


@pytest.mark.parametrize("vk", [0xA6, 0xAD, 0xAF, 0xB3, 0xB7])
def test_volume_and_media_keys_are_ignored(hotkey, vk):
    hotkey.hold(LCTRL, LALT)
    hotkey.hold(LCTRL, LALT, vk)
    assert hotkey.hold(LCTRL, LALT) == ["start"]


def test_ask_is_reported_once_and_masks_the_win_key_again(hotkey):
    mask = [(keys.VK_MASK, True), (keys.VK_MASK, False)]
    hotkey.hold(LCTRL, LALT)
    assert hotkey.sent == mask
    hotkey.hold(LCTRL, LALT, LWIN)
    assert hotkey.sent == mask * 2
    hotkey.hold(LCTRL, LALT)
    assert hotkey.hold() == ["start", "ask", ("stop", True, False)]


def test_no_mask_without_alt_or_win(monkeypatch):
    hotkey = Hotkey(monkeypatch, "f9")
    assert hotkey.hold(0x78) == ["start"] and hotkey.sent == []


def test_our_own_keys_do_not_end_a_recording(hotkey, monkeypatch):
    hotkey.hold(LCTRL, LALT)
    monkeypatch.setattr(keys, "_last_sent", hotkey.now)
    assert hotkey.hold(LALT, keys.VK_V, seconds=0.04) == ["start"]
    assert hotkey.hold(LCTRL, LALT) == ["start"]


def test_held_until_the_release_is_noticed(hotkey, monkeypatch):
    """Otherwise remote typing resumes first and hides the release, and the recording runs on."""
    hotkey.hold(LCTRL, LALT)
    hotkey.down = set()
    monkeypatch.setattr(keys, "_last_sent", hotkey.now)
    hotkey.ptt._poll()
    assert hotkey.ptt.held
    hotkey.hold()
    assert not hotkey.ptt.held and hotkey.calls == ["start", ("stop", False, False)]


def test_quitting_while_held_does_not_leave_it_held(hotkey):
    hotkey.hold(LCTRL, LALT)
    hotkey.down = set()
    hotkey.ptt.stop()
    hotkey.ptt._run()
    assert not hotkey.ptt.held


def test_text_with_an_emoji_cannot_be_typed_as_key_presses():
    assert keys.keystrokes_for("\U0001f600", 0) is None  # real Windows call: must not raise


def test_a_failing_callback_does_not_stop_the_hotkey(hotkey, monkeypatch, caplog):
    def broken():
        raise RuntimeError("no microphone")

    monkeypatch.setattr(hotkey.ptt, "_on_start", broken)
    looks = iter([{LCTRL, LALT}, {LCTRL, LALT}, set(), None])

    class Stop:
        def wait(self, _):
            hotkey.now += 0.1
            keys_down = next(looks)
            hotkey.down = keys_down or set()
            return keys_down is None

    hotkey.ptt._stop = Stop()
    hotkey.ptt._run()
    assert hotkey.calls == [("stop", False, False)]
    assert caplog.text.count("Hotkey callback failed") == 1


def test_injected_events(monkeypatch):
    """What reaches Windows: scan codes for real keys, characters as Unicode, and never a real key press."""
    seen = []

    def send_input(count, inputs, _size):
        seen.extend((i.ki.wVk, i.ki.wScan, i.ki.dwFlags) for i in inputs[:count])
        return count

    monkeypatch.setattr(keys, "user32", SimpleNamespace(SendInput=send_input, MapVirtualKeyW=lambda vk, _: vk + 1000))
    assert keys.send_paste()
    assert seen == [(0xA2, 1162, 0), (0x56, 1086, 0), (0x56, 1086, 2), (0xA2, 1162, 2)]
    once, seen[:] = list(seen), []
    monkeypatch.setattr(keys.time, "sleep", lambda _: None)
    keys.send_paste(remote=True)
    assert seen == once
    monkeypatch.setattr(keys.user32, "SendInput", lambda *_: 0)
    assert not keys.send_paste() and not keys.send_paste(remote=True)
    monkeypatch.setattr(keys.user32, "SendInput", send_input)
    seen.clear()
    assert keys.send_character("😀")
    assert seen == [(0, 0xD83D, 4), (0, 0xDE00, 4), (0, 0xD83D, 6), (0, 0xDE00, 6)]


def test_ask_keys_let_go_before_the_next_look_still_count(hotkey):
    hotkey.down = {LCTRL, LALT, LWIN}
    hotkey.ptt._poll()
    assert hotkey.hold() == ["start", "ask", ("stop", True, False)]


def test_without_an_ask_key_nothing_asks(monkeypatch):
    hotkey = Hotkey(monkeypatch, ask="")
    hotkey.hold(LCTRL, LALT)
    assert hotkey.hold() == ["start", ("stop", False, False)]
