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

## Results (24 December 2026)

Measured with the real app, speech engine and Mac, with public recordings played at normal speed in
place of the microphone, two runs of each clip with Qwen3.5 4B on the Mac, and without pasting into a real window (0.05 s is counted for that).
"Before" comes from the timings in the app's own log.

| What | Before | After |
|---|---|---|
| 10 s dictation, release to text | 3.7 s | 0.8 to 1.2 s (three clips of 8 to 12 s) |
| 2 s dictation | about 2.5 s | 0.3 to 0.4 s |
| 57 s dictation (before: 49 s) | 9.3 s | 1.9 s |
| Clean-up computer not answering | 4 s extra, every time | no extra; the press already found out |
| Pill | 30 frames a second, 17 to 41 ms each | 60 a second, 0.4 to 2.2 ms (3.0 ms while words arrive, 6.4 ms at worst 5%) |

Clean-up, 18 made-up dictations (numbers written as digits count as right):

| Model | Size | Right | Also does requests, edits and meeting notes |
|---|---|---|---|
| Claude Haiku 5.5 (before) | cloud | 18 | yes |
| Qwen3.5 35B-A3B on the Mac | 34 GB | 17 | yes |
| **Qwen3.5 4B on the Mac (in use)** | 2.7 GB | 16 | yes |
| Superwhisper S1-mini | 0.5 GB | 16 | no |
| LFM3 1.7B | 1.8 GB | 9 | not tried |

The scores are not quite like for like: the 4B was scored with today's stricter check of every clean-up, the
others with an earlier, looser one. The 35B was slower: 1.0 to 1.8 s for 10 s dictations, 2.4 to 2.6 s for 57 s.
S1-mini and LFM3 were only tried on this computer's processor.

What the 4B got wrong: a mis-heard dictionary word ("cooper netties" for Kubernetes; the 35B missed it too),
and a spoken shopping list whose first words it dropped. That one was caught, so simple tidying was pasted. It was also given 16 more made-up dictations of 40 to 90 words and 40 public
sentences with "um"s added: 1 of 16 and 2 of 40 were caught changing words. Before the instructions said to keep every
word, that was 2 and 5, and 14 of the 18 were right.

Every clean-up is compared with what was heard (`faithful.py`): all words, numbers, units and "not"s must
line up in order, apart from fillers, small grammar words and what the speaker took back. If they do not, the
text gets simple tidying instead. On 46 texts, one word was dropped or added, a "not" added, a digit
changed or two words swapped, in every place (7,361 changes): all were refused except 11 swaps of two forms of one word
("cruise", "cruises"). It allowed 68 of 69 correct texts; the other was a flaw in the test text. It cannot notice
every wrong word: another form or spelling of a word passes, and so do changes to small words such as "in" and "is".

Not tested: a real microphone (Bluetooth above all), pasting into real apps and Jump Desktop, and
listening to the sounds.

After LM Studio or the Mac restarts, or an hour without use, the first request loads the model again. That was measured
at 1.5 s, and at 6.8 s after the Mac had restarted. Pressing the hotkey already asks for it. If the model is still not
awake 1.5 s after that, a dictation waits for it only about a second (0.8 s, plus 1 s per 500 characters), then gets
simple tidying and the note "Pasted without clean-up". The model goes on loading, and the app uses it again as soon as
it answers.

If the speech engine (Lemonade) has stopped, the app notices within about 20 s, starts it and loads the model, which takes about
5 s. Pressing the hotkey looks as well, so that this happens while you talk. After a failure the app waits twice as long
each time before it tries again by itself, up to five minutes. It never starts a second copy while one is running or still
starting (Lemonade itself allows only one), and never ends one. A recording waits at most half a minute plus its own length
for an engine that hangs; then it is kept, and Retry sends it again.

How to switch the daily copy, and how to go back: [switching.md](switching.md).
