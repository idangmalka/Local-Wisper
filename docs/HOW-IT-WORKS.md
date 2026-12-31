# How it works

```
hotkey -> microphone -> speech engine (this PC) -> clean-up (the Mac) -> check -> paste
```

## A dictation, step by step

1. **Hotkey** (`keys.py`) starts a recording. The app also wakes the speech engine and the Mac's model, so they are ready
   when you let go.
2. **Microphone** (`audio.py`) records, plus 0.15 seconds after you let go, so the last word is whole.
3. **Speech engine** (`stt.py`, `live.py`): Whisper, run by Lemonade on the PC's graphics chip. Text is written down while
   you talk, so little is left at the end.
4. **Clean-up** (`brain.py`, `lmstudio.py`): the model on the Mac removes "um"s, fixes punctuation and fits the style to
   the app in front. It gets that app's name, never the window title.
5. **Check** (`faithful.py`, `corrections.py`): a clean-up that fails a word-by-word check is
   refused ([why, and what it misses](adr/0002-refuse-clean-up-that-changes-words.md)). The text then gets simple tidying (`tidy.py`).
6. **Paste** (`deliver.py`, `clipboard.py`): the text goes to the window that was in front when you let go, and your own
   clipboard comes back (up to 64 MB). If another window is in front by then, the text stays on the clipboard. In a remote desktop
   it is typed instead, because the other computer's clipboard lags behind, unless it is over 4,000 characters or has
   characters your keyboard layout lacks.

`app.py` joins these together. A **request** goes the same way, without the check. The selected text is read through
Windows (`context.py`). If that fails, it is copied with `Ctrl+C`, but not in the terminals, code editors and
remote desktops listed in that file, where it could stop a program or return old text. A terminal missing from the list is
not protected: add it. A selection of over 20,000 characters is refused.

## Meetings

- `detect.py` sees which program is using the microphone, and the pill offers to take notes. The list of call apps is in
  that file. Every call is offered once. If it starts while the last meeting's notes are being written, the offer comes when
  they are done, if the call still goes on. The offer stays for 20 seconds on
  the screen, so not behind a dictation, or until the call ends. Every call app has its own call, which is over 30 seconds
  after it let go of the microphone. So a next call in the same app within 30 seconds counts as the same call, and is not
  offered. If two apps use the microphone at once, the second is offered when the first lets go, or at
  once if the first was turned down, ignored or recorded. A recording started
  from an offer stops when no call app has used the microphone for 30 seconds: it goes on while, for example, a browser
  still holds it.
- `meeting.py` records the microphone ("Me") and the speakers (everyone else) separately, and writes them down in pieces of
  about 5 to 22 seconds. Speech without a pause is cut when 22 seconds are waiting, and the last 3 of them go with the
  next piece, so that the end is not a piece too short to write down. Each line is saved as it comes. Pieces with less
  than about a second of sound, with only clicks shorter than 0.07 seconds each, or with only a stock phrase such as
  "okay" or "thank you", are left out: Whisper invents those from noise. The notes are renewed while the meeting goes on
  and written once more at the end.
- The microphone is the one chosen in Settings, found as in dictation: the first in Windows' list with that text in its
  name. Of two with the same name both take the first, but the two sound libraries may list
  them in another order, so that can be a different one. If it isn't connected or doesn't open, the Windows default is
  recorded. The pill says which one that is, with a sound, and keeps showing "Other microphone" beside the clock. The window
  and the saved file say it too. If the chosen one comes back, it is used from the next meeting on.
- While sound plays through the speakers, the microphone is ignored, so nobody is written down twice (`echo.py`). Just
  after that it can still hear them. From their speech the app learns how much later that is, and leaves out only the
  moments that sound like them, so a quick answer keeps its start. What it can't tell apart is kept, but in the first
  second it is no line without something that is clearly not the speakers. If this ever fails, the microphone goes on
  without it. What you say while the speakers play is left out. With headphones, turn this off in Settings.
- Not guaranteed, when you use speakers:
  - If the microphone hears them late, as with Bluetooth, and you answer before that sound has ended, the louder of the two
    counts: their last word can end up in your line, or a softly spoken first word of yours can be lost. If it hears them
    early and they begin right after your last word, the start of their first word can end up in your line.
  - Before the app has heard enough of them to learn the delay, or just after the delay changed, the end of their words can
    end up in your line. A single word is often enough to notice a change.
  - If the microphone hears them more than 0.6 seconds late, or the times of the two recordings change against each other,
    the end of what they say can end up as "Me".
  - In a room with steady loud noise, that noise can still give a made-up line in a pause of a second or more. With a
    steady hum just under the level that counts as sound, clicks can give one too.
  - A short last word after a pause can fall in a piece of its own, and is then left out with the pieces of less than about
    a second.
