"""An approver's own list groups: every waiting card under a heading, over as many messages as it takes."""
import json
from datetime import timedelta

import pytest

from approvals import cards, cli, config, core, digest, store
from test_digest import MON_8AM, card, text_of

GROUPS = ["Red", "Green"]


@pytest.fixture
def slack(monkeypatch):
    doc = json.loads(config.CONFIG.read_text())
    doc["approvers"] = {"first": {"approver": "UFIRST", "channel": "CFIRST", "approver_name": "First", "list_groups": GROUPS},
                        "second": {"approver": "USECOND", "channel": "CSECOND", "approver_name": "Second"}}
    config.CONFIG.write_text(json.dumps(doc))
    live, calls = {}, []

    def post(blocks, text, channel_id=None, sender=None):
        assert len(blocks) <= cards.BLOCKS_MAX
        ts = f"100.{len(calls)}"
        calls.append(("post", ts))
        live[ts] = blocks
        return ts

    def update(ts, blocks, text, channel_id=None):
        assert len(blocks) <= cards.BLOCKS_MAX
        calls.append(("update", ts))
        live[ts] = blocks

    monkeypatch.setattr(digest.slackapi, "post", post)
    monkeypatch.setattr(digest.slackapi, "update", update)
    monkeypatch.setattr(digest.slackapi, "delete", lambda ts, channel_id=None: live.pop(ts))
    monkeypatch.setattr(digest.slackapi, "message_url", lambda ts, channel_id=None: f"https://x.slack.com/p{ts}")
    return live, calls


def mine(n, group=None, target="first", **kw):
    rec = card(n, **kw)
    rec["target"] = target
    if group:
        rec["list_group"] = group
    store.save(rec)
    return rec


def all_text(live):
    return "\n".join(text_of(b) for b in live.values())


def test_every_card_is_listed_once_with_its_buttons_under_its_heading(slack):
    live, _ = slack
    for n in range(1, 61):
        mine(n, {0: "Red", 1: "Green"}.get(n % 3), deadline=MON_8AM + timedelta(hours=100 - n))
    digest.tick(MON_8AM, target="first")
    buttons = [b["block_id"] for blocks in live.values() for b in blocks if b["type"] == "actions"]
    assert sorted(buttons) == sorted(f"list|AP-{n:04d}|1" for n in range(1, 61))
    text = all_text(live)
    assert "60 cards are waiting on you" in text and "Red 20 · Green 20 · Other 20" in text
    red = text[text.index("*Red* · 20"):text.index("*Green* · 20")]
    order = [n for _, n in sorted((red.index(f"AP-{n:04d}"), n) for n in range(3, 61, 3))]
    assert order == list(range(60, 0, -3))   # soonest deadline first


def test_a_group_longer_than_a_message_continues_in_the_next(slack):
    live, _ = slack
    for n in range(1, 31):
        mine(n, "Red")
    digest.tick(MON_8AM, target="first")
    assert len(live) == 2 and "*Red* · 30 _(continued)_" in all_text(live)


def test_an_answer_edits_only_the_messages_it_changes_and_moves_nothing(slack):
    live, calls = slack
    for n in range(1, 61):
        mine(n, "Red" if n <= 20 else "Green" if n <= 40 else None)
    digest.tick(MON_8AM, target="first")
    pages = digest.load_state("first")["pages"]
    calls.clear()
    core.decide(rec := store.load("AP-0050"), 1, "approved", by="UFIRST")
    store.save(rec)
    digest.tick(MON_8AM + timedelta(minutes=1), target="first")
    assert calls == [("update", pages[0]["ts"]), ("update", pages[2]["ts"])]
    assert "59 cards are waiting" in all_text(live) and "*Other* · 19 of 20 left" in all_text(live)
    assert [p["sections"] for p in digest.load_state("first")["pages"]] == [p["sections"] for p in pages]


def test_a_failed_message_is_posted_by_the_next_sweep_without_repeating_the_first(slack, monkeypatch):
    live, calls = slack
    for n in range(1, 31):
        mine(n)
    post = digest.slackapi.post

    def flaky(*a, **kw):
        if len(calls) == 1:
            calls.append(("failed", None))
            raise RuntimeError("Slack is down")
        return post(*a, **kw)
    monkeypatch.setattr(digest.slackapi, "post", flaky)
    digest.tick(MON_8AM, target="first")
    assert len(live) == 1
    digest.tick(MON_8AM + timedelta(seconds=5), target="first")
    assert len(live) == 2 and [c[0] for c in calls].count("post") == 2


