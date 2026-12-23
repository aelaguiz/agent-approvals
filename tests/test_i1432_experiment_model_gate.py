"""Regression tests for I-1432 / RQ-1867:R2 & R5: an experiment card brings its model sheet, and at Cratejoy a math audit."""

import importlib
import json
import subprocess
import types

import pytest

from approvals import cli, config, reader

SHEET_URL = "https://docs.google.com/spreadsheets/d/1fbiKPm5tjQvhP_StQ81t9Kn7R1rQvvKi0QxWuYWRxXo/edit"


@pytest.fixture(autouse=True)
def _restore_real_prep_gate():
    importlib.reload(cli)


@pytest.fixture
def cratejoy(monkeypatch):
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Dan", "id_prefix": "CJ"})


@pytest.fixture
def poker_skill(monkeypatch):
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})


def _valid_primitive_check():
    return {
        "q1_base_today": "Opened live onboarding paywall flow and verified current 34/1000 baseline in pd read.",
        "q2_missing_primitive": "No missing upstream primitive; both paywall screens and telemetry hooks are already built.",
        "q3_retiring_or_replaced": "Tests replacing the current post-onboarding paywall for 50% of eligible new sign-ups.",
        "q4_first_step_without_this_card": "Nothing upstream can move without the approver's go-ahead to start the split.",
    }


def _experiment_card(**overrides):
    card = {
        "type": "experiment",
        "title": "Start 50/50 onboarding paywall experiment",
        "why": "Should this be an experiment? Yes: reverts to today's paywall if behind; 1,400 weekly reach reads +3 pts in 2 weeks.",
        "approves": "starting the 50/50 onboarding paywall split for 2 weeks.",
        "agent": "Product pod · product-play-undecided-v2",
        "facts": [["Testing", "New onboarding paywall vs today's, 50/50"]],
        "primitive_check": _valid_primitive_check(),
    }
    card.update(overrides)
    return card


def _record_read_receipt(card):
    seat = cli._prep_seat(card.get("agent"))
    for key in cli._card_prep_keys(card):
        cli._record_local_prep("read", seat, key)


def test_experiment_start_missing_sheet_and_audit_is_blocked(tmp_path, monkeypatch, capsys, cratejoy):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card()
    _record_read_receipt(card)

    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "bottoms-up funnel model gate" in err
    assert "docs.google.com/spreadsheets/d/" in err
    assert "independent math audit" in err


def test_experiment_start_with_sheet_but_no_math_audit_is_blocked(tmp_path, monkeypatch, capsys, cratejoy):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card(
        facts=[
            ["Testing", "New onboarding paywall vs today's, 50/50"],
            ["Model sheet", SHEET_URL],
        ]
    )
    _record_read_receipt(card)

    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "independent math audit" in err
    assert "missing live Google Sheet URL" not in err


def test_experiment_start_with_audit_but_no_sheet_is_blocked(tmp_path, monkeypatch, capsys, cratejoy):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card(
        facts=[
            ["Checked", "Independent math audit PASS by product-analyst"],
        ]
    )
    _record_read_receipt(card)

    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "missing live Google Sheet URL" in err


def test_experiment_start_rejects_self_audit(tmp_path, monkeypatch, capsys, cratejoy):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card(
        facts=[["Model sheet", SHEET_URL]],
        model_audit={"auditor": "product-play-undecided-v2", "status": "PASS"},
    )
    _record_read_receipt(card)

    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None))
    assert exc.value.code == 1
    assert "must not be the proposing seat" in capsys.readouterr().err


def test_experiment_start_with_sheet_and_independent_audit_passes(tmp_path, monkeypatch, capsys, cratejoy):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card(
        facts=[
            ["Model sheet", SHEET_URL],
            ["Checked", "Independent math audit PASS by product-analyst (0 formula errors, canonical inputs verified)"],
        ]
    )
    _record_read_receipt(card)

    cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None))
    assert capsys.readouterr().err == ""


def test_poker_skill_card_needs_its_sheet_and_no_audit(tmp_path, monkeypatch, capsys, poker_skill):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    args = types.SimpleNamespace(test=False, agent=None)

    card = _experiment_card(facts=[["Model sheet", SHEET_URL], ["Checked", "Nobody has checked the number yet"]])
    _record_read_receipt(card)
    cli._enforce_submit_prep_gate(card, args)
    assert capsys.readouterr().err == ""

    no_sheet = _experiment_card()
    _record_read_receipt(no_sheet)
    with pytest.raises(SystemExit):
        cli._enforce_submit_prep_gate(no_sheet, args)
    err = capsys.readouterr().err
    assert "missing live Google Sheet URL" in err
    assert "math audit" not in err


