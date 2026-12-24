"""The morning list: posted once a day, lists what waits on the approver, and crosses lines off as they answer."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from approvals import core, digest, store

MON_8AM = datetime(2026, 10, 26, 8, 0, 30, tzinfo=timezone.utc)   # the test config's timezone is UTC


@pytest.fixture
def slack(monkeypatch):
    posted, updated = [], []

    def post(blocks, text):
        posted.append((blocks, text))
        return f"100.{len(posted)}"
    monkeypatch.setattr(digest.slackapi, "post", post)
    monkeypatch.setattr(digest.slackapi, "update", lambda ts, blocks, text: updated.append((ts, blocks, text)))
    monkeypatch.setattr(digest.slackapi, "message_url", lambda ts: f"https://x.slack.com/p{ts}")
    return posted, updated


def card(n, status="pending", deadline=MON_8AM + timedelta(hours=8), test=False, type="creative", events=()):
    rec = {"id": f"AP-{n:04d}", "title": f"Card {n}", "agent": "Ads specialist", "status": status, "test": test,
           "versions": [{"n": 1, "card": {"type": type}}], "thread_ts": f"{n}.0", "decision": None,
           "created": store.iso(MON_8AM - timedelta(days=1)), "deadline": store.iso(deadline),
           "events": [dict(e) for e in events], "outbox": []}
    store.save(rec)
    return rec


def text_of(blocks):
    out = []
    for b in blocks:
        if b["type"] == "section":
            out.append(b["text"]["text"])
        elif b["type"] == "context":
            out.append(b["elements"][0]["text"])
    return "\n".join(out)


def test_posts_once_a_day_from_8am(slack):
    posted, updated = slack
    card(1)
    digest.tick(MON_8AM - timedelta(minutes=1))
    assert posted == []
    digest.tick(MON_8AM)
    digest.tick(MON_8AM + timedelta(hours=3))
    assert len(posted) == 1 and updated == []
    digest.tick(MON_8AM + timedelta(days=1))
    assert len(posted) == 2


def test_quiet_digest_skips_render_but_config_and_a_fresh_list_still_update(slack, monkeypatch):
    from approvals import config
    card(1)
    render = digest.render
    renders = []
    def tracked(st, records):
        renders.append(st["date"])
        return render(st, records)
    monkeypatch.setattr(digest, "render", tracked)
    digest.tick(MON_8AM)
    digest.tick(MON_8AM + timedelta(seconds=5))
    assert len(renders) == 1
    config_doc = json.loads(config.CONFIG.read_text())
    config_doc["team"] = {"riley": {"user": "UTEST", "name": "Riley"}}
    config.CONFIG.write_text(json.dumps(config_doc))
    digest.tick(MON_8AM + timedelta(seconds=10))
    assert len(renders) > 1
    prior = len(renders)
    digest.tick(MON_8AM + timedelta(seconds=15))
    assert len(renders) == prior
    digest.tick(MON_8AM + timedelta(seconds=20), asked=True)
    assert len(slack[0]) == 2


def test_unchanged_cards_redraw_when_the_team_menu_order_changes(slack):
    from approvals import config
    card(1)
    settings = json.loads(config.CONFIG.read_text())
    settings["team"] = {"riley": {"user": "URILEY", "name": "Riley"},
                        "sam": {"user": "USAM", "name": "Sam"}}
    config.CONFIG.write_text(json.dumps(settings))
    digest.tick(MON_8AM)
    settings["team"] = dict(reversed(list(settings["team"].items())))
    config.CONFIG.write_text(json.dumps(settings))
    digest.tick(MON_8AM + timedelta(seconds=5))
    updates = slack[1]
    assert len(updates) == 1
    menu = next(e for block in updates[0][1] for e in block.get("elements", []) if e.get("type") == "overflow")
    assert [o["text"]["text"] for o in menu["options"]] == ["Hand to Sam", "Hand to Riley"]


def test_lists_only_cards_waiting_on_the_approver_soonest_first(slack):
    posted, _ = slack
    card(1, deadline=MON_8AM + timedelta(days=3))
    card(2, status="question", deadline=MON_8AM + timedelta(days=1), type="price")
    card(3, deadline=MON_8AM + timedelta(hours=6))
    card(4, status="revising")
    card(5, status="approved")
    card(6, test=True)
    digest.tick(MON_8AM)
    blocks, text = posted[0]
    body = text_of(blocks)
    assert text.startswith("<@UAPPROVER>") and "3 cards are waiting on you" in text
    for absent in ("AP-0004", "AP-0005", "AP-0006"):
        assert absent not in body
    order = [body.index(s) for s in ("Expires today", "AP-0003", "Expires tomorrow", "AP-0002", "Later", "AP-0001")]
    assert order == sorted(order)
    assert "🏷️ <https://x.slack.com/p2.0|AP-0002>  *Card 2*" in body
    assert "❓ asked you a question · since Sun 8:00 am · expires Tue 8:00 am" in body
    assert "expires 2:00 pm" in body   # today's deadline shows no weekday


def test_answered_lines_cross_off_and_a_new_version_brings_one_back(slack, monkeypatch):
    posted, updated = slack
    card(1)
    card(2)
    digest.tick(MON_8AM)
    monkeypatch.setattr(store, "now", lambda: MON_8AM + timedelta(hours=1))
    store.update("AP-0001", lambda r: core.decide(r, 1, "approved", by="UAPPROVER"))
    digest.tick(MON_8AM + timedelta(hours=1))
    digest.tick(MON_8AM + timedelta(hours=2))   # nothing changed since: no edit
    assert len(updated) == 1
    ts, blocks, text = updated[0]
    body = text_of(blocks)
    assert ts == "100.1" and "1 of 2 still waiting on you" in text
    assert "~<https://x.slack.com/p1.0|AP-0001>  Card 1~" in body and "✅ You approved it, 9:00 am" in body
    assert "updated 9:00 am" in body

    def revise(r):
        r["status"], r["decision"] = "pending", None
        store.event(r, "revised", version=2)
    store.update("AP-0001", revise)
    digest.tick(MON_8AM + timedelta(hours=3))
    _, blocks, text = updated[-1]
    assert "2 cards are waiting on you" in text and "~" not in text_of(blocks)


def test_digest_waits_for_shared_snapshot_after_concurrent_answer(slack, monkeypatch):
    """The digest reads the objects shared by other hub readers, but still waits for a current look."""
    import copy
    import marshal
    import threading
    from concurrent.futures import ThreadPoolExecutor, TimeoutError

    from approvals import config

    first, second, reopened = card(1), card(2), card(3)
    docs = {r["id"]: (1, r) for r in (first, second)}
    remote = store.Record("http://record.invalid", "fixture")

    def call(method, path, body=None, **kwargs):
        if method == "GET" and path == "/api/pod/cards":
            return 200, {"cards": [{"id": rid, "rev": rev} for rid, (rev, _) in docs.items()]}
        if method == "POST" and path == "/api/pod/cards/read":
            return 200, {"cards": [{"rev": docs[rid][0], "record": copy.deepcopy(docs[rid][1])}
                                   for rid in body["ids"]]}
        if method == "GET" and path == "/api/pod/cards/who":
            return 200, {"deputy": None}
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(remote, "call", call)
    monkeypatch.setattr(config, "lists", lambda: None)
    monkeypatch.setattr(store, "record", lambda: remote)
    def no_copy(_):
        pytest.fail("digest copied the card cache")
    monkeypatch.setattr(marshal, "loads", no_copy)
    posted, updated = slack
    digest.tick(MON_8AM)
    assert "2 cards are waiting on you" in posted[0][1]
    old_snapshot = remote.all(shared=True)
    assert old_snapshot[0]["status"] == "pending"

    answer_time = MON_8AM + timedelta(minutes=1)
    changed = copy.deepcopy(first)
    changed.update(status="approved", decision={"verdict": "approved", "by": "UAPPROVER",
                                                 "at": store.iso(answer_time), "version": 1})
    reopened["versions"][-1]["reopen_kind"] = "declined"
    started = threading.Event()
    original_all = store.all_records

    def read(*args, **kwargs):
        started.set()
        return original_all(*args, **kwargs)

    monkeypatch.setattr(store, "all_records", read)
    with ThreadPoolExecutor(max_workers=1) as worker:
        with remote.looking:
            # A record write invalidates the previous look while another reader owns the lookup lock.
            docs[first["id"]] = (2, changed)
            docs[reopened["id"]] = (1, reopened)
            remote.writes += 1
            remote.fresh = None
            assert remote.all(shared=True) is old_snapshot
            refresh = worker.submit(digest.tick, answer_time)
            assert started.wait(2)
            with pytest.raises(TimeoutError):
                refresh.result(timeout=0.1)
            assert not updated
        refresh.result(timeout=2)

    assert len(updated) == 1
    _, blocks, text = updated[0]
    assert "2 of 3 still waiting on you" in text
    assert "✅ You approved it" in text_of(blocks)
    assert "AP-0003" in text_of(blocks)
    assert old_snapshot[0]["status"] == "pending"
    assert remote.all(shared=True)[0]["status"] == "approved"
    digest.tick(answer_time + timedelta(seconds=5))
    assert len(updated) == 1


def test_each_way_a_card_stops_waiting_says_what_happened(slack):
    _, updated = slack
    for n in range(1, 5):
        card(n)
    digest.tick(MON_8AM)
    store.update("AP-0001", lambda r: core.decide(r, 1, "declined", by="UAPPROVER"))
    store.update("AP-0002", lambda r: core.take_replies(r, [("5.0", "shorter please")]))
    store.update("AP-0003", core.expire)

    def withdraw(r):
        r["status"], r["withdrawn"] = "withdrawn", {"at": store.iso(), "text": "moot"}
    store.update("AP-0004", withdraw)
    digest.tick(MON_8AM + timedelta(hours=1))
    _, blocks, text = updated[-1]
    body = text_of(blocks)
    assert "Nothing left waiting on you" in text
    assert "❌ You declined it" in body and "💬 You replied" in body and "the agent is working on it" in body
    assert "⌛ No answer by 4:00 pm, so not approved" in body and "↩️ The agent withdrew it" in body


def test_cards_closed_with_no_answer_since_the_last_list(slack):
    posted, _ = slack
    yesterday = MON_8AM - timedelta(days=1)
    (digest.config.HOME / "digest.json").write_text(json.dumps(
        {"date": "2026-10-25", "ts": "99.1", "listed": [], "closed": [], "posted_at": store.iso(yesterday),
         "updated_at": None, "content": "x"}))
    card(1, status="expired", deadline=yesterday + timedelta(hours=9),
         events=[{"kind": "expired", "at": store.iso(yesterday + timedelta(hours=9))}])
    card(2, status="expired", deadline=yesterday - timedelta(hours=2),
         events=[{"kind": "expired", "at": store.iso(yesterday - timedelta(hours=2))}])
    digest.tick(MON_8AM)
    blocks, text = posted[0]
    body = text_of(blocks)
    assert text == "<@UAPPROVER> ☀️ Nothing is waiting on you"
    assert "Closed with no answer since the last list" in body and "A reply in the card's thread reopens it" in body
    assert "AP-0001" in body and "closed Sun 5:00 pm" in body and "AP-0002" not in body


def test_a_new_version_puts_a_card_back_on_the_list_after_a_waiting_line(slack):
    """Its agent said the card waited on someone else, then posted a new version: it waits on the approver again.
    A waiting line posted after the newest version still keeps the card off the list."""
    posted, _ = slack
    hours_ago = lambda h: store.iso(MON_8AM - timedelta(hours=h))
    rec = card(1, events=[{"kind": "revised", "version": 2, "at": hours_ago(1)}])
    rec["timeline"] = [{"text": "the designer redrawing it", "kind": "waiting", "part": None, "at": hours_ago(2)}]
    store.save(rec)
    rec = card(2, events=[{"kind": "revised", "version": 2, "at": hours_ago(3)}])
    rec["timeline"] = [{"text": "the designer redrawing it", "kind": "waiting", "part": None, "at": hours_ago(2)}]
    store.save(rec)
    digest.tick(MON_8AM)
    listed = text_of(posted[0][0])
    assert "AP-0001" in listed and "AP-0002" not in listed


def test_nothing_waiting_is_one_line_and_mentions_no_one(slack):
    posted, _ = slack
    card(1, status="done")
    digest.tick(MON_8AM)
    blocks, text = posted[0]
    assert text == "☀️ Nothing is waiting on you" and len(blocks) == 2


def test_a_failed_post_is_tried_again_next_sweep(slack, monkeypatch):
    posted, _ = slack
    card(1)
    ok = digest.slackapi.post

    def down(blocks, text):
        raise RuntimeError("slack is down")
    monkeypatch.setattr(digest.slackapi, "post", down)
    with pytest.raises(RuntimeError):
        digest.tick(MON_8AM)
    assert digest.load_state() is None
    monkeypatch.setattr(digest.slackapi, "post", ok)
    digest.tick(MON_8AM + timedelta(seconds=30))
    assert len(posted) == 1 and digest.load_state()["listed"] == ["AP-0001"]


def test_a_list_asked_for_replaces_the_last_one(slack, monkeypatch):
    posted, updated = slack
    card(1)
    digest.tick(MON_8AM)
    card(2)   # arrives after the morning list
    digest.tick(MON_8AM + timedelta(hours=7), asked=True)
    blocks, text = posted[1]
    assert text == "📋 2 cards are waiting on you"   # no ping: the approver just asked
    assert "AP-0002" in text_of(blocks)
    ts, blocks, _ = updated[0]
    assert ts == "100.1" and text_of(blocks) == "Replaced by <https://x.slack.com/p100.2|a newer list> posted 3:00 pm."
    monkeypatch.setattr(store, "now", lambda: MON_8AM + timedelta(hours=8))
    store.update("AP-0001", lambda r: core.decide(r, 1, "approved", by="UAPPROVER"))
    digest.tick(MON_8AM + timedelta(hours=8))
    assert updated[-1][0] == "100.2" and "1 of 2 still waiting on you" in updated[-1][2]   # only the newest is kept current
    digest.tick(MON_8AM + timedelta(days=1))
    assert posted[-1][1].startswith("<@UAPPROVER> ☀️") and updated[-1][0] == "100.2"


def test_asking_before_8am_still_gets_the_morning_list(slack):
    posted, _ = slack
    card(1)
    digest.tick(MON_8AM - timedelta(hours=2), asked=True)
    digest.tick(MON_8AM)
    digest.tick(MON_8AM + timedelta(hours=1))
    assert [t for _, t in posted] == ["📋 1 card is waiting on you", "<@UAPPROVER> ☀️ 1 card is waiting on you"]


def buttons_of(blocks):
    return [[(e["text"]["text"], e["value"]) for e in b["elements"]] for b in blocks if b["type"] == "actions"]


def shaped(n, **card_fields):
    rec = card(n)
    rec["versions"][0]["card"].update(card_fields)
    store.save(rec)


def test_each_waiting_line_answers_its_card_in_one_tap(slack):
    posted, _ = slack
    card(1)
    rec = card(2, type="experiment")
    rec["versions"].append({"n": 2, "card": {"type": "experiment"}})
    store.save(rec)
    shaped(3, parts=[{"title": "a"}, {"title": "b"}])
    shaped(4, parts=[{"title": "a"}, {"title": "b", "own_yes": True}])
    shaped(5, items=["x", "y", "z"])
    shaped(6, options=[{"name": "Build the panel", "title": "a panel"}, {"name": "Build the rail", "title": "a rail"}], pick="Build the rail")
    shaped(7, options=[{"name": "Build the panel", "image": "a.png"}, {"name": "Build the rail", "image": "b.png"}])
    rec = card(8, status="approved")   # approved, with a condition only the approver can clear: listed, nothing to tap
    rec["timeline"] = [{"text": "play it before it merges", "kind": "on_you", "part": None, "at": rec["created"]}]
    store.save(rec)
    # A release: every row needs its own yes, so Approve all covers none and each row gets its own button
    shaped(9, parts=[{"title": "Server", "own_yes": True}, {"title": "Google Play, 100%", "own_yes": True}])
    digest.tick(MON_8AM)
    no = lambda i, v=1: [("Deny", f"AP-000{i}|{v}|decline"), ("Remove", f"AP-000{i}|{v}|remove")]
    assert buttons_of(posted[0][0]) == [
        [("Approve", "AP-0001|1|approve")] + no(1),
        [("Approve", "AP-0002|2|approve")] + no(2, 2),   # the newest version's
        [("Approve all 2", "AP-0003|1|all")] + no(3),
        [("Approve a", "AP-0004|1|p1:approve"), ("Approve b", "AP-0004|1|p2:approve")] + no(4),
        [("Approve all 3", "AP-0005|1|approve")] + no(5),
        [("Build the panel", "AP-0006|1|pick:0"), ("Build the rail", "AP-0006|1|pick:1")] + no(6),
        no(7),   # a choice in pictures is decided by looking at them
        [("Approve Server", "AP-0009|1|p1:approve"), ("Approve Google Play, 100%", "AP-0009|1|p2:approve")] + no(9),
    ]
    assert "AP-0008" in text_of(posted[0][0]) and "waiting on you: play it before it merges" in text_of(posted[0][0])


def test_an_approved_card_leaves_the_list_whatever_its_agent_said_waited_on_him_before(slack):
    """Approved cards stayed on the list as waiting on him (November 12 to 15): one for a 'waiting on you' line its
    agent posted before his yes, one for a 'waiting on you' line its agent had since followed with 'waiting on the
    designer'. A condition posted after his yes still waits on him."""
    posted, _ = slack
    hours_ago = lambda h: store.iso(MON_8AM - timedelta(hours=h))
    yes = lambda h: {"verdict": "approved", "version": 1, "by": "U1", "where": "button", "at": hours_ago(h)}
    rec = card(1, status="approved")
    rec["timeline"] = [{"text": "the card stands, for your choice", "kind": "on_you", "part": None, "at": hours_ago(5)}]
    rec["decision"] = yes(4)
    store.save(rec)
    rec = card(2, status="approved")
    rec["timeline"] = [{"text": "after your yes, one thing", "kind": "on_you", "part": None, "at": hours_ago(3.5)},
                       {"text": "the designer drawing the rest", "kind": "waiting", "part": None, "at": hours_ago(3)}]
    rec["decision"] = yes(4)
    store.save(rec)
    rec = card(3, status="approved")
    rec["timeline"] = [{"text": "one message from you", "kind": "on_you", "part": None, "at": hours_ago(3)}]
    rec["decision"] = yes(4)
    store.save(rec)
    digest.tick(MON_8AM)
    listed = text_of(posted[0][0])
    assert "AP-0001" not in listed and "AP-0002" not in listed
    assert "waiting on you: one message from you" in listed


