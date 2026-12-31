# Runbook

## Test

```powershell
uv run pytest
```

This takes about two minutes. The tests use stand-ins for the microphone, the speakers, the speech engine, the Mac,
Windows' list of apps that use the microphone, and people's voices, and a private clipboard. So they do not show how well
speech is written down or real voices are told apart. They run in a pretend home folder.
The tests of the window's page (`tests/test_window.py`) use Microsoft Edge without a visible window and with an empty profile.
Without Edge they are skipped, and pytest says so.

A guard (`tests/conftest.py`) also stops a test and fails it when its Python code:

- opens, lists, moves or deletes something in `%LOCALAPPDATA%\LocalWisper` or `Documents\Meeting Notes`, or a `.env` the
  test did not make itself;
- connects to another computer, or to the usual port of your speech engine or the running app;
- loads the library that records meetings.

It does not see calls straight into Windows, what other programs do that a test starts, connections to other ports on this
PC, or a notes folder you chose yourself in Settings.

GitHub is set to run the same tests on Windows for every pull request and every change on `main`
([tests.yml](../.github/workflows/tests.yml)), with the locked dependencies and no keys or private data. In the pull
request, look at the check "All tests (Windows)":

- **Green:** every test passed, except any named in a "Test did not run" warning on the check's page.
- **Red with a failed step:** open the check and look at the first failed step. If that is "Run all tests", its end names
  the tests that failed. If it is an earlier one, no test ran.
- **Red with no steps at all:** GitHub did not start the job, so nothing was tested. Run the tests on this PC instead.

To try the real speech engine and Mac on a sound file (16 kHz, 16-bit, mono WAV), without pasting anything:

```powershell
uv run local-wisper file speech.wav
```

This adds lines to the daily copy's log. It needs an `.env` in the same folder if LM Studio asks for a key.

The scripts in `scripts/` measure real speech: `stt_bench.py` counts wrong words, `diarize_eval.py` checks speaker names,
and `npu_gpu_bench.py` compares the two chips. Each explains itself at the top. The recordings are not in the project; `tts_clips.ps1` makes
some with Windows' own voices.

## Release: update the daily copy

The app this computer uses every day is in `C:\Users\idang\Apps\Local-Wisper`. It runs the `main` branch. An update
changes only the program: history, dictionary, sounds and pill position are in `%LOCALAPPDATA%\LocalWisper`, and settings
and keys are in the folder's own `config.toml` and `.env`, which are not in the repository.

Only one copy can run at a time: a second one closes itself. So the running one must really be gone before the other
is started.

### Closing the running copy properly

Do this before updating and before going back. `startup.ps1` stops a running copy by force, which loses a
recording that is still being worked on. An older copy, which saves failed recordings only on Quit, loses
those too.

1. Finish any dictation. Stop any meeting recording and wait for its notes.
2. Look in the tray menu for "Try failed recordings again (2)" and remember the number. Do not choose it now: it pastes
   them wherever the cursor is. They are on disk, or Quit saves them, for the next start.
3. Right-click the tray icon and choose **Quit**.
4. Check that nothing is left. This must print nothing (closing can take a while):

   ```powershell
   Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object CommandLine -match 'local_wisper|local-wisper\.exe' | Select-Object ProcessId, CommandLine
   ```

   A copy started as administrator may not show here. If a tray icon is still there, do not go on.
5. If there were failed recordings, check that they were saved. Each name is the date and time the recording was made,
   so go by the times, not by how many there are: an old file may be left over. If one is missing (a full disk, for
   example), stop and find out why first.

   ```powershell
   Get-ChildItem "$env:LOCALAPPDATA\LocalWisper\unfinished\*.wav" -ErrorAction SilentlyContinue | Select-Object Name, Length
   ```

To try saved recordings later: click into an empty note first, then choose it in the tray menu, and check the text
that arrives.

### Updating

