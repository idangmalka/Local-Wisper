# Refuse a clean-up that changes what was said

A small model sometimes drops or changes words, and the owner would not notice before sending the text. So every clean-up
is compared with what was heard, word by word (`faithful.py`). If words, numbers, units, a "not" or the order differ in a
way that is not allowed, the clean-up is thrown away and the text gets simple tidying. When in doubt it refuses: a wrong
refusal costs polish, while a wrong pass pastes something the owner never said.

It cannot notice everything. Changes to small words ("in", "on", "is", "was") and other forms or spellings of a word pass,
and "I told you, no, Sam" can become "I told Sam". When 7,361 single mistakes were put into 46 texts, all but 11 were
refused, and 68 of 69 correct texts were allowed.

Many spoken corrections therefore stay as they were said. Loosening the check to accept more of them was tried three times
and let wrong text through each time. Instead, the Mac is asked a second time about only the part with the correction, and
that answer must pass this check and a stricter one (`corrections.py`). The sentences that went wrong are kept in
`tests/first_answers.json`.
