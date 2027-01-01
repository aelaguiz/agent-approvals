"""Tests for PL-1569 / I-1397 Step 2.1: first-class `feature` card type in approvals CLI."""

import json
import subprocess
import types

import pytest

from approvals import cards, cli, config, reader, slackapi, store
from samples import SAMPLES


def test_feature_is_first_class_card_type_and_in_primitive_check_types():
    assert "feature" in cards.TYPES
    assert "feature" in reader.PRIMITIVE_CHECK_TYPES
    section = cli._type_section("feature")
    assert section.startswith("## feature\n")


def test_guide_feature_loads_learnings_and_visual_check(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")
    monkeypatch.setattr(store, "record_prep_run", lambda *a, **kw: None)
    monkeypatch.setattr(
        store,
        "learnings",
        lambda card_type: [
            {
                "id": "LN-900",
                "title": "Show today beside proposed on real rendered screens",
                "says": "Always attach real rendered screens beside today's screen.",
            }
        ]
        if card_type == "feature"
        else [],
    )
    cli.cmd_guide(types.SimpleNamespace(type="feature"))
    out = capsys.readouterr().out
    assert "LN-900" in out
    assert "## feature" in out
    assert out.count('"design_run"') == 2   # the paragraph and the example
    assert reader.GUIDE_PRIMITIVE_QUESTIONS in out


def test_read_with_type_feature_checks_its_words_and_lists_linked_records(tmp_path, monkeypatch):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})

    seen_briefs = []

    def fake_run(brief, which, company):
        seen_briefs.append(brief)
        return subprocess.CompletedProcess(
            ["claude"],
            0,
            stdout="HE WOULD STOP AT:\nnowhere\nSHOULD THIS CARD EXIST YET: yes\n",
            stderr="",
        )

    monkeypatch.setattr(reader, "run", fake_run)

    card_path = tmp_path / "feature_draft.json"
    card = {
        "title": "Quick rematch on post-game summary",
        "why": "38% of players start another Sit & Go within 60s.",
        "image": "/tmp/mock_rematch.png",
        "facts": [["Plan", "PL-1569 and RQ-1812"]],
        "approves": "shipping the quick rematch button per PL-1569",
    }
    card_path.write_text(json.dumps(card))

    cli.cmd_read(types.SimpleNamespace(card=[str(card_path)], reader="claude", card_type="feature"))
    assert len(seen_briefs) == 1
    brief = seen_briefs[0]
    assert "[feature card]" in brief
    assert "<linked_records>" in brief
    assert "/tmp/mock_rematch.png" not in brief.split("<linked_records>")[1]
    assert "PL-1569" in brief
    assert "RQ-1812" in brief
    assert "FEATURE CARD CHECK" in brief
    assert "Do NOT block clean v1 work" in brief


def _run_text(piece="F-16", procedure="PROC-152", **states):
    """`pd open` on a design run, with a numbered note under a step as real ones have."""
    names = ["find-out-why", "look-up", "draw-options-whole", "judge-it-rough", "make-it-buildable",
             "look-as-the-person-will", "check-the-build"]
    lines = ["RUN-123 · running · 6 of 7 done", f"Procedure: {procedure} Run the full design process · version 3 at start",
             f"For: {piece} Show the score", ""]
    for n, name in enumerate(names, 1):
        state = states.get(f"step{n}", "Open" if n == 7 else "Done")
        lines += [f"{n}. [{name}] Some title · designer", f"   {state}" + ("" if state == "Open" else " · designer · Dec 1 1:00 pm"),
                  f"   designer · Dec 1 1:00 pm · What I found: {states.get(f'note{n}', '')}", "", "5. **Size.** One bar.", "   Open to change.", ""]
    return "\n".join(lines)


@pytest.fixture
def submit(tmp_path, monkeypatch):
    """Submit a feature card with these fields while `pd open` answers with `pd`; returns the record."""
    monkeypatch.setenv("CODEX_THREAD_ID", "test-session")
    monkeypatch.setattr(slackapi, "post", lambda *args, **kw: "1.0")
    monkeypatch.setattr(slackapi, "permalink", lambda ts: "https://slack.test/request")
    real_run = subprocess.run

    def go(pd=None, code=0, **fields):
        def run(command, *args, **kwargs):
            if command[:2] != ["pd", "open"] or command[2] != "RUN-123":
                return real_run(command, *args, **kwargs)
            if isinstance(pd, Exception):
                raise pd
            assert pd is not None, "submit asked Pod Base about a run it had no need to read"
            return subprocess.CompletedProcess(command, code, stdout=pd, stderr="")

        monkeypatch.setattr(subprocess, "run", run)
        path = tmp_path / "card.json"
        path.write_text(json.dumps(dict(SAMPLES["content"], type="feature", about="F-16", **fields)))
        cli.main(["submit", str(path), "--agent", "Feature pod"])
        [rec] = store.all_records()
        return rec

    return go


@pytest.mark.parametrize("fields, pd, code, says", [
    ({}, None, 0, "no design run"),
    ({"design_run": "RUN-123", "no_design_run": "It changes nothing people see."}, None, 0, "both"),
    ({"no_design_run": "small fix"}, None, 0, "too short"),
    ({"design_run": "RUN-123"}, "refused: RUN-123 is not in the record. Find it with pd search <its name>.", 1, "no such run"),
    ({"design_run": "RUN-123"}, _run_text(procedure="PROC-1520"), 0, "not a run of the design process"),
    ({"design_run": "RUN-123"}, _run_text(step5="Open", step6="Open"), 0, "pd run RUN-123 done make-it-buildable -"),
    ({"design_run": "RUN-123"}, _run_text(step2="Skipped"), 0, "step 2 is skipped"),
    ({"design_run": "RUN-123"}, _run_text(piece="F-168"), 0, "isn't for F-16,"),
    ({"design_run": "RUN-123"}, _run_text(piece="F-168", note2="F-16 is on hold."), 0, "isn't for F-16,"),
])
def test_submit_turns_back_a_feature_card_without_its_own_finished_design_run(submit, capsys, fields, pd, code, says):
    with pytest.raises(SystemExit):
        submit(pd, code, **fields)
    assert says in capsys.readouterr().err
    assert store.all_records() == []


@pytest.mark.parametrize("fields, pd", [
    ({"design_run": "RUN-123"}, _run_text()),
    ({"design_run": "RUN-123"}, _run_text(piece="ST-7", note6="The judge looked at F-16's four finished pictures.")),
    ({"no_design_run": "A cut-off word put right on one button."}, None),
])
def test_submit_keeps_the_design_answer_on_the_record_and_off_the_card(submit, fields, pd):
    rec = submit(pd, **fields)
    assert {k: rec[k] for k in fields} == fields
    assert not fields.keys() & rec["versions"][0]["card"].keys()


@pytest.mark.parametrize("pd, code", [
    (FileNotFoundError("pd"), 0), (subprocess.TimeoutExpired("pd", 30), 0), ("Pod Base did not answer.", 1),
])
def test_a_feature_card_goes_up_when_pod_base_cannot_be_asked(submit, capsys, pd, code):
    assert submit(pd, code, design_run="RUN-123")["design_run"] == "RUN-123"
    assert "RUN-123 wasn't checked" in capsys.readouterr().err


def test_the_other_workspace_is_not_asked_for_a_design_run(submit, monkeypatch):
    settings = config.settings
    monkeypatch.setattr(config, "settings", lambda: {**settings(), "id_prefix": "CJ"})
    assert submit()["id"].startswith("CJ-")
