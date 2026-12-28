"""A named approver assigns a card to another approver, who keeps it."""
import json
from datetime import timedelta

import pytest

from approvals import cards, config, digest, listener, store
from test_deputy import to
from test_kinds import run, submit_payload, txt, values
from test_team import NOW, RID, card, click, latest, revise, slack, team

ALEX, SAM, SAMS = "UALEX", "UAPPROVER", "CTEST"
NOTE = "You know this one."


@pytest.fixture
def named(team, slack):
    team["approvers"] = {"alex": {"channel": "CALEX", "approver": ALEX, "approver_name": "Alex"},
                         "riley": {"channel": "CRILEY", "approver": "URILEY", "approver_name": "Riley"}}
    config.CONFIG.write_text(json.dumps(team))
    return card(target="alex")


def assign(key="approver", user=ALEX):
    answer, follow = listener.Listener().handle_submission(submit_payload(
        f"{RID}|1|assign", {"person": {"person": {"selected_option": {"value": key}}}, "words": {"words": {"value": NOTE}}}, user))
    run(follow)
    return answer


def test_an_assigned_card_stays_with_its_new_person_and_their_answer_counts(named, slack, monkeypatch):
    assert f"{RID}|1|assign" in values(cards.card_blocks(named, 1))
    click("assign", ALEX, "CALEX")
    assert [o["value"] for o in slack.views[-1]["blocks"][1]["element"]["options"]] == ["approver", "riley"]
    assert assign() is None
    rec, send = latest()
    assert send["user"] == SAM and "return_at" not in send and rec["status"] == "pending"   # the note isn't a reply
    [told] = to(RID)
    assert "Alex assigned this card to Sam" in told["text"] and NOTE in told["text"]
    assert not digest.waiting(rec) and digest.held_by(rec)[0] is None

    listener.Listener().sweep()
    [(_, blocks, kw)] = [p for p in slack.posts if p[2].get("channel_id") == SAMS]   # their own channel, once
    assert not slack.opens
    assert "Alex assigned you this card" in txt(blocks) and NOTE in txt(blocks) and "It stays with you." in txt(blocks)
    assert "back to" not in txt(blocks)

    rec, _ = latest()
    monkeypatch.setattr(store, "now", lambda: store.parse(rec["deadline"]) - timedelta(minutes=1))
    listener.Listener().sweep()
    rec, _ = latest()
    assert cards.handed(rec) and "It stays with Sam" in txt(cards.card_blocks(rec, 1, "handed"))
    click("approve", SAM, SAMS)
    rec, _ = latest()
    assert rec["decision"]["by"] == SAM and cards.teammate(rec, rec["decision"]) == "Sam"
    assert "Alex handed this card to Sam, and Sam's answer counts as Alex's" in to(RID)[-1]["text"]


def test_an_assigned_card_gives_a_full_working_day(named):
    named["deadline"] = store.iso(NOW + timedelta(minutes=5))
    store.save(named)
    assign()
    assert store.parse(latest()[0]["deadline"]) >= NOW + timedelta(days=1)


def test_a_new_version_stays_with_them_and_not_mine_sends_it_back(named, slack, tmp_path):
    assign()
    revise(tmp_path)
    rec, send = latest()
    assert send["version"] == 2 and send["user"] == SAM and send["handed"]["note"] == NOTE and "return_at" not in send
    listener.Listener().sweep()
    click("notmine", SAM, SAMS, n=2)
    rec, _ = latest()
    assert digest.waiting(rec) and "back with Alex from Sam" in to(RID)[-1]["text"]


def test_only_its_approver_assigns_it_and_only_to_another_approver(named):
    assert "Only Alex" in txt(assign(user=SAM))
    assert assign("alex") and assign("morgan")
    assert not store.load(RID).get("also")


def test_the_default_approvers_card_keeps_hand_to(named):
    rec = card("AP-0002")
    assert cards.hand_menu(rec, 1)["type"] == "overflow" and "assign" not in cards.views(rec, 1)


def test_an_open_card_kept_before_assign_existed_gets_its_pop_up(named):
    named["versions"][0]["views"] = {"see": {}}
    assert cards.lacks_assign_view(named)
    store.Record.keep_views(named)
    assert named["versions"][0]["views"]["assign"]["submit"] and not cards.lacks_assign_view(named)
