"""A new card stays unposted until the deputy leaves it for the approver, a person answers it, or the wait runs out."""
import json
from datetime import timedelta
from pathlib import Path

import pytest
from slack_sdk.errors import SlackApiError

from approvals import cards, cli, config, core, digest, hold, listener, slackapi, store
from samples import SAMPLES, SCREEN
from test_deputy import APPROVER, as_session, be_deputy, call, press, to
from test_kinds import slack  # noqa: F401 (a fixture)

RID = "AP-0001"


@pytest.fixture
def held(monkeypatch, slack, tmp_path):
    """A workspace that holds cards, with the deputy on; returns a function that submits or revises a card."""
    settings = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(settings, hold_minutes=15)))
    be_deputy(live=True)
    sent = {"posts": [], "files": [], "notes": [], "private": []}

    def post(blocks, text, thread_ts=None, broadcast=False, channel_id=None, sender=None, **kw):
        sent["posts"].append({"thread": thread_ts, "text": text, "blocks": blocks, "channel": channel_id})
        return f"100.{len(sent['posts'])}"

    def private(path, title):
        sent["private"].append(str(path))
        return f"F{len(sent['private'])}"

    def download(file_id, folder, name):
        path = Path(folder) / f"{name}.png"
        path.write_bytes(file_id.encode())
        return path
    monkeypatch.setattr(slackapi, "post", post)
    monkeypatch.setattr(slackapi, "upload_private_image", private)
    monkeypatch.setattr(slackapi, "download", download)
    monkeypatch.setattr(slackapi, "note", lambda ts, text, **kw: sent["notes"].append((ts, text)) or "101.1")
    monkeypatch.setattr(slackapi, "upload_to_thread", lambda path, ts, title, comment=None, **kw: sent["files"].append((ts, title)))
    monkeypatch.setattr(slackapi, "upload_pictures_to_thread",
                        lambda items, ts, comment, **kw: [{"id": Path(p).read_text(), "url": "u"} for p, _ in items])
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/{ts}")
    monkeypatch.setattr(slackapi, "history", lambda oldest, **kw: [])
    monkeypatch.setattr(slackapi, "update", lambda *a, **kw: None)

    def put(sample="budget", revise=False, args=(), **fields):
        as_session(monkeypatch, "sid-a", agent="Pricing")
        path = tmp_path / "card.json"
        path.write_text(json.dumps(dict(SAMPLES[sample], **fields)))
        cli.main(["revise", RID, str(path), *args] if revise else ["submit", str(path), *args])
        as_session(monkeypatch, "sid-dep")
        return store.load(RID)
    put.sent = sent
    put.hub = listener.Listener()
    return put


def later(monkeypatch, minutes):
    now = store.now()
    monkeypatch.setattr(store, "now", lambda: now + timedelta(minutes=minutes))


def test_a_card_the_deputy_approves_or_sends_back_is_never_posted(held):
    rec = held()
    assert rec["held"] and not rec["thread_ts"] and to(RID, "deputy")[0]["kind"] == "posted"
    held.hub.release_held()
    call(RID, "--approve", "--version", "1", "--why", "Routine.")
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["status"] == "approved" and to(RID)[-1]["kind"] == "decision" and held.sent["posts"] == []
    # What its agent does next stays off his channel too.
    cli.main(["ack", RID, "Doing it now."])
    cli.main(["done", RID, "It is live."])
    held.hub.release_held()
    assert held.sent["posts"] == [] and not digest._ours(store.load(RID))


def test_a_card_sent_back_stays_hidden_through_its_next_version(held):
    held()
    call(RID, "--bounce", "--version", "1", "--why", "Say what it costs.")
    held.hub.release_held()
    assert store.load(RID)["status"] == "bounced" and to(RID)[-1]["kind"] == "bounced"
    rec = held(revise=True, changes="Costs added.", answers="correction: the cost was missing.")
    assert rec["held"] and len(rec["versions"]) == 2 and to(RID, "deputy")[-1]["kind"] == "posted"
    held.hub.release_held()
    assert held.sent["posts"] == []
    call(RID, "--his", "--version", "2", "--why", "New spending.")
    held.hub.release_held()
    rec = store.load(RID)
    assert [p["thread"] for p in held.sent["posts"]] == [None] and rec["versions"][1]["ts"] == rec["thread_ts"]


