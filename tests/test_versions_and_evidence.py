"""Settled requests: replies after a decline, new versions after an approval, withdrawing; and evidence."""
import json
from datetime import timedelta

import pytest

from approvals import cards, cli, core, listener, reach, slackapi, store
from samples import MONEY_REVISION, SAMPLES
from test_cards_store import make_rec


@pytest.fixture
def slack(monkeypatch):
    """Records every post instead of sending it."""
    posts = []
    n = iter(range(100, 10000))
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, thread_ts=None, broadcast=False:
                        posts.append({"text": text, "thread": thread_ts, "broadcast": broadcast}) or f"{next(n)}.0")
    monkeypatch.setattr(slackapi, "update", lambda ts, blocks, text: None)
    monkeypatch.setattr(slackapi, "note", lambda ts, text: posts.append({"note": text}) or f"{next(n)}.0")
    monkeypatch.setattr(slackapi, "upload_to_thread", lambda path, ts, title, comment=None: posts.append({"file": str(path), "title": title}))
    monkeypatch.setattr(slackapi, "permalink", lambda ts: "https://slack/x")
    return posts


def saved(**kw):
    rec = make_rec(dict(SAMPLES["money"]), deadline=store.iso(store.now() + timedelta(hours=5)), **kw)
    store.save(rec)
    return rec


def card_file(tmp_path, **kw):
    p = tmp_path / "card.json"
    p.write_text(json.dumps(dict(SAMPLES["money"], **kw)))
    return str(p)


@pytest.mark.parametrize("extra_facts", [[], [[f"Detail {i}", "A supporting fact"] for i in range(48)]],
                         ids=["separate facts", "combined facts"])
def test_withdrawal_choices_are_shown_with_exact_scope(tmp_path, extra_facts):
    approval = dict(outcome="superseded", plan="PLAN-1", steps="all", successor="WORK-2",
                    revision=1, terms=10, reason="The replacement is ready.")
    decline = dict(outcome="declined", plan="PLAN-1", steps=[dict(k=1, j=2, revision=3), dict(k=2, j=1, revision=4)],
                   revision=1, terms=10, reason="The rest can continue.")
    card = cli._load_card(card_file(tmp_path, about="WORK-1", approves="Use the updated proposal.",
                                   job_withdrawal=approval, if_declined=decline,
                                   facts=[["If approved · Work", "WORK-9"], ["Budget", "$100"], *extra_facts]))
    expected = [
        ["If approved", "Replace"],
        ["If approved · Work", "WORK-1"],
        ["If approved · Plan", "PLAN-1"],
        ["If approved · Steps", "All remaining steps"],
        ["If approved · Successor", "WORK-2"],
        ["If declined", "Withdraw"],
        ["If declined · Work", "WORK-1"],
        ["If declined · Plan", "PLAN-1"],
        ["If declined · Steps", "1.2 (revision 3), 2.1 (revision 4)"],
        ["Budget", "$100"],
    ]
    assert card["facts"] == expected + extra_facts
    assert card["job_withdrawal"] == approval and card["if_declined"] == decline
    changed = dict(card)
    del changed["job_withdrawal"]
    revised = cli._load_card(card_file(tmp_path, **changed))
    assert revised["facts"] == expected[5:] + extra_facts
    blocks = cards.card_blocks(make_rec(card), 1)
    texts = [block["text"]["text"] for block in blocks if block["type"] == "section"]
    if extra_facts:
        assert any(all(f"*{label}:* {value}" in text for label, value in expected) for text in texts)
    else:
        assert all(f"*{label}*\n{value}" in texts for label, value in expected)


def test_long_withdrawal_shows_even_the_last_step(tmp_path):
    steps = [dict(k=2, j=i, revision=4) for i in range(1, 251)]
    scope = dict(outcome="cancelled", plan="PLAN-1", steps=steps, revision=1, terms=10, reason="Replaced.")
    draft = cli._load_card(card_file(tmp_path, about="WORK-1", job_withdrawal=scope))
    blocks = cards.card_blocks(make_rec(draft), 1)
    text = " ".join(block["text"]["text"] for block in blocks if block["type"] == "section")
    assert "2.250 (revision 4)" in text


