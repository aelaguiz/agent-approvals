"""A card that closed with no answer at its deadline still takes the approver's answer, exactly as before the
deadline, and its agent is told the answer came late. Everything else that was closed stays closed."""
from datetime import timedelta

import pytest

from approvals import cards, cli, core, listener, store
from test_deputy import call, to
from test_kinds import submit_payload, txt, values
from test_team import NOW, RID, USER, card, click, leave, slack, team   # noqa: F401 (fixtures)


APPROVER, CHANNEL = "UAPPROVER", "CTEST"
LATE = ("This answer came after the deadline: the card closed with no answer at Mon 11:00 am, "
        "and {name} answered at Mon 12:00 pm.")


def expired(rec=None, **kw):
    """A card whose deadline passed an hour ago and that the hub closed then."""
    rec = rec or card(**kw)
    rec["deadline"] = store.iso(NOW - timedelta(hours=1))
    store.save(rec)
    store.update(RID, core.expire)
    return store.load(RID)


def answer(rid=RID):
    """The message the asker gets after the expiry notice."""
    expiry, *rest = to(rid)
    assert expiry["kind"] == "expired"
    [message] = rest
    return message


def test_an_expired_card_keeps_its_buttons_with_its_expired_line(team, slack):
    rec = expired()
    assert core.mode_for(rec) == "open"
    blocks = cards.card_blocks(rec, 1, core.mode_for(rec))
    assert f"{RID}|1|approve" in values(blocks) and f"{RID}|1|decline" in values(blocks)
    assert "No answer by Mon 11:00 am, so not approved · An answer now still counts, and its agent hears it came late" in txt(blocks)
    assert not any(e["type"] == "overflow" for b in blocks if b["type"] == "actions" for e in b["elements"])


@pytest.mark.parametrize("what,verdict,said", [("approve", "approved", "Sam approved it (button in Slack, Mon 12:00 pm)."),
                                               ("decline", "declined", "Sam declined it (button in Slack, Mon 12:00 pm).")])
def test_the_approvers_late_press_is_his_answer_and_its_agent_hears_it_came_late(team, slack, what, verdict, said):
    title = expired()["title"]
    click(what, user=APPROVER, channel=CHANNEL)
    rec = store.load(RID)
    assert rec["status"] == verdict and slack.notices == []
    assert rec["decision"] == {"verdict": verdict, "version": 1, "by": APPROVER, "where": "button", "words": None,
                               "at": store.iso(NOW)}
    message = answer()
    assert message["kind"] == "decision" and message["needs_ack"]
    assert message["text"].startswith(f'[Approvals] {RID} v1 "{title}": {LATE.format(name="Sam")} {said}')
    assert core.mode_for(rec) == "final"
    redrawn = [blocks for ts, blocks, _ in slack.updates if ts == rec["thread_ts"]][-1]
    assert f"{'Approved' if verdict == 'approved' else 'Declined'} by Sam" in txt(redrawn)


def test_a_late_pick_from_the_pop_up_is_taken(team, slack):
    expired(kind="batch")
    L = listener.Listener()
    click("items", user=APPROVER, channel=CHANNEL)
    assert slack.views and slack.notices == []
    state = {"items0": {"items": {"selected_options": [{"value": "1"}, {"value": "2"}]}}}
    reply, follow = L.handle_submission(submit_payload(f"{RID}|1|items", state, user=APPROVER))
    assert reply is None
    follow()
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["items"] == [1, 2]
    assert LATE.format(name="Sam") in answer()["text"]


def test_a_late_press_on_the_pod_dashboard_is_taken_the_same_way(team, slack):
    expired()
    where = core.VIA.set("dashboard")
    try:
        r, _ = listener.Listener().press(store.load(RID), 1, "approve", APPROVER)
    finally:
        core.VIA.reset(where)
    assert r == "ok" and store.load(RID)["status"] == "approved"
    text = answer()["text"]
    assert LATE.format(name="Sam") in text and "Sam approved it (button on the pod dashboard, Mon 12:00 pm)" in text


def test_a_late_reply_reopens_the_card_as_before_and_says_it_came_late(team, slack):
    expired()
    store.update(RID, lambda r: core.take_replies(r, [("2.0", "Go ahead")], by=APPROVER))
    rec = store.load(RID)
    assert rec["status"] == "revising" and rec["decision"] is None
    text = answer()["text"]
    assert LATE.format(name="Sam") in text and 'Sam replied in Slack at Mon 12:00 pm: "Go ahead".' in text


def test_a_teammate_who_could_answer_before_the_deadline_can_answer_late(team, slack):
    card()
    leave()
    listener.Listener().sweep()
    expired(store.load(RID))
    click("approve", user=USER, channel=CHANNEL)
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["by"] == USER
    assert LATE.format(name="Riley") in answer()["text"]


# ---------- what stays refused ----------

@pytest.mark.parametrize("state,refusal", [
    ("approved", "This one is already decided."),
    ("declined", "This one is already decided."),
    ("withdrawn", "The agent withdrew this one, so there's nothing to decide."),
    ("removed", "You removed this one from your list, so there's nothing to decide."),
])
def test_a_card_closed_any_other_way_stays_refused(team, slack, state, refusal):
    card()
    if state in ("approved", "declined", "removed"):
        click({"approved": "approve", "declined": "decline", "removed": "remove"}[state], user=APPROVER, channel=CHANNEL)
    else:
        cli.main(["withdraw", RID, "No longer needed"])
    before = store.load(RID)
    assert not cards.answers_late(before) and core.mode_for(before) == "final"
    click("decline" if state == "approved" else "approve", user=APPROVER, channel=CHANNEL)
    assert slack.notices[-1] == refusal and store.load(RID) == before


def test_an_auto_approval_he_took_back_stays_refused(team, slack):
    card()
    call(RID, "--approve", "--why", "Inside the standing search-ads budget.")
    click("takeback", user=APPROVER, channel=CHANNEL)
    before = store.load(RID)
    assert before["taken_back"] and before["status"] == "declined"
    click("approve", user=APPROVER, channel=CHANNEL)
    assert slack.notices[-1] == "This one is already decided." and store.load(RID) == before


def test_a_replaced_version_of_an_expired_card_stays_refused(team, slack):
    rec = card()
    rec["versions"].append(dict(rec["versions"][0], n=2))
    rec = expired(rec)
    click("approve", user=APPROVER, channel=CHANNEL, n=1)
    assert slack.notices[-1] == "That version was replaced; use the newest card's buttons."
    assert store.load(RID) == rec


def test_an_expired_set_stays_closed(team, slack):
    rec = expired(kind="set")
    assert not cards.answers_late(rec) and core.mode_for(rec) == "final"
    click("p1:approve", user=APPROVER, channel=CHANNEL)
    assert slack.notices[-1] == "This one is already decided." and store.load(RID) == rec


def test_a_teammate_who_could_not_answer_before_the_deadline_still_cannot(team, slack):
    rec = expired()
    click("approve", user=USER, channel=CHANNEL)
    assert slack.notices[-1] == "Only Sam can decide approvals." and store.load(RID) == rec


def test_a_purged_card_takes_no_answer(team, slack):
    expired(test=True)
    cli.main(["purge-tests", "--only", RID])
    with pytest.raises(Exception):
        click("approve", user=APPROVER, channel=CHANNEL)
    assert not store.all_records()