@pytest.mark.parametrize(
    "title,approves",
    [
        ("End X-497 onboarding paywall test and revert to control", "ending X-497 and returning 100% of users to control."),
        ("Stop the trial-to-paid split early due to harm", "stopping the split and turning off the variant."),
        ("Ship winner of X-408 to 100% of users", "shipping the winning variant to 100%."),
        ("Pause holdout X-427", "pausing X-427."),
    ],
)
def test_hold_experiment_stops_and_endings_pass_without_sheet(tmp_path, monkeypatch, capsys, title, approves):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card(title=title, approves=approves, facts=[["Result", "Control won by 4.2 pts"]])
    _record_read_receipt(card)

    assert reader.is_experiment_stop_or_ending(card)
    assert reader.validate_experiment_model(card) == []
    cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None))
    assert capsys.readouterr().err == ""


def test_hold_infra_guard_passes_with_concrete_no_funnel_model_and_rejects_stub(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(tmp_path / "prep_runs.json"))
    card = _experiment_card(
        title="Run 50/50 backend cache crash-guard split",
        approves="enabling the 50/50 cache crash-guard split for 72h.",
    )
    _record_read_receipt(card)

    # Stub reason is rejected
    with pytest.raises(SystemExit) as exc:
        cli._enforce_submit_prep_gate(card, types.SimpleNamespace(test=False, agent=None, no_funnel_model="n/a"))
    assert exc.value.code == 1
    assert "no_funnel_model" in capsys.readouterr().err

    # Concrete HOLD reason passes cleanly
    cli._enforce_submit_prep_gate(
        card,
        types.SimpleNamespace(
            test=False,
            agent=None,
            no_funnel_model="Pure backend cache crash-guard split making zero funnel-lift claim",
        ),
    )
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("card_type", ["feature", "budget", "email", "reply", "purchase"])
def test_hold_direct_ship_and_non_experiment_cards_never_trigger_experiment_model_gate(card_type):
    card = {"type": card_type, "title": "Direct-ship bug fix for paywall crash"}
    assert reader.validate_experiment_model(card) == []


@pytest.mark.parametrize("prefix,ask,check", [
    ("CJ", "math auditor PASS", "INDEPENDENT MATH AUDIT CHECK"),
    ("AP", "second agent", "MODEL AND SECOND AGENT"),
])
def test_guide_and_reader_brief_surface_experiment_model_check(monkeypatch, prefix, ask, check):
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": prefix})
    # approvals guide experiment (card=None) prints the experiment model reminder for that company
    guide_lines = cli._prep_check_lines("experiment")
    assert any("Experiment model check" in line and ask in line and "docs.google.com/spreadsheets/d/" in line
               for line in guide_lines)

    # Stop/ending card skips the experiment model reminder in read prep lines
    stop_card = _experiment_card(title="End X-497 and return to control", approves="ending X-497.")
    assert not any("Experiment model check" in line for line in cli._prep_check_lines("experiment", card=stop_card))

    # reader.brief injects <experiment_model_check> + prompt for experiment cards, not feature cards
    settings = {"approver_name": "Amir"}
    exp_brief = reader.brief(_experiment_card(), settings)
    assert "<experiment_model_check>" in exp_brief
    assert "MODEL SHEET URL: none attached on card.json" in exp_brief
    assert check in exp_brief

    feat_brief = reader.brief({"type": "feature", "title": "Polish button"}, settings)
    assert "<experiment_model_check>" not in feat_brief


def test_cmd_read_withholds_receipt_when_experiment_model_missing(tmp_path, monkeypatch, capsys):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: explicit or "product-play-undecided-v2")
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})
    monkeypatch.setattr(
        reader,
        "run",
        lambda brief, which, company: subprocess.CompletedProcess(
            ["claude"], 0, stdout="HE WOULD STOP AT:\nnowhere\nSHOULD THIS CARD EXIST YET: yes\n", stderr=""
        ),
    )

    card_path = tmp_path / "exp_missing_sheet.json"
    card = _experiment_card()
    card_path.write_text(json.dumps(card))

    cli.cmd_read(types.SimpleNamespace(card=[str(card_path)], reader="claude"))
    err = capsys.readouterr().err
    assert "submit will refuse this" in err
    assert "bottoms-up funnel model check" in err
    assert not cli._has_local_prep(cli._prep_seat(card["agent"]), cli._card_prep_keys(card))