def test_remove_crosses_it_off_and_tells_the_agent_it_is_closed_without_a_no(slack, monkeypatch):
    posted, updated = slack
    card(1)
    card(2)
    digest.tick(MON_8AM)
    monkeypatch.setattr(store, "now", lambda: MON_8AM + timedelta(hours=1))
    assert store.update("AP-0001", lambda r: core.press(r, 1, "remove", by="UAPPROVER")) == "ok"
    rec = store.load("AP-0001")
    assert rec["status"] == "withdrawn" and rec["withdrawn"]["by"] == "UAPPROVER"
    msg = rec["outbox"][-1]["text"]
    assert "Sam removed it from his list" in msg and "nothing still waiting on it is approved" in msg
    assert "Removing isn't declining" in msg and "approvals ack AP-0001" in msg
    assert store.update("AP-0001", lambda r: core.press(r, 1, "approve", by="UAPPROVER")) == "removed"
    digest.tick(MON_8AM + timedelta(hours=1))
    _, blocks, text = updated[-1]
    assert "1 of 2 still waiting on you" in text and "🗑️ You removed it, 9:00 am" in text_of(blocks)
    assert [row[0][1] for row in buttons_of(blocks)] == ["AP-0002|1|approve"]   # answered lines have no buttons


def test_a_long_list_stays_within_slacks_limit_and_says_how_many_more(slack):
    posted, _ = slack
    for n in range(1, 21):
        card(n)
    digest.tick(MON_8AM)
    blocks, _ = posted[0]
    assert len(blocks) == 50 and len(buttons_of(blocks)) == 15
    assert "…and 5 more. Answer some, then post in the channel for a fresh list." in text_of(blocks)


