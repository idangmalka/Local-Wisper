import time

import pytest

from local_wisper.faithful import asked_snippets, changed_too_much


@pytest.mark.parametrize("heard, cleaned", [
    ("um so can you uh send it to Mark no to Sarah", "Can you send it to Sarah?"),
    ("the total is twenty three thousand dollars which is twelve percent more", "The total is $23,000, which is 12% more."),
    ("git checkout dash b feature slash login", "git checkout -b feature/login"),
    ("the shopping list is bullet point milk bullet point eggs bullet point two loaves of bread",
     "The shopping list is:\n- milk\n- eggs\n- two loaves of bread"),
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
    ("buy two loaves and three eggs", "Buy:\n- 2 loaves\n- 3 eggs"),
    ("pay ten no wait twelve dollars", "Pay $12."),
    ("oh I see two of them", "I see two of them."),
    ("I don't think we should, um, I don't think we should go", "I don't think we should go."),
    ("a hundred people came", "100 people came."),
    ("it is no where near the sea and no one knows", "It is nowhere near the sea, and no one knows."),
    ("one and a half hours", "1.5 hours."),
    ("calculate x times y plus z", "Calculate x*y + z."),
    ("calculate x/y", "Calculate x / y."),
    ("we moved to the UK", "We moved to the U.K."),
    ("x to the power of two", "x**2"),
    ("the shopping list is milk eggs", "The shopping list is:\n* milk\n* eggs"),
    ("open docs slash plan or https colon slash slash example dot com", "Open docs/plan or https://example.com."),
    ("the flat is 90 m\u00b2", "The flat is 90 m\u00b2."),
    ("wake me at nine a m", "Wake me at 9 a.m."),
    ("wake me at nine thirty pm", "Wake me at 9:30 PM."),
    ("we are open 24/7", "We are open 24/7."),
    ("the fee is .5 percent", "The fee is 0.5%."),
    ("the fee is point five percent", "The fee is .5%."),
    ("pay five dollars", "Pay $5.00."),
    ("the rent is 1,500 dollars", "The rent is $1,500.00."),
    ("call 555 1234", "Call 555-1234."),
    ("the ratio is 1:2", "The ratio is 1:2."),
    ("if x is less than 5", "If x < 5"),
    ("two plus two equals four", "2 + 2 = 4"),
    ("i write c plus plus", "I write C++."),
    ("meet at 3:30 not 4:30", "Meet at 3:30, not 4:30."),
    ("New Line Cinema made the film", "New Line Cinema made the film."),
    ("check if it's the database or if it's something else", "Check whether it's the database or something else."),
    ("pay five dollars and five cents", "Pay $5.05."),
    ("take half a tablet", "Take ½ a tablet."),
    ("call me at ten past five", "Call me at 5:10."),
    ("it costs five to ten dollars", "It costs $5 to $10."),
    ("sales grew in the third quarter", "Sales grew in Q3."),
    ("we use version three point fifteen point two", "We use version 3.15.2."),
    ("not five but six", "Not 5 but 6."),
    ("open the door", "Open the door."),
    ("we need a new line of credit", "We need a new line of credit."),
    ("dear Dana new paragraph see you soon new line Idan", "Dear Dana,\n\nSee you soon.\nIdan"),
    ("is it ready question mark", "Is it ready?"),
    ("open bracket draft close bracket", "(draft)"),
    ("the file is docs slash plan dot md", "The file is docs/plan.md."),
    ("I want to, you know, change the the logo", "I want to change the logo."),
    ("we meet on Monday sorry Tuesday", "We meet on Tuesday."),
])
def test_a_real_clean_up_is_accepted(heard, cleaned):
    assert changed_too_much(heard, cleaned) == ""