def test_a_card_left_for_the_approver_is_posted_whole_once(held, tmp_path):
    proof = tmp_path / "proof.csv"
    proof.write_text("a,b")
    held("creative", evidence=["Checked on the live site.", f"Counts: {proof}"], gallery=[{"label": "The end card", "image": SCREEN}])
    store.update(RID, lambda r: hold.park_post(r, [], "CFO: fine by me", None))
    call(RID, "--his", "--version", "1", "--why", "A new ad.")
    held.hub.release_held()
    held.hub.release_held()
    rec = store.load(RID)
    root, note = held.sent["posts"]
    assert root["thread"] is None and "A new ad." in json.dumps(root["blocks"]) and note["thread"] == rec["thread_ts"]
    assert rec["link"] and rec["versions"][0]["files"]["gallery:0"]["id"]
    assert held.sent["notes"] == [(rec["thread_ts"], "Checked on the live site.")] and held.sent["files"] == [(rec["thread_ts"], "Counts")]
    assert not {"held", "to_post", "parked"} & rec.keys() and digest.waiting(rec) and digest._ours(rec)


def test_with_no_call_the_card_reaches_the_approver_when_the_wait_ends(held, monkeypatch):
    held()
    later(monkeypatch, 14)
    held.hub.release_held()
    assert held.sent["posts"] == []
    later(monkeypatch, 2)
    held.hub.release_held()
    assert len(held.sent["posts"]) == 1 and digest.waiting(store.load(RID))


def test_a_card_that_closes_soon_waits_half_its_time(held, monkeypatch):
    held(args=("--deadline-minutes", "10"))
    later(monkeypatch, 5.1)
    held.hub.release_held()
    assert len(held.sent["posts"]) == 1


def test_a_closing_time_in_minutes_is_kept_on_the_card_until_its_next_version(held):
    assert held(args=("--deadline-minutes", "10"))["deadline_minutes"] == 10
    call(RID, "--bounce", "--version", "1", "--why", "Say what it costs.")
    assert "deadline_minutes" not in held(revise=True, changes="Costs added.", answers="correction: the cost was missing.")


def test_an_answer_from_the_dashboard_ends_the_hold(held):
    held()
    store.update(RID, lambda r: core.take_replies(r, [(None, "What does it cost?")], by=APPROVER))
    held.hub.release_held()
    assert len(held.sent["posts"]) == 1 and store.load(RID)["status"] == "revising"


def test_a_dry_run_call_shows_the_card(held):
    be_deputy(live=False)
    held()
    call(RID, "--approve", "--version", "1", "--why", "Routine.")
    held.hub.release_held()
    assert store.load(RID)["status"] == "pending" and len(held.sent["posts"]) == 1


