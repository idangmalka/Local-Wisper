# Finish line: the first version

Approved by the owner on 28 December 2026.

## Who it is for

Only the owner, on their PC with their Mac. It needs no installer, accounts or support for other computers.

## What the owner must be able to do

1. **Dictate in English.** Hold the hotkey, speak, and clean text appears at the cursor.
2. **Get meeting notes in English.** Record a call and get a transcript, a summary and action items, with calls noticed
   and speakers named.

## It is finished when

- **Dictation:** 10 seconds of speech appears in under 1.5 seconds with no lost words, using the owner's real microphone
  in the browser, chat apps and Jump Desktop.
- **Meetings:** automatic tests pass for recording, transcript, notes, noticing calls and speaker names.

Automatic tests use made-up words in place of the speech engine. So the first version can be finished without proof that
meetings are written down correctly or that real voices are told apart. The owner chose this.

## What is left, in order

Finished steps stay in this list. A step is finished when all its tickets are closed and its boxes ticked.

1. **Tests.** Run them on GitHub for every pull request ([#7](https://github.com/idangmalka/Local-Wisper/issues/7)), and test a normal meeting ([#8](https://github.com/idangmalka/Local-Wisper/issues/8)),
   noticing calls ([#9](https://github.com/idangmalka/Local-Wisper/issues/9)) and
   speaker names ([#10](https://github.com/idangmalka/Local-Wisper/issues/10)).
2. **Two meeting bugs.**
   - Every meeting keeps its own file, also when two start in the same minute
     ([#11](https://github.com/idangmalka/Local-Wisper/issues/11)).
   - If recording the microphone or the speakers fails, the pill, the window and the saved meeting say so
     ([#12](https://github.com/idangmalka/Local-Wisper/issues/12)).
3. **Keep failed dictations through a crash** ([#13](https://github.com/idangmalka/Local-Wisper/issues/13)). A recording that could not be written down is saved to disk only by **Quit**.
   Today a crash or a forced stop loses it, and a Windows shutdown probably does too.
4. **Safer meetings.**
   - Keep a piece of sound the speech engine could not write down, and try it again. Today it is lost. Only failed pieces
     are kept ([#16](https://github.com/idangmalka/Local-Wisper/issues/16),
     [#17](https://github.com/idangmalka/Local-Wisper/issues/17)).
   - Write the notes again from a saved transcript, for when the Mac was off
     ([#15](https://github.com/idangmalka/Local-Wisper/issues/15)).
   - Meetings use the microphone chosen in Settings. If it can't be used, they use the Windows default and say so
     ([#14](https://github.com/idangmalka/Local-Wisper/issues/14)).
   - Keep the end of long speech. Speech without a pause is cut after 22 seconds, and a rest shorter than about a second
     is lost ([#21](https://github.com/idangmalka/Local-Wisper/issues/21)).
   - Keep a quick answer, and the other side's first word, in the right place. Today the start of an answer within a second
     is lost, and that first word can end up in a line of "Me"
     ([#22](https://github.com/idangmalka/Local-Wisper/issues/22)).
   - Offer notes for a call that starts while the last meeting's notes are being written. Today it is never offered
     ([#27](https://github.com/idangmalka/Local-Wisper/issues/27)).
5. **Delete after 90 days:** history and failed recordings, including failed pieces of meetings. Meeting transcripts and
   notes stay. Today nothing is deleted by itself ([#18](https://github.com/idangmalka/Local-Wisper/issues/18)).
6. **Real use.**
   - [ ] Update the daily copy.
   - [ ] Do the dictation check above.
7. **Remove the old copy.**
   - [ ] The old folder, `Code\HP-Server\Local-Wisper`.
   - [ ] Any copy of the data made before the switch.

Merging, updating the daily copy and removing the old one each need the owner's yes.

## Does not hold up the finish

- **In the app already:** requests, questions about meetings, and Hebrew.
- **Known limit:** many spoken corrections stay as they were said. In a test with made-up sentences, 17 of 40 were
  carried out.
- **Later:**
  - Quitting during a meeting should not open the window. The meeting is saved, but the page may not load
    ([#23](https://github.com/idangmalka/Local-Wisper/issues/23)).
  - Two people on the other side who speak soon after each other can share one line and one name
    ([#28](https://github.com/idangmalka/Local-Wisper/issues/28)).
  - "Tidy the text" should turn off only the clean-up. Today it also turns off requests, notes and questions about meetings.
  - Settings says the NPU handles only English meetings. It handles any fixed language, but Hebrew goes to the
    graphics chip while a Hebrew model is set.
  - Check meeting accuracy with real speech. The owner sets the limit after the first measurement. For
    clear English, an earlier test on public recordings (FLEURS) found 8 wrong words in 100.
