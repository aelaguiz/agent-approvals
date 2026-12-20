"""B-610: `approvals read` and `approvals submit` name the seat the same way, so a seat's clean read lets its own
submit through however it gives its name, and nobody else's."""

import importlib
import json
import subprocess
import types

import pytest

from approvals import cli, config, reach, reader

SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID")
NAME_VARS = ("APPROVALS_FROM", "APPROVALS_AGENT", "PD_MEMBER")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    importlib.reload(cli)
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    for var in SESSION_VARS + NAME_VARS:
        monkeypatch.delenv(var, raising=False)
    # No pod seat folder here: the name comes only from the card, --agent or the environment.
    monkeypatch.setattr(reach.pods, "here", lambda *a, **kw: None)
    monkeypatch.setattr(reach.pods, "name", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "CJ"})
    monkeypatch.setattr(cli.store, "corrections", lambda t: [])
    monkeypatch.setattr(cli.store, "record_prep_run", lambda *a, **kw: None)
    monkeypatch.setattr(reader, "run", lambda brief, which, company: subprocess.CompletedProcess(
        [which], 0, stdout="HE WOULD STOP AT:\nnowhere\nSHOULD THIS CARD EXIST YET: yes\n", stderr=""))


def _card(**extra):
    card = {
        "type": "content",
        "title": "Publish the Trust page refresh",
        "approves": "Publishing the refreshed Trust page",
        "primitive_check": {
            "q1_base_today": "The Trust page is live and its sources are current in the record.",
            "q2_missing_primitive": "No missing primitive; the page and its publisher already exist.",
            "q3_retiring_or_replaced": "Replaces the older Trust page copy once the refresh publishes.",
            "q4_first_step_without_this_card": "Nothing publishes without the approver's yes on this card.",
        },
    }
    card.update(extra)
    return card


def _read(tmp_path, card, agent=None):
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card))
    cli.cmd_read(types.SimpleNamespace(card=[str(path)], reader="claude", agent=agent))


def _submit_gate(card, agent=None):
    cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=agent, reader_unavailable=None,
                                                              no_funnel_model=None))


def _refused(card, capsys, agent=None):
    capsys.readouterr()
    with pytest.raises(SystemExit):
        _submit_gate(card, agent=agent)
    return capsys.readouterr().err


def test_trust_lead_replay_read_unnamed_submit_with_agent_same_session(tmp_path, monkeypatch, capsys):
    """The Dec 18 case: read could not take --agent, so the receipt was saved as read::<key>; submit
    --agent 'Trust lead' looked for read:Trust lead:<key>. The same session's submit now passes."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "trust-lead-session")
    card = _card()
    _read(tmp_path, card)
    _submit_gate(card, agent="Trust lead")


@pytest.mark.parametrize("how", ["card", "flag", "approvals_from", "approvals_agent"])
def test_same_seat_passes_whichever_way_it_names_itself_across_sessions(tmp_path, monkeypatch, how):
    """With no shared session (a restart between read and submit), the name alone carries the receipt."""
    card, agent = _card(), None
    if how == "card":
        card["agent"] = "Trust lead"
    elif how == "flag":
        agent = "Trust lead"
    elif how == "approvals_from":
        monkeypatch.setenv("APPROVALS_FROM", "Trust lead")
    else:
        monkeypatch.setenv("APPROVALS_AGENT", "Trust lead")
    _read(tmp_path, card, agent=agent)
    _submit_gate(card, agent=agent)


def test_another_seat_read_does_not_pass(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "trust-lead-session")
    card = _card()
    _read(tmp_path, card, agent="Trust lead")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cfo-session")
    err = _refused(card, capsys, agent="CFO")
    assert "seat CFO" in err
    assert f"read:CFO:{cli._card_prep_keys(card)[0]}" in err
    assert "read:session=cfo-session:" in err


def test_another_unnamed_seat_does_not_pass_on_an_unnamed_read(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "trust-lead-session")
    card = _card()
    _read(tmp_path, card)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cfo-session")
    err = _refused(card, capsys, agent="CFO")
    assert "seat CFO" in err


@pytest.mark.parametrize("field,value", [
    ("type", "feature"),
    ("title", "Publish a different page"),
    ("approves", "Publishing every page"),
    ("primitive_check", {**_card()["primitive_check"], "q1_base_today": "Changed after the read was already clean."}),
])
def test_core_edit_needs_a_fresh_read(tmp_path, monkeypatch, capsys, field, value):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "trust-lead-session")
    card = _card()
    _read(tmp_path, card, agent="Trust lead")
    edited = {**card, field: value}
    err = _refused(edited, capsys, agent="Trust lead")
    assert f"read:Trust lead:{cli._card_prep_keys(edited)[0]}" in err


def test_reader_saying_no_withholds_the_receipt(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "trust-lead-session")
    monkeypatch.setattr(reader, "run", lambda brief, which, company: subprocess.CompletedProcess(
        [which], 0, stdout="SHOULD THIS CARD EXIST YET: no\n", stderr=""))
    card = _card()
    with pytest.raises(SystemExit):
        _read(tmp_path, card, agent="Trust lead")
    _refused(card, capsys, agent="Trust lead")


def test_read_accepts_agent_flag(capsys):
    with pytest.raises(SystemExit):
        cli.main(["read", "--help"])
    assert "--agent" in capsys.readouterr().out


def test_named_read_does_not_pass_another_name_in_the_same_session(tmp_path, monkeypatch, capsys):
    """Review of 2ff1771: read --agent 'Trust lead' then submit --agent CFO in one Codex thread passed on the session
    receipt. A named read is bound to its seat."""
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-one")
    card = _card()
    _read(tmp_path, card, agent="Trust lead")
    err = _refused(card, capsys, agent="CFO")
    assert "seat CFO" in err
    _submit_gate(card, agent="Trust lead")


def test_unnamed_read_does_not_pass_another_unnamed_session(tmp_path, monkeypatch, capsys):
    """Review of 2ff1771 (older than B-610): unnamed reads shared read::<key>, so any unnamed session passed."""
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-one")
    card = _card()
    _read(tmp_path, card)
    assert not any(k.startswith("read::") for k in cli._read_local_prep())
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-two")
    err = _refused(card, capsys)
    assert "seat (unnamed)" in err
    assert "read:session=thread-two:" in err
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-one")
    _submit_gate(card)


def test_no_name_and_no_session_keeps_no_receipt(tmp_path, monkeypatch, capsys):
    card = _card()
    _read(tmp_path, card)
    assert cli._read_local_prep() == {}
    err = _refused(card, capsys)
    assert "no seat name and no agent session" in err
