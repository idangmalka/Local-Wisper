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
  that file.
- `meeting.py` records the microphone ("Me") and the speakers (everyone else) separately, and writes them down in pieces of
  about 5 to 22 seconds. Speech without a pause is cut when 22 seconds are waiting, and the last 3 of them go with the
  next piece, so that the end is not a piece too short to write down. Each line is saved as it comes. Pieces with less
  than about a second of sound, with only clicks shorter than 0.07 seconds each, or with only a stock phrase such as
  "okay" or "thank you", are left out: Whisper invents those from noise. The notes are renewed while the meeting goes on
  and written once more at the end.
- While sound plays through the speakers, the microphone is ignored, so nobody is written down twice (`echo.py`). Just
  after that it can still hear them. From their speech the app learns how much later that is, and leaves out only the
  moments that sound like them, so a quick answer keeps its start. What it can't tell apart is kept, but in the first
  second it is no line without something that is clearly not the speakers. If this ever fails, the microphone goes on
  without it. What you say while the speakers play is left out. With headphones, turn this off in Settings.
- Not guaranteed, when you use speakers:
  - If the microphone hears them late, as with Bluetooth, and you answer before that sound has ended, the louder of the two
    counts: their last word can end up in your line, or a softly spoken first word of yours can be lost. If it hears them early and they begin right after your last
    word, the start of their first word can end up in your line.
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
- Every meeting gets a file of its own, named after the minute it began. A second one in that minute is
  `2026-03-02 1000 (2) meeting.md`. An existing file is never written over.
- `diarize.py` tells the other voices apart on the PC. It is a best guess. Its 40 MB model is downloaded once.
- `meeting_qa.py` answers questions about one meeting or all of them, newest first, as many as fit.

## The window and the pill

- `hub.py` and `hub.html` are the window: a page served only to this PC, with a new secret for every run. Saving changed
  settings restarts the app, and is refused during a meeting. It shows the latest 300 entries of the history.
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
| History, dictionary, log, pill position, sounds, speaker model | `%LOCALAPPDATA%\LocalWisper` |
| Failed recordings | In memory while the app runs. **Quit** saves them in `%LOCALAPPDATA%\LocalWisper\unfinished`; a crash or forced stop loses them |
| Meetings, as Markdown with transcript and notes | `Documents\Meeting Notes`, or the folder in Settings. If that cannot be written: `%LOCALAPPDATA%\LocalWisper` |
| Settings and keys | `config.toml` and `.env` in the program's folder |

All of this is private, and the app does not encrypt it.

## When something is slow or off

- **The Mac:** a dictation waits 2 seconds, plus 1 second for every 250 characters, and less while the model is still
  loading. Then it gets simple tidying. After that the Mac is left alone for up to a minute, unless it answers sooner.
- **The speech engine:** the app looks every 20 seconds, and at every press, whether Lemonade is running, and starts it if
  not. After failures it tries less often, at least every five minutes. A dictation waits at most 30 seconds plus its own
  length, then it is kept and you can press Retry, which waits up to 90 seconds plus that length.

## Languages and chips

- **English** is one quick pass. With `language = "auto"`, each recording takes about twice as long, and Hebrew is written
  down again by a Hebrew model.
- **Graphics chip or NPU:** dictation uses the graphics chip, which took 0.3 to 0.6 seconds against 2.0 to 2.4 on the NPU.
  Meetings can use the NPU if their language is fixed. With "auto" they are written down as English there. Hebrew uses the
  graphics chip as long as a Hebrew model is set. A piece that fails on the NPU is tried on the graphics chip.
- **Lemonade is shared:** switching the speech engine in Settings changes it for every program that uses Lemonade.
