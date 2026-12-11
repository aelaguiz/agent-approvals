"""Tests for targeted card deadline stretching across working windows and updated expiry wording."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from approvals import config, core, listener, store

CT = ZoneInfo("America/Chicago")


@pytest.fixture
def target_env(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.setattr(
        config,
        "settings",
        lambda: {
            "timezone": "America/Chicago",
            "approver": "U_FOUNDER",
            "approver_name": "Alex",
            "channel": "C_MAIN",
            "approvers": {
                "partner": {
                    "approver": "U_PARTNER",
                    "approver_name": "Jordan",
                    "channel": "C_PARTNER",
                },
            },
            "team": {
                "partner": {
                    "user": "U_PARTNER",
                    "name": "Jordan",
                    "work": ["06:00", "15:00"],
                    "quiet": ["15:00", "02:00"],
                },
            },
            "team_answers_any": False,
            "handoff_hours": 8,
            "deputy_decides": True,
        },
    )
    return tmp_path


def _make_rec(*, target="partner", created, deadline, card_type="feature", status="pending", parts=None):
    c = {
        "type": card_type,
        "title": "Ship fix",
        "why": "Fixes a real bug.",
        "approves": "shipping the fix",
        "does_not_approve": "other changes",
    }
    if parts:
        c["parts"] = parts
    rec = {
        "id": "AP-9001",
        "type": card_type,
        "title": c["title"],
        "agent": "Engineering pod · engineer",
        "created": store.iso(created),
        "deadline": store.iso(deadline),
        "status": status,
        "test": False,
        "versions": [{"n": 1, "card": c, "posted_at": store.iso(created)}],
        "thread_ts": "1700000000.000100",
        "last_seen": None,
        "open_question": None,
        "decision": None,
        "done": None,
        "events": [],
        "outbox": [],
        "reach": {"agent": "Engineering pod · engineer"},
        "moves": [],
        "card_dirty": False,
    }
    if target is not None:
        rec["target"] = target
    return rec


def test_target_deadline_stretches_mid_sitting_to_window_close(target_env):
    # Submitted Wed Dec 9 6:26 am CT with 48h -> raw deadline Fri Dec 11 6:26 am CT -> snaps to Fri 3:00 pm CT
    start = datetime(2026, 12, 9, 6, 26, tzinfo=CT).astimezone(timezone.utc)
    due = core.target_deadline(start, 48, "partner")
    assert due.astimezone(CT) == datetime(2026, 12, 11, 15, 0, tzinfo=CT)


def test_target_deadline_stretches_friday_quiet_hours_through_monday_close(target_env):
    # Submitted Fri Dec 11 4:00 pm CT (quiet hours) with 48h -> raw Sun 4:00 pm CT -> stretches to Mon Dec 14 3:00 pm CT
    start = datetime(2026, 12, 11, 16, 0, tzinfo=CT).astimezone(timezone.utc)
    due = core.target_deadline(start, 48, "partner")
    assert due.astimezone(CT) == datetime(2026, 12, 14, 15, 0, tzinfo=CT)


def test_target_deadline_leaves_untargeted_cards_unchanged(target_env):
    start = datetime(2026, 12, 9, 6, 26, tzinfo=CT).astimezone(timezone.utc)
    due = core.target_deadline(start, 48, None)
    assert due == datetime(2026, 12, 11, 6, 26, tzinfo=CT).astimezone(timezone.utc)


def test_stretch_target_deadline_is_idempotent_and_extends_open_card_in_sweep(target_env, monkeypatch):
    # Open card expiring at Fri 6:26 am CT while now is Fri 5:30 am CT
    created = datetime(2026, 12, 9, 6, 26, tzinfo=CT).astimezone(timezone.utc)
    raw_due = datetime(2026, 12, 11, 6, 26, tzinfo=CT).astimezone(timezone.utc)
    now = datetime(2026, 12, 11, 5, 30, tzinfo=CT).astimezone(timezone.utc)
    monkeypatch.setattr(store, "now", lambda: now)

    rec = _make_rec(target="partner", created=created, deadline=raw_due)
    store.save(rec)

    assert core.needs_target_deadline_stretch(rec) is True
    changed = store.update(rec["id"], core.stretch_target_deadline_if_needed)
    assert changed is True

    updated = store.load(rec["id"])
    assert store.parse(updated["deadline"]).astimezone(CT) == datetime(2026, 12, 11, 15, 0, tzinfo=CT)
    assert updated["card_dirty"] is True

    # Idempotent: second check does not stretch again
    assert core.needs_target_deadline_stretch(updated) is False
    assert store.update(rec["id"], core.stretch_target_deadline_if_needed) is False

    # And after 3:00 pm CT it expires normally
    after_close = datetime(2026, 12, 11, 15, 1, tzinfo=CT).astimezone(timezone.utc)
    monkeypatch.setattr(store, "now", lambda: after_close)
    assert store.parse(updated["deadline"]) <= store.now()


def test_expiry_wording_clarifies_no_answer_is_not_a_no(target_env):
    created = datetime(2026, 12, 9, 6, 26, tzinfo=CT).astimezone(timezone.utc)
    raw_due = datetime(2026, 12, 11, 15, 0, tzinfo=CT).astimezone(timezone.utc)

    single = _make_rec(target="partner", created=created, deadline=raw_due)
    msg = core.msg_decision(single, "expired", "deadline")
    assert "No answer is not a no" in msg
    assert "ask again" in msg
    assert "Don't resubmit" not in msg

    multi = _make_rec(
        target="partner",
        created=created,
        deadline=raw_due,
        parts=[{"id": "p1", "title": "Fix A", "approves": "shipping A"}],
    )
    core.expire(multi)
    multi_msg = multi["outbox"][-1]["text"]
    assert "No answer is not a no" in multi_msg
    assert "ask again" in multi_msg
    assert "Don't resubmit" not in multi_msg
