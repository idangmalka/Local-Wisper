# Starts Local Wisper now and at every sign-in (no console window).
#   .\scripts\startup.ps1            install the Startup shortcut and launch
#   .\scripts\startup.ps1 -Remove    remove the shortcut and stop the app
param([switch]$Remove)

$project = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $project ".venv\Scripts\pythonw.exe"
$link = Join-Path ([Environment]::GetFolderPath("Startup")) "Local Wisper.lnk"

function Stop-LocalWisper {
    Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
        Where-Object { $_.CommandLine -like "*local_wisper*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
}

if ($Remove) {
    Stop-LocalWisper
    if (Test-Path $link) { Remove-Item $link }
    "Local Wisper stopped and removed from startup."
    return
}

if (-not (Test-Path $pythonw)) { throw "Run 'uv sync' in $project first." }

$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = "-m local_wisper"
$shortcut.WorkingDirectory = $project
$shortcut.Description = "Local Wisper dictation"
$shortcut.Save()

Stop-LocalWisper
Start-Process -FilePath $pythonw -ArgumentList "-m", "local_wisper" -WorkingDirectory $project
"Local Wisper is running (tray icon) and will start at sign-in."
