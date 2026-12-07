"""Tests for PL-1569 / I-1397 Step 2.1: first-class `feature` card type in approvals CLI."""

import json
import subprocess
import types

from approvals import cards, cli, config, reader, store


def test_feature_is_first_class_card_type_and_in_primitive_check_types():
    assert "feature" in cards.TYPES
    assert "feature" in reader.PRIMITIVE_CHECK_TYPES
    section = cli._type_section("feature")
    assert section.startswith("## feature\n")
    assert "approvals guide feature" in section


def test_guide_feature_loads_feature_corrections_and_visual_check(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")
    monkeypatch.setattr(store, "record_prep_run", lambda *a, **kw: None)
    monkeypatch.setattr(
        store,
        "corrections",
        lambda card_type: [
            {
                "id": "C-900",
                "title": "Show today beside proposed on real rendered screens",
                "says": "Always attach real rendered screens beside today's screen.",
            }
        ]
        if card_type == "feature"
        else [],
    )
    cli.cmd_guide(types.SimpleNamespace(type="feature"))
    out = capsys.readouterr().out
    assert "C-900" in out
    assert "## feature" in out
    assert "Visual surface check (PROC-152)" in out
    assert reader.GUIDE_PRIMITIVE_QUESTIONS in out


def test_read_with_type_feature_runs_6_intuition_preflight_and_lists_artifacts(tmp_path, monkeypatch):
    prep_file = tmp_path / "prep_runs.json"
    monkeypatch.setenv("APPROVALS_PREP_FILE", str(prep_file))
    monkeypatch.setattr(cli, "_prep_seat", lambda explicit=None: "feature-lead")
    monkeypatch.setattr(cli, "_unnamed_corrections", lambda card, held: [])
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir", "id_prefix": "AP"})

    seen_briefs = []

    def fake_run(brief, which):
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
    assert "<feature_artifacts>" in brief
    assert "image: /tmp/mock_rematch.png" in brief
    assert "PL-1569" in brief
    assert "RQ-1812" in brief
    assert "FEATURE CARD 6-INTUITION PRE-FLIGHT & GATE 6 AUDIT" in brief
    assert "Do NOT block clean v1 work" in brief