def test_a_list_that_fills_its_room_exactly_still_fits_with_its_headline(slack):
    # Two headings and 15 lines filled the room to the block, so the headline added after made 51 (November 12).
    posted, _ = slack
    for n in range(1, 17):
        card(n, deadline=MON_8AM + (timedelta(hours=8) if n <= 10 else timedelta(days=1) if n <= 15 else timedelta(days=3)))
    digest.tick(MON_8AM)
    blocks, _ = posted[0]
    assert len(blocks) <= 50 and "more. Answer some" in text_of(blocks)


def test_a_cards_line_says_where_its_words_go_from_its_recipients(slack):
    """AP-2251: an email card whose yes sends a message on X is listed under 💬 On X, not ✉️; one naming no recipients
    keeps its type's emoji."""
    posted, _ = slack
    on_x = card(1, type="email")
    on_x["versions"][0]["card"]["recipients"] = [{"place": "x", "handle": "@ElRivieraPoker"}]
    store.save(on_x)
    card(2, type="email")
    digest.tick(MON_8AM)
    lines = text_of(posted[0][0])
    assert "💬 On X · <" in lines and "|AP-0001>" in lines.split("💬 On X · ")[1].split("\n")[0]
    assert "✉️ <" in lines and "|AP-0002>" in lines.split("✉️ ")[1].split("\n")[0]


