"""Tests for PL-46 / CJ-1906 unlinked-card submission guard."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from approvals import cli, config, goal_guard, slackapi, store


def _base_card(**overrides):
    card = {
        "type": "account",
        "title": "Pause a legacy cron job",
        "part_of": None,
        "stands": {
            "whole": "Staging host cleanup",
            "his_latest": "No earlier words on this host; checked today.",
            "state": "not-on-his-mind",
        },
        "why": "Stop unnecessary log noise on the staging host.",
        "facts": [["Scope", "Staging host only"]],
        "approves": "Pausing the legacy cron job on staging.",
        "does_not_approve": "Deleting any production data.",
    }
    card.update(overrides)
    return card


def test_unlinked_card_without_about_refused_unless_rationale_provided():
    errs, warns = goal_guard.check_card_goal_link(_base_card())
    assert len(errs) == 1
    assert "no Pod Base `about` record" in errs[0]
    assert "--unlinked-reason" in errs[0]
    assert warns == []

    # Short stub rationale is still refused.
    errs_short, _ = goal_guard.check_card_goal_link(_base_card(), unlinked_reason="needed")
    assert len(errs_short) == 1

    # Concrete rationale allows submission with a 1-line warning.
    errs_ok, warns_ok = goal_guard.check_card_goal_link(
        _base_card(),
        unlinked_reason="Active checkout outage losing orders right now.",
    )
    assert errs_ok == []
    assert len(warns_ok) == 1
    assert "Active checkout outage" in warns_ok[0]


def test_about_with_missing_for_in_pod_base_refused_unless_rationale_provided():
    errs, warns = goal_guard.check_card_goal_link(
        _base_card(about="B-215"),
        query_missing_for=lambda rid: True if rid == "B-215" else False,
    )
    assert len(errs) == 1
    assert "`B-215` has no linked revenue goal or leadership ask" in errs[0]
    assert "pd change B-215 for" in errs[0]
    assert warns == []

    # JSON unlinked_reason also satisfies the gate.
    errs_ok, warns_ok = goal_guard.check_card_goal_link(
        _base_card(about="B-215", unlinked_reason="Processor compliance obligation with $5k fine risk."),
        query_missing_for=lambda rid: True,
    )
    assert errs_ok == []
    assert len(warns_ok) == 1
    assert "B-215" in warns_ok[0]


def test_linked_about_and_top_or_escalation_prefixes_pass_without_friction():
    # Linked thing (`For: ...` present -> query returns False).
    called = []
    errs, warns = goal_guard.check_card_goal_link(
        _base_card(about="B-206"),
        query_missing_for=lambda rid: called.append(rid) or False,
    )
    assert called == ["B-206"]
    assert errs == []
    assert warns == []

    # Top / escalation prefixes skip pd open completely.
    for prefix_id in ("D-832", "G-14", "INC-42", "PER-7", "C-101"):
        called_top = []
        errs, warns = goal_guard.check_card_goal_link(
            _base_card(about=prefix_id),
            query_missing_for=lambda rid: called_top.append(rid) or True,
        )
        assert called_top == [], f"{prefix_id} should not trigger pd open"
        assert errs == []
        assert warns == []


def test_pd_unavailable_or_error_fails_open():
    # Fail-open when query returns None (e.g. pd absent, timeout, or non-zero exit).
    errs, warns = goal_guard.check_card_goal_link(
        _base_card(about="B-999"),
        query_missing_for=lambda rid: None,
    )
    assert errs == []
    assert warns == []


def test_query_thing_missing_for_parses_pd_open_header(monkeypatch):
    monkeypatch.setattr(goal_guard.shutil, "which", lambda name: "/usr/local/bin/pd")

    def fake_run_missing(*args, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "B-215 · bug · Open · held by marketing-sellers (M-20)\n"
                "Fix micro-copy on seller badge\n"
                "https://pods.cratejoy.com/#/thing/B-215\n"
                "Missing: what it is for.\n"
                "pod marketing · opened Dec 9\n"
            ),
        )

    monkeypatch.setattr(goal_guard.subprocess, "run", fake_run_missing)
    assert goal_guard._query_thing_missing_for("B-215") is True

    def fake_run_linked(*args, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "B-206 · bug · Waiting · held by system-dashboard-engineer (M-73)\n"
                "Live screens breach speed bar\n"
                "https://pods.cratejoy.com/#/thing/B-206\n"
                "For: Amir’s ask D-647 › I-28\n"
            ),
        )

    monkeypatch.setattr(goal_guard.subprocess, "run", fake_run_linked)
    assert goal_guard._query_thing_missing_for("B-206") is False

    def fake_run_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pd", timeout=3)

    monkeypatch.setattr(goal_guard.subprocess, "run", fake_run_timeout)
    assert goal_guard._query_thing_missing_for("B-206") is None


def test_cmd_submit_enforces_goal_guard_and_strips_unlinked_reason_from_card(monkeypatch, tmp_path, capsys):
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(_base_card(about="B-215")))

    monkeypatch.setattr(config, "is_test_run", lambda: False)
    monkeypatch.setattr(config, "target", lambda to=None: {"channel": "C_TEST", "approver_name": "Amir"})
    monkeypatch.setattr(store, "check_submit_card", lambda card: None)
    monkeypatch.setattr(goal_guard, "_query_thing_missing_for", lambda rid: True)

    with pytest.raises(SystemExit) as exc:
        cli.main(["submit", str(card_path)])
    assert exc.value.code == 1
    assert "B-215" in capsys.readouterr().err

    # With --unlinked-reason, submit passes the guard and records unlinked_reason on rec (not on posted card).
    captured = {}

    def fake_submit_one(card, a, set_pos, thread=None):
        captured["card_keys"] = set(card.keys())
        captured["unlinked_reason"] = a.unlinked_reason
        return {"id": "CJ-9999", "versions": [{"n": 1, "card": card}], "test": False}

    monkeypatch.setattr(cli, "_check_cited_attribution", lambda card: None)
    monkeypatch.setattr(cli, "_enforce_submit_prep_gate", lambda card, a: None)
    monkeypatch.setattr(cli, "_check_human_routing", lambda card, a, target: None)
    monkeypatch.setattr(cli, "_unnamed_corrections", lambda card, held: [])
    monkeypatch.setattr(cli, "_submit_one", fake_submit_one)
    monkeypatch.setattr(cli, "_suggest_names", lambda *args, **kwargs: None)
    monkeypatch.setattr(slackapi, "read_thread", lambda thread: None)

    cli.main(["submit", str(card_path), "--unlinked-reason", "Active merchant billing loss $2k/day."])
    err = capsys.readouterr().err
    assert "Unlinked card rationale noted (B-215 has no linked goal or leadership ask)" in err
    assert captured["unlinked_reason"] == "Active merchant billing loss $2k/day."
