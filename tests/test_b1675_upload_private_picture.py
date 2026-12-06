"""Regression tests for B-1675: first image upload on approval card failing with bare invalid_blocks."""

import pytest
from slack_sdk.errors import SlackApiError

from approvals import slackapi


def test_upload_private_picture_waits_for_slack_file_processing(monkeypatch):
    polls = []

    class FakeClient:
        def files_upload_v2(self, **kw):
            return {"file": {"id": "F_NEW"}}

        def files_info(self, file):
            polls.append(file)
            if len(polls) < 3:
                return {"file": {"id": file}}
            return {"file": {"id": file, "original_w": 733, "original_h": 1149}}

    monkeypatch.setattr(slackapi, "client", lambda: FakeClient())
    monkeypatch.setattr(slackapi.time, "sleep", lambda _s: None)

    fid = slackapi.upload_private_picture(b"png-bytes", "img.png", "Picture 1")
    assert fid == "F_NEW"
    assert polls == ["F_NEW", "F_NEW", "F_NEW"]


def test_post_retries_bare_invalid_blocks_when_media_blocks_present(monkeypatch):
    calls = []

    class FakeClient:
        def chat_postMessage(self, **kw):
            calls.append(kw)
            if len(calls) < 3:
                raise SlackApiError("invalid_blocks", {"ok": False, "error": "invalid_blocks"})
            return {"ts": "1234.5678"}

    monkeypatch.setattr(slackapi, "client", lambda: FakeClient())
    monkeypatch.setattr(slackapi, "channel", lambda: "C123")
    monkeypatch.setattr(slackapi.time, "sleep", lambda _s: None)

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "hello"}},
        {"type": "image", "slack_file": {"id": "F_NEW"}, "alt_text": "Picture 1"},
    ]
    ts = slackapi.post(blocks, "hello", thread_ts="1.1")
    assert ts == "1234.5678"
    assert len(calls) == 3


def test_post_does_not_retry_invalid_blocks_without_media_blocks(monkeypatch):
    calls = []

    class FakeClient:
        def chat_postMessage(self, **kw):
            calls.append(kw)
            raise SlackApiError("invalid_blocks", {"ok": False, "error": "invalid_blocks"})

    monkeypatch.setattr(slackapi, "client", lambda: FakeClient())
    monkeypatch.setattr(slackapi, "channel", lambda: "C123")
    monkeypatch.setattr(slackapi.time, "sleep", lambda _s: None)

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "hello"}}]
    with pytest.raises(SlackApiError):
        slackapi.post(blocks, "hello", thread_ts="1.1")
    assert len(calls) == 1