def test_video_options_hide_one_tap_pick_buttons_on_the_morning_list(slack):
    posted, _ = slack
    shaped(1, options=[{"name": "Run clip A", "video": "a.mp4"}, {"name": "Run clip B", "video": "b.mp4"}], pick="Run clip A")
    digest.tick(MON_8AM)
    assert buttons_of(posted[0][0]) == [[("Deny", "AP-0001|1|decline"), ("Remove", "AP-0001|1|remove")]]


def needed(rec, by):
    store.save(dict(rec, yes_by=store.iso(by)))


def test_a_card_goes_by_when_its_yes_is_needed_if_that_is_before_it_closes(slack):
    posted, updated = slack
    day = timedelta(days=1)
    card(1, deadline=MON_8AM + day)
    card(2, deadline=MON_8AM + timedelta(hours=9))
    needed(card(3, deadline=MON_8AM + 5 * day), MON_8AM.replace(hour=15, minute=0, second=0))
    needed(card(4, deadline=MON_8AM + 5 * day), MON_8AM.replace(hour=12, minute=0, second=0) + day)
    needed(card(5, deadline=MON_8AM + 3 * day), MON_8AM + 4 * day)   # needed after it closes: no effect
    digest.tick(MON_8AM)
    text = text_of(posted[0][0])
    order = ["Needed or expires today", "Card 3", "Card 2", "Needed or expires tomorrow", "Card 1", "Card 4", "Later", "Card 5"]
    assert [text.index(x) for x in order] == sorted(text.index(x) for x in order)
    assert "*yes needed by 3:00 pm* · expires Sat 8:00 am" in text and "*yes needed by Tue 12:00 pm*" in text
    assert text.count("yes needed by") == 2

    # Answered, its line is crossed off where it stood.
    store.update("AP-0003", lambda r: r.update(status="approved", decision={"verdict": "approved", "at": store.iso(MON_8AM)}))
    digest.tick(MON_8AM + timedelta(minutes=5))
    text = text_of(updated[-1][1])
    assert text.index("Needed or expires today") < text.index("Card 3") < text.index("Card 2") and "~<" in text


