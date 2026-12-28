"""What was said never reaches the log, whatever the Mac sends back."""

import logging

import httpx
import pytest

from local_wisper.lmstudio import LmStudio


@pytest.mark.parametrize("status, body", [
    (400, '{"error": "cannot read: SECRET context"}'), (404, "SECRET"), (500, "SECRET"), (401, "SECRET"),
    (200, "SECRET"), (200, '{"choices": "SECRET"}'), (200, '["SECRET"]'),
    (200, '{"choices": [{"message": {"content": ["SECRET"]}}]}'),
])
def test_nothing_that_was_said_reaches_the_log(caplog, status, body):
    caplog.set_level(logging.DEBUG)
    client = LmStudio("https://mac.test", "small", httpx.MockTransport(lambda request: httpx.Response(status, text=body)))
    text, problem = client.chat("system", [{"role": "user", "content": "SECRET"}], 1.0, 10)
    assert text is None and problem
    assert "SECRET" not in caplog.text and "SECRET" not in problem and (status == 200 or str(status) in caplog.text)


def test_a_broken_connection_does_not_bring_its_text_into_the_log(caplog):
    def broken(_request):
        raise httpx.RemoteProtocolError("illegal status line: SECRET")

    client = LmStudio("https://mac.test", "small", httpx.MockTransport(broken))
    assert client.chat("system", [{"role": "user", "content": "SECRET"}], 1.0, 10)[0] is None
    assert "RemoteProtocolError" in caplog.text and "SECRET" not in caplog.text
