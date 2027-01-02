"""Regression test: macOS launchd daemons block indefinitely in open() on symlinks to /Volumes/<drive>/..."""

from pathlib import Path
from unittest.mock import patch

from approvals import transcripts


def test_external_volume_symlink_is_skipped_without_opening(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(transcripts.sys, "platform", "darwin")

    # 1. Symlink targeting /Volumes/<drive>/... must be skipped without calling open()
    ext_link = tmp_path / "archived.jsonl"
    ext_link.symlink_to("/Volumes/T7/aimgr-claude-logs/archived.jsonl")

    def boom(*args, **kwargs):
        raise AssertionError(f"must not call open() on external-volume symlink: {args}")

    with patch("builtins.open", side_effect=boom):
        assert transcripts._is_external_volume_symlink(str(ext_link)) is True
        assert transcripts.contains(str(ext_link), "(ref 2eaff7)") is False
        assert transcripts.first_user_text(str(ext_link)) is None
        assert transcripts.opening(str(ext_link)) is None
        assert transcripts.continues(str(ext_link)) is None
        assert transcripts._is_codex_subagent_rollout(str(ext_link)) is False
        assert transcripts.codex_model_effort(str(ext_link)) == (None, None)

    # 2. Normal local file and local symlink still read cleanly
    local_file = tmp_path / "active.jsonl"
    local_file.write_text('{"text": "hello (ref abc123)"}\n', encoding="utf-8")
    local_link = tmp_path / "active-link.jsonl"
    local_link.symlink_to(local_file)

    assert transcripts._is_external_volume_symlink(str(local_file)) is False
    assert transcripts._is_external_volume_symlink(str(local_link)) is False
    assert transcripts.contains(str(local_file), "(ref abc123)") is True
    assert transcripts.contains(str(local_link), "(ref abc123)") is True


def test_mark_acked_supersedes_unsent_bounce_on_bounced_card():
    from approvals import core

    rec = {
        "status": "bounced",
        "outbox": [
            {
                "ref": "01bd3d",
                "kind": "bounced",
                "needs_ack": True,
                "sent_at": None,
                "delivered_at": None,
                "acked_at": None,
                "seen_by_agent": False,
            },
            {
                "ref": "fb0001",
                "kind": "feedback",
                "needs_ack": True,
                "sent_at": None,
                "delivered_at": None,
                "acked_at": None,
                "seen_by_agent": False,
            },
        ],
    }
    kinds = core.mark_acked(rec)
    assert kinds == ["bounced"]
    assert rec["outbox"][0]["acked_at"] is not None
    assert rec["outbox"][0]["delivered_at"] is not None
    # Unsent feedback must still wait until actually sent/seen
    assert rec["outbox"][1]["acked_at"] is None
    assert rec["outbox"][1]["delivered_at"] is None


def test_contains_finds_a_ref_anywhere_reading_in_pieces(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "_PIECE", 8)
    f = tmp_path / "t.jsonl"
    for before in range(20):
        for after in range(20):
            f.write_bytes(b"x" * before + b"(ref abc123)" + b"y" * after)
            assert transcripts.contains(str(f), "(ref abc123)")
            assert not transcripts.contains(str(f), "(ref abc124)")
    f.write_bytes(b"")
    assert not transcripts.contains(str(f), "(ref abc123)")
