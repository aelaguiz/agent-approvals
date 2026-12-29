"""Tests for ST-17573 / AP-6146: keep delegated approval cards with partner for 12h after last reply."""

from datetime import timedelta

from approvals import cards, core, listener, store
from test_team import NOW, RID, USER, card, click, latest, slack, team


APPROVER = "UAPPROVER"
CHANNEL = "CTEST"


def _hand_and_deliver():
    card()
    click("hand:riley", user=APPROVER, channel=CHANNEL, n=1)
    listener.Listener().sweep()


def test_partner_reply_at_2h_extends_return_to_14h_and_blocks_3h_return(team, slack, monkeypatch):
    _hand_and_deliver()
    t2 = NOW + timedelta(hours=2)
    monkeypatch.setattr(store, "now", lambda: t2)

    store.update(RID, lambda r: core.take_replies(r, [("2.0", "Can we check the rollout copy?")], by=USER))
    rec, send = latest()
    assert send["last_activity_at"] == store.iso(t2)
    assert store.parse(send["return_at"]) == t2 + timedelta(hours=12)
    assert any(e["kind"] == "handoff_extended" and e["reason"] == "partner_activity" for e in rec["events"])

    # Agent answers so status returns to pending; at t = 3h card must NOT auto-return
    store.update(RID, lambda r: r.update(status="pending"))
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(hours=3, minutes=5))
    listener.Listener().sweep()
    rec, send = latest()
    assert cards.handed(rec)
    assert send.get("returned_at") is None


def test_no_partner_activity_still_warns_at_2h_and_returns_at_3h(team, slack, monkeypatch):
    _hand_and_deliver()
    L = listener.Listener()
    t2 = NOW + timedelta(hours=2)
    monkeypatch.setattr(store, "now", lambda: t2)
    L.sweep()
    _, send = latest()
    assert send.get("warned_at") is not None

    t3 = NOW + timedelta(hours=3, minutes=1)
    monkeypatch.setattr(store, "now", lambda: t3)
    L.sweep()
    _, send = latest()
    assert send.get("returned_at") == store.iso(t3)


def test_partner_activity_followed_by_12h_silence_returns_cleanly(team, slack, monkeypatch):
    _hand_and_deliver()
    L = listener.Listener()
    t2 = NOW + timedelta(hours=2)
    monkeypatch.setattr(store, "now", lambda: t2)
    store.update(RID, lambda r: core.take_replies(r, [("2.0", "Working through this")], by=USER))
    store.update(RID, lambda r: r.update(status="pending"))

    # Mark 1h warning sent before t = 14h, then advance past 12h silence
    t13 = t2 + timedelta(hours=11)
    store.update(RID, lambda r: cards.also_on(r, 1).update(warned_at=store.iso(t13)))
    t14 = t2 + timedelta(hours=12, minutes=1)
    monkeypatch.setattr(store, "now", lambda: t14)
    L.sweep()
    _, send = latest()
    assert send.get("returned_at") == store.iso(t14)


def test_explicit_take_mine_overrides_active_12h_extension_immediately(team, slack, monkeypatch):
    _hand_and_deliver()
    t2 = NOW + timedelta(hours=2)
    monkeypatch.setattr(store, "now", lambda: t2)
    store.update(RID, lambda r: core.take_replies(r, [("2.0", "Looking now")], by=USER))
    store.update(RID, lambda r: r.update(status="pending"))

    _, send = latest()
    assert store.parse(send["return_at"]) == t2 + timedelta(hours=12)
    assert store.update(RID, lambda r: core.take_mine(r, 1, APPROVER)) == "ok"
    rec, _ = latest()
    assert not cards.handed(rec)


def test_partner_replies_on_a_handed_card_send_the_asker_one_notice(team, slack, monkeypatch):
    _hand_and_deliver()
    store.update(RID, lambda r: core.take_replies(r, [("2.0", "Yes, go."), ("2.1", "Start today.")], by=USER))
    rec, _ = latest()
    assert rec["events"][-1]["kind"] == "handoff_extended"
    [item] = [i for i in rec["outbox"] if i["kind"] == "feedback" and not i.get("to")]
    assert "Yes, go." in item["text"] and "Start today." in item["text"]

    # Pod Base takes the notice only when it names the reply; the hub then keeps it as received until it's answered.
    key, sent = f"{RID}:{item['ref']}", []
    route = {"continuing": True, "state": "ready", "ref": item["ref"]}

    def submit(items):
        taken = [i for i in items if core.process_comment_event(store.load(i["card"]), item)]
        sent.extend(taken)
        if taken:
            route.update(state="received", receipt=41)
        return {key: dict(route)} if taken else {}

    monkeypatch.setattr(store, "decision_routes", lambda items, **kw: {key: dict(route)} if items else {})
    monkeypatch.setattr(store, "submit_process_notices", submit)
    hub = listener.Listener()
    hub.deliver_due()
    hub.deliver_due()
    assert sent == [{"card": RID, "ref": item["ref"]}]
    rec, _ = latest()
    [item] = [i for i in rec["outbox"] if i["ref"] == item["ref"]]
    assert core.process_comment_event(rec, item)["text"] == "Start today."
    assert core.awaiting_reply(rec, item)
