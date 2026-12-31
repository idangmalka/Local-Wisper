# Local Wisper

Hold a hotkey anywhere in Windows, speak, and let go: clean text appears at the cursor. It also records meetings and
writes their notes.

It is made for one person: its owner, on their own Windows PC, with their own Mac doing the clean-up. There is no
installer. What the first finished version must do is in [docs/FINISH-LINE.md](docs/FINISH-LINE.md).

## Use it

| Do this | What happens |
|---|---|
| Hold `Ctrl+Alt`, speak, let go | **Dictation**: the text is pasted |
| Double-tap `Ctrl+Alt`, speak, press it once more | The same, hands-free |
| Hold `Ctrl+Alt+Win` and say what you want | **Request**: the answer is pasted |
| Select text, hold `Ctrl+Alt+Win`, say what to change | The result replaces the selection |
| Hover over the pill and click **Meeting** | A meeting is recorded, and its notes are written when you stop |
| Click the tray icon | The window: meetings, questions about them, history, dictionary and settings |

- Another key pressed in the first second of holding the hotkey cancels the recording, so shortcuts such as `Ctrl+Alt+S`
  still work. After that second, other keys are ignored.
- Drag the pill to move it to one of six spots on the screen.
- When a call starts, the pill offers to take notes. A recording started from that offer stops by itself about 30 seconds
  after the call ends.
- Click a speaker's name in a transcript to rename it.
- Tell the other people in a meeting that you are recording.

The words used here are explained in [GLOSSARY.md](GLOSSARY.md). For messages and problems, see
[docs/RUNBOOK.md](docs/RUNBOOK.md#common-problems).

## Run it

You need:

- [uv](https://docs.astral.sh/uv/) and [Lemonade](https://lemonade-server.ai/) on the PC, with the speech model named in
  `config.toml`.
- LM Studio on the Mac, with the model named there, reachable at the address under `[mac]`. Without the Mac, dictation
  still works with simple tidying.

In the project folder:

```powershell
uv sync                          # install
Copy-Item config.toml.example config.toml    # first time only: then put your Mac's address in it, under [mac]
uv run local-wisper check        # test the speech engine and the Mac, and name the default microphone
uv run local-wisper              # run in this console
powershell -ExecutionPolicy Bypass -File .\scripts\startup.ps1            # or: run now and at every sign-in
powershell -ExecutionPolicy Bypass -File .\scripts\startup.ps1 -Remove    # stop it and remove it from sign-in
```

`startup.ps1` ends a running copy by force, so quit it from the tray icon first, or a recording still being
worked on is lost. It also makes its own folder the one that starts at sign-in: run it only from the copy you use every day.

Settings are in `config.toml`, which explains each one, and in the window. Keys are in `.env`. Neither file is in git:
`LM_STUDIO_API_KEY` if LM Studio asks for one, and `ANTHROPIC_API_KEY` only if Claude is the back-up.

## More

- [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md): the parts, where data is kept, and what leaves the PC
- [docs/RUNBOOK.md](docs/RUNBOOK.md): test, update, go back, solve problems
- [docs/adr/](docs/adr/): why some things are the way they are
- [CLAUDE.md](CLAUDE.md): rules for agents

## Licence

[MIT](LICENSE).