@pytest.mark.parametrize("draft", [{}, {"about": "WORK-9"}])
def test_revised_withdrawal_uses_the_saved_target(tmp_path, slack, draft):
    rec = saved()
    first = rec["versions"][0]["card"]
    first["about"] = "WORK-1"
    store.save(rec)
    scope = dict(outcome="cancelled", plan="PLAN-1", steps="all", revision=1, terms=10, reason="No more work needed.")
    path = card_file(tmp_path, changes="Corrected the title.", answers="correction: The title was out of date.",
                     job_withdrawal=scope, **draft)
    cli.main(["revise", rec["id"], path])
    original, revised = store.load(rec["id"])["versions"]
    assert original["card"] == first
    assert revised["card"]["about"] == "WORK-1"
    assert revised["card"]["facts"][:4] == [
        ["If approved", "Cancel"], ["If approved · Work", "WORK-1"],
        ["If approved · Plan", "PLAN-1"], ["If approved · Steps", "All remaining steps"],
    ]


def test_a_reply_on_a_declined_card_still_reaches_the_agent():
    rec = saved()
    core.decide(rec, 1, "declined", "UAPPROVER")
    store.save(rec)
    L = listener.Listener()
    assert [r["id"] for r in L.watched()] == ["AP-0001"]
    kind = core.take_replies(rec, [("9.0", "you still need to make something for that slot")])
    assert kind == "comment" and "after the decision" in rec["outbox"][-1]["text"]


def test_a_decline_tells_the_agent_to_drop_the_proposal_not_the_goal():
    rec = saved()
    core.decide(rec, 1, "declined", "UAPPROVER")
    text = rec["outbox"][-1]["text"]
    assert ("Then drop this proposal and don't send it again. If what it was for still matters, the next proposal is a "
            "different one, and whether it reaches him as a card depends on where he stands on the thing it belongs to: "
            "find that out before you promise him one.") in text


@pytest.mark.parametrize("fields, expected", [
    ({}, cli._REVISE_ANSWERS_REQUIRED),
    ({"answers": ""}, cli._REVISE_ANSWERS_REQUIRED),
    ({"answers": " "}, cli._REVISE_ANSWERS_REQUIRED),
    ({"answers": 42}, cli._REVISE_ANSWERS_REQUIRED),
    ({"answers": "x" * 401}, "Not posted yet. The `answers` field is 401 characters long. "
                            "Shorten it to at most 400 characters and run this again."),
])
@pytest.mark.parametrize("reply", [[], ["--answer", "Here's my answer."]])
def test_every_revision_needs_answers_before_posting(tmp_path, slack, capsys, fields, expected, reply):
    rec = saved()
    with pytest.raises(SystemExit) as exc:
        cli.main(["revise", "AP-0001", card_file(tmp_path, changes="Corrected the amount.", **fields), *reply])
    assert exc.value.code == 1
    assert capsys.readouterr().err == expected + "\n"
    assert not slack and store.load("AP-0001")["versions"] == rec["versions"]


def test_a_new_version_after_an_approval_can_be_approved(tmp_path, slack):
    rec = saved()
    core.decide(rec, 1, "approved", "UAPPROVER")
    store.save(rec)
    cli.main(["revise", "AP-0001", card_file(tmp_path, **MONEY_REVISION)])
    rec = store.load("AP-0001")
    answers = MONEY_REVISION["answers"]
    assert rec["versions"][1]["card"]["answers"] == answers
    assert "answers" not in rec["versions"][0]["card"]
    assert answers not in json.dumps(cards.card_blocks(rec, 2, "open"))
    assert rec["status"] == "pending" and rec["decision"] is None and rec["versions"][0]["decision"]["verdict"] == "approved"
    assert core.mode_for(rec) == "open"
    assert core.decide(rec, 2, "approved", "UAPPROVER") == "ok"
    assert any(p.get("broadcast") and "posted v2" in p["text"] for p in slack)   # the channel shows it
    cards_in_thread = [p["text"] for p in slack if "text" in p and not p["broadcast"]]
    assert cards_in_thread == [cards.card_text(rec, 2)]   # the new version only; v1 isn't posted again


