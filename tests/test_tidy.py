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
    ("send it um. then call uh... Bob in the U.K. today", "Send it. Then call Bob in the U.K. today"),
    ("um", "um"),  # nothing else was said: keep it rather than paste nothing
])
def test_tidy(heard, expected):
    assert tidy(heard) == expected
