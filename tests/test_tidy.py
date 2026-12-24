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
])
def test_a_real_clean_up_is_accepted(heard, cleaned):
    assert changed_too_much(heard, cleaned) == ""


@pytest.mark.parametrize("heard, cleaned", [
    ("what's the capital of France", "The capital of France is Paris, a city on the Seine known for the Eiffel Tower."),
    ("write a function that adds two numbers", "def add(a, b):\n    result = a + b\n    return result\n\nprint(add(1, 2)) # 3"),
    ("please move the meeting to Thursday and tell everyone to bring their laptop and the printed report", "Move the meeting."),
    ("can you help me plan my week", "Of course! Tell me your priorities."),
    ("hello there", ""),
])
def test_an_answer_or_a_loss_is_refused(heard, cleaned):
    assert changed_too_much(heard, cleaned)


def test_dictionary_words_are_no_new_words():
    heard = "ask cooper netties"
    assert changed_too_much(heard, "Ask Kubernetes Postgres Tailscale Lemonade", "") != ""
    assert changed_too_much(heard, "Ask Kubernetes Postgres Tailscale", "Kubernetes, Postgres, Tailscale") == ""
