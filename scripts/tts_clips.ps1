# Render test clips with the installed Windows (System.Speech) voices to 16 kHz mono WAV files.
# Never plays audio. Usage: .\scripts\tts_clips.ps1 -OutDir C:\temp\tts [-PerVoice 4]
param([Parameter(Mandatory)] [string]$OutDir, [int]$PerVoice = 4)
Add-Type -AssemblyName System.Speech
New-Item -ItemType Directory -Force $OutDir | Out-Null
$lines = @(
  "Let's go over the quarterly numbers before we talk about hiring for the new team.",
  "I spoke with the vendor yesterday and they can deliver the hardware by the end of next month.",
  "The main risk is the database migration, because nobody has tested the rollback plan yet.",
  "Can you share your screen so we can all look at the dashboard together?",
  "I think we should postpone the launch by a week and use the time for more testing.",
  "Marketing wants a short demo video, about two minutes long, for the conference in March.",
  "Our customers keep asking for an offline mode, so let's put it on the roadmap.",
  "Before we wrap up, does anyone have questions about the action items from today?"
)
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = $s.GetInstalledVoices() | Where-Object Enabled | ForEach-Object { $_.VoiceInfo.Name }
$i = 0
foreach ($v in $voices) {
  $s.SelectVoice($v)
  for ($k = 0; $k -lt $PerVoice; $k++) {
    $s.Rate = @(-2, 0, 2, 1)[$k % 4]
    $text = $lines[($i + $k) % $lines.Count] + " " + $lines[($i + $k + 3) % $lines.Count]
    $name = ($v -replace "Microsoft ", "" -replace " Desktop", "") + "_$k.wav"
    $s.SetOutputToWaveFile((Join-Path $OutDir $name), $fmt)
    $s.Speak($text)
    $s.SetOutputToNull()
  }
  $i++
}
$s.Dispose()
Get-ChildItem $OutDir -Filter *.wav | Select-Object Name, Length
