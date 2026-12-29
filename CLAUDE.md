# Local Wisper: rules for agents

A dictation and meeting-notes app for Windows, used every day by its one owner.

## Read when

- **Choosing or scoping work:** [docs/FINISH-LINE.md](docs/FINISH-LINE.md). Work goes in its order.
- **Changing code:** [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md) for the parts, and [docs/adr/](docs/adr/) before changing
  where text goes or how a clean-up is checked.
- **Testing, updating the daily copy or going back:** [docs/RUNBOOK.md](docs/RUNBOOK.md).
- **Naming things** in the app, code or documents: [GLOSSARY.md](GLOSSARY.md).

## Needs the owner's yes, each time

- Merging to `main`.
- Updating or restarting the daily copy, `C:\Users\idang\Apps\Local-Wisper`. A yes to a merge does not cover this.
- Deleting the old copy, a backup, or any recording, history or meeting.

## Privacy

- Sound stays on the PC. Text goes only to the owner's Mac. Only the owner turns on the Claude back-up.
- History, recordings, meeting notes, the log, `.env` and backups of them are private: open them only when the owner asks. Keep dictated text
  out of the log, commits and pull requests.
- Test with made-up or public speech.

## Working here

- Work on a branch in its own worktree, and leave other people's unfinished work alone.
- `scripts/startup.ps1` ends the running app by force and makes the folder it is in the one that starts at sign-in. Run it
  only from the daily copy, as part of an approved update.
- Run all tests before asking for a merge, and show the result.
- Aim: no dictation is lost. A failed recording is saved to disk at once, but one that is still being recorded or written
  down is only in memory, so close the app with **Quit**.
- Write messages to the user in short, plain words.
- Each fact lives in one document. Change that document in the same pull request as the code.
