# Local Wisper

Hold a hotkey anywhere in Windows, speak, release: clean text is pasted at the cursor.

| Hold | What happens |
|---|---|
| `Ctrl+Alt` | **Dictate.** Whisper writes down what you say on this computer, a model on your own Mac removes the "um"s and fixes punctuation, and the text is pasted. |
| `Ctrl+Alt+Win` | **Ask.** What you say is an instruction ("write a polite decline to this meeting"); the answer is pasted. |
| `Ctrl+Alt+Win` with text selected | **Edit the selection.** Say "make this more formal", "translate to Spanish" or "fix the grammar"; the result replaces the selection. |

(The hotkeys are set in `config.toml` or Settings.)

Dictation adapts to the app you are typing in: casual in Slack or Teams, full sentences and
paragraphs in email, commands and file paths kept verbatim (no trailing period) in code
editors and terminals.

**Hands-free.** For long dictation, double-tap `Ctrl+Alt` (two quick presses) instead of
holding it: recording stays on and you can let go. Press `Ctrl+Alt` once more to stop and
paste, or click the pill's stop or cancel button. Double-tap `Ctrl+Alt+Win` for a hands-free
request. Long dictations work: the text is written down while you talk, so little is left to do
when you stop.

Only the app's name (e.g. "Slack") is sent to the model, never the window
title. Turn it off with `app_aware = false` under `[claude]`.

The selection is read through UI Automation, without keystrokes. Where that is not supported
it is copied with `Ctrl+C` and the clipboard is restored, but never in terminals or code
editors (where `Ctrl+C` would stop a running program) or when the app cannot be identified.
Selections over 20,000 characters are refused. Turn it off with `use_selection = false`.

## Personal dictionary

`%LOCALAPPDATA%\LocalWisper\dictionary.json` holds **words** (names and jargon: Whisper is
primed with them and the clean-up uses their spelling) and **snippets**: say the trigger phrase
("my signature") while dictating and the stored text is inserted exactly. Changes apply to
the next dictation, no restart needed.

A small pill floats at the bottom of the screen and always says what is going on:

| You see | It means |
|---|---|
| Moving bars and your words | The microphone is on: talk |
| Dots | You let go; the text is on its way |
| A tick | The text has been pasted |
| "Didn't hear anything" | The microphone (named on the pill) picked up no sound |
| "Pasted without clean-up" | The Mac did not answer, so the text got simple tidying only. Said once, not every time. If the Mac needs a key or refused it, it says so: put it in Settings > Mac key |
| "Copied, press Ctrl+V to paste" | You moved to another window before the text was ready |
| A red message with **Retry** | It could not be written down. The recording is kept: Retry tries again |
| "The rest is copied" | You switched windows while text was being typed into a remote desktop. Ctrl+V adds the rest |

Recordings that could not be written down are kept, also when you quit or restart: right-click the tray
icon to try them again or forget them. Until then they stay as sound files on this computer, in
`%LOCALAPPDATA%\LocalWisper\unfinished`.

Pressing any other key during the hold cancels, so shortcuts such as `Ctrl+Alt+S` still work.

## Clicking the pill

Hover the pill and it opens into two buttons:

- **Dictate** records hands-free. Click the red stop button (or press the hotkey) to
  transcribe and paste; click the cross to discard.
- **Meeting** starts a meeting recording and opens the Local Wisper window.

Clicking the pill never takes focus away from the app you are typing in.

**Move the pill** by dragging it: on release it snaps to the nearest of six spots (top or
bottom; left, centre or right) on that screen, and stays there after restarts. At the top,
the live text appears below the pill. Tray menu >
**Reset pill position** puts it back at the bottom centre.

## Meetings and the Local Wisper window

Start a meeting from the pill, the tray menu or the window's **Start meeting** button. Your
microphone ("Me") and whatever plays through your speakers ("Others") are transcribed locally
and appear in the window a few seconds after they are spoken. A summary appears after the
first minute and is rewritten as the meeting goes on. When you stop, the model writes the final
notes (title, summary, key points, decisions, action items).

**Calls are noticed for you.** When Zoom, Teams, Webex, Slack, Discord or a browser call
(Google Meet and the like) starts using the microphone, the pill offers "Zoom call · Take
notes?" for 20 seconds. Click **Take notes** to start recording; that recording stops by itself
about 30 seconds after the call app stops using the microphone, and the notes are written as
usual. Turn this off with `auto_detect = false` under `[meeting]` in `config.toml`; the list of
apps is at the top of `local_wisper/detect.py`.

**Ask about your meetings.** Under the notes of any meeting, live or past, type a question
("what did we decide about the launch date?") to get an answer from that meeting's notes and
transcript. The box at the top of the sidebar asks across all saved meetings at once (newest
first, as many as the model can take at once) and links the meetings the answer came from. Answers say
so when the transcripts do not contain the answer.

The window also lists past meetings and your dictation history. Double-click the tray icon
to open it. Meetings are saved as Markdown in `Documents\Meeting Notes`.

- While the speakers are playing, the microphone is ignored so the other side is not
  transcribed twice. With headphones, set `mute_mic_while_others_speak = false` in
  `config.toml` so you are captured even when you talk over someone.
