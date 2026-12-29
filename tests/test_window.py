"""The page of the window in a real browser: the button that writes notes again, and what stays up to date by itself."""

import time

import pytest

import browser as browser_module
from local_wisper import pieces
from pretend import me, wait
from test_notes_again import NEW, NEW_NOTES, NOTES, OLD, OTHER, begin, meeting, save

pytestmark = pytest.mark.skipif(browser_module.EDGE is None, reason="Microsoft Edge is not installed")
AGAIN = "document.querySelector('#again')"
FREE = f"{AGAIN} && !{AGAIN}.disabled"


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    made = browser_module.Browser(tmp_path_factory.mktemp("edge"))
    yield made
    made.close()


@pytest.fixture
def m(meetings):
    made = meetings()
    made.mac.notes = NEW
    yield made
    made.mac.gate.set()


@pytest.fixture
def look(browser, m):
    """Open a window on a meeting."""
    pages = []

    def look(meeting_id=OLD, **size):
        page = browser.open(f"http://127.0.0.1:{m.app.hub.port}/#{meeting_id.replace(' ', '%20')}", **size)
        pages.append(page)
        page.until(AGAIN if meeting_id != "live" else "document.querySelector('#notes')")
        return page

    yield look
    errors = [error for page in pages for error in page.errors]
    for page in pages:
        page.close()
    assert not errors


def test_the_button_writes_the_notes_again_once_however_often_it_is_clicked(m, look):
    save(m)
    page = look()
    assert page.text("#again") == "Write notes again" and "books a room" in page.text("#notes")
    m.mac.gate.clear()
    page.click("#again", times=3)
    page.until(f"{AGAIN}.disabled && {AGAIN}.textContent === 'Writing notes…'")
    page.until("document.querySelector('#nav').innerText.includes('Writing notes…')")
    wait(lambda: m.mac.asked)
    page.click("#again")
    page.click("#askInput")
    page.type("half a question")
    m.mac.gate.set()
    page.until(f"{FREE} && document.querySelector('#title').textContent === 'Room for the launch'")
    page.until("document.querySelector('#againMsg').textContent === 'The new notes are ready.'")
    assert "needs a room" in page.text("#notes") and len(m.mac.asked) == 1
    assert page.js("document.querySelector('#askInput').value") == "half a question"
    assert m.app.saved_meetings.job["number"] == 1


def test_the_window_says_why_it_failed_and_the_button_works_again(m, look):
    save(m, meeting(notes=""))
    m.mac.on = False
    page = look()
    assert page.text("#again") == "Write notes"
    page.click("#again")
    page.until("document.querySelector('#againMsg').textContent.includes(\"Your Mac isn't answering\")")
    m.mac.on = True
    page.click("#again")
    page.until("document.querySelector('#notes').innerText.includes('needs a room')")


def test_another_window_shows_and_copies_the_new_notes_too(m, look):
    """Also when it missed how the job ended, because another one began right after it."""
    path = save(m)
    save(m, name=OTHER)
    page = look()
    page.js("navigator.clipboard.writeText = (text) => { window.copied = text; }")
    page.js("window.realFetch = fetch; window.fetch = () => new Promise(() => {}); 0")  # as if asleep
    time.sleep(1.1)  # its last question has been answered
    for name in (OLD, OTHER):
        m.write_again(name)
        wait(lambda: not m.app.saved_meetings.writing, 10)
    m.name(OLD, "Dana", "Eve")
    page.js("window.fetch = window.realFetch; poll(); 0")
    page.until("document.querySelector('#notes').innerText.includes('Eve books it')")
    assert page.text("#title") == "Room for the launch" and "Eve" in page.text("#transcript")
    page.click("#copy")
    assert page.js("window.copied") == NEW_NOTES.replace("Dana", "Eve") and page.text("#copy") == "Copied"
    path.write_text(meeting(notes="Typed by hand."), encoding="utf-8")
    page.until("document.querySelector('#notes').innerText.includes('Typed by hand.')")
    assert page.text("#copy") == "Copy notes"


def test_a_name_being_typed_stays_when_the_notes_change(m, look):
    save(m)
    page = look()
    begin(m)
    page.click(".who[data-who='Dana']")
    page.type("Ev")
    m.mac.gate.set()
    page.until("document.querySelector('#notes').innerText.includes('needs a room')")
    assert page.js("document.querySelector('.rename').value") == "Ev"


