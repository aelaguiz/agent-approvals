"""Unit tests for closed-loop 1-tap Founder Undo / Train policy loop (I-1361 / PL-1500 Step 3.1)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from approvals import cards, core, digest, policy_training, store


def _sample_auto_approved_rec():
    return {
        "id": "AP-9001",
        "type": "content",
        "title": "Publish tutorial short",
        "agent": "Content · writer",
        "status": "approved",
        "thread_ts": "1796560000.000100",
        "versions": [{"n": 1, "card": {"type": "content", "title": "Publish tutorial short", "why": "Ready"}}],
        "decision": {
            "version": 1,
            "verdict": "approved",
            "where": "deputy",
            "by": "Chief of staff",
            "pol_id": "POL-3",
            "pol_version": 2,
        },
        "calls": [{
            "at": datetime.now(timezone.utc).isoformat(),
            "version": 1,
            "call": "approve",
            "live": True,
            "by": "Chief of staff",
            "why": "Matches POL-3",
        }],
        "events": [],
        "outbox": [],
    }


def _sample_needs_human_rec():
    return {
        "id": "AP-9002",
        "type": "content",
        "title": "New sponsor callout",
        "agent": "Growth · lead",
        "status": "pending",
        "thread_ts": "1796560000.000200",
        "versions": [{"n": 1, "card": {"type": "content", "title": "New sponsor callout", "why": "Partner ask"}}],
        "decision": None,
        "calls": [{
            "at": datetime.now(timezone.utc).isoformat(),
            "version": 1,
            "call": "his",
            "live": True,
            "by": "Chief of staff",
            "why": "Sponsor terms need founder eyes",
        }],
        "events": [],
        "outbox": [],
    }


def test_take_back_row_includes_1tap_pol_undo_button():
    rec = _sample_auto_approved_rec()
    row = cards.take_back_row(rec, 1)
    values = [el["value"] for el in row["elements"]]
    assert "AP-9001|1|pol_undo" in values
    assert "AP-9001|1|takeback" in values
    assert row["elements"][0]["style"] == "danger"


def test_needs_human_train_row_and_modals():
    rec = _sample_needs_human_rec()
    row = cards.needs_human_train_row(rec, 1)
    assert row["elements"][0]["value"] == "AP-9002|1|pol_train"
    undo_modal = cards.policy_undo_view(_sample_auto_approved_rec(), 1)
    assert undo_modal["private_metadata"] == "AP-9001|1|pol_undo"
    train_modal = cards.policy_train_view(rec, 1)
    assert train_modal["private_metadata"] == "AP-9002|1|pol_train"


def test_digest_summary_renders_1tap_undo_button_in_live_mode():
    rec = _sample_auto_approved_rec()
    d = {"live": True, "reach": {"agent": "Chief of staff"}}
    since = datetime.now(timezone.utc) - timedelta(hours=12)
    with patch("approvals.slackapi.message_url", return_value="https://slack.example/p1"), \
         patch("approvals.config.is_test_run", return_value=False):
        blocks, _ = digest.summary(d, since, [rec])
    undo_blocks = [b for b in blocks if b.get("block_id") == "deputy-undo"]
    assert len(undo_blocks) == 1
    assert undo_blocks[0]["elements"][0]["value"] == "AP-9001|1|pol_undo"


def test_build_policy_diff_proposal_undo_and_train_with_replay():
    fake_replay = lambda prop: {"ran": True, "passed": 32, "total": 32, "false_auto": 0, "note": "all green"}
    undo_prop = policy_training.build_policy_diff_proposal(
        _sample_auto_approved_rec(),
        kind="undo",
        reason="Never auto-approve when a sponsor is mentioned",
        replay_runner=fake_replay,
    )
    assert undo_prop["pol_id"] == "POL-3"
    assert "demoted_paused" in undo_prop["thread_text"]
    assert "32/32 passed (FALSE_AUTO=0)" in undo_prop["thread_text"]
    assert "pd policy set POL-3" in undo_prop["cli_hint"]

    train_prop = policy_training.build_policy_diff_proposal(
        _sample_needs_human_rec(),
        kind="train",
        reason="Auto-approve routine sponsor-free partner recaps under $0 spend",
        replay_runner=fake_replay,
    )
    assert train_prop["kind"] == "train"
    assert "32/32 passed (FALSE_AUTO=0)" in train_prop["thread_text"]
    assert "NEEDS_HUMAN training" in train_prop["thread_text"]


def test_undo_auto_approval_demotes_policy_before_reverting_card():
    rec = _sample_auto_approved_rec()
    called = []
    with patch.object(store, "demote_policy", side_effect=lambda *a, **kw: called.append((a, kw))):
        res = core.undo_auto_approval(rec, "Amir", "Sponsor mention must ask founder")
    assert res == "ok"
    assert len(called) == 1
    assert called[0][0][0] == "POL-3"
    assert rec["status"] == "pending"
    assert rec["decision"] is None
    assert rec["outbox"] and "POL-3 has been immediately demoted" in rec["outbox"][-1]["text"]