@pytest.mark.parametrize("heard, cleaned", [
    ("what's the capital of France", "The capital of France is Paris, a city on the Seine known for the Eiffel Tower."),
    ("write a function that adds two numbers", "def add(a, b):\n    result = a + b\n    return result\n\nprint(add(1, 2)) # 3"),
    ("please move the meeting to Thursday and tell everyone to bring their laptop and the printed report", "Move the meeting."),
    ("can you help me plan my week", "Of course! Tell me your priorities."),
    ("hello there", ""),
    ("buy two loaves and three eggs", "- 2 loaves\n- 3 eggs"),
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
    ("Pay Alice 12 and Bob 34", "Pay Alice 1 and Bob 234."),
    ("Pay Alice 15 dollars and Bob 50 euros", "Pay Alice 15 euros and Bob 50 dollars."),
    ("Use 5 to 10 percent", "Use 510%."),
    ("Use 5-10 percent", "Use 510%."),
    ("Wait 5 \u2013 10 minutes", "Wait 510 minutes."),
    ("Wait 5\u2013 10 minutes", "Wait 510 minutes."),
    ("Wait 5- 10 minutes", "Wait 510 minutes."),
    ("Wait 5\u201110 minutes", "Wait 510 minutes."),
    ("Ship 12 boxes and 3 crates", "Ship 1 box and 23 crates."),
    ("Ship 12 boxes and 3 crates", "Ship 12 crates and 3 boxes."),
    ("The appointment is at a quarter past five", "The appointment is at five."),
    ("The appointment is at ten past five", "The appointment is at ten to five."),
    ("Take half a tablet", "Take a tablet."),
    ("we use version three point ten", "We use version 3.1."),
    ("Open the door", "Close the door."),
    ("Calculate x/y", "Calculate x*y."),
    ("Calculate x**2", "Calculate x*2."),
    ("Calculate x ** -2", "Calculate x * -2."),
    ("2**-3", "2*-3"),
    ("Use x times y", "Use x**y."),
    ("Use x / y", "Use x * y."),
    ("Calculate x+y", "Calculate x-y."),
    ("Calculate (a+b)*c", "Calculate (a+b)/c."),
    ("We need 1000-2000 units", "We need 10002000 units."),
    ("The price is $1,000-2,000", "The price is $10,002,000."),
    ("Wake me at 9am", "Wake me at 9."),
    ("Wake me at 9 am", "Wake me at 9 pm."),
    ("It is 2^3", "It is 23."),
    ("They are 5'10 tall", "They are 510 tall."),
    ("Set it to 1e-5", "Set it to 1e5."),
    ("The fee is .5 percent", "The fee is 5%."),
    ("The fee is five percent", "The fee is .5%."),
    ("Use .5 mg", "Use 5 mg."),
    ("The ratio is 1:2", "The ratio is 12."),
    ("The ratio is 1:20", "The ratio is 120."),
    ("Set the timer for 1:00:30", "Set the timer for 1:30."),
    ("We need 100-200 units", "We need 100200 units."),
    ("We need 100 200 units", "We need 100200 units."),
    ("version 3.10", "Version 3.1."),
    ("we are not sorry we came", "We came."),
    ("do not scratch that paint", "Do paint."),
    ("this is not a correction to the contract", "This is to the contract."),
    ("if x < 5", "If x > 5"),
    ("if x <= 5", "If x < 5"),
    ("5 + 3", "5 * 3"),
    ("stop marking or scratching the wall", "Stop marking scratching the wall."),
    ("Do not open the door", "Do not close the door."),
    ("Not 5 but 6", "5 but not 6."),
    ("We need a new line of credit", "We need a line of credit."),
    ("turn off the light", "Turn on the light."),
    ("you owe me ten dollars", "I owe you $10."),
    ("take the red or the blue one", "Take the red and the blue one."),
    ("we should increase the price", "We should decrease the price."),
    ("the meeting is on Tuesday", "The meeting is on Thursday."),
    ("there is a delay, no payment is due", "There is a delay, payment is due."),
    ("the company has no debt", "The company has debt."),
    ("please turn the kitchen lights off before you leave the house tonight and lock both of the doors",
     "Please turn the kitchen lights on before you leave the house tonight and lock both of the doors."),
    ("please send the signed contract to Alice this afternoon unless the bank calls us about the missing payment",
     "Please send the signed contract to Alice this afternoon. The bank calls us about the missing payment."),
    ("pay ten dollars, no payment after that", "Pay dollars, no payment after that."),
])
def test_an_answer_or_a_loss_is_refused(heard, cleaned):
    assert changed_too_much(heard, cleaned)


def test_dictionary_spellings_may_replace_what_sounds_like_them():
    heard = "ask cooper netties team"
    assert changed_too_much(heard, "Ask the Kubernetes team.", ["Kubernetes"]) == ""
    assert changed_too_much("hello", "Kubernetes.", ["Kubernetes"])
    assert changed_too_much("move local whisper to post gress", "Move Local Wisper to Postgres.", ["Local Wisper", "Postgres"]) == ""


@pytest.mark.parametrize("stuck", ["test ", "I want to go, ", "and the ", "five ", "no wait five ", "or if it is ", "no "])
def test_a_stuck_repeat_is_compared_quickly(stuck):
    started = time.perf_counter()
    heard = stuck * 400
    assert changed_too_much(heard, heard) == ""
    assert changed_too_much(heard, heard + "extra banana")
    assert time.perf_counter() - started < 5  # about one second, on a computer with nothing else to do


SNIPPETS = ["my home address", "my work address", "my old address", "my personal signature", "my professional signature",
            "my first signature", "my signature", "sign off"]


