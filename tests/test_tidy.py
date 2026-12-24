import pytest

from local_wisper.tidy import changed_too_much, tidy


@pytest.mark.parametrize("heard, expected", [
    ("um so I I think the the build is uh broken", "So I think the build is broken"),
    ("Um, yes. uh we can.", "Yes. We can."),
    ("I know that that is fine and she had had enough", "I know that that is fine and she had had enough"),
    ("the umbrella hummed", "The umbrella hummed"),
    ("um", "um"),  # nothing else was said: keep it rather than paste nothing
])
def test_tidy(heard, expected):
    assert tidy(heard) == expected


@pytest.mark.parametrize("heard, cleaned", [
    ("um so can you uh send it to Mark no to Sarah", "Can you send it to Sarah?"),
    ("the total is twenty three thousand dollars which is twelve percent more", "The total is $23,000, which is 12% more."),
    ("git checkout dash b feature slash login", "git checkout -b feature/login"),
    ("the shopping list is bullet point milk bullet point eggs bullet point two loaves of bread",
     "- milk\n- eggs\n- two loaves of bread"),
    ("the front end is slow", "The frontend is slow."),
    ("yes", "Yes."),
    ("um uh do not send it", "Don't send it."),
    ("i can't make it at five no six", "I can't make it at 6."),
    ("pay fifteen dollars", "Pay $15."),
    ("call me at nine oh five", "Call me at 9:05."),
    ("it was in nineteen ninety nine", "It was in 1999."),
    ("in twenty twenty six we grew three point five percent", "In 2026, we grew 3.5%."),
    ("the total came to twenty three thousand four hundred and fifty dollars", "The total came to $23,450."),
    ("lets meet at half past three", "Let's meet at 3:30."),
    ("one of them is broken", "One of them is broken."),
    ("no no I agree with you", "No, I agree with you."),
    ("first open the door second close it", "1. Open the door\n2. Close it"),
    ("it's gonna rain, you know", "It's going to rain."),
    ("their is a problem hear", "There is a problem here."),
])
def test_a_real_clean_up_is_accepted(heard, cleaned):
    assert changed_too_much(heard, cleaned) == ""


@pytest.mark.parametrize("heard, cleaned", [
    ("what's the capital of France", "The capital of France is Paris, a city on the Seine known for the Eiffel Tower."),
    ("write a function that adds two numbers", "def add(a, b):\n    result = a + b\n    return result\n\nprint(add(1, 2)) # 3"),
    ("please move the meeting to Thursday and tell everyone to bring their laptop and the printed report", "Move the meeting."),
    ("can you help me plan my week", "Of course! Tell me your priorities."),
    ("hello there", ""),
    ("do not send the contract", "Send the contract."),
    ("send the contract", "Do not send the contract."),
    ("there is no budget", "There is budget."),
    ("what is two plus two", "Four."),
    ("what is two plus two", "2 + 2 is 4."),
    ("pay 15 dollars", "Pay 50 dollars."),
    ("pay fifteen dollars", "Pay $50."),
    ("pay 15 dollars", "Pay dollars."),
    ("what's the capital of France", "The capital of France is Paris."),
    ("the first call is at ten and the second at eleven", "The first call is at 10."),
    ("call Dana", "Email Dana."),
])
def test_an_answer_or_a_loss_is_refused(heard, cleaned):
    assert changed_too_much(heard, cleaned)


def test_dictionary_spellings_may_replace_what_sounds_like_them():
    heard = "ask cooper netties team"
    assert changed_too_much(heard, "Ask the Kubernetes team.", ["Kubernetes"]) == ""
    assert changed_too_much("hello", "Kubernetes.", ["Kubernetes"])
    assert changed_too_much("move local whisper to post gress", "Move Local Wisper to Postgres.", ["Local Wisper", "Postgres"]) == ""