def test_a_list_with_no_needed_by_time_keeps_its_headings(slack):
    card(1)
    card(2, deadline=MON_8AM + timedelta(days=1))
    digest.tick(MON_8AM)
    text = text_of(slack[0][0][0])
    assert "🔴 *Expires today*" in text and "🟡 *Expires tomorrow*" in text and "eeded" not in text


def test_a_card_with_the_team_says_when_its_yes_is_needed_and_comes_first(slack, monkeypatch):
    monkeypatch.setattr(digest.cards, "hand_menu", lambda rec, n: None)
    send = {"name": "Riley", "user": "URILEY", "version": 1, "ts": "9.9", "handed": {"by": "U", "at": store.iso(MON_8AM)},
            "at": store.iso(MON_8AM), "return_at": store.iso(MON_8AM + timedelta(days=2))}
    for n, by in ((1, None), (2, MON_8AM + timedelta(hours=2))):
        rec = dict(card(n, deadline=MON_8AM + timedelta(days=3 + n)), also=[send])
        needed(rec, by) if by else store.save(rec)
    digest.tick(MON_8AM)
    text = text_of(slack[0][0][0])
    assert text.index("With your team") < text.index("Card 2") < text.index("Card 1")
    assert text.count("yes needed by") == 1


@pytest.fixture
def dan(monkeypatch):
    """A second leader, with a list of their own."""
    from approvals import config
    settings = json.loads(config.CONFIG.read_text())
    settings["approvers"] = {"dan": {"channel": "CDAN", "approver": "UDAN", "approver_name": "Dan"}}
    config.CONFIG.write_text(json.dumps(settings))
    posted, updated = [], []

    def post(blocks, text, **kw):
        posted.append((kw.get("channel_id"), text_of(blocks)))
        return f"100.{len(posted)}"
    monkeypatch.setattr(digest.slackapi, "post", post)
    monkeypatch.setattr(digest.slackapi, "update", lambda ts, blocks, text, **kw: updated.append((kw.get("channel_id"), text_of(blocks))))
    monkeypatch.setattr(digest.slackapi, "message_url", lambda ts, channel_id=None: f"https://x.slack.com/{channel_id}/p{ts}")
    monkeypatch.setattr(digest.cards, "hand_menu", lambda rec, n: None)
    return posted, updated


