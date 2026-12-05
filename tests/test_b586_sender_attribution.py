"""Tests for B-586 / PL-396 Step 1.1: canonical pod+seat sender resolution and junk-agent rejection."""
from types import SimpleNamespace
import pytest

from approvals import cli, pods, reach


def test_capture_prefers_pods_here_over_junk_card_agent_and_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APPROVALS_FROM", raising=False)
    monkeypatch.delenv("APPROVALS_AGENT", raising=False)
    monkeypatch.delenv("PD_MEMBER", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    monkeypatch.setattr(pods, "here", lambda: {"pod": "feature", "copy": "designer-5"})

    who = reach.capture("2026-12-04-idea225-card")
    assert who["agent"] == "feature-designer-5"
    assert who["seat"] == {"pod": "feature", "copy": "designer-5"}


def test_capture_preserves_legitimate_non_pod_label(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APPROVALS_FROM", raising=False)
    monkeypatch.delenv("APPROVALS_AGENT", raising=False)
    monkeypatch.delenv("PD_MEMBER", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-2")
    monkeypatch.setattr(pods, "here", lambda: None)

    who = reach.capture("Amir's Claude session")
    assert who["agent"] == "Amir's Claude session"
    assert not reach.is_junk_agent(who["agent"])


@pytest.mark.parametrize(
    "junk",
    ["2026-12-04-idea225-card", "card", "psbrain", "merge-2040", "@me", "foo-deck", "draft.json"],
)
def test_submit_one_rejects_junk_sender(monkeypatch, tmp_path, junk):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APPROVALS_FROM", raising=False)
    monkeypatch.delenv("APPROVALS_AGENT", raising=False)
    monkeypatch.delenv("PD_MEMBER", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-3")
    monkeypatch.setattr(pods, "here", lambda: None)

    args = SimpleNamespace(agent=None, deadline_minutes=None, test=True, allow_parallel=None, to=None)
    card = {"type": "experiment", "title": "Test", "agent": junk}
    with pytest.raises(SystemExit) as exc:
        cli._submit_one(card, args, set_pos=None)
    assert exc.value.code != 0


def test_capture_drops_cwd_basename_fallback_and_submit_refuses(monkeypatch, tmp_path):
    """PL-444 / RQ-664 T1: never fall back to Path(cwd).name when no seat/env/--agent is present."""
    work_dir = tmp_path / "random-folder"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    monkeypatch.delenv("APPROVALS_FROM", raising=False)
    monkeypatch.delenv("APPROVALS_AGENT", raising=False)
    monkeypatch.delenv("PD_MEMBER", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-4")
    monkeypatch.setattr(pods, "here", lambda: None)

    who = reach.capture(None)
    assert who["agent"] is None

    args = SimpleNamespace(agent=None, deadline_minutes=None, test=True, allow_parallel=None, to=None)
    card = {"type": "experiment", "title": "Test"}
    with pytest.raises(SystemExit) as exc:
        cli._submit_one(card, args, set_pos=None)
    assert exc.value.code != 0
