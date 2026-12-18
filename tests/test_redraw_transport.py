"""Card redraw retries read the newest saved record before sending again."""
from types import SimpleNamespace
from urllib.error import URLError

import pytest
from slack_sdk.errors import SlackApiError

from approvals import slackapi

# Other tests' fixture delegates redraw_update to their ordinary Slack mock.
redraw_update = slackapi.redraw_update


@pytest.mark.parametrize(("error", "delay", "quick_retries"), [
    (SlackApiError("rate limited", SimpleNamespace(status_code=429, headers={"Retry-After": ["60"]})), 60.25, 5),
    (SlackApiError("invalid blocks", {"error": "invalid_blocks"}), 2, 7),
    (URLError("connection failed"), .75, 1),
])
def test_redraw_transport_defers_retry_to_the_card_worker(monkeypatch, error, delay, quick_retries):
    edits = []

    def update(**kw):
        edits.append(kw)
        raise error

    monkeypatch.setattr(slackapi, "redraw_client", lambda: SimpleNamespace(chat_update=update))
    monkeypatch.setattr(slackapi.random, "random", lambda: .25)
    blocks = [{"type": "image", "slack_file": {"id": "F-FIXTURE"}}]
    with pytest.raises(slackapi.RedrawRetry) as caught:
        redraw_update("1.2", blocks, "Fixture", channel_id="C-FIXTURE")
    assert len(edits) == 1 and edits[0]["blocks"] == blocks
    assert caught.value.delay == delay and caught.value.quick_retries == quick_retries


def test_redraw_client_does_not_retry_a_stale_request():
    client = slackapi.redraw_client()
    assert client.timeout == 30 and client.retry_handlers == []