def hand(rec, user, **more):
    send = {"name": "Dan", "user": user, "version": 1, "ts": "9.9", "channel": "DDAN", "at": store.iso(MON_8AM),
            "handed": {"by": "U", "at": store.iso(MON_8AM)}, "return_at": store.iso(MON_8AM + timedelta(days=2)), **more}
    store.save(dict(rec, also=[send]))


def test_a_card_handed_to_another_leader_is_on_their_list_until_it_goes_back(dan):
    posted, updated = dan
    hand(card(1, deadline=MON_8AM + timedelta(days=5)), "UDAN")
    row, = digest.by_leader(store.all_records())
    assert row["for"] == "Dan" and store.parse(row["closes"]) == MON_8AM + timedelta(days=2)

    digest.tick(MON_8AM)
    digest.tick(MON_8AM, target="dan")
    assert "Nothing is waiting on you" in posted[0][1] and "With your team" in posted[0][1]
    channel, text = posted[1]
    assert channel == "CDAN" and "1 card is waiting on you" in text
    assert "Handed to you" in text and "https://x.slack.com/DDAN/p9.9|AP-0001" in text and "Wed 8:00 am" in text

    store.update("AP-0001", lambda r: r["also"][0].update(returned_at=store.iso(MON_8AM + timedelta(days=1))))
    digest.tick(MON_8AM + timedelta(hours=1), target="dan")
    assert "Nothing left waiting on you" in updated[-1][1] and "No longer waiting on you" in updated[-1][1]
    row, = digest.by_leader(store.all_records())
    assert row["for"] != "Dan"