def test_a_new_list_leaves_one_line_of_the_old_one(slack):
    live, _ = slack
    for n in range(1, 31):
        mine(n)
    digest.tick(MON_8AM, target="first")
    digest.tick(MON_8AM + timedelta(minutes=5), asked=True, target="first")
    assert len(live) == 3 and sum("Replaced by" in text_of(b) for b in live.values()) == 1


@pytest.mark.parametrize("others", [0, 22])   # 22: the closed card is alone in the last message
def test_a_closed_card_asked_again_leaves_the_closed_heading(slack, others):
    live, _ = slack
    for n in range(2, 2 + others):
        mine(n, "Green")
    rec = mine(1, "Red", status="expired", events=[{"kind": "expired", "at": store.iso(MON_8AM - timedelta(hours=1))}])
    digest.tick(MON_8AM, target="first")
    assert "Closed with no answer" in all_text(live)
    rec.update(status="pending", versions=rec["versions"] + [{"n": 2, "card": {"type": "creative"}, "reopen_kind": "revision"}])
    store.save(rec)
    digest.tick(MON_8AM + timedelta(minutes=1), target="first")
    text = all_text(live)
    assert "Closed with no answer" not in text and "AP-0001" in text[text.index("*Red* · 1"):] and text.count("AP-0001") == 1


def test_a_card_a_teammate_hands_back_returns_to_its_heading(slack):
    live, _ = slack
    rec = mine(1, "Red")
    rec["also"] = [{"user": "USECOND", "name": "Second", "version": 1, "at": store.iso(MON_8AM), "sent_at": store.iso(MON_8AM),
                    "return_at": None, "handed": {"by": "UFIRST", "assigned": True}}]
    store.save(rec)
    digest.tick(MON_8AM, target="first")
    assert "With your team" in all_text(live)
    rec["also"][0]["handed_back_at"] = store.iso(MON_8AM)
    store.save(rec)
    digest.tick(MON_8AM + timedelta(minutes=1), target="first")
    assert "With your team" not in all_text(live) and "*Red* · 1" in all_text(live)


def test_a_card_another_approver_assigned_is_under_its_heading_even_when_it_comes_late(slack):
    live, _ = slack
    mine(1, "Red")
    digest.tick(MON_8AM, target="first")
    rec = mine(2, target="second")
    rec["also"] = [{"user": "UFIRST", "name": "First", "version": 1, "at": store.iso(MON_8AM), "sent_at": store.iso(MON_8AM),
                    "ts": "9.9", "channel": "CFIRST", "return_at": None, "handed": {"by": "USECOND", "assigned": True}}]
    store.save(rec)
    cli.main(["sort", "Green", "AP-0002"])
    digest.tick(MON_8AM + timedelta(minutes=1), target="first")
    text = all_text(live)
    assert "2 cards are waiting on you" in text and "AP-0002" in text[text.index("*Green* · 1"):]


def test_other_approvers_lists_are_as_before(slack):
    live, _ = slack
    mine(1, "Red", target="second")
    digest.tick(MON_8AM, target="second")
    assert "Expires today" in all_text(live) and "Red" not in all_text(live)
    assert "pages" not in digest.load_state("second")


def test_sort_checks_the_name_and_every_card_before_it_saves(slack, capsys):
    mine(1), mine(2), mine(3, target="second")
    cli.main(["sort", "red", "AP-0001", "AP-0002"])
    assert store.load("AP-0002")["list_group"] == "Red"
    for bad in (["sort", "Blue", "AP-0001"], ["sort", "Green", "AP-0001", "AP-0003"]):
        with pytest.raises(SystemExit):
            cli.main(bad)
    assert store.load("AP-0001")["list_group"] == "Red"
    cli.main(["sort", "none", "AP-0001"])
    assert "list_group" not in store.load("AP-0001")
    assert "approvals sort" in core.make_your_call(store.load("AP-0001"))
    assert "approvals sort" not in core.make_your_call(store.load("AP-0003"))
