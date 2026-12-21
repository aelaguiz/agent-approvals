"""A handed-down routing instruction can move a card, but cannot decide it."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from approvals import cards, config, core, hub as transport, listener, slackapi, store
from samples import s
from test_answers_from_record import FakeRecord
from test_cards_store import make_rec


RID = "REQ-0001"
APPROVER = "U000APPROVER"
BOB = "U000TEAMMATE"
NOW = datetime(2026, 1, 16, 16, tzinfo=timezone.utc)  # Friday, with one hour left in Bob's day


@pytest.fixture
def carrier(monkeypatch):
    settings = config.file_settings()
    settings.update(
        approver=APPROVER, approver_name="Sam",
        team={
            "bob": {"user": BOB, "name": "Bob",
                    "hours": {"days": [1, 2, 3, 4, 5], "from": "09:00", "to": "17:00", "zone": "UTC"}},
            "casey": {"user": "U000OTHER", "name": "Casey"},
        },
    )
    config.CONFIG.write_text(json.dumps(settings))
    monkeypatch.setattr(store, "now", lambda: NOW)
    fake = FakeRecord()
    monkeypatch.setattr(store, "record", lambda: fake)
    form = s(type="content", title="Add a sample to the guide", approves="Add one sample",
             does_not_approve="Change the guide's title", facts=[["Audience", "Readers of the guide"]])
    fake.put(make_rec(form, id=RID, deadline=store.iso(NOW + timedelta(days=2)),
                      reach={"session_id": "test-asker"}))
    hub = listener.Listener()
    hub.later = lambda follow_up: follow_up()
    notes, refreshes = [], []
    monkeypatch.setattr(slackapi, "note", lambda ts, text, **kw: notes.append((ts, text)))
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: notes.append((kw["thread_ts"], text)))
    monkeypatch.setattr(hub, "try_refresh", lambda rid: refreshes.append(rid))
    monkeypatch.setattr(hub, "refresh_list", lambda: refreshes.append("list"))
    return hub, fake, notes, refreshes


def carry(hub, fake, via, what, **fields):
    aid = fake.take({"card": RID, "version": 1, "what": what, "via": via,
                     "key": f"test:{len(fake.rows)}", **fields})["answer"]
    actor, where, answer = store.ACTOR.set("outer-actor"), core.VIA.set("outer-via"), store.ANSWER.set(-1)
    try:
        outcome = hub.carry(fake.answers()[-1])
        assert (store.ACTOR.get(), core.VIA.get(), store.ANSWER.get()) == ("outer-actor", "outer-via", -1)
    finally:
        store.ANSWER.reset(answer)
        core.VIA.reset(where)
        store.ACTOR.reset(actor)
    assert fake.rows[-1]["id"] == aid
    if outcome is None:
        assert fake.rows[-1].get("carried")
    else:
        assert fake.rows[-1]["refused"] == outcome
        assert not fake.rows[-1].get("carried")
    return outcome


def test_directive_can_hand_reassign_and_take_back_without_deciding(carrier):
    hub, fake, notes, refreshes = carrier
    fake.set_deputy({"reach": {"session_id": "test-deputy"}})
    config.forget_lists()
    actor, ref, reason = "alice<&>", "DIR-100<&>", "Review <draft> & figures"
    assert carry(hub, fake, "directive", "hand:bob",
                 detail={"actor": actor, "where": f"  {ref}\n", "hours": 4, "reason": reason}) is None
    rec = store.load(RID)
    hand = cards.also_on(rec, 1)
    assert cards.handed(rec)
    assert hand["user"] == BOB and hand["handed"]["by"] == APPROVER
    assert hand["return_at"] == "2026-01-19T12:00:00+00:00"
    assert store.parse(rec["deadline"]) > store.parse(hand["return_at"])
    provenance = {"via": "directive", "actor": actor, "directive": ref, "reason": reason, "hours": 4}
    event = rec["events"][-1]
    assert event["kind"] == "handed" and event["answer"] == fake.rows[-1]["id"]
    for field, value in provenance.items():
        assert hand["handed"][field] == event[field] == value

    assert carry(hub, fake, "directive", "hand:casey",
                 detail={"actor": "alice", "where": "DIR-101"}) is None
    rec = store.load(RID)
    prior, current = rec["also"]
    assert prior["closed_at"] == current["at"] and prior["closed_for"] == "Casey"
    assert cards.handed(rec) and current["name"] == "Casey"
    assert "reason" not in current["handed"] and "hours" not in current["handed"]

    assert carry(hub, fake, "directive", "hand:bob",
                 detail={"actor": "alice", "where": "DIR-102"}) is None
    rec = store.load(RID)
    assert cards.also_on(rec, 1)["user"] == BOB
    assert rec["also"][1]["closed_for"] == "Bob"

    assert carry(hub, fake, "directive", "mine",
                 detail={"actor": actor, "where": ref, "reason": reason}) is None
    rec = store.load(RID)
    assert not cards.handed(rec)
    assert rec["also"][-1]["returned_by"] == "approver" and rec["also"][-1]["skipped"]
    assert rec["status"] == "pending" and rec["decision"] is None
    assert [e["kind"] for e in rec["events"]] == ["handed", "handed", "handed", "mine"]
    event = rec["events"][-1]
    assert event["answer"] == fake.rows[-1]["id"]
    for field in ("via", "actor", "directive", "reason"):
        assert event[field] == provenance[field]
    assert [o["kind"] for o in rec["outbox"] if o.get("to") != "deputy"] == ["handed"] * 3
    first, reassigned, _, back = [o["text"] for o in rec["outbox"] if o.get("to") == "deputy"]
    assert "handed it to Bob" in first and "handed it to Casey" in reassigned
    assert "took" in back and "back" in back

    assert refreshes == [RID, "list"] * 4
    assert len(notes) == 4 and all(ts == rec["thread_ts"] for ts, _ in notes)
    assert "Sam handed this card to Bob" in notes[0][1] and "4h" in notes[0][1]
    assert "Sam took this card back" in notes[-1][1]
    for _, words in (notes[0], notes[-1]):
        assert "via alice&lt;&amp;&gt;" in words and "per DIR-100&lt;&amp;&gt;" in words
        assert "Review &lt;draft&gt; &amp; figures" in words


@pytest.mark.parametrize("hours", [0, -1, 41, float("nan"), float("inf"), True, "4"])
def test_bad_hours_cannot_create_a_hand(carrier, hours):
    hub, fake, notes, refreshes = carrier
    before, revision = fake.read(RID)
    assert carry(hub, fake, "directive", "hand:bob",
                 detail={"actor": "alice", "where": "DIR-100", "hours": hours})
    assert fake.read(RID) == (before, revision) and not notes and not refreshes

    rec = store.load(RID)
    assert core.hand(rec, 1, APPROVER, "bob", hours=hours, directive={"actor": "alice", "directive": "DIR-100"}) != "ok"
    assert rec == before


@pytest.mark.parametrize("detail", [
    {"where": "DIR-100"}, {"actor": " \t", "where": "DIR-100"}, {"actor": 17, "where": "DIR-100"},
    {"actor": "alice"}, {"actor": "alice", "where": "  "}, {"actor": "alice", "where": 100},
])
def test_directive_requires_a_named_actor_and_reference(carrier, detail):
    hub, fake, notes, refreshes = carrier
    before = store.load(RID)
    assert carry(hub, fake, "directive", "hand:bob", detail=detail)
    assert store.load(RID) == before and not notes and not refreshes


@pytest.mark.parametrize("via,what", [
    ("directive", "approve"), ("directive", "decline"), ("directive", "record"),
    ("directive", "pick:0"), ("directive", "all"), ("directive", "sleep"), ("directive", "wake"),
    ("directive", "expire"), ("directive", "hand:"), ("directive", "hand:unknown"),
    ("timer", "record"), ("timer", "hand:bob"), ("recorded", "expire"),
    ("recorded", "mine"), ("deputy", "call:decline"), ("unknown", "record"), ("unknown", "expire"),
])
def test_an_action_cannot_use_the_wrong_path(carrier, monkeypatch, via, what):
    hub, fake, notes, refreshes = carrier
    before = store.load(RID)
    monkeypatch.setattr(store, "now", lambda: store.parse(before["deadline"]))
    assert carry(hub, fake, via, what, detail={"actor": "alice", "where": "DIR-100", "verdict": "approved"},
                 words="A recorded yes")
    assert store.load(RID) == before and not notes and not refreshes


def test_timer_still_expires_a_card_at_its_deadline(carrier, monkeypatch):
    hub, fake, _, _ = carrier
    before = store.load(RID)
    monkeypatch.setattr(store, "now", lambda: store.parse(before["deadline"]))
    assert carry(hub, fake, "timer", "expire") is None
    rec = store.load(RID)
    assert rec["status"] == "expired"
    assert rec["events"][-1]["kind"] == "expired"
    assert "actor" not in rec["events"][-1]


def test_timer_still_returns_an_unanswered_hand(carrier, monkeypatch):
    hub, fake, _, _ = carrier
    monkeypatch.setattr(cards, "ap_handoff", lambda rec: True)
    assert carry(hub, fake, "directive", "hand:bob",
                 detail={"actor": "alice", "where": "DIR-100", "hours": 4}) is None

    def deliver(rec):
        cards.also_on(rec, 1).update(sent_at=store.iso(), ts="2.1", channel="D000TEAMMATE")

    store.update(RID, deliver)
    before = store.load(RID)
    hand = cards.also_on(before, 1)
    monkeypatch.setattr(store, "now", lambda: store.parse(hand["return_at"]))
    detail = {"actor": "alice", "where": "DIR-101", "verdict": "approved"}
    for via in ("directive", "recorded"):
        assert carry(hub, fake, via, "return", detail=detail)
        assert store.load(RID) == before

    assert carry(hub, fake, "timer", "return") is None
    rec = store.load(RID)
    assert not cards.handed(rec) and rec["decision"] is None
    assert rec["events"][-1]["kind"] == "returned"
    assert "actor" not in rec["events"][-1]


def test_recorded_answer_still_records_the_verdict(carrier):
    hub, fake, _, _ = carrier
    assert carry(hub, fake, "recorded", "record", detail={"verdict": "declined", "where": "agent chat"},
                 words="No, leave the guide as it is.") is None
    rec = store.load(RID)
    assert rec["status"] == "declined"
    assert rec["decision"]["where"] == "agent chat"
    assert rec["decision"]["words"] == "No, leave the guide as it is."


def test_hub_returns_a_receipt_then_reads_the_records_persisted_outcome(carrier, monkeypatch):
    hub, fake, _, _ = carrier
    record_client = store.Record("http://record.test", "test-token")
    take = fake.take

    def record_call(method, path, body=None):
        if (method, path) == ("POST", "/api/pod/cards/answers"):
            return 200, take(body)
        assert (method, path) == ("GET", "/api/pod/cards/answers/1")
        [answer] = fake.rows
        return 200, {"carried_at": store.iso() if answer.get("carried") else None,
                     "refused": answer.get("refused")}

    monkeypatch.setattr(record_client, "call", record_call)
    monkeypatch.setattr(fake, "take", record_client.take)
    monkeypatch.setattr(fake, "answer_status", record_client.answer_status, raising=False)
    server = transport.serve(port=0, carrier=hub.give)
    monkeypatch.setattr(config, "hub_url", lambda: f"http://127.0.0.1:{server.server_port}")
    try:
        taken = store.give({"card": RID, "version": 1, "what": "hand:bob", "via": "directive",
                            "key": "directive:test-run:REQ-0001:v1:hand:bob",
                            "words": None, "items": None, "until": None,
                            "detail": {"where": "DIR-100", "actor": "alice"}})
        assert hub.answers_waiting.is_set()
        assert store.answer_status(taken["answer"], timeout=1) == {"carried_at": None, "refused": None}
        hub.carry_waiting()
        hub.outcomes.clear()
        assert store.answer_status(taken["answer"], timeout=1) == {"carried_at": store.iso(), "refused": None}
    finally:
        server.shutdown()
        server.server_close()