def test_a_card_handed_over_after_the_morning_list_joins_the_current_one(dan):
    posted, updated = dan
    rec, noon = card(1, deadline=MON_8AM + timedelta(days=5)), MON_8AM + timedelta(hours=4)
    digest.tick(MON_8AM)
    digest.tick(MON_8AM, target="dan")
    assert "Nothing is waiting on you" in posted[1][1]
    hand(rec, "UDAN", at=store.iso(noon), return_at=store.iso(noon + timedelta(hours=2)))
    digest.tick(noon)
    assert "You handed it to Dan" in updated[-1][1]
    digest.tick(noon, target="dan")
    assert updated[-1][0] == "CDAN" and "1 card is waiting on you" in updated[-1][1] and "2:00 pm" in updated[-1][1]
    before = len(updated)
    digest.tick(noon + timedelta(minutes=1), target="dan")
    assert len(updated) == before

    store.update("AP-0001", lambda r: r["also"][0].update(returned_at=store.iso(noon + timedelta(hours=2))))
    digest.tick(noon + timedelta(hours=3), target="dan")
    assert "Nothing left waiting on you" in updated[-1][1] and "No longer waiting on you" in updated[-1][1]
    assert len(posted) == 2


def test_a_card_handed_to_a_teammate_with_no_list_is_on_no_leaders(dan):
    hand(card(1), "URILEY")
    assert digest.by_leader(store.all_records()) == []


