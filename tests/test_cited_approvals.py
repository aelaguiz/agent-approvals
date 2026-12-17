import json
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, reader, store
from test_cards_store import make_rec
from test_versions_and_evidence import slack


DRAFT = {
    "type": "experiment", "title": "Run the layout test", "why": "It will show whether the new layout is clearer.",
    "part_of": None, "stands": {"state": "new-to-him", "whole": "Layout test", "his_latest": "No prior discussion."},
    "facts": [["Audience", "The next 100 visitors"]], "approves": "Run the test", "does_not_approve": "Keep the layout",
}


def decision(by, where="button", verdict="approved"):
    return dict(by=by, where=where, verdict=verdict, version=1)


@pytest.fixture
def people():
    s = json.loads(config.CONFIG.read_text())
    s.update(approver="U111", approver_name="Owner", team_answers_any=True,
             team={"alex": {"name": "Alex", "user": "U222"}})
    config.CONFIG.write_text(json.dumps(s))


@pytest.fixture
def prior(people):
    for rid, answer, title in (
        ("AP-2801", decision("Sam", "deputy"), "Run the preview"),
        ("AP-1946", decision("U222"), "Try the new button"),
        ("AP-1727", decision("U111"), "Run the first test"),
    ):
        store.save(make_rec(dict(DRAFT, title=title), id=rid, status="approved", decision=answer))


@pytest.mark.parametrize("fields,kind,name,text", [
    ({"decision": decision("Sam", "deputy")}, "deputy", "Sam", "approved for Owner by his deputy, Sam (deputy)"),
    ({"decision": decision(None, "deputy")}, "deputy", "the deputy", "approved for Owner by his deputy, the deputy (deputy)"),
    ({"decision": decision("U222")}, "teammate", "Alex", "approved by Alex (button)"),
    ({"decision": decision("U111", None)}, "approver", "Owner", "approved by Owner"),
    ({"status": "done", "decision": decision("U111")}, "approver", "Owner", "approved by Owner (button)"),
    ({"taken_back": True, "decision": decision("U111")}, "unapproved", "Owner", "declined by Owner (took back the auto-approval)"),
    ({"decision": decision("U222", "pop-up", "declined")}, "unapproved", "Alex", "declined by Alex (pop-up)"),
    ({"decision": decision(None, "deadline", "expired")}, "unapproved", "Owner", "expired"),
    ({}, "unapproved", None, "pending"),
])
def test_resolved_decision(people, fields, kind, name, text):
    rec = make_rec(DRAFT, **fields)
    assert core.resolved_decision(rec) == dict(kind=kind, name=name, text=text)
    assert core.approved_by_text(rec) == text


@pytest.mark.parametrize("approved,kind,name,text", [
    ([decision(None, "deputy"), decision("Sam", "deputy", "chose")],
     "deputy", "Sam", "parts approved for Owner by his deputy, Sam (deputy)"),
    ([decision("U222"), decision("U222", "pop-up", "chose")], "teammate", "Alex", "parts approved by Alex"),
    ([decision("U111")], "approver", "Owner", "parts approved by Owner"),
    ([decision("Sam", "deputy"), decision("U222"), decision("U111")],
     "unapproved", None, "parts approved by Sam (deputy for Owner), Alex, Owner"),
])
def test_resolved_parts_credit_approvers_not_the_last_responder(people, approved, kind, name, text):
    answers = dict(enumerate(approved + [decision("U111", verdict="declined")]))
    rec = make_rec(DRAFT, answers=answers)
    assert core.resolved_decision(rec) == dict(kind=kind, name=name, text=text)
    rec.update(status="approved", decision=decision("U111", "rows"))
    assert core.resolved_decision(rec) == dict(kind=kind, name=name, text=text)


def test_citations_walk_nested_copy_and_keep_the_first_mention(prior):
    draft = {"title": "See ap-1946 and AP-1727", "sections": [{"lines": [["Earlier", "AP-2801"]]}],
             "table": {"rows": [["AP-1946", "AP-9999"]]}, "quotes": [{"text": "CJ-9999"}]}
    cited = core.cited_cards(draft, skip_id="ap-1727")
    assert [c["id"] for c in cited] == ["AP-1946", "AP-2801", "AP-9999"]
    assert cited[0] == dict(id="AP-1946", title="Try the new button", status="approved",
                            decision=dict(kind="teammate", name="Alex", text="approved by Alex (button)"))
    assert cited[-1]["missing"] and cited[-1]["error"]


@pytest.mark.parametrize("error", [None, OSError, KeyError])
def test_citation_reports_load_errors(monkeypatch, error):
    error = error or store.StoreError
    def load(rid):
        raise error("No record available")
    monkeypatch.setattr(store, "load", load)
    assert core.cited_cards({"why": "See AP-9999"}) == [
        dict(id="AP-9999", missing=True, error=str(error("No record available")))
    ]


def test_show_prints_resolved_approval_near_the_top(prior, capsys):
    cli.main(["show", "AP-2801"])
    rec = json.loads(capsys.readouterr().out)
    assert list(rec)[:2] == ["id", "approved_by"]
    assert rec["approved_by"] == "approved for Owner by his deputy, Sam (deputy)"
    assert rec["decision"]["by"] == "Sam"