- The other side's voices are labelled **Speaker 1**, **Speaker 2**, … by a small offline
  voice model (NeMo TitaNet, 40 MB, downloaded once into `%LOCALAPPDATA%\LocalWisper\models`,
  runs on the CPU). Labels are a best guess: two similar voices can share a label. Turn off
  with `speakers = false` under `[meeting]`.
- Click any speaker name in the transcript to rename it ("Speaker 1" → "Dana"), live or after
  the meeting. The whole meeting follows, including later lines from that voice and the saved
  notes. Giving two speakers the same name merges them.
- Tell the other participants you are recording.
- The window is served only to this computer (`127.0.0.1`) and needs a per-run token.

## How it fits together

```
hotkey -> microphone -> Whisper (Lemonade, this computer) -> LM Studio (your Mac, over Tailscale) -> paste
```

- Audio never leaves this computer. Only the text goes to the Mac, over your private Tailscale
  network. Nothing goes to a cloud service unless you turn on Claude as a back-up
  (`backup = true` under `[claude]`), which is off. If you do, text also goes to Claude while the Mac
  is still loading its model or is slow to answer, not only when it is switched off.
- If the Mac does not answer in about two seconds, the text is pasted with simple tidying, and the
  Mac is not asked again for a minute, so the next dictation does not wait.
- Set `enabled = false` under `[claude]` to use no language model at all.
- Local Wisper keeps Lemonade running: if it stops, it is started again within about 20 seconds. If that
  fails, it is tried less and less often, at least every five minutes, and at once when you press the hotkey.
  To keep Lemonade closed, quit Local Wisper first.
- If Lemonade does not answer within 30 seconds plus the length of the recording, the recording is kept and you
  can press **Retry**, which waits up to 90 seconds plus that length.
- Lemonade is an OpenAI-compatible server on `http://localhost:13305/v1`, so any other
  tool on this machine can use the same Whisper model:
  `curl http://localhost:13305/v1/audio/transcriptions -F model=Whisper-Large-v3-Turbo -F file=@speech.wav`

## Run

```powershell
.\scripts\startup.ps1            # start now and at every sign-in
.\scripts\startup.ps1 -Remove    # stop and remove from startup
uv run local-wisper              # run in a console instead (logs to the terminal)
uv run local-wisper check        # verify Lemonade, the model, the mic and the Mac
```

Settings are in `config.toml`. Keys live in `.env`: `LM_STUDIO_API_KEY` if LM Studio asks for one, and
`ANTHROPIC_API_KEY` if Claude is the back-up. The log has one line per dictation saying where the time went.
Log and history of everything pasted: `%LOCALAPPDATA%\LocalWisper`.

## Settings and Dictionary

The window has a **Settings** page (also in the tray menu) for the hotkey, language, overlay,
microphone, the Mac, Claude as back-up, meetings, the speech engine and the keys. Saving writes `config.toml`
(comments are kept) and restarts Local Wisper so the change takes effect; it refuses while a
meeting is recording. A new key is written to `.env` and is never shown again, only
"configured" or "not configured"; **Test** asks the model for one word.

The **Dictionary** page holds words the app should spell correctly and snippets
(say a trigger phrase, get the stored text). It is saved in
`%LOCALAPPDATA%\LocalWisper\dictionary.json` and applies from the next dictation, no restart.

## Hebrew

Off by default: `language = "en"` is one quick pass, and the Hebrew model is not loaded. With
`language = "auto"`, each dictation is first transcribed by the standard model. If it
detects Hebrew, the audio is transcribed again by the ivrit.ai Hebrew model
(`Whisper-Large-v3-Turbo-ivrit`, on the GPU). On a FLEURS test set this halved Hebrew errors
(word error rate 39.6% → 19.6%) without hurting English (8%). It adds about 1 s to Hebrew
dictations only. Change or clear the model under Settings > Hebrew model.

## GPU or NPU

Measured on this machine (Ryzen AI MAX+ 388), Whisper-Large-v3-Turbo per request:

| Backend | Time |
|---|---|
| Radeon 8060S (Vulkan) | 0.3–0.6 s |
| NPU, language fixed | 2.0–2.4 s |
| NPU, language auto-detected | about 4 s |

The NPU runs only Whisper's encoder (on a fixed 30-second window); the decoder still runs on
the CPU, so short dictations do not benefit. It also cannot run the Hebrew model. Dictation
therefore stays on the GPU. Meetings, where a few seconds of delay do not matter, can use the
NPU: Settings > Meetings > Meeting engine = NPU (`engine = "npu"` under `[meeting]`). This
needs a fixed meeting language; with "auto", NPU meetings are transcribed as English, and
Hebrew meetings always use the GPU. If the NPU fails, that chunk falls back to the GPU.

To move all of Whisper to the NPU instead (Settings > Speech engine, or a terminal):

```powershell
lemonade config set whispercpp.backend=npu
lemonade unload
```

Use `whispercpp.backend=vulkan` to switch back.

## Limits

- It cannot paste into windows running as administrator unless Local Wisper is also started as administrator.
- The clipboard is used to paste and restored afterwards, pictures and files included (up to 64 MB).

## Tests

`uv run pytest` runs everything in about a minute. The tests use no microphone, no models and no network.