def test_a_card_put_off_stays_off_the_list_until_the_day_chosen(slack):
    posted, updated = slack
    day = timedelta(days=1)
    asleep = card(1, deadline=MON_8AM + 5 * day)
    until = MON_8AM + 2 * day + timedelta(hours=1)   # Wednesday 9 am, after that morning's list
    store.save(dict(asleep, sleep={"until": store.iso(until), "by": "UAPPROVER", "at": store.iso(MON_8AM)}))
    card(2, deadline=MON_8AM + 5 * day)
    digest.tick(MON_8AM)
    assert "1 card is waiting on you" in text_of(posted[0][0]) and "Card 1" not in text_of(posted[0][0])
    digest.tick(MON_8AM + 2 * day)
    assert "2 cards are waiting on you" in text_of(posted[1][0]) and "Card 1" in text_of(posted[1][0])

    # Put off while it's on the list: crossed off there, and out of the count.
    store.update("AP-0002", lambda r: r.update(sleep={"until": store.iso(MON_8AM + 4 * day), "by": "UAPPROVER", "at": store.iso(until)}))
    digest.tick(MON_8AM + 2 * day + timedelta(hours=2))
    text = text_of(updated[-1][1])
    assert "1 of 2 still waiting on you" in text and "You put it off until Oct 30" in text

    # A version posted since is a new ask, so it's back, until the approver puts that one off too.
    revised = until + timedelta(hours=3)
    store.update("AP-0002", lambda r: r["events"].append({"kind": "revised", "at": store.iso(revised), "version": 2}))
    digest.tick(revised)
    assert "2 cards are waiting on you" in text_of(updated[-1][1])
    store.update("AP-0002", lambda r: r["sleep"].update(at=store.iso(revised + timedelta(hours=1))))
    digest.tick(revised + timedelta(hours=1))
    assert "1 of 2 still waiting on you" in text_of(updated[-1][1])