def test_a_card_withdrawn_before_its_post_is_not_posted(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    store.update(RID, hold.let_go)
    as_session(monkeypatch, "sid-a", agent="Pricing")
    cli.main(["withdraw", RID, "Not needed."])
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["status"] == "withdrawn" and rec["held"] and not hold.ready(rec) and held.sent["posts"] == []


def test_a_card_withdrawn_after_slack_took_its_post_is_attached(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    store.update(RID, hold.let_go)
    root = {"ts": "99.1", "blocks": cards.mark_post(store.load(RID), cards.card_blocks(store.load(RID), 1, "open"))}
    as_session(monkeypatch, "sid-a", agent="Pricing")
    cli.main(["withdraw", RID, "Not needed."])
    monkeypatch.setattr(slackapi, "history", lambda oldest, **kw: [root])
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["thread_ts"] == "99.1" and rec["card_dirty"] and held.sent["posts"] == []


def test_an_older_commands_card_is_not_held(held):
    rec = dict(held(), hub_posts=False)
    rec.pop("held")
    hold.start(rec)
    assert "held" not in rec


def test_recover_attaches_a_held_cards_post(held, monkeypatch):
    held()
    monkeypatch.setattr(cli, "_verify_slack_root_for_card", lambda rec, ts: None)
    cli.main(["recover", RID, "--ts", "99.1"])
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["thread_ts"] == "99.1" and "held" not in rec and held.sent["posts"] == []


def test_a_failed_post_is_tried_again_and_alarmed(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    posted = slackapi.post
    monkeypatch.setattr(slackapi, "post", lambda *a, **kw: 1 / 0)
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["to_post"] and not rec["thread_ts"]
    said = []
    monkeypatch.setattr(held.hub, "say_alarm", lambda alarm, rid, *a: said.append(rid))
    held.hub.alarm_unposted({}, [rec], store.now() + timedelta(minutes=11))
    assert said == [RID]
    monkeypatch.setattr(slackapi, "post", posted)
    held.hub.post_after.clear()
    held.hub.release_held()
    assert store.load(RID)["thread_ts"]


def test_a_held_card_raises_no_alarm_and_the_same_card_finds_it(held, capsys):
    rec = held(about="G-1")
    said = []
    held.hub.say_alarm = lambda *a: said.append(a)
    held.hub.alarm_unposted({}, [rec], store.now() + timedelta(minutes=60))
    assert said == []
    with pytest.raises((SystemExit, store.Refused), match="|".join([RID, "1"])):
        held(about="G-1")
    assert len(list(store.all_records())) == 1


def test_a_held_card_that_is_posted_by_an_older_command_is_let_go(held):
    held()
    store.update(RID, lambda r: r.__setitem__("thread_ts", "5.1"))
    held.hub.release_held()
    rec = store.load(RID)
    assert not {"held", "to_post"} & rec.keys() and rec["thread_ts"] == "5.1"


def to_lee():
    s = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(s, approvers={"lee": {"approver": "ULEE", "approver_name": "Lee", "channel": "CLEE"}})))
    return "--to", "lee"


def test_a_card_for_the_wrong_person_goes_back_and_reaches_only_the_right_one(held):
    lee = to_lee()
    held()
    assert "ask its maker to send it again with `approvals submit --to <name>`" in to(RID, "deputy")[0]["text"]
    call(RID, "--bounce", "--version", "1", "--why", "Only Lee decides this. Send it --to lee.")
    assert "`approvals submit --to <name> <card.json>`" in to(RID)[-1]["text"]
    held(args=lee)   # the same card, minutes later
    call("AP-0002", "--his", "--version", "1", "--why", "New spending.")
    held.hub.release_held()
    assert [p["channel"] for p in held.sent["posts"]] == ["CLEE"]
    assert store.load("AP-0002")["target"] == "lee" and store.load(RID)["status"] == "bounced"


def test_a_named_approvers_card_waits_for_the_deputy_too(held):
    rec = held(args=to_lee())
    assert rec["held"] and rec["deputy_reads"] and to(RID, "deputy")[0]["kind"] == "posted"
    assert core.needs_deputy_for_delivery([rec])
    call(RID, "--his", "--version", "1", "--why", "New to sellers.")
    held.hub.release_held()
    assert store.load(RID)["thread_ts"] and {p["channel"] for p in held.sent["posts"]} == {"CLEE"}


def test_the_deputy_can_approve_a_named_approvers_card(held):
    held(args=to_lee())
    call(RID, "--approve", "--version", "1", "--why", "A routine kind.")
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["status"] == "approved" and "for Lee" in to(RID)[-1]["text"] and held.sent["posts"] == []


@pytest.mark.parametrize("why", ["no setting", "no deputy", "its own card", "a named approver who asked", "a card filed as asked for"])
def test_cards_the_deputy_will_not_read_first_post_at_once(held, monkeypatch, why):
    args = ()
    if why == "no setting":
        config.CONFIG.write_text(json.dumps({k: v for k, v in json.loads(config.CONFIG.read_text()).items() if k != "hold_minutes"}))
    elif why == "no deputy":
        store.set_deputy(None)
    elif why == "its own card":
        be_deputy(live=True, session_id="sid-a")
    elif why == "a card filed as asked for":
        args = (*to_lee(), "--they-asked")
    else:
        args = to_lee()
        start = hold.start
        monkeypatch.setattr(hold, "start", lambda rec: start(rec | {"thread": {"channel": "DLEE", "approver": True}}))
    rec = held(args=args)
    assert rec["thread_ts"] and not {"held", "deputy_reads"} & rec.keys()


def test_a_command_cannot_hold_a_card_or_let_the_deputy_answer_it(held):
    config.CONFIG.write_text(json.dumps({k: v for k, v in json.loads(config.CONFIG.read_text()).items() if k != "hold_minutes"}))
    for posts in (True, False):
        rec = {"target": "lee", "held": {"minutes": 15}, "deputy_reads": True, "hub_posts": posts}
        hold.start(rec)
        assert rec == {"target": "lee"}


def test_the_list_says_who_put_a_card_off(held, capsys):
    rec = held(args=to_lee())
    until = store.now() + timedelta(days=5)
    store.update(RID, lambda r: r.__setitem__("sleep", {"until": store.iso(until)}))
    day = cards.local(until)
    capsys.readouterr()
    cli.main(["list"])
    assert f"put off by Lee until {day:%b} {day.day}  v1" in capsys.readouterr().out
    cli.main(["show", RID])
    assert json.loads(capsys.readouterr().out)["put_off"].startswith("put off by Lee")
    for change in ({"sleep": {"until": store.iso(store.now() - timedelta(hours=1))}}, {"sleep": None}, {"status": "approved"}):
        assert core.put_off(dict(store.load(RID), **change)) is None


@pytest.mark.parametrize("holds", [True, False])
def test_a_named_approver_hears_each_morning_what_was_approved_for_them(held, monkeypatch, holds):
    held(args=to_lee())
    start = store.now().replace(hour=9, minute=0)
    monkeypatch.setattr(store, "now", lambda: start)
    call(RID, "--approve", "--version", "1", "--why", "A tested repair.")
    store.set_deputy(dict(store.deputy(), live=False))   # paused since
    if not holds:
        config.CONFIG.write_text(json.dumps(dict(json.loads(config.CONFIG.read_text()), hold_minutes=None)))
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: "https://slack.test/list")
    posts = held.sent["posts"]
    posts.clear()
    digest.tick(start.replace(hour=8, minute=1) + timedelta(days=1), target="lee")
    assert {p["channel"] for p in posts} == {"CLEE"} and len(posts) == (2 if holds else 1)
    if holds:
        assert posts[1]["text"] == "🤖 1 card was approved for you since yesterday morning"
        assert "A tested repair." in json.dumps(posts[1]["blocks"]) and "deputy|0|" not in json.dumps(posts[1]["blocks"])
    posts.clear()
    digest.tick(start.replace(hour=8, minute=1) + timedelta(days=2), target="lee")
    assert len(posts) == 1   # nothing approved since, so only the list


