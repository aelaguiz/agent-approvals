"""Regression tests for RUN-4898 / I-291: per-card submit Q1-Q4 gate."""

import types

import pytest

from approvals import cli, reader


def _make_card(card_type="feature", title="Build wide frame", agent="Feature pod · lead"):
    return {"type": card_type, "title": title, "agent": agent}


def test_submit_refuses_once_with_q1_q4_when_unread_and_passes_on_resubmit(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    card = _make_card()
    args = types.SimpleNamespace(test=False, agent=None)

    # First submit without prior read on this card: refused once with Q1-Q4.
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, args)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Card not posted yet" in err
    assert reader.PRIMITIVE_QUESTIONS in err

    # Second submit of the same card (even with minor typo edit) passes cleanly with no stall.
    edited = {**card, "body": "minor edit after answering Q1-Q4"}
    cli._enforce_submit_prep_gate(edited, args)
    assert capsys.readouterr().err == ""


def test_read_on_card_a_passes_card_a_but_does_not_waive_teammate_card_b_of_same_type(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    card_a = _make_card(card_type="content", title="Own content card A")
    card_b = _make_card(card_type="content", title="Teammate pre-built content card B")
    args = types.SimpleNamespace(test=False, agent=None)

    # Running guide content + read on card A passes card A with nothing new...
    cli._record_local_prep("guide", "Feature pod · lead", "content")
    for key in cli._card_prep_keys(card_a):
        cli._record_local_prep("read", "Feature pod · lead", key)
    cli._enforce_submit_prep_gate(card_a, args)
    assert capsys.readouterr().err == ""

    # ...but submitting teammate's different card B of the SAME type still surfaces Q1-Q4 once!
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card_b, args)
    assert exc.value.code == 1
    assert reader.PRIMITIVE_QUESTIONS in capsys.readouterr().err


def test_submit_test_flag_bypasses_prep_gate(tmp_path, monkeypatch):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")

    cli._enforce_submit_prep_gate(_make_card(), types.SimpleNamespace(test=True, agent=None))
