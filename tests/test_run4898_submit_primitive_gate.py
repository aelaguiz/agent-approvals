"""Regression tests for ST-15828 / RUN-5043 / I-291: structured primitive_check + bound read gate."""

import importlib
import json
import subprocess
import types

import pytest

from approvals import cli, config, reader


@pytest.fixture(autouse=True)
def _restore_real_prep_gate(monkeypatch):
    importlib.reload(cli)


def _valid_primitive_check():
    return {
        "q1_base_today": "Opened live pods.fun.country/#/reports and verified SR-* API + Web reader are live on #1004.",
        "q2_missing_primitive": "No missing Step-1 primitive; upstream schema, CLI, and Web/iOS surfaces are all merged and verified.",
        "q3_retiring_or_replaced": "Retires legacy TM-12 weekly cron and old M1 weekly-ops scripts after the first live Monday run.",
        "q4_first_step_without_this_card": "Nothing upstream can move without Amir's go-ahead to enable the Monday 3:30 am production schedule.",
    }


def _make_card(card_type="feature", title="Build wide frame", agent="Feature pod · lead", primitive_check=None):
    card = {"type": card_type, "title": title, "agent": agent}
    if primitive_check is not None:
        card["primitive_check"] = primitive_check
    return card


def test_submit_hard_blocks_missing_primitive_check_with_no_resubmit_bypass(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    card = _make_card()
    args = types.SimpleNamespace(test=False, agent=None)

    for _ in range(2):
        with pytest.raises(SystemExit) as exc:
            cli._enforce_submit_prep_gate(card, args)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "failed `primitive_check` gate" in err
        assert "q1_base_today" in err


@pytest.mark.parametrize("bad_value", ["", "n/a", "N/A", "none", "ok", "yes", "too short"])
def test_submit_refuses_stub_or_short_primitive_check_answers(tmp_path, monkeypatch, capsys, bad_value):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    pc = _valid_primitive_check()
    pc["q2_missing_primitive"] = bad_value
    card = _make_card(primitive_check=pc)
    args = types.SimpleNamespace(test=False, agent=None)

    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, args)
    assert exc.value.code == 1
    assert "q2_missing_primitive" in capsys.readouterr().err


def test_submit_requires_read_bound_to_exact_card_and_primitive_check_hash(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")

    card = _make_card(primitive_check=_valid_primitive_check())
    args = types.SimpleNamespace(test=False, agent=None)

    # Valid primitive_check but no approvals read yet -> blocked.
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, args)
    assert exc.value.code == 1
    assert "has not run `approvals read`" in capsys.readouterr().err

    # Recording a read on this exact (card + primitive_check) passes.
    for key in cli._card_prep_keys(card):
        cli._record_local_prep("read", "Feature pod · lead", key)
    cli._enforce_submit_prep_gate(card, args)
    assert capsys.readouterr().err == ""

    # Mutating primitive_check or approves after read invalidates the receipt!
    edited_pc = {**card, "primitive_check": {**card["primitive_check"], "q1_base_today": "Edited answer after read without re-running approvals read."}}
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(edited_pc, args)
    assert exc.value.code == 1

    edited_approves = {**card, "approves": "Expanded scope after read"}
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(edited_approves, args)
    assert exc.value.code == 1

    # Fixing a small wording stop in why/facts preserves the receipt (no endless re-read loop).
    capsys.readouterr()
    edited_wording = {**card, "why": "Tightened wording after cold-reader stop"}
    cli._enforce_submit_prep_gate(edited_wording, args)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("card_type", ["email", "reply", "budget", "purchase", "money", "account"])
def test_non_build_card_types_skip_primitive_check_gate(tmp_path, monkeypatch, card_type):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")
    cli._enforce_submit_prep_gate(_make_card(card_type=card_type), types.SimpleNamespace(test=False, agent=None))


def test_reader_auto_fallback_and_reader_unavailable_outage_escape(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})
    monkeypatch.setenv("CLAUDECODE", "1")

    seen_backends = []

    def fake_run(brief, which, company):
        seen_backends.append(which)
        if which == "claude":
            return subprocess.CompletedProcess(["claude"], 1, stdout="", stderr="Not logged in")
        return subprocess.CompletedProcess(["codex"], 0, stdout="HE WOULD STOP AT:\nnowhere\nSHOULD THIS CARD EXIST YET: yes\n", stderr="")

    monkeypatch.setattr(reader, "run", fake_run)
    card_path = tmp_path / "fallback.json"
    card = _make_card(title="Fallback card", primitive_check=_valid_primitive_check())
    card_path.write_text(json.dumps(card))
    cli.cmd_read(types.SimpleNamespace(card=[str(card_path)], reader=None))
    assert seen_backends == ["claude", "codex"]
    assert cli._has_local_prep("Feature pod · lead", cli._card_prep_keys(card))

    # --reader-unavailable bypasses only the read receipt (still validates primitive_check).
    unread = _make_card(title="Urgent card during total outage", primitive_check=_valid_primitive_check())
    cli._enforce_submit_prep_gate(
        unread,
        types.SimpleNamespace(test=False, agent=None, reader_unavailable="Both Claude and Codex backends returned 503"),
    )
    with pytest.raises(SystemExit):
        cli._enforce_submit_prep_gate(
            unread,
            types.SimpleNamespace(test=False, agent=None, reader_unavailable="down"),
        )


