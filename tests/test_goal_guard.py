"""Tests for the warning on a card with no goal behind it."""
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


def test_a_card_with_no_goal_behind_it_gets_a_warning():
    check = goal_guard.check_card_goal_link
    assert "no Pod Base `about` record" in check(_base_card())
    assert "B-215 has no linked goal" in check(_base_card(about="B-215"), query_missing_for=lambda rid: True)
    for reason in ({"unlinked_reason": "Orders are failing."}, {}):
        card = _base_card(about="B-215") if reason else _base_card(about="B-215", unlinked_reason="Orders are failing.")
        assert check(card, query_missing_for=lambda rid: True, **reason) == (
            "Unlinked card rationale noted (B-215 has no linked goal or leadership ask): Orders are failing.")


@pytest.mark.parametrize("about,missing", [("B-206", False), ("B-999", None), ("G-14", True), ("INC-42", True),
                                           ("PER-7", True), ("C-101", True)])
def test_a_linked_or_unreadable_record_gets_no_warning(about, missing):
    assert goal_guard.check_card_goal_link(_base_card(about=about), query_missing_for=lambda rid: missing) is None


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
                "For: I-28\n"
            ),
        )

    monkeypatch.setattr(goal_guard.subprocess, "run", fake_run_linked)
    assert goal_guard._query_thing_missing_for("B-206") is False

    def fake_run_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pd", timeout=3)

    monkeypatch.setattr(goal_guard.subprocess, "run", fake_run_timeout)
    assert goal_guard._query_thing_missing_for("B-206") is None


def test_submit_warns_and_posts_a_card_with_no_goal_behind_it(monkeypatch, tmp_path, capsys):
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(_base_card(about="B-215")))

    monkeypatch.setattr(config, "is_test_run", lambda: False)
    monkeypatch.setattr(config, "target", lambda to=None: {"channel": "C_TEST", "approver_name": "Amir"})
    monkeypatch.setattr(store, "check_submit_card", lambda card: None)
    monkeypatch.setattr(goal_guard, "_query_thing_missing_for", lambda rid: True)

    captured = {}

    def fake_submit_one(card, a, set_pos, thread=None):
        captured["card_keys"] = set(card.keys())
        captured["unlinked_reason"] = a.unlinked_reason
        return {"id": "CJ-9999", "versions": [{"n": 1, "card": card}], "test": False}

    monkeypatch.setattr(cli, "_check_cited_attribution", lambda card: None)
    monkeypatch.setattr(cli, "_enforce_submit_prep_gate", lambda card, a: None)
    monkeypatch.setattr(cli, "_check_human_routing", lambda card, a, target: None)
    monkeypatch.setattr(cli, "_submit_one", fake_submit_one)
    monkeypatch.setattr(cli, "_suggest_names", lambda *args, **kwargs: None)
    monkeypatch.setattr(slackapi, "read_thread", lambda thread: None)

    cli.main(["submit", str(card_path)])
    assert "Warning: B-215 has no linked goal" in capsys.readouterr().err and captured["unlinked_reason"] is None

    cli.main(["submit", str(card_path), "--unlinked-reason", "Active merchant billing loss $2k/day."])
    err = capsys.readouterr().err
    assert "Unlinked card rationale noted (B-215 has no linked goal or leadership ask)" in err
    assert captured["unlinked_reason"] == "Active merchant billing loss $2k/day."
