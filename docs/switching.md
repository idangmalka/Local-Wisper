# Switching the daily copy to this version

The new version goes in its own folder. The old folder is not touched, so it stays ready to go back to.

| | Folder |
|---|---|
| Old | `C:\Users\idang\Code\HP-Server\Local-Wisper` |
| New | `C:\Users\idang\Apps\Local-Wisper` |

Both use the same history, dictionary, sounds and pill position in `%LOCALAPPDATA%\LocalWisper`, in the same format.
The hotkeys are the same. Only one copy can run at a time: a second one closes itself. So the running one
must really be gone before the other is started.

## Closing the running copy properly

Do this before switching and before going back. `startup.ps1` stops a running copy by force, which loses a
recording that is still being worked on or waiting to be tried again.

1. Finish any dictation. Stop any meeting recording and wait for its notes.
2. In the new version, look in the tray menu for "Try failed recordings again (2)" and remember the number. Do not
   choose it now: it pastes them wherever the cursor is. Quit saves them for the next time the new version runs.
   The old version cannot read them.
3. Right-click the tray icon and choose **Quit**.
4. Check that nothing is left. This must print nothing (closing can take a while):

   ```powershell
   Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object CommandLine -like '*local_wisper*' | Select-Object ProcessId, CommandLine
   ```

   A copy started as administrator may not show here. If a tray icon is still there, do not go on.
5. If there were failed recordings, check that they were saved. Each name is the date and time the recording was made,
   so go by the times, not by how many there are: an old file may be left over. If one is missing (a full disk, for
   example), stop and find out why first.

   ```powershell
   Get-ChildItem "$env:LOCALAPPDATA\LocalWisper\unfinished\*.wav" -ErrorAction SilentlyContinue | Select-Object Name, Length
   ```

To try saved recordings later in the new version: click into an empty note first, then choose it in the tray menu, and
check the text that arrives.

## Going back

1. Close the new version as above.
2. Start the old one. This also makes it the one that starts at sign-in:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Code\HP-Server\Local-Wisper\scripts\startup.ps1
   ```

3. Wait until the tray icon is ready, then run the check from step 4 above again. One line must name `HP-Server\Local-Wisper\.venv`, and none `Apps\Local-Wisper`.
   The script says "running" without checking, so do not go by that.
4. Make one short dictation into an empty note, to be sure it works.

What was written down in between stays in the history. Failed recordings are not in it. Leave the shared files as they are. Only if one of them is
damaged: quit the app, copy the whole current `LocalWisper` folder somewhere first, then put back that one file from the
copy made before the switch. Putting everything back would remove the newer history.

## Switching

1. Only the first time, get the new version ready while the old one keeps running. If the new folder already exists, skip
   this step: it has its own settings and keys by now, and these lines would put the old ones back. If a line fails, the
   rest does not run; do not go on. To finish one that stopped halfway, run `uv sync` in the new folder until it ends without an
   error (it can be run again at any time; a `.venv` folder alone does not mean it finished), and copy `.env` only if the
   old folder has one and the new one does not. If the new folder has no `pyproject.toml`, the download itself stopped:
   there are no settings in it yet, so delete that folder and start this step again.

   ```powershell
   & {
   $ErrorActionPreference = 'Stop'
   if (Test-Path C:\Users\idang\Apps\Local-Wisper) { throw 'Already there. Skip this step.' }
   git clone --branch smooth-dictation https://github.com/idangmalka/Local-Wisper.git C:\Users\idang\Apps\Local-Wisper
   if ($LASTEXITCODE) { throw 'The download failed.' }
   $keys = 'C:\Users\idang\Code\HP-Server\Local-Wisper\.env'
   if (Test-Path $keys) { Copy-Item $keys C:\Users\idang\Apps\Local-Wisper\.env }
   Set-Location C:\Users\idang\Apps\Local-Wisper
   uv sync
   if ($LASTEXITCODE) { throw 'The installation failed.' }
   }
   ```

   Settings do not come along by themselves. Before the first start, compare `config.toml` in the two folders and copy
   over each value you had changed, such as the hotkeys, `folder` or `vocabulary`. If the old one has `enabled = false`
   under `[claude]`, set that in the new one too, or it sends your words to the Mac. Leave `model` under `[claude]`,
   `language` and the new `[mac]` part as they are in the new file, unless you mean to change them.

2. Close the old version as above. Dictation is away from here until step 4.
3. Copy the shared files, on this computer only, into a new folder each time:

   ```powershell
   Copy-Item -Recurse "$env:LOCALAPPDATA\LocalWisper" "$env:LOCALAPPDATA\LocalWisper-before-switch-$(Get-Date -Format yyyyMMdd-HHmmss)"
   ```

4. Start the new version, now and at every sign-in:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Apps\Local-Wisper\scripts\startup.ps1
   ```

5. Wait until the tray icon is ready, then run the check again. One line must name `Apps\Local-Wisper\.venv`, and none `HP-Server\Local-Wisper`. Also look for errors
   in `%LOCALAPPDATA%\LocalWisper\local-wisper.log`.
6. Try one short dictation, one long one, one into the app used most, and one through Jump Desktop.

If something is wrong, go back with the steps above, closing the new version properly first.

The copy of the shared files holds private dictations. Delete it once the new version is trusted. Keep the old folder until then too.