def refuse(error, **more):
    def post(*a, **kw):
        raise SlackApiError("refused", {"ok": False, "error": error, **more})
    return post


def test_the_morning_summarys_undo_is_not_the_cards_post(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    summary = {"ts": "50.1", "blocks": [{"type": "actions", "block_id": "deputy-undo",
                                         "elements": [cards.button("Undo", f"{RID}|1|pol_undo", "danger")]}]}
    monkeypatch.setattr(slackapi, "history", lambda oldest, **kw: [summary])
    held.hub.release_held()
    assert len(held.sent["posts"]) == 1 and store.load(RID)["thread_ts"] == "100.1"


def test_a_post_whose_receipt_was_lost_is_not_made_twice(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: exec("raise KeyboardInterrupt"))   # the hub stops here
    with pytest.raises(KeyboardInterrupt):
        held.hub.release_held()
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: "u")
    monkeypatch.setattr(slackapi, "history", lambda oldest, **kw: [{"ts": "100.1", "blocks": held.sent["posts"][0]["blocks"]}])
    held.hub.release_held()
    assert len(held.sent["posts"]) == 1 and store.load(RID)["thread_ts"] == "100.1"


@pytest.mark.parametrize("sample", SAMPLES)
@pytest.mark.parametrize("mode", ["open", "final"])
def test_every_kind_of_card_carries_its_own_mark(held, sample, mode):
    rec = held(sample)
    if mode == "final":
        rec.update(status="approved", decision={"verdict": "approved", "by": "Sam", "at": store.iso(), "version": 1})
    blocks = cards.card_blocks(rec, 1, mode)
    marked = cards.mark_post(rec, blocks)
    ids = [b["block_id"] for b in marked if b.get("block_id")]
    assert cards.is_post_of(rec, {"blocks": marked}) and len(ids) == len(set(ids)) and len(marked) == len(blocks)
    assert not cards.is_post_of(rec, {"blocks": blocks}) and not cards.is_post_of({"id": "AP-00012"}, {"blocks": marked})