def test_verified_chat_records_the_revision_author_and_keeps_the_asker(tmp_path, slack, monkeypatch):
    rec = saved()
    original_reach = {"record_only": True, "session_id": "first-chat", "agent": rec["agent"]}
    rec["reach"] = original_reach
    store.save(rec)
    def verify(*, required, terminal):
        assert required and not terminal
        return {"agent": "Revision chat", "session": "second-chat", "tool": "codex",
                "member": "M-42", "proof": "verified-by-pod-base"}

    monkeypatch.setattr(cli, "_approval_asker", verify)
    cli.main(["revise", "AP-0001", card_file(tmp_path, **MONEY_REVISION)])
    revised = store.load("AP-0001")
    assert revised["reach"] == original_reach
    assert revised["agent"] == rec["agent"]
    assert revised["versions"][1]["author"] == "Revision chat"
    assert any(p.get("broadcast") and p["text"].startswith(f"{rec['agent']} posted v2:") for p in slack)


def test_a_third_version_takes_down_the_second_ones_line_in_the_channel(tmp_path, slack, monkeypatch):
    saved()
    deleted = []
    monkeypatch.setattr(slackapi, "delete", deleted.append)
    cli.main(["revise", "AP-0001", card_file(tmp_path, changes="first change", answers='"Make the amount clearer."')])
    line_v2 = store.load("AP-0001")["versions"][1]["line_ts"]
    cli.main(["revise", "AP-0001", card_file(tmp_path, changes="second change", answers='"Show where it goes."')])
    assert deleted == [line_v2]


def test_a_replaced_version_shrinks_to_a_line_that_opens_it_and_the_new_one_links_back():
    rec = make_rec(dict(SAMPLES["money"]))
    rec["versions"][0]["copy_ts"] = "1.4"
    rec["versions"].append({"n": 2, "card": dict(SAMPLES["money"], changes="Japan dropped, per your reply"), "copy_ts": "1.5"})
    old = cards.card_blocks(rec, 1, "replaced")
    assert len(old) == 1 and old[0]["accessory"]["value"] == "AP-0001|1|see" and "replaced by v2" in old[0]["text"]["text"]
    new = cards.card_blocks(rec, 2, "open")
    assert any(b.get("accessory", {}).get("value") == "AP-0001|1|see" for b in new)
    assert not any(b.get("accessory") for b in cards.card_blocks(rec, 2, "view"))


def test_a_declined_card_can_be_revised_with_answers_as_its_change_summary(tmp_path, slack):
    rec = saved()
    core.decide(rec, 1, "declined", "UAPPROVER")
    store.save(rec)
    cli.main(["revise", "AP-0001", card_file(tmp_path, answers="The smaller amount fits the budget.")])
    rec = store.load("AP-0001")
    assert rec["status"] == "pending" and rec["versions"][0]["decision"]["verdict"] == "declined"
    assert "The smaller amount fits the budget." in json.dumps(cards.card_blocks(rec, 2))


def test_a_card_revised_into_another_type_takes_the_new_type(tmp_path, slack):
    before = saved()["type"]
    path = tmp_path / "other.json"
    path.write_text(json.dumps({**json.loads(open(card_file(tmp_path, answers="An email reaches them.", changes="Now a purchase.")).read()),
                                "type": "purchase"}))
    cli.main(["revise", "AP-0001", str(path)])
    rec = store.load("AP-0001")
    assert before != "purchase" and rec["type"] == rec["versions"][-1]["card"]["type"] == "purchase"


