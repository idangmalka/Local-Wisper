# Local Wisper

Hold a hotkey anywhere in Windows, speak, release: clean text is pasted at the cursor.

| Hold | What happens |
|---|---|
| `Ctrl+Win` | **Dictate.** Whisper transcribes locally, Claude Haiku removes filler words and fixes punctuation, the text is pasted. |
| `Ctrl+Win+Alt` | **Ask Claude.** What you say is an instruction ("write a polite decline to this meeting"); Claude's answer is pasted. |
| `Ctrl+Win+Alt` with text selected | **Edit the selection.** Say "make this more formal", "translate to English" or "fix the grammar"; the result replaces the selection. |

Dictation adapts to the app you are typing in: casual in Slack or Teams, full sentences and
paragraphs in email, commands and file paths kept verbatim (no trailing period) in code
editors and terminals.

**Hands-free.** For long dictation, double-tap `Ctrl+Win` (two quick presses) instead of
holding it: recording stays on and you can let go. Press `Ctrl+Win` once more to stop and
paste, or click the pill's stop or cancel button. Double-tap `Ctrl+Win+Alt` for a hands-free
request to Claude. Long dictations work: the pill previews the last few seconds, and the whole
recording is transcribed and polished when you stop.

Only the app's name (e.g. "Slack") is sent to Claude, never the window
title. Turn it off with `app_aware = false` under `[claude]`.

The selection is read through UI Automation, without keystrokes. Where that is not supported
it is copied with `Ctrl+C` and the clipboard is restored, but never in terminals or code
editors (where `Ctrl+C` would stop a running program) or when the app cannot be identified.
Selections over 20,000 characters are refused. Turn it off with `use_selection = false`.

## Personal dictionary

`%LOCALAPPDATA%\LocalWisper\dictionary.json` holds **words** (names and jargon: Whisper is
primed with them and Claude uses their spelling) and **snippets**: say the trigger phrase
("my signature") while dictating and the stored text is inserted exactly. Changes apply to
the next dictation, no restart needed.

A small pill floats at the bottom of the screen. While you hold the hotkey it shows level
bars and the words as you speak them; the polished text is pasted when you release. Pressing
any other key during the hold cancels, so shortcuts like `Ctrl+Win+D` still work.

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
first minute and is rewritten as the meeting goes on. When you stop, Claude writes the final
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
first, up to about 300,000 characters) and links the meetings the answer came from. Answers say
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
hotkey -> microphone -> Lemonade Server (Whisper-Large-v3-Turbo, local) -> Claude Haiku -> paste
```

- Audio never leaves the machine. Only the transcribed text goes to the Claude API.
- If Claude is unreachable, the raw transcript is pasted instead. Set `enabled = false`
  under `[claude]` in `config.toml` to run fully offline.
- Lemonade is an OpenAI-compatible server on `http://localhost:13305/v1`, so any other
  tool on this machine can use the same Whisper model:
  `curl http://localhost:13305/v1/audio/transcriptions -F model=Whisper-Large-v3-Turbo -F file=@speech.wav`

## Run

```powershell
.\scripts\startup.ps1            # start now and at every sign-in
.\scripts\startup.ps1 -Remove    # stop and remove from startup
uv run local-wisper              # run in a console instead (logs to the terminal)
uv run local-wisper check        # verify Lemonade, the model, the mic and the API key
```

API keys live in `.env`. `NVIDIA_API_KEY=...` is used first (`nvidia_model` in `config.toml`,
then `nvidia_fallback_model`); `ANTHROPIC_API_KEY=...` is the back-up whenever there is no
NVIDIA key or both NVIDIA models fail. `uv run python scripts/test_nvidia.py [model]` sends
one test message to NVIDIA. Settings are in `config.toml`.
Log and history of everything pasted: `%LOCALAPPDATA%\LocalWisper`.

## Settings and Dictionary

The window has a **Settings** page (also in the tray menu) for the hotkey, language, overlay,
Claude options, meetings, the speech engine and the API key. Saving writes `config.toml`
(comments are kept) and restarts Local Wisper so the change takes effect; it refuses while a
meeting is recording. A new API key is written to `.env` and is never shown again, only
"configured" or "not configured"; **Test** makes one short Claude call.

The **Dictionary** page holds words Whisper and Claude should spell correctly and snippets
(say a trigger phrase, get the stored text). It is saved in
`%LOCALAPPDATA%\LocalWisper\dictionary.json` and applies from the next dictation, no restart.

## Hebrew

With `language = "auto"`, each dictation is first transcribed by the standard model. If it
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
- The clipboard is used to paste and restored afterwards; a copied image or file is not restored.
