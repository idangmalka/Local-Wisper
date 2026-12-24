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
2. In the new version, if the tray menu shows "Try failed recordings again", use it until it is gone. The old
   version cannot read those recordings. If they keep failing, they are saved in
   `%LOCALAPPDATA%\LocalWisper\unfinished` when the app is closed with Quit, and only the new version can try them again.
3. Right-click the tray icon and choose **Quit**.
4. Check that nothing is left. This must print nothing (closing can take a while):

   ```powershell
   Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object CommandLine -like '*local_wisper*' | Select-Object ProcessId, CommandLine
   ```

   A copy started as administrator may not show here. If a tray icon is still there, do not go on.

## Going back

1. Close the new version as above.
2. Start the old one. This also makes it the one that starts at sign-in:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Code\HP-Server\Local-Wisper\scripts\startup.ps1
   ```

3. Run the check from step 4 above again. One line must name `HP-Server\Local-Wisper\.venv`, and none `Apps\Local-Wisper`.
   The script says "running" without checking, so do not go by that.

What was dictated in between stays in the history. Leave the shared files as they are. Only if one of them is
damaged: quit the app, copy the whole current `LocalWisper` folder somewhere first, then put back that one file from the
copy made before the switch. Putting everything back would remove the newer history.

## Switching

1. Get the new version ready while the old one keeps running:

   ```powershell
   git clone --branch smooth-dictation https://github.com/idangmalka/Local-Wisper.git C:\Users\idang\Apps\Local-Wisper
   Copy-Item C:\Users\idang\Code\HP-Server\Local-Wisper\.env C:\Users\idang\Apps\Local-Wisper\.env
   Set-Location C:\Users\idang\Apps\Local-Wisper
   uv sync
   ```

2. Close the old version as above. Dictation is away from here until step 4.
3. Copy the shared files, on this computer only, into a new folder each time:

   ```powershell
   Copy-Item -Recurse "$env:LOCALAPPDATA\LocalWisper" "$env:LOCALAPPDATA\LocalWisper-before-switch-$(Get-Date -Format yyyyMMdd-HHmmss)"
   ```

4. Start the new version, now and at every sign-in:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Apps\Local-Wisper\scripts\startup.ps1
   ```

5. Run the check again. One line must name `Apps\Local-Wisper\.venv`, and none `HP-Server\Local-Wisper`. Also look for errors
   in `%LOCALAPPDATA%\LocalWisper\local-wisper.log`.
6. Try one short dictation, one long one, one into the app used most, and one through Jump Desktop.

If something is wrong, go back with the steps above, closing the new version properly first.

The copy of the shared files holds private dictations. Delete it once the new version is trusted. Keep the old folder until then too.