def test_withdrawing_takes_the_buttons_away_and_presses_say_why(slack):
    saved()
    cli.main(["withdraw", "AP-0001", "I dropped this version; a new script is coming as a new card."])
    rec = store.load("AP-0001")
    blocks = cards.card_blocks(rec, 1, core.mode_for(rec))
    values = [e.get("value", "") for b in blocks if b["type"] == "actions" for e in b["elements"]]
    assert rec["status"] == "withdrawn" and values == ["AP-0001|1|see"]   # only the button that shows the card as asked
    assert blocks[0]["text"]["text"].startswith("↩️ Withdrawn:")
    assert "a new script is coming" in json.dumps(blocks)
    assert core.decide(rec, 1, "approved", "UAPPROVER") == "withdrawn"
    assert core.take_replies(rec, [("9.0", "ok")]) == "comment"


def test_a_question_shows_in_the_channel(slack):
    saved()
    cli.main(["ask", "AP-0001", "Mexico at MX$899 or MX$999?"])
    assert slack[-1]["broadcast"] and "MX$899" in slack[-1]["text"]
    rec = store.load("AP-0001")
    question = [e for e in rec["events"] if e["kind"] == "question"][-1]
    assert question["ts"] == rec["open_question"]["ts"]   # the post is its line, so the dashboard draws it once


def test_evidence_as_one_block_of_text_is_one_post(slack):
    rec = saved()
    cli._post_evidence(rec, "Last month's bank statement: $1,000 in, $400 out.")
    assert slack == [{"note": "Last month's bank statement: $1,000 in, $400 out."}]


def test_files_named_in_evidence_are_uploaded_so_they_open_in_slack(tmp_path, monkeypatch, slack):
    rec = saved()
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "answer.md").write_text("the answer")
    (tmp_path / "recipe.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    cli._post_evidence(rec, [f"Recipe and both comparisons: {tmp_path / 'recipe.json'}", "notes/answer.md",
                             "Checks: the plan check passed", "Workbook: https://docs.google.com/spreadsheets/d/x"])
    assert slack[0] == {"file": str(tmp_path / "recipe.json"), "title": "Recipe and both comparisons"}
    assert slack[1] == {"file": str(tmp_path / "notes" / "answer.md"), "title": "answer.md"}
    assert slack[2:] == [{"note": "Checks: the plan check passed"}, {"note": "Workbook: https://docs.google.com/spreadsheets/d/x"}]


def test_evidence_in_another_shape_is_refused():
    assert any("evidence" in e for e in cards.validate(dict(SAMPLES["money"], evidence={"a": 1})))
    assert cards.validate(dict(SAMPLES["money"], evidence="one block of text")) == []


def test_an_answer_hands_the_card_back_as_it_stands_and_acknowledges(slack):
    rec = saved()
    core.take_replies(rec, [("9.0", "is this for every payer or just puzzles?")])
    rec["outbox"][-1]["delivered_at"] = store.iso()
    store.save(rec)
    cli.main(["answer", "AP-0001", "Every payer, not just puzzles. Wherever someone buys Plus, the next screen takes them to it."])
    rec = store.load("AP-0001")
    assert rec["status"] == "pending" and len(rec["versions"]) == 1 and rec["outbox"][-1]["acked_at"]
    assert slack[-1]["thread"] == rec["thread_ts"] and not slack[-1]["broadcast"]
    blocks = cards.answer_blocks(rec, "Every payer, not just puzzles. More below.\n- one\n- two", store.now())
    assert blocks[0]["text"]["text"].startswith("*Every payer, not just puzzles.*") and "• one\n• two" in blocks[0]["text"]["text"]
    colon = cards.answer_blocks(rec, "It doesn't change it: testers keep press-and-hold. More.", store.now())
    assert colon[0]["text"]["text"].startswith("*It doesn't change it: testers keep press-and-hold.*")


