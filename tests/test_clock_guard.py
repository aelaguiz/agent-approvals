"""Tests for the future-clock-stamp guard on `approvals submit` and `approvals revise` (C-101)."""
from __future__ import annotations

from datetime import datetime
import json
from zoneinfo import ZoneInfo

import pytest

from approvals import cli, clock_guard, config, store

CST = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 9, 10, 30, tzinfo=CST)


def _base_card(**overrides):
    card = {
        "type": "account",
        "title": "Publish updated seller listing",
        "why": "Listing matches live Shopify catalog.",
        "part_of": None,
        "stands": {
            "whole": "nothing larger",
            "his_latest": "No prior thread.",
            "state": "not-on-his-mind",
        },
        "facts": [["Verified", "Checked live pages at 10:28 am Dec 9"]],
        "approves": "Publish the updated listing.",
        "does_not_approve": "No price or fee changes.",
    }
    card.update(overrides)
    return card


def test_c101_refuses_future_observation_stamps_in_facts():
    card = _base_card(
        facts=[
            ["Shopify, 10:40 am Dec 9", "3 listings active"],
            ["Live pages, 10:44 am Dec 9", "All 3 render cleanly"],
        ]
    )
    errs = clock_guard.check_card_future_clock_times(card, now=NOW, default_tz=CST)
    assert len(errs) == 2
    assert '"10:40 am"' in errs[0]
    assert "10 min ahead" in errs[0]
    assert "10:30 am CST, Dec 9" in errs[0]
    assert '"10:44 am"' in errs[1]
    assert "14 min ahead" in errs[1]


def test_allows_past_and_within_tolerance_stamps():
    card = _base_card(
        facts=[
            ["Shopify, 10:28 am Dec 9", "Checked live"],
            ["Live pages, 10:31 am Dec 9", "Within 2m tolerance"],
            ["Exact edge, 10:32 am Dec 9", "Still within 2m tolerance"],
        ]
    )
    assert clock_guard.check_card_future_clock_times(card, now=NOW, default_tz=CST) == []


def test_allows_future_deadlines_schedules_and_other_dates():
    card = _base_card(
        why="Scheduled to launch by 11:30 am CST unless held.",
        facts=[
            ["Deadline", "11:00 am"],
            ["Next check", "11:45 am CT"],
            ["Tomorrow", "10:40 am tomorrow"],
            ["Future date", "Dec 10 10:40 am"],
            ["Range", "10:15 am - 10:45 am"],
        ],
        table={
            "columns": ["Item", "Scheduled"],
            "rows": [["Email blast", "11:15 am"]],
        },
    )
    assert clock_guard.check_card_future_clock_times(card, now=NOW, default_tz=CST) == []


def test_refuses_future_stamp_in_table_and_nested_fields():
    card = _base_card(
        table={
            "columns": ["Surface", "Observed"],
            "rows": [["Checkout", "10:42 am Dec 9"]],
        },
        answers="Checked live at 10:45 am Dec 9 and confirmed.",
    )
    errs = clock_guard.check_card_future_clock_times(card, now=NOW, default_tz=CST)
    assert len(errs) == 2
    assert any("table.rows[0][1]" in e and "10:42 am" in e for e in errs)
    assert any("answers" in e and "10:45 am" in e for e in errs)


def test_cli_submit_refuses_future_stamp_and_allow_future_time_bypasses(tmp_path, monkeypatch, capsys):
    # Configure workspace timezone to America/Chicago and freeze store.now() to 10:30 am CST
    cfg_path = config.HOME / "config.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["timezone"] = "America/Chicago"
    cfg_path.write_text(json.dumps(cfg))
    monkeypatch.setattr(store, "now", lambda: NOW)

    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(_base_card(
        about="G-832",
        facts=[["Shopify, 10:40 am Dec 9", "3 listings active"]]
    )))

    # 1. Default submit must fail before touching Slack or session capture
    monkeypatch.setattr("sys.argv", ["approvals", "submit", str(card_path)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Card refused" in err
    assert "10:40 am" in err
    assert "--allow-future-time" in err

    # 2. With --allow-future-time, it passes the clock guard and reaches _submit_one
    called = []
    monkeypatch.setattr(cli, "_submit_one", lambda card, a, set_pos, thread=None: called.append(card) or {"id": "AP-1", "test": True, "versions": [{"card": card}]})
    monkeypatch.setattr(cli, "_suggest_names", lambda *args, **kwargs: None)
    monkeypatch.setattr("sys.argv", ["approvals", "submit", "--allow-future-time", str(card_path)])
    cli.main()
    assert len(called) == 1


def test_cli_revise_refuses_future_stamp_and_allow_future_time_bypasses(tmp_path, monkeypatch, capsys):
    cfg_path = config.HOME / "config.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["timezone"] = "America/Chicago"
    cfg_path.write_text(json.dumps(cfg))
    monkeypatch.setattr(store, "now", lambda: NOW)

    prev_card = _base_card()
    rec = {
        "id": "AP-42",
        "type": "account",
        "status": "pending",
        "agent": "marketing-sellers",
        "reach": {"agent": "marketing-sellers", "session_id": "s1"},
        "versions": [{"n": 1, "card": prev_card, "posted_at": NOW.isoformat()}],
        "events": [],
        "outbox": [],
        "moves": [],
        "thread_ts": None,
    }
    monkeypatch.setattr(store, "read", lambda cid: (rec, 1))
    monkeypatch.setattr(cli, "_check_owner", lambda r, me: None)
    monkeypatch.setattr(cli, "_check_revision", lambda r, prev=None: False)

    rev_card = _base_card(
        answers="correction: refreshed live page count.",
        changes="Updated Shopify and live page counts.",
        facts=[["Live pages, 10:44 am Dec 9", "All 3 render cleanly"]],
    )
    card_path = tmp_path / "revise.json"
    card_path.write_text(json.dumps(rev_card))

    # 1. Default revise refuses future stamp
    monkeypatch.setattr("sys.argv", ["approvals", "revise", "AP-42", str(card_path)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Card refused" in err
    assert "10:44 am" in err

    # 2. With --allow-future-time, it passes the clock guard (hits _check_cited_attribution sentinel)
    class _ReachedPastGuard(Exception):
        pass

    monkeypatch.setattr(cli, "_check_cited_attribution", lambda card, skip_id=None: (_ for _ in ()).throw(_ReachedPastGuard()))
    monkeypatch.setattr("sys.argv", ["approvals", "revise", "--allow-future-time", "AP-42", str(card_path)])
    with pytest.raises(_ReachedPastGuard):
        cli.main()