def draft_file(tmp_path, why, **fields):
    path = tmp_path / (fields.get("title", DRAFT["title"]) + ".json")
    path.write_text(json.dumps(DRAFT | {"about": "G-1", "agent": "Product · lead", "why": why} | fields))
    return str(path)


def test_read_gives_the_reader_citations_and_prints_the_same_attribution(prior, tmp_path, monkeypatch, capsys):
    def run(brief, which, company):
        assert ("<cited_cards>\n- AP-2801 (approved · approved for Owner by his deputy, Sam (deputy)): Run the preview\n"
                "</cited_cards>\n\n<card>") in brief
        assert "AP-9999" not in brief.split("</cited_cards>", 1)[0]
        assert "leaves that approval unattributed, or credits the deputy or a teammate for a cited approval he gave" in reader.ASK_TEXT
        return SimpleNamespace(returncode=0, stdout="Reader output\n")
    monkeypatch.setattr(reader, "run", run)
    cli.main(["read", draft_file(tmp_path, "See AP-2801 and AP-9999.")])
    out, err = capsys.readouterr()
    assert "Reader output\n\nCited cards:\n- AP-2801: approved for Owner by his deputy, Sam (deputy) — Run the preview" in out
    assert "Warning: cannot read cited card AP-9999:" in err


@pytest.mark.parametrize("cmd", ["submit", "revise"])
@pytest.mark.parametrize("why,refusal", [
    ("Approved on AP-2801", ("AP-2801", "Sam", "as deputy")),
    ("Approved by your deputy on AP-2801", None),
    ("Sam approved AP-2801", None),
    ("On AP-1946 you approved", ("AP-1946", "Alex", "by name")),
    ("On AP-1946 Alex approved", None),
    ("On AP-1946 Alexandra approved", ("AP-1946", "Alex", "by name")),
    ("AP-1727 (deputy-approved; Owner has not seen it)", ("AP-1727", "Owner", "directly")),
    ("AP-1727 (Owner has not seen it)", ("AP-1727", "Owner", "directly")),
    ("Owner approved AP-1727. AP-2801 (approved by your deputy)", None),
    ("See AP-9999", None),
])
def test_post_checks_cited_attribution(prior, slack, cmd, why, refusal, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "fixture")
    rid = "AP-1900"
    store.save(make_rec(DRAFT, id=rid))
    path = draft_file(tmp_path, why, changes="Updated the audience.", answers="correction: the audience was too narrow.")
    argv = [cmd, rid, path] if cmd == "revise" else [cmd, path]
    if refusal:
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 1
        lines = capsys.readouterr().err.splitlines()
        assert any(line.startswith(f"- {refusal[0]}:") for line in lines[:-1])
        assert lines[-1].startswith("Fix cited approvals:") and all(part in lines[-1] for part in refusal)
        assert not slack and len(store.load(rid)["versions"]) == 1
    else:
        cli.main(argv)
        assert slack
        if "AP-9999" in why:
            assert "Warning: cannot read cited card AP-9999:" in capsys.readouterr().err


def test_revise_does_not_require_reattributing_the_card_itself(prior, slack, tmp_path):
    path = draft_file(tmp_path, "See ap-2801.", changes="Updated the audience.", answers="correction: AP-2801 said 50.")
    cli.main(["revise", "AP-2801", path])
    assert slack and len(store.load("AP-2801")["versions"]) == 2


def test_submit_checks_the_whole_set_and_ignores_corrections_metadata(prior, slack, tmp_path, capsys):
    first = draft_file(tmp_path, "Run a preview.", corrections_seen=["AP-1946"])
    second = draft_file(tmp_path, "Approved on AP-2801", title="Second card", corrections_seen=["Sam"])
    with pytest.raises(SystemExit):
        cli.main(["submit", first, second])
    assert not slack
    assert capsys.readouterr().err.splitlines()[-1] == "Fix cited approvals: AP-2801: credit Sam as deputy."


def test_submit_checks_the_configured_prefix(people, slack, tmp_path, capsys):
    s = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(s, id_prefix="CJ")))
    store.save(make_rec(DRAFT, id="CJ-2801", status="approved", decision=decision("Sam", "deputy")))
    with pytest.raises(SystemExit):
        cli.main(["submit", draft_file(tmp_path, "Approved on CJ-2801, following AP-9999.")])
    err = capsys.readouterr().err
    assert "AP-9999" not in err and "CJ-2801: credit Sam as deputy" in err.splitlines()[-1]
    assert not slack


@pytest.mark.parametrize(
    "phrasing",
    [
        "Follows your approval on AP-2801. (Sam reviewed another card as deputy.)",
        "You approved AP-2801 last week. Deputy Sam checked the rest.",
        "Continues your card AP-2801; Sam is deputy.",
        "Builds on AP-2801 (your yes). Sam approved as deputy elsewhere.",
    ],
)
def test_c33_refuses_you_approved_claim_on_deputy_card_even_when_deputy_named_elsewhere(
    prior, slack, tmp_path, capsys, phrasing
):
    with pytest.raises(SystemExit):
        cli.main(["submit", draft_file(tmp_path, phrasing)])
    err = capsys.readouterr().err
    assert "AP-2801" in err and "credit Sam as deputy instead of 'you'" in err
    assert not slack


def test_c33_allows_negated_not_your_approval_and_proper_deputy_credit(prior, slack, tmp_path):
    cli.main(["submit", draft_file(tmp_path, "Sam approved AP-2801 as deputy (not your approval).")])
    assert slack

