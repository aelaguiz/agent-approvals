"""Managed owners use their registered terminal before a card can be sent."""
import json
from types import SimpleNamespace

import pytest

from approvals import cli, store


def test_submit_uses_the_verified_actor_and_preserves_native_return_path(monkeypatch):
    monkeypatch.setenv("PD_OWNER_SEAT", "unverified-local-name")
    monkeypatch.setenv("APPROVALS_FROM", "An unrelated display name")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "active-conversation")
    monkeypatch.setattr(cli.pods, "here", lambda: None)
    monkeypatch.setattr(cli, "_media", lambda *args: [])
    monkeypatch.setattr(cli.core, "target_deadline", lambda *args: store.now())

    def identity(args, **kwargs):
        assert args == ["pd", "_approval-asker"]
        result = dict(actor="inbox-lead", agent="System lead", member="M-10", proof="short-lived")
        return SimpleNamespace(returncode=0, stdout=json.dumps(result))

    def capture(record, media):
        assert record["agent"] == "System lead"
        assert record["versions"][0]["actor"] == "inbox-lead"
        assert record["reach"]["session_id"] == "active-conversation"
        assert record["reach"]["seat"] is None and not record["reach"].get("record_only")
        assert store.ASKER_PROOF.get() == "short-lived"
        raise store.Refused("stopped before creating anything")

    monkeypatch.setattr(cli.subprocess, "run", identity)
    monkeypatch.setattr(store, "create", capture)
    args = SimpleNamespace(agent="Display name", deadline_minutes=None, test=True)
    card = dict(title="A decision", type="budget")
    with pytest.raises(store.Refused, match="stopped before creating"):
        cli._submit_one(card, args, None)
    assert store.ASKER_PROOF.get() is None
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="{}"))

    def capture_fallback(record, media):
        assert record["agent"] == "An unrelated display name"
        assert record["versions"][0].get("actor") != "inbox-lead"
        assert record["reach"]["session_id"] == "active-conversation"
        assert store.ASKER_PROOF.get() is None
        raise store.Refused("stopped before creating anything")

    monkeypatch.setattr(store, "create", capture_fallback)
    with pytest.raises(store.Refused, match="stopped before creating"):
        cli._submit_one(card, args, None)
