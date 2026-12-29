# Clean-up runs on the owner's Mac, not in the cloud

Sound never leaves the PC, and text goes only to a model on the owner's own Mac, over their private Tailscale network. The
app first used Claude and then NVIDIA's hosted service. NVIDIA timed out after 4 seconds on most dictations, and private
words went to other companies. Claude stays in the app as a back-up that is off, and only the owner may turn it on.

## Considered Options

Scores are for 18 made-up dictations, measured on 24 December 2026. Times were taken with recordings
instead of a real microphone, counting 0.05 s for pasting. The 4B was scored with a stricter check than the others.

| Model | Right | Why not |
|---|---|---|
| **Qwen3.5 4B on the Mac** | 16 | chosen: 0.8 to 1.2 s for 10 s of speech, from letting go to text |
| Qwen3.5 35B-A3B on the Mac | 17 | slower: 1.0 to 1.8 s for the same |
| Claude Haiku 5.5 | 18 | cloud |
| Superwhisper S1-mini | 16 | cannot do requests, edits or notes |
| LFM3 1.7B | 9 | too many mistakes |

## Consequences

When the Mac is off or slow, dictation gets simple tidying, requests get no answer, and a
meeting keeps only its last running summary, if there was one.