- If the microphone or the speakers can't be recorded, also right at the start, the pill says which with a sound and keeps
  showing it beside the clock. The other side goes on. The window and the saved file say what is missing and from when.
  Without the speakers, the microphone may still hear the other side, whose words are then written down as "Me".
  It is not tried again: stop, and start a new meeting. If both fail, the meeting ends and its notes are written. A
  microphone that is only muted, or that Windows no longer uses by default, is not noticed.
- A piece the speech engine can't write down is kept as sound on the PC, in the app's data folder and never next to the
  notes (`pieces.py`). Pieces that were written down are not kept. The transcript has a line where the piece is missing,
  such as `_[10:04:12] Me: not written down (piece 20260302-100412-250000-me)_`, and the window says how many there are. That
  code is all that ties the sound to its place, so the piece stays with its meeting if the file gets another name. Don't
  change the code. Without that line in the transcript nothing is filled in: the sound is kept until it is too old, and
  the meeting that has the file name it was saved for says so. If a deleted file comes back, its pieces count again.
- If the sound can't be saved either, for example on a full disk, that piece is lost and the meeting goes on. The pill
  says so once, and the window, the transcript and the message at the end say it too. The same goes for a piece that was
  being saved when the app crashed. Sound that was still waiting for the speech engine at a crash is lost without a line.
- **Try again**, on a meeting with missing pieces in the window, has them written down by the same speech engine, one by one
  (`saved_meetings.py`). The words replace the line about the piece, as "Me" or "Others", or the name you gave that side:
  the voices can't be told apart any more. Nothing else in the file changes, also not the notes: have those written again
  after it. For a piece without speech the line just goes. What fails again stays.
  - Below the words comes `<!-- piece 20260302-100412-250000-me -->`, which the window and Markdown readers don't show.
    It is the proof that the words were saved. The sound is deleted only when a transcript on the disk has that and none
    still has the line about the missing piece. While any transcript can't be read, no sound is deleted: that is done after
    a later try or at the next start. So no piece is lost or written twice after a crash or **Quit** halfway.
  - A dictation goes first: from the moment you press the hotkey, the piece at the speech engine is let go, and it starts
    again from its beginning after the dictation. Dictations without a pause keep a piece waiting as long as they go on.
  - A meeting goes first too: while one is recorded or its notes are written, trying again is refused or stops at
    once. Of one meeting, new notes and missing pieces take turns.
  - It goes on with the window closed; Windows then says how it ended. It stops after two pieces in a row without an
    answer from the speech engine, or three with the same error. Pieces that failed most often come last the next time.
- Every meeting gets a file of its own, named after the minute it began. A second one in that minute is
  `2026-03-02 1000 (2) meeting.md`. An existing file is never written over.
- **Write notes again**, on a saved meeting in the window, has the notes and the title written anew from the transcript, for
  example when the Mac was off (`saved_meetings.py`). The button says "Write notes" if there are none. The transcript, times,
  speaker names and what the file says about the recording stay. Only finished notes go into the file, all at once, so after a
  failure or a crash it is as it was. This is done for one meeting at a time, and goes on with the window closed; Windows then
  says how it ended. **Quit** does not wait for it: the old notes stay. If a speaker is renamed meanwhile, the notes are written once more with
  the new name. A title typed in the file meanwhile stays. If anything else in the file was changed, or the file is gone, the
  new notes are not saved. Nor are they written if the file was edited so that it isn't clear where the transcript starts. It
  is given up if the Mac and Claude leave one request unanswered for 11 minutes.
- `diarize.py` tells the other voices apart on the PC. It is a best guess. Its 40 MB model is downloaded once.
- `meeting_qa.py` answers questions about one meeting or all of them, newest first, as many as fit.

## The window and the pill

- `hub.py` and `hub.html` are the window: a page served only to this PC, with a new secret for every run. Saving changed
  settings restarts the app, and is refused during a meeting, while notes are being written and while missing pieces are
  being tried again. It shows the latest 300 entries of the history.
- `overlay.py` and `pill_draw.py` are the pill. It never takes the focus from the app you type in.

## What leaves the PC

| What | Where |
|---|---|
| Sound | Nowhere |
| Dictated text, with the app's name and your dictionary's words and trigger phrases | The Mac |
| Requests, with the app's name and the selected text, and the clipboard only if you turn that on | The Mac |
| Meeting transcripts and notes, with your questions about them | The Mac |
| All of that text, if Claude is turned on as a back-up and the Mac gives no usable answer for any reason, also while it is loading | Anthropic |

[Why the Mac](adr/0001-clean-up-on-the-owners-mac.md). The stored text of a snippet is put in on the PC after the clean-up.

## Where things are kept