def test_a_late_answer_does_not_replace_the_notes_of_a_live_meeting(m, look):
    save(m)
    m.start()
    m.room.play(me("the budget is too high"))
    page = look("live")
    page.until("document.querySelector('.item[data-id=\"live\"]')")
    page.click(f".item[data-id='{OLD}']")
    page.until(AGAIN)
    # Hold the next answer about the saved meeting back until the live one is on the page.
    page.js("""window.realFetch = fetch; window.held = null;
        window.fetch = (path, more) => path.startsWith('/api/meeting?') ? realFetch(path, more).then((r) =>
            new Promise((go) => { window.held = () => go(r); })) : realFetch(path, more); 0""")
    m.write_again(OLD)
    page.until("window.held")
    page.click(".item[data-id='live']")
    page.until("shown === 'live'")
    page.js("window.held(); 0")
    time.sleep(0.2)
    assert "needs a room" not in page.text("main") and page.text("#title") == "Live meeting"


def test_a_meeting_that_is_slow_to_open_does_not_end_up_on_the_page_of_another(m, look):
    save(m)
    save(m, meeting(title="Another one"), name=OTHER)
    page = look()
    page.js("""window.realFetch = fetch; window.asked = 0; window.go = null;
        window.fetch = (path, more) => path.startsWith('/api/meeting?') && !window.asked++ ?
            new Promise((go) => { window.go = () => go(realFetch(path, more)); }) : realFetch(path, more); 0""")
    page.click(f".item[data-id='{OTHER}']")
    page.until("window.go")
    time.sleep(1.3)  # the window asks how things are meanwhile
    assert page.text("#title") == "Old plans"  # still whole: its buttons belong to that meeting
    page.js("window.go(); 0")
    page.until("document.querySelector('#title').textContent === 'Another one'")


@pytest.mark.parametrize("width", [1180, 640, 560])
def test_the_title_and_the_buttons_fit(m, look, width):
    save(m, meeting(title="Planning the launch and the rehearsal", notes=NOTES))
    page = look(width=width, height=780)
    title, *buttons = page.js("""[document.querySelector('#title'), ...document.querySelectorAll('header button')]
        .map((e) => { const r = e.getBoundingClientRect(); return [r.left, r.right, r.width, r.height]; })""")
    assert len(buttons) == 3 and all(left >= 0 and right <= width for left, right, *_rest in (title, *buttons))
    assert title[2] >= 250 and title[3] < 90  # at most three lines


def test_the_length_of_a_live_meeting_does_not_follow_the_clock(m, look):
    m.start()
    m.room.play(me("we start now", at=0.3), rest=60)
    m.clock.change(3600, 0)
    m.room.play(me("and go on", at=0.3), rest=60)
    page = look("live")
    page.until("/Recording · 02:/.test(document.querySelector('#sub').textContent)")
    assert "02:" in page.text("#nav")
    m.stop()


# --- pieces that could not be written down ---


def lose_pieces(m, *words):
    """A meeting in which these remarks of the owner could not be written down. Returns its id."""
    m.engine.fails = lambda said: any(remark in said for remark in words)
    m.start()
    for remark in ("good morning shall we begin", "the budget is too high", "the launch is on Monday"):
        m.room.play(me(remark), rest=6)
    m.stop()
    m.engine.fails = lambda said: False
    return m.files()[-1].name


def test_the_window_says_how_many_pieces_are_missing(m, look):
    m.engine.fails = lambda said: "budget" in said or "launch" in said
    m.start()
    m.room.play(me("the budget is too high"), rest=6)
    page = look("live")
    page.until("document.querySelector('#piecesMsg').textContent === '1 piece of this meeting is not written down. The sound is kept. You can try again when the meeting is over.'")
    m.room.play(me("the launch is on Monday"), rest=6)
    m.stop()
    page.until("document.querySelector('#again') && document.querySelector('#piecesMsg').textContent.startsWith('2 pieces of this meeting are')")
    assert "2 pieces missing" in page.text("#nav")
    save(m)
    page.until("document.querySelector('#nav').innerText.includes('Old plans')")
    page.click(f".item[data-id='{OLD}']")
    page.until("document.querySelector('#title').textContent === 'Old plans'")
    assert page.js("document.querySelector('#tryPieces').hidden")
    assert page.text("#piecesMsg") == "" and page.js("document.querySelector('#pieces').offsetHeight") == 0


LINE, TRY = "document.querySelector('#piecesMsg').textContent", "document.querySelector('#tryPieces')"