@pytest.mark.parametrize("heard, cleaned, fine", [
    ("send my home address to Bob", "Send ⟦S1⟧ to Bob.", True),
    ("thanks um my signature", "Thanks.\n\n⟦S7⟧", True),
    ("thanks signoff", "Thanks. ⟦S8⟧", True),
    ("send my home addres", "Send ⟦S1⟧.", True),  # a small mis-hearing
    ("send my home address and my work address", "Send ⟦S1⟧ and ⟦S2⟧.", True),
    ("send my home address and my work address", "Send ⟦S2⟧ and ⟦S1⟧.", False),
    ("send my home address", "Send ⟦S2⟧.", False),
    ("send my new address", "Send ⟦S3⟧.", False),
    ("use my personal signature", "Use ⟦S5⟧.", False),
    ("insert my second signature", "Insert ⟦S6⟧.", False),
    ("that is not my signature", "That is ⟦S7⟧.", False),
    ("send my signature to Bob", "Send to Bob ⟦S7⟧.", False),
    ("send my signature", "Send ⟦S7⟧ ⟦S7⟧.", False),
    ("send my signature", "Send ⟦S99⟧.", False),
])
def test_only_the_snippet_that_was_said_is_put_in_where_it_was_said(heard, cleaned, fine):
    assert (changed_too_much(heard, cleaned, [], SNIPPETS) == "") == fine


def test_a_mistake_in_the_check_only_costs_the_clean_up(monkeypatch):
    monkeypatch.setattr("local_wisper.faithful._tokens", lambda *a, **k: 1 / 0)
    assert changed_too_much("hello", "Hello.") == "the comparison failed"


INSIDE = ["my address", "my address in London", "signature", "my work signature", "colour", "color code"]


@pytest.mark.parametrize("heard, cleaned, fine", [
    ("send my address in London", "Send \u27e6S2\u27e7.", True),
    ("send my address in London", "Send \u27e6S1\u27e7 in London.", False),
    ("send my address in Londen", "Send \u27e6S1\u27e7 in London.", False),
    ("send my address in Paris", "Send \u27e6S1\u27e7 in Paris.", True),
    ("use my work signature", "Use \u27e6S4\u27e7.", True),
    ("use my work signature", "Use my work \u27e6S3\u27e7.", False),
    ("use my home signature", "Use my home \u27e6S3\u27e7.", True),
    ("send my address", "Send my address.", False),  # it was asked for
    ("send my address no my work signature", "Send \u27e6S4\u27e7.", True),
    ("send my my address", "Send \u27e6S1\u27e7.", True),
])
def test_a_trigger_inside_another_is_not_used(heard, cleaned, fine):
    assert (changed_too_much(heard, cleaned, [], INSIDE) == "") == fine


@pytest.mark.parametrize("heard, cleaned", [
    ("Use 5 lb", "Use \u00a35"), ("Use \u00a35", "Use 5 lbs"), ("Calculate x - y", "Calculate x y"),
    ("use 5 mm screws", "Use 5 screws"), ("use 5 mm screws", "Use 5 cm screws"), ("five mm", "Five."),
    ("Set the rate to, um, .5 percent", "Set the rate to 5 percent"), ("Convert mm to inches", "Convert to inches"),
    ("Calculate x - 5", "Calculate x 5"), ("Calculate a - b", "Calculate a b"), ("Calculate 5 - x", "Calculate 5 x"),
    ("Calculate b - a", "Calculate b a"), ("x - a equals five", "x equals five"),
    ("Calculate x - a and add three", "Calculate x and add three"), ("Use mm, not inches.", "Use not inches."),
    ("Convert it to mm, please.", "Convert it to please."),
    ("Wait 5 \u2013 10 minutes", "Wait 5 minus 10 minutes"),
])
def test_a_changed_unit_or_sign_is_refused(heard, cleaned):
    assert changed_too_much(heard, cleaned)


@pytest.mark.parametrize("heard, cleaned", [
    ("Use 5 lb", "Use 5 lbs."), ("use five pounds", "Use 5 lb."), ("it costs five pounds", "It costs \u00a35."),
    ("x minus y", "x - y"), ("Calculate x - y", "Calculate x - y."), ("a five millimeter gap", "A 5 mm gap."),
    ("mm use it", "Use it."), ("Set the rate to, um, .5 percent", "Set the rate to 0.5 percent."),
    ("Convert mm to inches", "Convert millimeters to inches."), ("x minus five", "x - 5"), ("Calculate a - b", "Calculate a - b."),
    ("Wait 5 to 10 minutes", "Wait 5 \u2013 10 minutes."), ("x minus a equals five", "x - a equals 5"),
    ("mm convert to PDF", "Convert to PDF."), ("Convert 5cm to mm please", "Convert 5 cm to millimeters, please."),
    ("Convert it to mm, please.", "Convert it to millimeters, please."), ("Use mm, not inches.", "Use millimeters, not inches."),
    ("we take plan b - i think it works", "We take plan B. I think it works."),
])
def test_the_same_unit_or_sign_written_differently_is_fine(heard, cleaned):
    assert changed_too_much(heard, cleaned) == ""


def test_a_snippet_right_after_a_comma_is_found():
    text = "Thanks,my signature"
    assert [(text[a:b], n) for a, b, n in asked_snippets(text, ["my signature"])] == [("my signature", 1)]
    assert asked_snippets("pay 1,000 to me", ["my signature"]) == []