| What | Where |
|---|---|
| History, dictionary, log, pill position, sounds, speaker model, date of the last look for old data | `%LOCALAPPDATA%\LocalWisper` |
| Failed recordings | `%LOCALAPPDATA%\LocalWisper\unfinished`, from the moment they fail until their text has arrived or you choose "Forget failed recordings". After a restart they wait in the tray menu, and are never pasted by themselves. A file that another program has open when it should be deleted gets an empty `.gone` file beside it, so that it is deleted later, also after a restart. If the disk cannot be written, they stay in memory, and the next failure or **Quit** tries to save them again |
| Meetings, as Markdown with transcript and notes | `Documents\Meeting Notes`, or the folder in Settings. If that cannot be written: `%LOCALAPPDATA%\LocalWisper` |
| Failed pieces of meetings | `%LOCALAPPDATA%\LocalWisper\unfinished-meetings`, from the moment they fail until their words are saved. The name of each file says when the piece began, its side and its meeting |
| Settings and keys | `config.toml` and `.env` in the program's folder |

All of this is private, and the app does not encrypt it.

## What is deleted after 90 days

`old_data.py` deletes three things by itself, and nothing else. Meetings, the dictionary, settings, the log and files with
another name stay.

| What | Its age comes from |
|---|---|
| Entries of the history | The `time` in the entry |
| Failed recordings, with their `.tmp` and `.gone` files | The date in the file's name, which is when the recording was made. For one that could not be saved: the same date in memory |
| Failed pieces of meetings, with their `.tmp` files, also if no transcript has a line about them | The date in the file's name, which is when the piece began |

- The date Windows gives a file is never used. Without a date that can be read, or with one in the future, a thing is kept.
- **26 hours extra:** a thing goes once it is 90 days and 26 hours old. The dates have no time zone, and two time zones
  differ by at most 26 hours.
- Only files with exactly a name that the app gives are deleted. A copy with another name stays, also if the app offers it.
- The app looks when it starts and then every hour that the PC is on, in the background. So after sleep it looks within
  an hour.
- **A wrong clock:** time that the app can't account for never counts as age. Such a gap is saved with its size. For 90 days
  and 26 hours after it, things must look older by the size of all those gaps before they go. By then, everything that was
  made before the gap really is that old.
  - **While the app runs,** the clock is held against the time that really went by, at every look and also at the moment that a
    history entry, a failed recording or a failed piece gets its date. A difference of more than 10 minutes is a gap. A look
    that is under way stops, before the next file and right before the history is replaced.
  - **At a start,** before anything can get a date, the clock is held against the last date. If it is earlier, or more than 3
    days later, the difference is a gap: a holiday looks the same as a clock that was put right. So after a holiday of 14
    days, things stay up to 14 days longer. Being closed for less than 3 days counts as time gone by.
  - The last date and the gaps are in `clock.json`, in the data folder. Without that file, the newest entry of the history is the
    last date. If the file is damaged or can't be read, or there is no such entry, the last date is 1970: so nothing goes for
    90 days and 26 hours. While the file can't be written, nothing is deleted. A dictation is saved and pasted all the same.
- **Known limits:**
  - At a start, a clock that is wrong by at most 3 days is believed, and while the app runs, one that is off by 10 minutes. So
    each time that such a clock is put right while the app is closed, things can go up to 3 days too early.
  - Dates from before the first run of this version are taken as they are, and so is the newest entry of the history if
    `clock.json` was deleted: the gaps that were in it are forgotten then.
  - A clock that goes wrong is not noticed if `clock.json` can't be written from then until the app closes, and the date at the
    next start is right again. The same goes if the file is missing at a start and can't be written then, with a wrong clock.
  - If the app is mostly closed for more than 3 days at a time, that time never counts, so things stay much longer.
  - While a look deletes entries of the history, a dictation can wait for a moment to add its own: 14 ms with 100,000
    entries (35 MB), and about 2 ms more if another one was added just before.
  - Two copies of the app at the same time, and folders that were replaced by links, are not taken into account.
- The new history is written beside the old one and replaces it in one step, so after a crash or on a full disk it is whole.
  An entry added meanwhile is in it.
- A recording or piece that is being tried again stays until that is over.
- The transcript keeps its line about a deleted piece. The window says that its sound is gone, and no longer offers to try
  it again.

## When something is slow or off

- **The Mac:** a dictation waits 2 seconds, plus 1 second for every 250 characters, and less while the model is still
  loading. Then it gets simple tidying. After that the Mac is left alone for up to a minute, unless it answers sooner.
- **The speech engine:** the app looks every 20 seconds, and at every press, whether Lemonade is running, and starts it if
  not. After failures it tries less often, at least every five minutes. A dictation waits at most 30 seconds plus its own
  length, then it is saved and you can press Retry, which waits up to 90 seconds plus that length.

## Languages and chips

- **English** is one quick pass. With `language = "auto"`, each recording takes about twice as long, and Hebrew is written
  down again by a Hebrew model.
- **Graphics chip or NPU:** dictation uses the graphics chip, which took 0.3 to 0.6 seconds against 2.0 to 2.4 on the NPU.
  Meetings can use the NPU if their language is fixed. With "auto" they are written down as English there. Hebrew uses the
  graphics chip as long as a Hebrew model is set. A piece that fails on the NPU is tried on the graphics chip.
- **Lemonade is shared:** switching the speech engine in Settings changes it for every program that uses Lemonade.