def test_an_answer_on_an_approved_card_changes_nothing_else(slack):
    rec = saved()
    core.decide(rec, 1, "approved", "UAPPROVER")
    store.save(rec)
    cli.main(["answer", "AP-0001", "Correction: the size is about a third smaller. Your yes stands unless you say otherwise."])
    assert store.load("AP-0001")["status"] == "approved"


def test_waiting_on_someone_else_shows_on_the_card_and_keeps_it_off_the_morning_list(slack):
    from approvals import digest
    saved()
    cli.main(["status", "AP-0001", "Joey's design note, by Tuesday", "--waiting-on"])
    rec = store.load("AP-0001")
    assert "Waiting on:* Joey's design note" in json.dumps(cards.card_blocks(rec, 1, "open"))
    assert not digest.waiting(rec)
    cli.main(["status", "AP-0001", "Joey said yes to the design"])
    assert digest.waiting(store.load("AP-0001"))


def test_a_card_without_a_why_is_refused_and_says_what_goes_in_it():
    card = dict(SAMPLES["money"]); card.pop("why")
    errs = cards.validate(card)
    assert any(e.startswith("why is required") and "judgment you gained by doing the work" in e for e in errs)


def test_revision_shows_what_changed_before_why():
    rec = make_rec(SAMPLES["money"])
    rec["versions"].append({"n": 2, "card": dict(SAMPLES["money"], changes="The transfer is now $2,000.")})
    for mode in ("open", "view"):
        text = json.dumps(cards.card_blocks(rec, 2, mode))
        assert max(text.index("The transfer is now $2,000."), text.index("Your yes covers")) < text.index("*Why:*")


def test_a_row_can_be_named_by_its_id(slack):
    from kinds import KINDS
    from test_kinds import rec_for
    store.save(rec_for(KINDS["set"]))
    rec = store.load("AP-0001")
    pid = cards.part_id(rec["versions"][0]["card"]["parts"][1], 2)
    assert cli._row(rec, pid) == 2 and cli._row(rec, "2") == 2 and cli._row(rec, "nope") == 0


def test_a_card_too_long_for_a_block_per_fact_keeps_its_facts_together():
    card = dict(SAMPLES["money"], facts=[[f"Fact {i}", "a line"] for i in range(48)])
    rec = make_rec(card)
    blocks = cards.card_blocks(rec, 1, "open")
    assert len(blocks) <= cards.BLOCKS_MAX and any("*Fact 0:* a line" in json.dumps(b) for b in blocks)


def test_a_version_after_his_reply_goes_under_it_as_one_line_not_a_whole_card(tmp_path, slack, monkeypatch):
    rec = saved()
    core.take_replies(rec, [("9.0", "make it Japan only")])
    store.save(rec)
    deleted = []
    monkeypatch.setattr(slackapi, "delete", deleted.append)
    cli.main(["revise", "AP-0001", card_file(tmp_path, changes="Japan only, per your reply", answers='"make it Japan only"')])
    rec = store.load("AP-0001")
    assert not any(p.get("broadcast") for p in slack)   # no line in the channel
    posts = [p["text"] for p in slack if "text" in p]
    assert posts == [f"{rec['agent']} updated the card (v2): Japan only, per your reply"]
    v2 = rec["versions"][1]
    assert not v2.get("copy_ts") and not v2.get("line_ts")
    assert rec["events"][-1]["kind"] == "ack" and rec["events"][-1]["ts"]   # the dashboard shows the line once


