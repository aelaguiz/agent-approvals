"""Regression tests for RUN-4898 / I-291: surface Q1-Q4 once on approvals submit if guide/read was skipped."""

import types

import pytest

from approvals import cli, reader


def _make_card(card_type="feature", title="Build wide frame", agent="Feature pod · lead"):
    return {"type": card_type, "title": title, "agent": agent}


def test_submit_refuses_once_with_q1_q4_when_no_guide_or_read_and_passes_on_resubmit(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    card = _make_card()
    args = types.SimpleNamespace(test=False, agent=None)

    # First submit without prior guide/read: refused once with Q1-Q4.
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, args)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Card not posted yet" in err
    assert reader.PRIMITIVE_QUESTIONS in err

    # Second submit of the same card after answering Q1-Q4: passes cleanly with no stall.
    cli._enforce_submit_prep_gate(card, args)
    assert capsys.readouterr().err == ""


def test_submit_sees_nothing_new_after_guide_or_read(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    card = _make_card(card_type="feature")
    args = types.SimpleNamespace(test=False, agent=None)

    # Recording guide for this seat + type lets submit pass immediately on first try.
    cli._record_local_prep("guide", "Feature pod · lead", "feature")
    cli._enforce_submit_prep_gate(card, args)
    assert capsys.readouterr().err == ""

    # Recording read for another type also lets submit pass immediately on first try.
    card2 = _make_card(card_type="player_message", title="Push notification")
    cli._record_local_prep("read", "Feature pod · lead", "player_message")
    cli._enforce_submit_prep_gate(card2, args)
    assert capsys.readouterr().err == ""


def test_submit_test_flag_bypasses_prep_gate(tmp_path, monkeypatch):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")

    cli._enforce_submit_prep_gate(_make_card(), types.SimpleNamespace(test=True, agent=None))