**Tell the owner before the first update to a version that deletes old data (#18), and get their yes.** Its first run can
delete old entries of the history, failed recordings and failed pieces of meetings within a second. That can't be undone in
the app. Only the copy from step 2 still has them. [What is deleted, and by which
date](HOW-IT-WORKS.md#what-is-deleted-after-90-days). How much goes at once depends on the newest entry of the history:

- **At most 3 days old:** everything older than 90 days (and 26 hours) goes at once.
- **Older, say 5 days:** those 5 days don't count yet. What is older than 95 days goes at once, and the rest as it gets
  that old, or after 90 days at the latest.
- **No history, or no date in it that can be read:** nothing goes for the first 90 days.

1. Close the running copy as above. Dictation is away from here until step 4.
2. Copy the program and the shared files, on this computer only, into new folders each time. This also prints the
   version you have now: keep it for going back.

   ```powershell
   $time = Get-Date -Format yyyyMMdd-HHmmss
   Copy-Item -Recurse C:\Users\idang\Apps\Local-Wisper "C:\Users\idang\Apps\Local-Wisper-before-$time"
   Copy-Item -Recurse "$env:LOCALAPPDATA\LocalWisper" "$env:LOCALAPPDATA\LocalWisper-before-update-$time"
   git -C C:\Users\idang\Apps\Local-Wisper rev-parse HEAD
   ```

3. Get the newest `main`. If a line fails, the rest does not run; do not go on, but go back as below. Only
   "Files were changed here" is different: nothing was updated yet.

   ```powershell
   & {
   $ErrorActionPreference = 'Stop'
   Set-Location C:\Users\idang\Apps\Local-Wisper
   $settings = [IO.File]::ReadAllBytes("$PWD\config.toml")
   try {
   if (git ls-files config.toml) { git checkout -- config.toml }    # only in versions that still had it in git
   if (git status --porcelain) { throw 'Files were changed here. Look at them first: git status' }
   git fetch origin
   if ($LASTEXITCODE) { throw 'The download failed.' }
   git switch main
   if ($LASTEXITCODE) { throw 'Could not switch to main.' }
   git merge --ff-only origin/main
   if ($LASTEXITCODE) { throw 'main here is not the same as on GitHub.' }
   } finally { [IO.File]::WriteAllBytes("$PWD\config.toml", $settings) }
   uv sync --locked
   if ($LASTEXITCODE) { throw 'The installation failed.' }
   }
   ```

   The first update from a version with `config.toml` in git deletes that file, so these lines put your own back. Check
   **before step 4** that it is there and has your Mac's address, and `enabled = false` under `[claude]` if you had that:
   without it, your words go to the Mac.

4. Start it, now and at every sign-in:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Apps\Local-Wisper\scripts\startup.ps1
   ```

5. Wait until the tray icon is ready. That mostly takes a few seconds, but the first start can take half a minute. Then
   check that the running version is the newest one:

   ```powershell
   Set-Location C:\Users\idang\Apps\Local-Wisper
   git rev-parse HEAD origin/main    # two times the same
   git status --porcelain            # nothing
   ```

   Run the check from step 4 of closing again: every line must be of one copy (Windows shows two lines for it, one of
   them with `Apps\Local-Wisper\.venv`). Also look for new errors in `%LOCALAPPDATA%\LocalWisper\local-wisper.log`.
   `uv run local-wisper check` tests the speech engine and the Mac, and names the Windows default
   microphone.
6. Try one short dictation, one long one, one into the app used most, and one through Jump Desktop.

If something is wrong, go back with the steps below.

### Going back

1. Close the running copy as above.
2. Put the version from step 2 of the update back, and start it:

   ```powershell
   $settings = [IO.File]::ReadAllBytes('C:\Users\idang\Apps\Local-Wisper\config.toml')
   git -C C:\Users\idang\Apps\Local-Wisper switch --detach <the version you kept>
   [IO.File]::WriteAllBytes('C:\Users\idang\Apps\Local-Wisper\config.toml', $settings)    # an older version brings its own
   uv sync --locked --directory C:\Users\idang\Apps\Local-Wisper
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Apps\Local-Wisper\scripts\startup.ps1
   ```

   If that fails, rename `Apps\Local-Wisper`, copy the `Local-Wisper-before-...` folder to `Apps\Local-Wisper`, and run
   the last line again. The copy must have the same folder name as before, because the `.venv` in it points there.
3. Make one short dictation into an empty note, to be sure it works.

What was written down in between stays in the history. Failed recordings are not in it. Leave the shared files as they
are. Only if one of them is damaged: quit the app, copy the whole current `LocalWisper` folder somewhere first, then put
back that one file from the copy made before the update. Putting everything back would remove the newer history.

The copies hold private dictations and keys. Delete them once the new version is trusted.

## Common problems

| You see | What it means, and what to do |
|---|---|
| "Didn't hear anything" | The microphone named on the pill picked up no sound. Check that it is the right one |
| "Didn't catch that" | There was sound, but no words were found. The recording is not kept |
| "Pasted without clean-up" | The Mac did not answer. This is said once. If it names a key, fix it under Settings > Mac key |
| "Copied, press Ctrl+V to paste" | You had moved to another window. Click where you want the text and press Ctrl+V |
| "Windows blocks pasting here" | That window runs as administrator. Press Ctrl+V yourself, or start Local Wisper as administrator too |
| "The rest is copied" | You switched windows while text was being typed. Go back and press Ctrl+V |
| "Couldn't paste" or "Only part was typed" | The whole text is under "Copy last result" in the tray menu |
| "That selection is too long to edit" | Select less than 20,000 characters |
| "Speech engine isn't answering", with Retry | The recording is kept. Once it is on disk, a crash does not lose it either; if the disk could not be written (the log says so), it is only in memory. Press Retry, or use the tray menu later |
| "Couldn't delete a recording" | Mostly another program, such as a virus scanner, has the sound file open for a moment: choose "Forget failed recordings" again. If it keeps coming back, something else is wrong, such as the rights to the folder: the log names the reason |
| "Speech engine isn't installed" | Lemonade is not in `%LOCALAPPDATA%\lemonade_server` |
| "Your microphone isn't being recorded" or "The speakers aren't being recorded" | That device failed or was unplugged during a meeting. The other side goes on. Connect it, stop the meeting, wait for its notes and start a new one |
| "Recording ..., not the one you chose" | The microphone in Settings wasn't connected or didn't open when the meeting began, so this one, the Windows default, is recorded. To use yours, connect it, stop the meeting, wait for its notes and start a new one |
| "The recording stopped: no microphone or speakers" | Both failed. What was said is saved. Connect them and start a new meeting |
| "2 pieces of this meeting are not written down" | The speech engine failed on them. Their sound is kept. Press "Try again" beside it. Then have the notes written again |
| "... still not written down" | It was tried again, and it says why. Nothing is lost. Solve that, then press "Try again" |
| "... of what was said is lost" | There is no sound of that piece: it could not be saved, or a crash came in between. The transcript says when it was |
| "... not written down, and its sound is gone" | The piece is older than 90 days, so its sound is not kept any more. This is not an error. The transcript says when it was |
| "The sound of 2 pieces was saved for a meeting with this file name" | The line about them is not in the transcript any more, or this is another file under the old name. Nothing is filled in and the sound is kept. Put the line, or the file, back to try them again |
| "... their sound can't be reached just now" | Windows does not let the app read `%LOCALAPPDATA%\LocalWisper\unfinished-meetings`. Nothing is called lost. The line goes when the folder can be read again |
| "The line about it is not in the transcript exactly once, or its words were filled in before" | The line with that code was copied, or deleted during the try, or the words are there with `<!-- piece ... -->` and the same code below them. In that last case delete the line, or to have the words written down again, the words and the comment. Leave the line once, below "## Transcript", and press "Try again" |
| "A piece of the meeting is lost, its sound can't be saved" | The speech engine failed on a piece and the disk could not be written. The meeting goes on. Free some space |
| "The meeting could not be saved whole" | The disk filled up. The first part of the transcript is in the file it names. Copy that file, and free some space |
| "Transcript saved, but the notes failed" | The Mac was off or slow. The last running summary is kept, if there was one. Switch the Mac on, open the meeting in the window and choose "Write notes again" (or "Write notes") |
| "The notes were not written" | You asked for them again, and it says why. The meeting is as it was. Solve that, then press the button again |

- **Lemonade keeps coming back** after you close it: quit Local Wisper first.
- **Your own words are missing from a meeting** where you talked over someone: with headphones, turn off "Mute the mic while
  others speak".
- **The pill is lost:** choose "Reset pill position" in the tray menu.
- **Anything else:** choose "Open log" in the tray menu. Each dictation has one line that says where the time went.