def test_cmd_read_does_not_record_receipt_without_valid_primitive_check(tmp_path, monkeypatch):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})
    monkeypatch.setattr(
        reader,
        "run",
        lambda brief, which, company: subprocess.CompletedProcess(["reader"], 0, stdout="HE WOULD STOP AT:\nnowhere\n", stderr=""),
    )

    # Card missing primitive_check: approvals read runs but writes NO receipt.
    no_pc_path = tmp_path / "no_pc.json"
    no_pc = _make_card()
    no_pc_path.write_text(json.dumps(no_pc))
    cli.cmd_read(types.SimpleNamespace(card=[str(no_pc_path)], reader="claude"))
    assert not cli._has_local_prep("Feature pod · lead", cli._card_prep_keys(no_pc))

    # Card WITH valid primitive_check: approvals read writes the bound receipt.
    with_pc_path = tmp_path / "with_pc.json"
    with_pc = _make_card(primitive_check=_valid_primitive_check())
    with_pc_path.write_text(json.dumps(with_pc))
    cli.cmd_read(types.SimpleNamespace(card=[str(with_pc_path)], reader="claude"))
    assert cli._has_local_prep("Feature pod · lead", cli._card_prep_keys(with_pc))


def test_cmd_read_withholds_receipt_and_exits_nonzero_when_reader_flags_no(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "feature-lead")
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})
    monkeypatch.setattr(
        reader,
        "run",
        lambda brief, which, company: subprocess.CompletedProcess(
            ["reader"],
            0,
            stdout="HE WOULD STOP AT:\nnowhere\nSHOULD THIS CARD EXIST YET: no: upstream surface is being retired.\n",
            stderr="",
        ),
    )

    card_path = tmp_path / "r2_card.json"
    card = _make_card(title="R2 retiring surface card", primitive_check=_valid_primitive_check())
    card_path.write_text(json.dumps(card))
    with pytest.raises(SystemExit) as exc:
        cli.cmd_read(types.SimpleNamespace(card=[str(card_path)], reader="claude"))
    assert exc.value.code == 1
    assert not cli._has_local_prep("Feature pod · lead", cli._card_prep_keys(card))
    assert "submit receipt withheld" in capsys.readouterr().err


def test_reader_brief_audits_primitive_check_without_changing_card_face():
    card = _make_card(primitive_check=_valid_primitive_check())
    # Amir's card face (card_text) never renders primitive_check!
    assert "q1_base_today" not in reader.card_text(card)
    assert "primitive_check" not in reader.card_text(card)
    # Cold reader brief receives <maker_primitive_check> + audit prompt!
    brief_text = reader.brief(card, {"approver_name": "Amir"})
    assert "<maker_primitive_check>" in brief_text
    assert "q1_base_today:" in brief_text
    assert "INTERNAL MAKER PRIMITIVE CHECK AUDIT" in brief_text


def test_submit_test_flag_bypasses_prep_gate(tmp_path, monkeypatch):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")

    cli._enforce_submit_prep_gate(_make_card(), types.SimpleNamespace(test=True, agent=None))


def test_read_and_submit_with_explicit_seat(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "ledger.json"))
    monkeypatch.setattr(cli.reach, "capture", lambda name: {"agent": name})
    monkeypatch.setattr(cli.store, "record_prep_run", lambda *a, **kw: True)
    monkeypatch.setattr(cli.store, "corrections", lambda _: [])
    monkeypatch.setattr(reader, "run", lambda *a: subprocess.CompletedProcess([], 0, "ok", ""))
    card = _make_card("content", agent=None, primitive_check=_valid_primitive_check())
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(card))
    cli.main(["read", str(path), "--agent", "editor"])
    args = types.SimpleNamespace(agent="editor")
    cli._enforce_submit_prep_gate(card, args)
    with pytest.raises(SystemExit):
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(agent="writer"))
    with pytest.raises(SystemExit):
        cli._enforce_submit_prep_gate(dict(card, title="Different title"), args)
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(path / "impossible.json"))
    with pytest.raises(SystemExit):
        cli.main(["read", str(path), "--agent", "editor"])
    assert "local submit receipt not saved" in capsys.readouterr().err


@pytest.mark.parametrize("label", ["", "  ", None])
def test_blank_header_refused_before_reader(tmp_path, monkeypatch, label):
    card = _make_card("content", primitive_check=_valid_primitive_check())
    card["table"] = {"columns": [label, "Total"], "rows": [["A", "1"]]}
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(card))
    monkeypatch.setattr(cli.store, "record_prep_run", lambda *a, **kw: pytest.fail("recorded invalid card"))
    with pytest.raises(SystemExit):
        cli.main(["read", str(path)])
    assert any("table.columns" in err for err in cli.cards.validate(card))
    card["table"]["columns"][0] = "Name"
    assert not any("table" in err for err in cli.cards.validate(card))


def test_anonymous_receipts_cannot_cross_seats_or_authorize_unknown(tmp_path, monkeypatch):
    ledger = tmp_path / "ledger.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(ledger))
    monkeypatch.setattr(cli.reach, "capture", lambda name: {"agent": name})
    card = _make_card("content", agent=None, primitive_check=_valid_primitive_check())
    key, = cli._card_prep_keys(card)
    assert not cli._record_local_prep("read", "", key)
    ledger.write_text(json.dumps({f"read::{key}": cli.time.time()}))
    for name in ("editor", None):
        with pytest.raises(SystemExit):
            cli._enforce_submit_prep_gate(card, types.SimpleNamespace(agent=name))
    ledger.write_text("{}")
    assert cli._record_local_prep("read", "editor", key)
    with pytest.raises(SystemExit):
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(agent=None))
