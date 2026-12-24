# Smooth dictation: the plan

## Why it felt clunky (measured on 24 December 2026)

| Problem | What was measured |
|---|---|
| Clean-up was the slowest step | In December NVIDIA timed out after 4 s on most dictations, then Claude took 1 to 4 s more |
| Extra speech work | Speech took 0.8 to 1.2 s even for short clips: language guessing, a possible second pass, and waiting behind the live preview |
| Lost first words | The microphone opened before anything appeared, and Windows' default is a Bluetooth headset |
| Lost last words | Sound still in the driver when the key was released was thrown away |
| Silence | About a third of recordings ended with "nothing heard" in the log and no message on screen |
| Paste risks | The text went to whatever window was in front; copied pictures and files were lost |
| Jerky pill | 17 to 41 ms to draw a frame, about 30 frames a second |

## Targets

| What | Target |
|---|---|
| Key release to pasted text, 10 s dictation | under 1.5 s |
| Same, 45 s dictation | under 2.5 s |
| Clean-up computer not answering | plain text pasted, no more than 2.5 s extra once, then no extra wait |
| Key press to the pill reacting | under 30 ms |
| Pill movement | 60 frames a second, under 4 ms a frame |
| Words lost at the end | none |
| Recording lost when something fails | never; it can be tried again |

## Steps

1. Microphone, hotkey, paste and pill.
2. Speech: English only, no language guessing, less work after the key is released.
3. Clean-up on the owner's Mac Studio (LM Studio, over Tailscale), with simple local tidying if it does not answer.
4. One place that decides what the pill shows; plain-words messages; try again.
5. Measure again, review, then switch the daily copy.
