import pytest

from local_wisper.tidy import changed_too_much, tidy


@pytest.mark.parametrize("heard, expected", [
    ("um so I I think the the build is uh broken", "So I think the build is broken"),
    ("Um, yes. uh we can.", "Yes. We can."),
    ("I know that that is fine and she had had enough", "I know that that is fine and she had had enough"),
    ("the umbrella hummed", "The umbrella hummed"),
    ("hi Dana new paragraph um thanks, new line Idan", "Hi Dana\n\nThanks\nIdan"),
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
    ("go to the second floor", "Go to the 2nd floor."),
    ("let us meet on the twenty first", "Let us meet on the 21st."),
    ("the meeting starts at three", "The meeting starts at 3:00."),
    ("it is a quarter past five", "It is 5:15."),
    ("it is a quarter to one", "It is 12:45."),
    ("the temperature is minus five degrees", "The temperature is -5 degrees."),
    ("we raised one point five million dollars", "We raised $1.5 million."),
    ("it costs twenty three thousand dollars", "It costs $23k."),
    ("call five five five one two three four", "Call 555-1234."),
    ("it takes five to six days", "It takes 5-6 days."),
    ("open twenty four seven", "Open 24/7."),
    ("send it to Mark no to Sarah", "Send it to Sarah."),
    ("buy two loaves and three eggs", "- 2 loaves\n- 3 eggs"),
    ("pay ten no wait twelve dollars", "Pay $12."),
    ("oh I see two of them", "I see two of them."),
    ("I don't think we should, um, I don't think we should go", "I don't think we should go."),
    ("a hundred people came", "100 people came."),
    ("it is no where near the sea and no one knows", "It is nowhere near the sea, and no one knows."),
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
    ("pay twenty five dollars", "Pay $5."),
    ("pay one hundred dollars", "Pay $1."),
    ("pay one hundred dollars", "Pay $1,100."),
    ("pay Alice 15 and Bob 50", "Pay Alice 50 and Bob 15."),
    ("pay Alice 15 and Bob 50", "Pay Bob 15 and Alice 50."),
    ("the temperature is minus five degrees", "The temperature is 5 degrees."),
    ("it grew three point five percent", "It grew 35%."),
    ("it costs fifteen dollars", "It costs \u20ac15."),
    ("no payment is required", "Payment required."),
    ("no funds are available", "Funds available."),
    ("do not email Bob, email Alice", "Email Bob, do not email Alice."),
    ("no I agree", "I agree."),
    ("pay ten dollars, no payment after that", "Pay dollars, no payment after that."),
])
def test_an_answer_or_a_loss_is_refused(heard, cleaned):
    assert changed_too_much(heard, cleaned)


def test_dictionary_spellings_may_replace_what_sounds_like_them():
    heard = "ask cooper netties team"
    assert changed_too_much(heard, "Ask the Kubernetes team.", ["Kubernetes"]) == ""
    assert changed_too_much("hello", "Kubernetes.", ["Kubernetes"])
    assert changed_too_much("move local whisper to post gress", "Move Local Wisper to Postgres.", ["Local Wisper", "Postgres"]) == ""