def test_one_button_tries_the_missing_pieces_again_with_progress_and_a_result(m, look):
    name = lose_pieces(m, "budget", "launch")
    page = look(name)
    page.until(f"{LINE} === '2 pieces of this meeting are not written down. The sound is kept.' && {TRY}.textContent === 'Try again'")
    m.engine.gate.clear()
    page.click("#tryPieces", times=3)
    page.until(f"{TRY}.ariaDisabled === 'true' && {TRY}.textContent === 'Piece 1 of 2…' && {LINE}.startsWith('Writing down the missing pieces.')")
    page.until("document.querySelector('#nav').innerText.includes('Trying missing pieces…')")
    m.engine.gate.set()
    page.until(f"{LINE}.startsWith('2 pieces are now in the transcript.') && {TRY}.hidden")
    page.until("document.querySelector('#transcript').innerText.includes('the budget is too high')")
    assert page.js("document.querySelector('#piecesMsg').className") == "msg good"
    assert "missing" not in page.text("#nav") and m.app.saved_meetings.pieces_job["number"] == 1


def test_after_the_notes_are_written_again_the_window_no_longer_asks_for_it(m, look):
    page = look(lose_pieces(m, "budget"))
    page.until(f"!{TRY}.hidden")
    page.click("#tryPieces")
    page.until(f"{LINE} === '1 piece is now in the transcript. The notes did not change: have them written again to include this.'")
    page.click("#again")
    page.until(f"{LINE} === '1 piece is now in the transcript.'")


def test_the_window_does_not_go_on_saying_that_the_sound_cannot_be_reached(m, look, monkeypatch):
    name, real = lose_pieces(m, "budget"), pieces.kept
    monkeypatch.setattr(pieces, "kept", lambda: (_ for _ in ()).throw(PermissionError("no rights")))
    page = look(name)
    page.until("document.querySelector('#gap').textContent.includes(\"can't be reached\")")
    assert page.js(f"{TRY}.hidden")
    monkeypatch.setattr(pieces, "kept", real)
    page.until(f"document.querySelector('#gap').textContent === '' && !{TRY}.hidden")


def test_with_the_keyboard_a_failure_says_why_and_the_button_works_again(m, look):
    name = lose_pieces(m, "budget")
    m.engine.fails = lambda said: True
    page = look(name)
    page.until(f"!{TRY}.hidden")
    page.js("document.querySelector('#file').focus()")
    for kind in ("keyDown", "keyUp"):
        page.ask("Input.dispatchKeyEvent", type=kind, key="Tab", code="Tab", windowsVirtualKeyCode=9)
    assert page.js("document.activeElement.id") == "tryPieces"

    def press():
        page.ask("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter", windowsVirtualKeyCode=13, text="\r")
        page.ask("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter", windowsVirtualKeyCode=13)

    press()
    page.until(f"{LINE} === '1 piece is still not written down. Speech engine had a problem. The sound is kept.'")
    assert page.js("document.querySelector('#piecesMsg').className") == "msg bad" and page.text("#tryPieces") == "Try again"
    m.engine.fails = lambda said: False
    assert page.js("document.activeElement.id") == "tryPieces"  # still there for the next Enter
    press()
    page.until(f"{LINE}.startsWith('1 piece is now in the transcript.')")


def test_the_button_goes_when_the_sound_is_deleted_after_90_days(m, look):
    name = lose_pieces(m, "budget")
    page = look(name)
    page.until(f"!{TRY}.hidden")
    m.clock.move(92 * 86400)
    m.app.saved_meetings.delete_old_pieces(m.clock.time() - 91 * 86400, lambda: False)
    page.until(f"{TRY}.hidden && document.querySelector('#gap').textContent.includes('its sound is gone')")
    assert page.text("#piecesMsg") == "" and "missing" not in page.text("#nav")


def test_the_window_says_why_pieces_cannot_be_tried_now(m, look):
    name = lose_pieces(m, "budget")
    page = look(name)
    page.until(f"!{TRY}.hidden")
    m.start()
    page.until("document.querySelector('.item[data-id=\"live\"]') && shown === 'live'")
    page.click(f".item[data-id='{name}']")
    page.until(f"{TRY} && !{TRY}.hidden")
    page.click("#tryPieces")
    page.until(f"{LINE}.startsWith('A meeting is being recorded')")
    assert page.js(f"{TRY}.ariaDisabled") == "false" and m.app.saved_meetings.pieces_job is None


@pytest.mark.parametrize("width", [1180, 640, 560])
def test_the_line_about_the_pieces_and_its_button_fit(m, look, width):
    page = look(lose_pieces(m, "budget"), width=width)
    page.until(f"!{TRY}.hidden")
    (left, right, height), (from_, to, high) = page.js("""['#piecesMsg', '#tryPieces'].map((css) => {
        const r = document.querySelector(css).getBoundingClientRect(); return [r.left, r.right, r.height]; })""")
    assert 0 <= left < right <= width and 0 <= from_ < to <= width and height < 70 and high < 50
    assert page.js("document.documentElement.scrollWidth") <= width
