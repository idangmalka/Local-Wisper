# Switching the daily copy to this version

The new version goes in its own folder. The old folder is not touched, so going back is one command.

| | Folder |
|---|---|
| Old | `C:\Users\idang\Code\HP-Server\Local-Wisper` |
| New | `C:\Users\idang\Apps\Local-Wisper` |

Both use the same history, dictionary, sounds and pill position in `%LOCALAPPDATA%\LocalWisper`, in the same format.
The hotkeys are the same. The old folder must stay until the new version has proved itself.

## Going back

In PowerShell. This stops the new version, starts the old one, and makes the old one start at sign-in again:

```powershell
powershell -ExecutionPolicy Bypass -File C:\Users\idang\Code\HP-Server\Local-Wisper\scripts\startup.ps1
```

Nothing dictated in between is lost: the old version reads the same history. If the shared files were damaged,
quit the app and copy them back from the `LocalWisper-before-switch` folder made below.

## Switching

Not while a dictation or a meeting recording is running. Dictation is away for a few seconds, in step 3 only.

1. Get the new version ready while the old one keeps running:

   ```powershell
   git clone --branch smooth-dictation https://github.com/idangmalka/Local-Wisper.git C:\Users\idang\Apps\Local-Wisper
   Copy-Item C:\Users\idang\Code\HP-Server\Local-Wisper\.env C:\Users\idang\Apps\Local-Wisper\.env
   Set-Location C:\Users\idang\Apps\Local-Wisper
   uv sync
   ```

2. Copy the shared files, on this computer only:

   ```powershell
   Copy-Item -Recurse $env:LOCALAPPDATA\LocalWisper $env:LOCALAPPDATA\LocalWisper-before-switch
   ```

3. Switch. This stops the old version, starts the new one, and points the sign-in shortcut at it:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Users\idang\Apps\Local-Wisper\scripts\startup.ps1
   ```

4. Check that one copy runs, from the new folder, and that `%LOCALAPPDATA%\LocalWisper\local-wisper.log` has no errors.
   Then try: one short dictation, one long one, one into the app used most, and one through Jump Desktop.

If anything in step 4 fails, go back first and look into it afterwards.

The copy of the shared files holds private dictations. Delete it once the new version is trusted.