def test_a_card_slack_refuses_goes_back_to_its_agent_with_the_reason(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    posted = slackapi.post
    monkeypatch.setattr(slackapi, "post", refuse("invalid_blocks", errors=["must be less than 3001 characters [json-pointer:/blocks/2/text]"]))
    held.hub.release_held()
    rec, told = store.load(RID), to(RID)[-1]
    assert rec["status"] == "bounced" and "to_post" not in rec and not hold.ready(rec)
    assert "invalid_blocks; must be less than 3001" in told["text"] and f"approvals revise {RID}" in told["text"]
    held.hub.release_held()
    assert len(to(RID)) == 1
    monkeypatch.setattr(slackapi, "post", posted)
    held(revise=True, changes="Shorter.", answers="correction: it was too long for Slack.")
    call(RID, "--his", "--version", "2", "--why", "Yours.")
    held.hub.release_held()
    assert store.load(RID)["thread_ts"] and len(held.sent["posts"]) == 1


def test_a_refused_card_that_was_already_answered_keeps_its_answer(held, monkeypatch):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    store.update(RID, hold.let_go)
    press(RID, "approve")
    monkeypatch.setattr(slackapi, "post", refuse("msg_blocks_too_long"))
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["status"] == "approved" and not hold.ready(rec) and "answer already on it stands" in to(RID)[-1]["text"]


@pytest.mark.parametrize("post", [refuse("service_unavailable"), refuse("invalid_auth"), refuse("channel_not_found"),
                                  lambda *a, **kw: exec("raise TimeoutError")])
def test_an_outage_is_retried(held, monkeypatch, post):
    held()
    call(RID, "--his", "--version", "1", "--why", "Yours.")
    monkeypatch.setattr(slackapi, "post", post)
    held.hub.release_held()
    rec = store.load(RID)
    assert rec["to_post"] and rec["status"] == "pending" and not to(RID)


def test_a_picture_still_processing_is_retried_and_a_ready_one_is_not(held, monkeypatch):
    held("creative", gallery=[{"label": "The end card", "image": SCREEN}])
    call(RID, "--his", "--version", "1", "--why", "A new ad.")
    monkeypatch.setattr(slackapi, "post", refuse("invalid_blocks"))
    asked, info = [], {}

    class Client:
        def files_info(self, file):
            asked.append(file)
            return {"file": info}
    monkeypatch.setattr(slackapi, "client", Client)
    held.hub.release_held()
    assert store.load(RID)["to_post"] and asked
    info["original_w"] = 800
    held.hub.post_after.clear()
    held.hub.release_held()
    assert store.load(RID)["status"] == "bounced"