def test_revise_with_an_answer_puts_the_answer_first_and_the_line_under_it(tmp_path, monkeypatch):
    saved()
    posted = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, thread_ts=None, broadcast=False:
                        posted.append({"blocks": blocks, "text": text, "broadcast": broadcast}) or f"{200 + len(posted)}.0")
    monkeypatch.setattr(slackapi, "update", lambda ts, blocks, text: None)
    answers = '"Were those lessons in the old catalog? Offer to move them."'
    cli.main(["revise", "AP-0001", card_file(tmp_path, changes="The email offers the move", answers=answers),
              "--answer", "Old catalog. All 10 of his lessons came from it."])
    rec = store.load("AP-0001")
    assert len(posted) == 1 and not posted[0]["broadcast"]
    shown = json.dumps(posted[0]["blocks"])
    assert shown.index("*Old catalog.*") < shown.index("Card updated at the top (v2): The email offers the move")
    assert rec["versions"][1]["card"]["answers"] == answers and "Were those lessons" not in shown
    answered = [e for e in rec["events"] if e["kind"] == "answered"]
    assert answered[-1]["text"].startswith("Old catalog.") and answered[-1]["ts"] == "201.0"
    assert rec["status"] == "pending" and not rec["versions"][1].get("copy_ts")


def test_an_older_copy_points_to_the_top_when_the_new_version_has_no_copy_below():
    rec = make_rec(dict(SAMPLES["money"]))
    rec["versions"].append({"n": 2, "card": dict(SAMPLES["money"], changes="a"), "copy_ts": "1.5"})
    rec["versions"].append({"n": 3, "card": dict(SAMPLES["money"], changes="b")})
    assert "replaced by v3 at the top" in cards.card_blocks(rec, 2, "replaced")[0]["text"]["text"]
    rec["versions"][2]["copy_ts"] = "1.6"
    assert "replaced by v3 below" in cards.card_blocks(rec, 2, "replaced")[0]["text"]["text"]


@pytest.mark.parametrize("keeps_answers", [False, True])
@pytest.mark.parametrize("outcome", ["approve", "bounce", "his"])
def test_managed_deputy_notices_cannot_call_a_replacement(tmp_path, slack, monkeypatch, capsys, keeps_answers, outcome):
    rec = saved()
    rid = rec["id"]
    deputy = {"actor": "area-approver", "member": "M-9", "live": True, "reach": {"agent": "Deputy", "session_id": "current-deputy"}}
    monkeypatch.setattr(store, "deputy", lambda target=None: deputy)
    monkeypatch.setattr(store, "keeps_answers", lambda: keeps_answers)
    monkeypatch.setattr(cli, "_appointed_deputy_proof", lambda *_: "signed-current-tab")
    monkeypatch.setattr(core, "tell_reviewer", lambda *_, **__: None)

    def require_current(payload):
        assert payload["version"] == len(store.load(rid)["versions"]) - 1
        assert payload["what"] == "call:" + outcome
        raise store.Refused("that version was replaced")

    monkeypatch.setattr(store, "give", require_current)
    core.ensure_submitted(rec)
    store.save(rec)

    def call_on(n):
        """The call by hand, on the version the deputy's newest notice names."""
        text = [item["text"] for item in store.load(rid)["outbox"] if item.get("to") == "deputy"][-1]
        assert f"Read v{n} with" in text and f"`pd deputy answer {rid}`" in text
        return ["call", rid, "--version", str(n), f"--{outcome}", "--why", "What I would say."]

    first = call_on(1)
    for n in (2, 3):
        path = card_file(tmp_path, budget=str(n * 100), changes=f"Changed the budget to {n * 100}.",
                         answers=f"adjustment: The requested amount is now {n * 100}.")
        cli.main(["revise", rid, path])
        revision = call_on(n)
        with monkeypatch.context() as session:
            session.delenv("PD_OWNER_SEAT", raising=False)
            session.setattr(reach, "capture", lambda *args: deputy["reach"])
            with pytest.raises(SystemExit):
                cli.main(first)
            assert "version was replaced" in capsys.readouterr().err
            index = first.index("--version")
            with pytest.raises(SystemExit):
                cli.main(first[:index] + first[index + 2:])
            assert "Give the version you reviewed" in capsys.readouterr().err
        saved_card = store.load(rid)
        assert saved_card["status"] == "pending"
        assert not saved_card.get("calls") and not saved_card.get("decision")
        first = revision
