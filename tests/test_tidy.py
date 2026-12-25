import pytest

from local_wisper.tidy import tidy


@pytest.mark.parametrize("heard, expected", [
    ("um so I I think the the build is uh broken", "So I think the build is broken"),
    ("Um, yes. uh we can.", "Yes. We can."),
    ("I know that that is fine and she had had enough", "I know that that is fine and she had had enough"),
    ("the umbrella hummed", "The umbrella hummed"),
    ("hi Dana new paragraph um thanks, new line Idan", "Hi Dana\n\nThanks\nIdan"),
    ("We need a new line of credit.", "We need a new line of credit."),
    ("we are launching a new line today", "We are launching a new line today"),
    ("start a new paragraph for each topic", "Start a new paragraph for each topic"),
    ("New Line Cinema made the film", "New Line Cinema made the film"),
    ("send it um. then call uh... bob in the U.K. today", "Send it. Then call bob in the U.K. today"),
    ("Send it, um. Then call", "Send it. Then call"),
    ("Is it ready, um, uh? I think so", "Is it ready? I think so"),
    ("My email\nwork  starts um\nMonday", "My email\nwork starts\nMonday"),
    ("call, um... work today, uh... I think", "Call, work today, I think"),
    ("Send my email, um... Work starts", "Send my email... Work starts"),
    ("um", "um"),  # nothing else was said: keep it rather than paste nothing
])
def test_tidy(heard, expected):
    assert tidy(heard) == expected


@pytest.mark.parametrize("heard, expected", [
    ("use 5 mm screws", "Use 5 mm screws"),
    ("um a five mm gap and mm yes", "A five mm gap and mm yes"),
    ("is that in mm", "Is that in mm"),
    ("mm I think so", "I think so"),
    ("set the rate to, um, .5 percent", "Set the rate to, .5 percent"),
    ("set it to um .5", "Set it to .5"),
    ("Convert cm to mm", "Convert cm to mm"),
    ("convert mm to inches", "Convert mm to inches"),
    ("10 by 20, mm", "10 by 20, mm"),
    ("convert it to mm", "Convert it to mm"),
    ("mm convert to PDF", "Convert to PDF"),
    ("Convert it to mm, please.", "Convert it to mm, please."),
    ("Convert 5cm to mm please", "Convert 5cm to mm please"),
    ("Use mm, not inches.", "Use mm, not inches."),
    ("is it in cm, mm, or inches", "Is it in cm, mm, or inches"),
    ("mm to inches", "Mm to inches"),
    ("mm per second", "Mm per second"),
    ("so, mm, I think so", "So, I think so"),
    ("Yes. Mm, I think so.", "Yes. I think so."),
    ("mmm I think so", "I think so"),
    ("convert the file mm to PDF", "Convert the file mm to PDF"),
    (".5 percent", ".5 percent"),
    ("about .5 percent", "About .5 percent"),
    ("hello new line .5 percent", "Hello\n.5 percent"),
    ("use new line characters in this file", "Use new line characters in this file"),
])
def test_amounts_and_words_that_look_like_something_else_stay(heard, expected):
    assert tidy(heard) == expected
