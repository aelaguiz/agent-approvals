"""A card left for the default approver can also be answered by one teammate."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from approvals import cards, cli, config, core, digest, listener, slackapi, store
from approvals.slackapi import post as slack_post
from kinds import KINDS
from samples import SAMPLES
from test_deputy import ASKER, as_session, be_deputy, call, to
from test_kinds import press_payload, rec_for, run, submit_payload, txt, values


RID = "AP-0001"
USER, DM = "UTEAM1", "DTEAM1"
WHY = "Riley runs the search ads."
CREDIT = "The card also went to Riley, and Riley's answer counts as Sam's, for this card."
NOW = datetime(2026, 1, 12, 12, tzinfo=timezone.utc)


@pytest.fixture
def team(tmp_home, monkeypatch):
    cfg = config.settings()
    cfg["team"] = {"riley": {"user": USER, "name": "Riley"}, "morgan": {"user": "UTEAM2", "name": "Morgan"}}
    cfg["approvers"] = {"lead": {"approver": "ULEAD", "approver_name": "Team lead", "channel": "CLEAD"}}
    config.CONFIG.write_text(json.dumps(cfg))
    monkeypatch.setattr(store, "now", lambda: NOW)
    as_session(monkeypatch, "sid-dep")
    be_deputy(live=True)
    return cfg


@pytest.fixture
def slack(monkeypatch):
    wire = SimpleNamespace(opens=[], posts=[], texts={}, updates=[], notes=[], notices=[], threads={}, reads=[], views=[], deletes=[])
    def post(blocks, text, **kw):
        ts = f"{store.now().timestamp() + len(wire.posts) / 10:.6f}"
        wire.posts.append((ts, blocks, kw))
        wire.texts[ts] = text
        return ts

    monkeypatch.setattr(slackapi, "open_dm", lambda user: wire.opens.append(user) or DM)
    monkeypatch.setattr(slackapi, "post", post)
    monkeypatch.setattr(slackapi, "update", lambda ts, blocks, text, **kw: wire.updates.append((ts, blocks, kw)))
    monkeypatch.setattr(slackapi, "note", lambda ts, text, **kw: wire.notes.append((ts, text)) or f"8.{len(wire.notes)}")
    monkeypatch.setattr(slackapi, "ephemeral", lambda user, text, ts=None, **kw: wire.notices.append(text))
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: f"https://slack.test/{ts}")
    monkeypatch.setattr(slackapi, "replies", lambda ts, **kw: wire.reads.append((ts, kw)) or wire.threads.get(ts, []))
    monkeypatch.setattr(slackapi, "views_open", lambda trigger, view: wire.views.append(view))
    monkeypatch.setattr(slackapi, "views_update", lambda vid, view, h=None: wire.views.append(view))
    monkeypatch.setattr(slackapi, "delete", lambda ts, **kw: wire.deletes.append((ts, kw)))
    monkeypatch.setattr(listener.Listener, "refresh_list", lambda self: None)
    return wire


def card(rid=RID, kind=None, **kw):
    rec = rec_for(KINDS[kind] if kind else SAMPLES["budget"], id=rid, thread_ts=f"{rid[-1]}.1",
                  reach=dict(ASKER), link=f"https://slack.test/{rid}", **kw)
    rec["versions"][0]["posted_at"] = rec["created"]
    rec["deadline"] = store.iso(store.now() + timedelta(days=2))
    store.save(rec)
    return rec


def leave(rid=RID, name="riley"):
    call(rid, "--his", "--also", name, "--why", WHY)


def click(what, user=USER, channel=DM, rid=RID, n=1):
    payload = press_payload(f"{rid}|{n}|{what}", user=user)
    payload["channel"] = {"id": channel}
    run(listener.Listener().handle_click(payload))


def latest(rid=RID):
    rec = store.load(rid)
    return rec, rec["also"][-1]


def reply(ts, words, user=USER):
    return {"ts": f"{float(ts) + 1:.6f}", "user": user, "text": words}


def revise(tmp_path, rid=RID):
    path = tmp_path / "card.json"
    path.write_text(json.dumps(dict(SAMPLES["budget"], changes="Lower the cap.", answers='"Lower the cap."')))
    cli.main(["revise", rid, str(path)])


def test_call_records_the_person_and_the_why_and_leaves_sending_to_the_sweep(team, slack, capsys):
    card()
    leave()
    rec, send = latest()
    assert rec["calls"][0]["also"] == rec["events"][0]["also"] == "riley"
    assert send == {"version": 1, "name": "Riley", "user": USER, "why": WHY, "at": store.iso(NOW), "send_after": None}
    assert "left for Sam and goes to Riley as a direct message" in capsys.readouterr().out
    assert not slack.opens and not slack.posts
    assert WHY in txt(cards.call_line(rec, 1)) and "Also goes to Riley" in txt(cards.call_line(rec, 1))


def test_a_card_already_left_for_the_approver_can_go_to_one_more_person_once(team, slack, capsys):
    card()
    call(RID, "--his", "--why", "New spend.")
    leave()
    listener.Listener().sweep()
    listener.Listener().sweep()
    rec, send = latest()
    assert rec["status"] == "pending" and [c.get("also") for c in rec["calls"]] == [None, "riley"]
    assert len(rec["also"]) == 1 and slack.opens == [USER] and len(slack.posts) == 1 and send["sent_at"]
    # Once it has been sent, or that send has closed, it does not go to a second person.
    for closed in {}, {"closed_at": store.iso(NOW)}:
        store.update(RID, lambda r: r["also"][0].update(closed))
        with pytest.raises(SystemExit):
            leave(name="morgan")
        assert len(store.load(RID)["also"]) == 1
    assert "v1 already has your call" in capsys.readouterr().err


@pytest.mark.parametrize("flag,name,target", [("--approve", "riley", None), ("--his", "unknown", None),
                                            ("--his", "riley", "lead")])
def test_unavailable_also_is_refused_with_the_configured_names(team, slack, capsys, flag, name, target):
    before = card(target=target)
    if target:
        store.set_deputy(store.deputy(), target)
    with pytest.raises(SystemExit):
        call(RID, flag, "--also", name, "--why", WHY)
    assert "Configured names: morgan, riley" in capsys.readouterr().err
    assert store.load(RID) == before and not slack.posts and not slack.updates


def test_the_deputy_instructions_list_names_only_for_the_default_approvers_team(team, capsys):
    rec = card()
    assert "`--also <name>` beside `--his`" in core.make_your_call(rec)
    assert "morgan, riley" in core.make_your_call(rec)
    assert "It stays Sam's card, and either can answer, so leave --also off when the decision is only Sam's." in core.make_your_call(rec)
    assert "--also" not in core.make_your_call(dict(rec, target="lead"))
    cli.main(["deputy", "--agent", "Test deputy"])
    assert "morgan, riley" in capsys.readouterr().out
    config.CONFIG.write_text(json.dumps(dict(team, team={})))
    assert "--also" not in core.make_your_call(rec)


def test_a_deputy_the_record_appointed_is_told_to_answer_beside_the_card(team):
    rec = card()
    store.set_deputy(dict(store.deputy(), actor="area-approver", member="M-3"))
    told = core.make_your_call(rec)
    assert f"`pd deputy answer {RID}`" in told and "approvals call" not in told


def test_the_deputy_instructions_explain_urgent_delivery(team):
    assert ("A card sent this way waits for that person's working hours; add --urgent to send it at once when it can't."
            in core.also_instruction())


@pytest.mark.parametrize("quiet,at,due", [
    (["21:00", "05:00"], "2026-01-12T20:59:00+00:00", None),
    (["21:00", "05:00"], "2026-01-12T21:00:00+00:00", "2026-01-13T05:00:00+00:00"),
    (["21:00", "05:00"], "2026-01-13T04:59:00+00:00", "2026-01-13T05:00:00+00:00"),
    (["21:00", "05:00"], "2026-01-13T05:00:00+00:00", None),
    (["09:00", "14:00"], "2026-01-12T12:00:00+00:00", "2026-01-12T14:00:00+00:00"),
])
def test_call_records_the_end_of_the_quiet_window(team, slack, monkeypatch, quiet, at, due):
    team["team"]["riley"]["quiet"] = quiet
    config.CONFIG.write_text(json.dumps(team))
    monkeypatch.setattr(store, "now", lambda: store.parse(at))
    card()
    leave()
    assert latest()[1]["send_after"] == due


@pytest.mark.parametrize("at,due", [
    ("13T14:00", None),
    ("13T19:00", "14T05:00"),
    ("14T03:00", "14T05:00"),
    ("16T19:00", "19T05:00"),
    ("17T11:00", "19T05:00"),
    ("18T20:00", "19T05:00"),
    ("19T03:00", "19T05:00"),
])
def test_a_quiet_window_holds_messages_until_weekday_working_hours(at, due):
    now = store.parse(f"2026-01-{at}:00+00:00")
    assert core.send_after(now, ["18:00", "05:00"]) == (f"2026-01-{due}:00+00:00" if due else None)


def test_a_teammate_whose_days_hold_saturday_gets_messages_then_in_their_own_zone():
    saturday = store.parse("2026-01-17T15:00:00+00:00")   # 10 am in New York, 9 am in Chicago
    assert core.send_after(saturday, ["18:00", "10:00"], [1, 2, 3, 4, 5, 6], "America/New_York") is None
    assert core.send_after(saturday, ["18:00", "10:00"], [1, 2, 3, 4, 5, 6], "America/Chicago") == "2026-01-17T10:00:00-06:00"
    assert core.send_after(saturday, ["18:00", "10:00"], [1, 2, 3, 4, 5], "America/New_York") == "2026-01-19T10:00:00-05:00"


def test_a_teammate_without_a_quiet_window_gets_messages_on_saturday():
    assert core.send_after(store.parse("2026-01-17T11:00:00+00:00"), None) is None


def test_the_sweep_waits_for_local_quiet_hours_and_sends_once(team, slack, monkeypatch, capsys):
    team["timezone"] = "America/Chicago"
    team["team"]["riley"]["quiet"] = ["21:00", "05:00"]
    config.CONFIG.write_text(json.dumps(team))
    now = store.parse("2026-01-13T04:00:00+00:00")  # 10 pm in the workspace
    monkeypatch.setattr(store, "now", lambda: now)
    card()
    leave()
    assert "goes to Riley at Tue 5:00 am, when Riley's working hours start" in capsys.readouterr().out
    assert "Also goes to Riley at Tue 5:00 am" in txt(cards.call_line(store.load(RID), 1))
    L = listener.Listener()
    L.sweep()
    assert not slack.opens
    now += timedelta(hours=7)
    L.sweep()
    L.sweep()
    rec, send = latest()
    assert slack.opens == [USER] and len(slack.posts) == 1
    assert (send["channel"], send["ts"], send["sent_at"]) == (DM, slack.posts[0][0], store.iso(now))
    assert "Also sent to Riley, 5:00 am" in txt(cards.call_line(rec, 1))
    lines = "\n".join(cli._happened(rec))
    assert "also to Riley" in lines and "sent v1 to Riley in a direct message, held until Jan 13 5:00 am" in lines


def test_a_send_held_over_the_weekend_shows_monday_and_waits_in_the_workspace_zone(team, slack, monkeypatch, capsys):
    team["timezone"] = "America/Chicago"
    team["team"]["riley"]["quiet"] = ["18:00", "05:00"]
    config.CONFIG.write_text(json.dumps(team))
    now = store.parse("2026-01-19T02:00:00+00:00")  # Sunday at 8 pm in the workspace
    monkeypatch.setattr(store, "now", lambda: now)
    card()
    leave()
    rec, send = latest()
    assert send["send_after"] == "2026-01-19T05:00:00-06:00"
    assert "goes to Riley at Mon 5:00 am, when Riley's working hours start" in capsys.readouterr().out
    assert "Also goes to Riley at Mon 5:00 am" in txt(cards.call_line(rec, 1))
    L = listener.Listener()
    L.sweep()
    assert not slack.opens
    now = store.parse(send["send_after"])
    L.sweep()
    assert slack.opens == [USER] and latest()[1]["sent_at"] == store.iso(now)


@pytest.mark.parametrize("at,held", [
    ("13T19:00", True),
    ("17T11:00", True),
    ("13T14:00", False),
])
def test_urgent_sends_go_at_once_and_explain_a_bypassed_hold(team, slack, monkeypatch, capsys, at, held):
    team["team"]["riley"]["quiet"] = ["18:00", "05:00"]
    config.CONFIG.write_text(json.dumps(team))
    now = store.parse(f"2026-01-{at}:00+00:00")
    monkeypatch.setattr(store, "now", lambda: now)
    card()
    call(RID, "--his", "--also", "riley", "--urgent", "--why", WHY)
    rec, send = latest()
    assert rec["calls"][0]["urgent"] is rec["events"][0]["urgent"] is send["urgent"] is True
    assert "send_after" not in send and not slack.opens
    assert ", as urgent" in capsys.readouterr().out
    listener.Listener().sweep()
    rec, send = latest()
    assert slack.opens == [USER] and len(slack.posts) == 1 and send["sent_at"] == store.iso(now)
    blocks = slack.posts[0][1]
    intro = "You can answer this card for Sam too."
    notice = "Sent outside your working hours because it can't wait for morning."
    assert blocks[0] == cards.ctx(intro + ("\n" + notice if held else ""))
    assert txt(blocks).count(notice) == int(held)
    assert f" · Also sent to Riley, {cards.clock(now)}, as urgent" in txt(cards.call_line(rec, 1))
    cli.main(["history"])
    assert 'left it for him, also to Riley, urgent. Why: "' + WHY + '"' in capsys.readouterr().out


@pytest.mark.parametrize("args", [("--his",), ("--approve",), ("--approve", "--also", "riley")])
def test_urgent_requires_a_send_to_a_teammate(team, slack, capsys, args):
    before = card()
    with pytest.raises(SystemExit):
        call(RID, *args, "--urgent", "--why", WHY)
    assert "--urgent requires --his and --also <name>" in capsys.readouterr().err
    assert store.load(RID) == before and not slack.posts and not slack.updates


@pytest.mark.parametrize("outcome", ["approved", "withdrawn", "row answered", "during open"])
def test_the_sweep_skips_a_send_for_a_card_that_no_longer_waits(team, slack, monkeypatch, outcome):
    card(kind="set" if outcome == "row answered" else None)
    leave()
    if outcome == "withdrawn":
        cli.main(["withdraw", RID, "No longer needed"])
    elif outcome == "approved":
        click("approve", user="UAPPROVER", channel="CTEST")
    elif outcome == "row answered":
        click("p1:approve", user="UAPPROVER", channel="CTEST")
    else:
        def open_dm(user):
            click("approve", user="UAPPROVER", channel="CTEST")
            return DM
        monkeypatch.setattr(slackapi, "open_dm", open_dm)
    listener.Listener().sweep()
    assert latest()[1]["skipped"] and not slack.posts
    if outcome == "row answered":
        assert "Also goes to Riley" not in txt(slack.updates[-1][1])


def test_a_failed_send_is_tried_in_the_next_sweep(team, slack, monkeypatch, caplog):
    card()
    leave()
    post = slackapi.post
    def broken(*a, **kw):
        raise ValueError("Slack failed")
    monkeypatch.setattr(slackapi, "post", broken)
    L = listener.Listener()
    L.sweep()
    assert not latest()[1].get("sent_at") and "direct message for AP-0001 failed" in caplog.text
    monkeypatch.setattr(slackapi, "post", post)
    L.sweep()
    assert len(slack.posts) == 1 and latest()[1]["sent_at"]


def test_a_call_that_sent_to_someone_stands_when_auto_approval_is_turned_on(team, slack, capsys):
    be_deputy()
    card()
    leave()
    listener.Listener().sweep()
    be_deputy(live=True)
    with pytest.raises(SystemExit):
        leave(name="morgan")
    assert "Sam handed this card to Riley; call it without --also." in capsys.readouterr().err
    assert slack.opens == [USER] and len(latest()[0]["also"]) == 1


def test_the_open_dm_reuses_the_card_without_the_source_quote_or_deputy_line(team, slack):
    rec = card(kind="message")
    rec["thread"] = {"link": "https://slack.test/origin", "quote": "Approver's original words"}
    store.save(rec)
    leave()
    listener.Listener().sweep()
    rec, send = latest()
    blocks = slack.posts[0][1]
    assert "You can answer this card for Sam too." in txt(blocks[0])
    assert txt(blocks[-1]).count("Sam has this card too. Whoever answers first has answered.") == 1
    assert f"<{rec['link']}|Open it in #approvals>" in txt(blocks[-1])
    assert "*Why you:* " + WHY in txt(blocks)
    assert "Original request" in txt(blocks) and "Approver's original words" not in txt(blocks)
    assert "left this for you" not in txt(blocks)
    assert "Your yes covers" in txt(blocks) and "image" in [b["type"] for b in blocks]
    assert set(values(blocks)) == set(values(cards.card_blocks(rec, 1))) | {f"{RID}|1|notmine"}
    assert blocks == cards.also_blocks(rec, send)


def test_a_long_dm_keeps_its_buttons_and_facts_under_slacks_block_limit(team, slack):
    rec = card()
    c = rec["versions"][0]["card"]
    rec["versions"][0]["card"] = dict(c, facts=[[f"Fact {i}", "Value"] for i in range(41)])
    store.save(rec)
    leave()
    listener.Listener().sweep()
    blocks = slack.posts[0][1]
    assert len(blocks) <= cards.BLOCKS_MAX
    assert "Fact 40" in txt(blocks) and f"{RID}|1|approve" in values(blocks) and f"{RID}|1|notmine" in values(blocks)


def test_a_card_at_slacks_limit_keeps_its_content_in_both_places(team, slack):
    rec = card()
    c = rec["versions"][0]["card"]
    c["facts"] = [["Total", "$250"]]
    room = cards.BLOCKS_MAX - len(cards.card_blocks(rec, 1))
    c["sections"] = [{"title": f"Section {i}", "lines": ["Detail"]} for i in range(room)]
    assert cards.validate(c) == []
    store.save(rec)
    leave()
    listener.Listener().sweep()
    rec, send = latest()
    for blocks in (cards.card_blocks(rec, 1), cards.also_blocks(rec, send)):
        assert len(blocks) <= cards.BLOCKS_MAX
        assert all(f"*Section {i}*" in txt(blocks) for i in range(room))
        assert f"{RID}|1|approve" in values(blocks)
    assert f"{RID}|1|notmine" in txt(cards.also_blocks(rec, send))


@pytest.mark.parametrize("team_answers_any", [False, True])
def test_cli_submitted_50_block_card_stays_within_limit_after_deputy_leave_and_handoff(
    team, slack, tmp_path, monkeypatch, team_answers_any
):
    cfg = config.settings()
    cfg["team_answers_any"] = team_answers_any
    config.CONFIG.write_text(json.dumps(cfg))
    monkeypatch.setattr(cli, "_has_local_prep", lambda seat, keys: True)
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p{ts}")
    c = dict(SAMPLES["money"], about="F-72", facts=[["Total", "$250"]], sections=[])
    room = cards.BLOCKS_MAX - len(cards.card_blocks(cards._stub(c), 1, "open"))
    c["sections"] = [{"title": f"Section {i}", "lines": ["Detail"]} for i in range(room)]
    assert cards.validate(c) == []
    path = tmp_path / "full.json"
    path.write_text(json.dumps(c))
    as_session(monkeypatch, "sid-ask", agent="Research pod · Writer")
    cli.main(["submit", str(path)])
    rec = store.load(RID)
    assert len(cards.card_blocks(rec, 1, "open")) == cards.BLOCKS_MAX

    # 1. Deputy leaves without --also, then approver clicks Hand to Riley and Listener sweeps the DM.
    as_session(monkeypatch, "sid-dep")
    call(RID, "--his", "--why", "Needs founder call.")
    click("hand:riley", user=team["approver"], channel=team["channel"])
    listener.Listener().sweep()

    # Every emitted Slack post (initial card + teammate DM) and update (#approvals + DM) must stay <= 50 blocks.
    orig_updates = [b for ts, b, _kw in slack.updates if ts == rec["thread_ts"]]
    assert len(orig_updates) >= 3
    for _ts, blocks, _kw in slack.updates:
        assert len(blocks) <= cards.BLOCKS_MAX
    for _ts, blocks, _kw in slack.posts:
        assert len(blocks) <= cards.BLOCKS_MAX

    # Verify the first deputy-leave #approvals update preserved all sections, deputy note and footer.
    first_update = orig_updates[0]
    assert all(f"*Section {i}*" in txt(first_update) for i in range(room))
    assert "Needs founder call." in txt(first_update) and f"{RID} · v1" in txt(first_update)
    assert f"{RID}|1|approve" in values(first_update)

    # Verify the final handed #approvals update after sweep preserves handoff timing, footer, controls, and content.
    final_update = orig_updates[-1]
    assert "You handed this to Riley" in txt(final_update) and "comes back to you" in txt(final_update)
    assert f"{RID} · v1" in txt(final_update) and f"{RID}|1|mine" in txt(final_update)
    if team_answers_any:
        assert all(f"*Section {i}*" in txt(final_update) for i in range(room))
        assert "Needs founder call." in txt(final_update)
        assert f"{RID}|1|approve" in values(final_update)
    else:
        assert f"{RID}|1|mine" in values(final_update) and f"{RID}|1|see" in values(final_update)

    # Verify the emitted teammate DM preserved all sections and usable controls.
    dm_blocks = slack.posts[-1][1]
    assert all(f"*Section {i}*" in txt(dm_blocks) for i in range(room))
    assert f"{RID}|1|approve" in values(dm_blocks)

    # 2. Handed-back primary card must also stay <= 50 with all sections, deputy note, handback note, and controls.
    rec = store.load(RID)
    rec["also"][-1]["handed_back_at"] = store.iso(NOW + timedelta(minutes=10))
    rec["also"][-1]["return_note"] = "Needs founder decision."
    cb_handed_back = cards.card_blocks(rec, 1, "open")
    assert len(cb_handed_back) <= cards.BLOCKS_MAX
    assert all(f"*Section {i}*" in txt(cb_handed_back) for i in range(room))
    assert "Needs founder call." in txt(cb_handed_back) and "handed it back" in txt(cb_handed_back)
    assert f"{RID} · v1" in txt(cb_handed_back)
    assert f"{RID}|1|approve" in values(cb_handed_back)


@pytest.mark.parametrize("state,line", [
    ("approved", "Approved by Sam"), ("declined", "Declined by Sam"), ("done", "Done"),
    ("withdrawn", "Withdrawn"), ("removed", "Removed from your list by Sam"),
    ("revising", "Riley replied"), ("expired", "No answer by"), ("handed back", "You handed it back to Sam"),
    ("replaced", "A newer version replaced this one."),
])
def test_the_dm_closes_with_what_happened_and_a_link(team, slack, tmp_path, state, line):
    card()
    leave()
    listener.Listener().sweep()
    if state in ("approved", "declined", "removed"):
        click({"approved": "approve", "declined": "decline", "removed": "remove"}[state], user="UAPPROVER", channel="CTEST")
    elif state == "done":
        click("approve", user="UAPPROVER", channel="CTEST")
        cli.main(["done", RID, "Done and checked"])
    elif state == "withdrawn":
        cli.main(["withdraw", RID, "No longer needed"])
    elif state == "replaced":
        revise(tmp_path)
    elif state == "handed back":
        click("notmine")
    elif state == "expired":
        store.update(RID, core.expire)
    else:
        store.update(RID, lambda r: core.take_replies(r, [("2.0", "Change the total")], by=USER))
    rec, send = latest()
    blocks = cards.also_blocks(rec, send)
    assert len(blocks) == 3 and not values(blocks)
    assert rec["versions"][0]["card"]["title"] in txt(blocks[0])
    assert line in txt(blocks[1]) and rec["link"] in txt(blocks[2])
    if state != "replaced":
        assert " am" in txt(blocks[1]) or " pm" in txt(blocks[1])


def test_refresh_updates_both_messages_and_a_dm_failure_does_not_block_the_card(team, slack, monkeypatch, caplog):
    card()
    leave()
    listener.Listener().sweep()
    rec, send = latest()
    assert any(ts == send["ts"] and kw.get("channel_id") == DM for ts, _, kw in slack.updates)
    slack.updates.clear()
    update = slackapi.update
    def fail_dm(ts, blocks, text, channel_id=None):
        if channel_id == DM:
            raise ValueError("no access")
        update(ts, blocks, text)
    monkeypatch.setattr(slackapi, "update", fail_dm)
    click("approve", channel="CTEST")
    assert "Riley approved" in txt(slack.updates[0][1]) and "direct message refresh" in caplog.text
    assert not store.load(RID)["card_dirty"]


def test_purge_tests_deletes_the_test_cards_sent_dm(team, slack):
    card(test=True)
    leave()
    listener.Listener().sweep()
    sent = latest()[1]
    cli.main(["purge-tests", "--only", RID])
    assert (sent["ts"], {"channel_id": DM}) in slack.deletes
    assert not store.all_records()


@pytest.mark.parametrize("channel", ["CTEST", DM])
def test_team_yes_is_named_to_every_reader(team, slack, channel):
    rec = card()
    store.set_reviewer({"types": [rec["type"]], "reach": {"session_id": "sid-reviewer"}, "test": False})
    leave()
    listener.Listener().sweep()
    click("approve", channel=channel)
    rec = store.load(RID)
    assert rec["decision"]["by"] == rec["events"][-1]["by"] == USER and rec["status"] == "approved"
    [answer] = to(RID)
    assert "Riley approved it" in answer["text"] and answer["text"].count(CREDIT) == 1
    assert "Riley approved it" in to(RID, "deputy")[-1]["text"]
    assert "Riley approved it" in to(RID, "reviewer")[-1]["text"]
    assert "Riley approved" in txt(cards.card_blocks(rec, 1, "final")[0])
    assert "Approved by Riley" in txt(cards.card_blocks(rec, 1, "final"))
    assert "Approved by Riley" in txt(cards.small_blocks(rec))
    assert "Riley approved it" in txt(digest._line(rec, NOW.date()))
    assert "v1 · Riley approved it" in "\n".join(cli._happened(rec))
    assert not core.plain_yes(rec, 1)
    assert "you approved 0 of those without a word" in txt(digest.summary(store.deputy(), NOW, [rec]))


def test_only_the_sent_person_can_answer_and_only_the_approver_can_remove_or_switch(team, slack):
    card()
    leave()
    click("approve", channel="CTEST")
    assert slack.notices[-1] == "Only Sam can decide approvals."
    listener.Listener().sweep()
    for what, user, channel in (("approve", "UTEAM2", DM), ("remove", USER, "CTEST"), ("takeback", USER, "CTEST")):
        click(what, user=user, channel=channel)
        assert slack.notices[-1] == "Only Sam can decide approvals."
    run(listener.Listener().handle_click(press_payload("deputy|0|pause", user=USER)))
    assert slack.notices[-1] == "Only Sam can decide approvals." and store.deputy()["live"]
    assert store.load(RID)["status"] == "pending"
    assert not listener.is_ask({"user": USER, "ts": "2.0", "text": "What's waiting?"})


def test_the_approvers_first_answer_stands(team, slack):
    card()
    leave()
    listener.Listener().sweep()
    click("approve", user="UAPPROVER", channel="CTEST")
    click("decline")
    rec = store.load(RID)
    assert slack.notices[-1] == "This one is already decided."
    assert rec["decision"]["by"] == "UAPPROVER" and core.plain_yes(rec, 1) and len(to(RID)) == 1


def test_a_new_version_ends_standing_until_the_deputy_names_the_person_again(team, slack, tmp_path):
    card()
    leave()
    L = listener.Listener()
    L.sweep()
    dm1 = latest()[1]["ts"]
    revise(tmp_path)
    click("approve")
    assert "version was replaced" in slack.notices[-1]
    click("approve", channel="CTEST", n=2)
    assert slack.notices[-1] == "Only Sam can decide approvals."
    leave()
    L.sweep()
    rec, send = latest()
    assert len(rec["also"]) == 2 and send["version"] == 2 and send["ts"] != dm1
    assert any(ts == dm1 and "A newer version replaced this one." in txt(blocks) for ts, blocks, _ in slack.updates)
    slack.threads[rec["thread_ts"]] = [{"ts": f"{float(dm1) + 0.05:.6f}", "user": USER, "text": "Yes to version one."}]
    L.poll_once()
    assert not to(RID)
    click("approve", n=2)
    assert store.load(RID)["decision"]["version"] == 2


@pytest.mark.parametrize("via_dm", [False, True])
def test_channel_and_dm_replies_reach_the_asker_once_with_the_name(team, slack, via_dm):
    card(thread={"link": "https://slack.test/origin", "small_ts": "8.0", "channel": "CSOURCE", "root_ts": "7.0"})
    leave()
    L = listener.Listener()
    L.sweep()
    rec, send = latest()
    thread = send["ts"] if via_dm else rec["thread_ts"]
    m = reply(send["ts"], "Do it.\nKeep the same cap.")
    slack.threads[thread] = [m]
    L.poll_once()
    L.next_poll.clear()
    L.poll_once()
    [answer] = to(RID)
    assert 'Riley replied in Slack' in answer["text"] and answer["text"].count(CREDIT) == 1
    assert '"Do it. / Keep the same cap."' in answer["text"]
    rec, send = latest()
    assert (send if via_dm else rec)["last_seen"] == m["ts"]
    assert rec["events"][-1]["by"] == USER
    assert "Riley replied" in "\n".join(cli._happened(rec))
    if via_dm:
        assert slack.notes == [(rec["thread_ts"], "💬 Riley replied in a direct message:\n" + cards.quoted(m["text"]))]
        assert rec["events"][-1]["copy_ts"] == "8.1"   # its copy in the thread, so the dashboard draws it once
        assert (thread, {"oldest": m["ts"], "channel_id": DM}) in slack.reads
        assert answer["react_ts"] == rec["thread_ts"]
        assert not rec["thread"].get("copied_ts")
    else:
        assert not slack.notes
        assert "Riley" in txt(slack.posts[-1][1]) and rec["thread"]["copied_ts"]
    cli.main(["record", RID, "--approved", "--words", m["text"], "--where", "Slack thread"])
    assert store.load(RID)["decision"]["by"] == USER


def test_the_agents_thread_posts_reach_the_teammates_dm_with_the_same_sender(team, slack, monkeypatch, tmp_path):
    card()
    leave()
    L = listener.Listener()
    L.sweep()
    rec, send = latest()
    slack.threads[send["ts"]] = [reply(send["ts"], "Does the cap include tax?")]
    L.poll_once()

    sender = {"name": "Test agent", "icon_url": "https://example.test/icon.png"}
    (tmp_path / ".approvals.json").write_text(json.dumps({"post_as": sender}))
    calls = []

    class Client:
        def chat_postMessage(self, **kw):
            calls.append(kw)
            return {"ts": str(100 + len(calls))}

    monkeypatch.setattr(slackapi, "post", slack_post)
    monkeypatch.setattr(slackapi, "client", Client)
    for cmd, words in (("answer", "Yes, the cap includes tax."), ("ack", "I checked the total."),
                       ("ask", "Does that total include shipping?")):
        cli.main([cmd, RID, words])
        channel, dm = calls
        assert (channel["channel"], channel["thread_ts"]) == (team["channel"], rec["thread_ts"])
        assert (dm["channel"], dm["thread_ts"]) == (DM, send["ts"])
        assert bool(channel.get("reply_broadcast")) == (cmd == "ask") and "reply_broadcast" not in dm
        assert channel["blocks"] == dm["blocks"] and channel["text"] == dm["text"] and words in dm["text"]
        assert channel["username"] == dm["username"] == sender["name"]
        assert channel["icon_url"] == dm["icon_url"] == sender["icon_url"]
        calls.clear()


def test_a_deputys_send_joins_the_conversation_after_the_teammate_replies(team, slack):
    rec = card()
    leave()
    L = listener.Listener()
    L.sweep()
    _, send = latest()
    first = reply(send["ts"], "Does it include tax?", user=team["approver"])
    slack.threads[rec["thread_ts"]] = [first]
    L.poll_thread(rec)
    cli.main(["answer", RID, "Yes, it includes tax."])
    assert [kw for _, _, kw in slack.posts if kw.get("thread_ts")] == [{"thread_ts": rec["thread_ts"]}]

    slack.threads[send["ts"]] = [reply(send["ts"], "What about shipping?")]
    L.poll_thread(*latest())
    cli.main(["answer", RID, "Shipping is included too."])
    second = reply(first["ts"], "Thanks.\nPlease check it again.", user=team["approver"])
    third = reply(second["ts"], "The cap stays the same.", user=team["approver"])
    slack.threads[rec["thread_ts"]] += [second, third, reply(third["ts"], "I'll check it.")]
    L.poll_thread(store.load(RID))
    L.poll_thread(store.load(RID))
    assert [slack.texts[ts] for ts, _, kw in slack.posts if kw.get("thread_ts") == send["ts"]] == [
        f"{rec['agent']}: Shipping is included too.",
        f"💬 {team['approver_name']} replied on the card:\n" + cards.quoted(second["text"]),
        f"💬 {team['approver_name']} replied on the card:\n" + cards.quoted(third["text"]),
    ]


@pytest.mark.parametrize("end", ["not mine", "closed send", "new version", "final"])
def test_the_old_direct_message_stops_getting_the_conversation(team, slack, tmp_path, end, capsys):
    rec = card()
    leave()
    L = listener.Listener()
    L.sweep()
    _, old = latest()
    slack.threads[old["ts"]] = [reply(old["ts"], "Does it include tax?")]
    L.poll_once()
    cli.main(["answer", RID, "Yes, it includes tax."])
    before = len(slack.posts)

    approver, channel = team["approver"], team["channel"]
    if end == "not mine":
        click("notmine")
    elif end == "closed send":
        click("hand:morgan", user=approver, channel=channel)
        L.sweep()
    elif end == "new version":
        revise(tmp_path)
    else:
        click("approve", user=approver, channel=channel)
    slack.threads[rec["thread_ts"]] = [reply(old["ts"], "What is the total?", user=approver)]
    L.poll_thread(store.load(RID))
    for cmd in ("answer", "ack"):
        cli.main([cmd, RID, "Shipping is included too."])
    ask = ["ask", RID, "Is shipping included too?"]
    if end == "final":
        with pytest.raises(SystemExit):
            cli.main(ask)
        assert "already approved" in capsys.readouterr().err
    else:
        cli.main(ask)
    assert all(kw.get("thread_ts") != old["ts"] for _, _, kw in slack.posts[before:])


def test_a_failed_dm_reply_keeps_the_channel_answer_and_reopens_the_card(team, slack, monkeypatch, caplog):
    rec = card()
    leave()
    L = listener.Listener()
    L.sweep()
    _, send = latest()
    slack.threads[send["ts"]] = [reply(send["ts"], "Does it include tax?")]
    L.poll_once()
    assert store.load(RID)["status"] == "revising"
    post = slackapi.post

    def fail_dm(blocks, text, **kw):
        if kw.get("channel_id") == DM:
            raise ValueError("Slack failed")
        return post(blocks, text, **kw)

    monkeypatch.setattr(slackapi, "post", fail_dm)
    cli.main(["answer", RID, "Yes, it includes tax."])
    ts, _, kw = slack.posts[-1]
    assert kw["thread_ts"] == rec["thread_ts"] and "Yes, it includes tax." in slack.texts[ts]
    rec, after = latest()
    assert rec["status"] == "pending" and after["ts"] == send["ts"]
    assert rec["events"][-1]["kind"] == "answered" and rec["events"][-1]["ts"] == ts
    assert caplog.text.count(f"direct message reply for {RID} failed") == 1


def test_open_direct_messages_are_read_every_15_seconds_ahead_of_the_rotation(team, slack, monkeypatch):
    card()
    leave()
    L = listener.Listener()
    L.sweep()
    rec, send = latest()
    for n in range(2, 201):
        store.save(dict(rec, id=f"AP-{n:04d}", thread_ts=f"{n}.1", also=[]))
    now = 100.0
    monkeypatch.setattr(listener.time, "monotonic", lambda: now)
    dm_read = (send["ts"], {"oldest": send["ts"], "channel_id": DM})
    L.poll_once()
    assert slack.reads[0] == dm_read and len(slack.reads) == 3

    slack.reads.clear()
    now += 14
    L.poll_once()
    assert dm_read not in slack.reads and len(slack.reads) == 3

    slack.reads.clear()
    now += 1
    L.poll_once()
    assert slack.reads[0] == dm_read and len(slack.reads) == 3
    assert slack.reads[1][0] != rec["thread_ts"]


def test_socket_flags_a_teammates_channel_reply_and_ignores_a_strangers(team, slack):
    L = listener.Listener()
    client = SimpleNamespace(send_socket_mode_response=lambda r: None)
    for thread, who in (("1.1", USER), ("2.1", "USTRANGER")):
        event = {"type": "message", "channel": team["channel"], "thread_ts": thread, "user": who}
        L.on_socket(client, SimpleNamespace(type="events_api", envelope_id="e", payload={"event": event}))
    assert L.poke == {(team["channel"], "1.1")}


def test_not_mine_leaves_the_card_waiting_and_ends_the_teammates_access(team, slack):
    before = card()
    leave()
    L = listener.Listener()
    L.sweep()
    click("notmine", user="UTEAM2")
    assert slack.notices[-1] == "Only Sam can decide approvals." and not latest()[1].get("handed_back_at")
    click("notmine")
    rec, send = latest()
    assert send["handed_back_at"] and rec["events"][-1]["kind"] == "also_handed_back"
    assert rec["status"] == "pending" and rec["deadline"] == before["deadline"]
    assert not to(RID) and "Riley handed it back as not Riley's to answer" in to(RID, "deputy")[-1]["text"]
    assert "It stays with Sam; there is nothing to call." in to(RID, "deputy")[-1]["text"]
    assert "Riley handed it back, 12:00 pm" in txt(cards.call_line(rec, 1))
    assert "Riley handed v1 back to Sam" in "\n".join(cli._happened(rec))
    click("approve", channel="CTEST")
    assert slack.notices[-1] == "Only Sam can decide approvals."
    slack.threads[rec["thread_ts"]] = slack.threads[send["ts"]] = [reply(send["ts"], "Yes")]
    L.poll_once()
    assert not to(RID) and not slack.notes and store.load(RID)["status"] == "pending"
    click("approve", user="UAPPROVER", channel="CTEST")
    assert store.load(RID)["status"] == "approved"


@pytest.mark.parametrize("kind,what,phrase", [
    ("choice", "pick:0", "Riley picked"),
    ("set", "p1:approve", "Riley approved this part"),
    ("set", "all", "Riley approved"),
])
def test_picks_and_row_buttons_carry_the_team_answer(team, slack, kind, what, phrase):
    card(kind=kind)
    leave()
    listener.Listener().sweep()
    click(what)
    [answer] = to(RID)
    assert phrase in answer["text"] and answer["text"].count(CREDIT) == 1
    rec = store.load(RID)
    assert rec["events"][-1]["by"] == USER
    assert not core.plain_yes(rec, 1)


@pytest.mark.parametrize("kind,what,phrase", [
    ("as_you", "edit", "Riley approved it with Riley's edited words"),
    ("message", "change", "Riley replied"),
    ("set", "p1:change", "Riley asked for a change to this part"),
    ("batch", "items", "Riley approved 1 of"),
])
def test_team_popups_and_recount_preserve_who_answered(team, slack, kind, what, phrase):
    card(kind=kind)
    leave()
    L = listener.Listener()
    L.sweep()
    click(what)
    assert slack.views[-1]["private_metadata"] == f"{RID}|1|{what}"
    fields = ({"items0": {"items": {"selected_options": [{"value": "1"}]}}} if what == "items"
              else {"words": {"words": {"value": "New words"}}})
    payload = submit_payload(f"{RID}|1|{what}", fields, user=USER)
    if what == "items":
        run(L.handle_click(dict(payload, actions=[{"action_id": "items"}])))
        assert "1" in slack.views[-1]["submit"]["text"]
    response, follow = L.handle_submission(payload)
    assert response is None
    run(follow)
    [answer] = to(RID)
    assert phrase in answer["text"] and answer["text"].count(CREDIT) == 1
    assert store.load(RID)["events"][-1]["by"] == USER
    if what != "items":
        assert "Riley " in slack.notes[-1][1] and "> New words" in slack.notes[-1][1]
    if what == "edit":
        assert "Riley's words" in txt(cards.card_blocks(store.load(RID), 1, "final"))


def test_the_morning_summary_reports_the_outcome_of_each_sent_card(team, slack):
    outcomes = ("✅ approved it", "❌ declined it", "💬 replied", "↩️ handed it back", "you answered first",
                "⏳ still open", "withdrawn by its agent")
    for i, _ in enumerate(outcomes, 1):
        rid = f"AP-{i:04d}"
        card(rid)
        leave(rid)
    listener.Listener().sweep()
    click("approve", rid=RID)
    click("decline", rid="AP-0002")
    store.update("AP-0003", lambda r: core.take_replies(r, [("7.0", "Do it")], by=USER))
    click("notmine", rid="AP-0004")
    click("approve", user="UAPPROVER", channel="CTEST", rid="AP-0005")
    cli.main(["withdraw", "AP-0007", "No longer needed"])
    card("AP-0008")
    leave("AP-0008")
    d = store.deputy()
    records = store.all_records()
    blocks, _ = digest.summary(d, NOW, records)
    text = "\n".join(b["text"]["text"] for b in blocks if b["type"] == "section")
    assert "👥 *7 cards also went to your team since yesterday morning*" in text
    for i, outcome in enumerate(outcomes, 1):
        line = next(line for line in text.splitlines() if f"|AP-{i:04d}>" in line)
        assert f"Riley · {outcome}" in line
    assert "AP-0008" not in text
    assert "your team" not in txt(digest.summary(d, NOW, [store.load("AP-0008")]))
    assert "your team" not in txt(digest.summary(dict(d, live=False), NOW, records))


def test_a_long_morning_summary_leaves_room_for_the_team(team, slack):
    rec = card()
    leave()
    listener.Listener().sweep()
    r, _ = latest()
    yes = {"call": "approve", "live": True, "at": store.iso(NOW), "why": "A" * 290, "version": 1}
    many = [dict(rec, id=f"AP-{i + 2:04d}", calls=[yes]) for i in range(1000)]
    blocks, _ = digest.summary(store.deputy(), NOW, [r, *many])
    assert len(digest.switched(blocks, False, NOW)) <= cards.BLOCKS_MAX
    assert all(len(b["text"]["text"]) <= 3000 for b in blocks if b["type"] == "section")
    assert "👥 *1 card also went to your team" in txt(blocks) and "…and " in txt(blocks)


def test_a_legacy_card_uses_only_the_approver_and_keeps_its_old_record(team, slack):
    card()
    click("approve", channel="CTEST")
    click("approve", user="UAPPROVER", channel="CTEST")
    rec = store.load(RID)
    assert "also" not in rec and "by" not in rec["events"][-1]
    assert core.plain_yes(rec, 1) and "Sam approved it" in to(RID)[0]["text"]
    assert CREDIT not in to(RID)[0]["text"] and not slack.opens


@pytest.fixture
def team_answers_any(team):
    team["team_answers_any"] = True
    config.CONFIG.write_text(json.dumps(team))
    return team


def test_a_teammate_can_approve_without_a_send_and_is_named_to_every_reader(team_answers_any, slack, capsys):
    rec = card()
    store.set_reviewer({"types": [rec["type"]], "reach": {"session_id": "sid-reviewer"}, "test": False})
    call(RID, "--his", "--why", WHY)
    click("approve", channel="CTEST")
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["events"][-1]["by"] == USER and not slack.opens
    [answer] = to(RID)
    assert "Riley approved it" in answer["text"]
    assert answer["text"].rsplit(" (ref ", 1)[0].endswith(
        "Riley is on Sam's team, and Riley's answer counts as Sam's, for this card.")
    assert "Riley approved it" in to(RID, "deputy")[-1]["text"]
    assert "Riley approved it" in to(RID, "reviewer")[-1]["text"]
    assert "Approved by Riley" in txt(cards.card_blocks(rec, 1, "final"))
    assert "Riley approved it" in txt(digest._line(rec, NOW.date()))
    assert not core.plain_yes(rec, 1)
    assert "you approved 0 of those without a word" in txt(digest.summary(store.deputy(), NOW, [rec]))
    capsys.readouterr()
    cli.main(["history", "--calls"])
    assert "v1 · Riley approved it" in capsys.readouterr().out


@pytest.mark.parametrize("sent", [False, True])
def test_an_unsent_teammates_channel_reply_counts_and_keeps_its_name(team_answers_any, slack, sent):
    rec = card(thread={"link": "https://slack.test/origin", "small_ts": "8.0", "channel": "CSOURCE", "root_ts": "7.0"})
    L = listener.Listener()
    if sent:
        leave()
        L.sweep()
    msg = reply(rec["thread_ts"], "Do it.", user="UTEAM2")
    slack.threads[rec["thread_ts"]] = [msg]
    L.poll_thread(rec)
    [answer] = to(RID)
    assert 'Morgan replied in Slack' in answer["text"] and "Morgan is on Sam's team" in answer["text"]
    assert "Morgan" in txt(slack.posts[-1][1])
    assert core.call(store.load(RID), "approve", WHY, "Deputy", True) == "it is back with its agent after Morgan's reply"
    cli.main(["record", RID, "--approved", "--words", msg["text"], "--where", "Slack thread"])
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["by"] == "UTEAM2"


def test_teammate_dashboard_comment_recorded_keeps_teammate_attribution(team_answers_any, slack):
    rec = card()
    L = listener.Listener()
    msg = reply(rec["thread_ts"], "These look good to me!", user="UTEAM2")
    slack.threads[rec["thread_ts"]] = [msg]
    L.poll_thread(rec)
    cli.main(["record", RID, "--approved", "--words", msg["text"], "--where", "pod dashboard"])
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["by"] == "UTEAM2"


def test_an_unsent_teammate_can_submit_edited_words(team_answers_any, slack):
    card(kind="as_you")
    click("edit", channel="CTEST")
    assert slack.views[-1]["private_metadata"] == f"{RID}|1|edit"
    payload = submit_payload(f"{RID}|1|edit", {"words": {"words": {"value": "New words"}}}, user=USER)
    response, follow = listener.Listener().handle_submission(payload)
    assert response is None
    run(follow)
    [answer] = to(RID)
    assert "Riley approved it with Riley's edited words" in answer["text"]
    assert "Riley approved it with these words" in slack.notes[-1][1]


def test_team_answering_leaves_the_approvers_controls_and_not_mine_reserved(team_answers_any, slack):
    card()
    click("hand:riley", user="UAPPROVER", channel="CTEST")
    L = listener.Listener()
    L.sweep()
    for what in ("remove", "mine", "hand:morgan", "notmine"):
        click(what, user="UTEAM2", channel="CTEST")
        assert slack.notices[-1] == "Only Sam can decide approvals."
    assert cards.handed(store.load(RID))
    click("notmine")
    assert latest()[1]["handed_back_at"]

    rid = "AP-0002"
    card(rid)
    call(rid, "--approve", "--why", WHY)
    click("takeback", channel="CTEST", rid=rid)
    assert slack.notices[-1] == "Only Sam can decide approvals." and cards.auto_approved(store.load(rid))
    run(L.handle_click(press_payload("deputy|0|pause", user=USER)))
    assert slack.notices[-1] == "Only Sam can decide approvals." and store.deputy()["live"]

    post = {"user": USER, "ts": "2.0", "text": "What's waiting?"}
    assert not listener.is_ask(post)
    assert not listener.is_ask(post, "lead")
    assert not listener.is_ask(dict(post, user="UAPPROVER"), "lead")
    assert listener.is_ask(dict(post, user="ULEAD"), "lead")


def test_team_answering_does_not_grant_access_to_a_stranger(team_answers_any, slack):
    rec = card()
    click("approve", user="USTRANGER", channel="CTEST")
    assert slack.notices[-1] == "Only Sam can decide approvals."
    slack.threads[rec["thread_ts"]] = [reply(rec["thread_ts"], "Do it.", user="USTRANGER")]
    listener.Listener().poll_thread(rec)
    assert store.load(RID)["status"] == "pending" and not to(RID)


@pytest.mark.parametrize("user,name", [("UAPPROVER", "Sam"), (USER, "Riley")])
def test_the_default_approver_and_team_can_answer_a_named_approvers_card(team_answers_any, slack, user, name):
    card(target="lead")
    click("approve", user=user, channel="CLEAD")
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["by"] == user
    assert f"{name} approved it" in to(RID)[0]["text"]
    assert f"Approved by {name}" in txt(cards.card_blocks(rec, 1, "final"))


@pytest.mark.parametrize("handed", [False, True])
def test_team_answering_keeps_the_send_name_and_credit(team_answers_any, slack, handed):
    card()
    if handed:
        click("hand:riley", user="UAPPROVER", channel="CTEST")
    else:
        leave()
    listener.Listener().sweep()
    team_answers_any["team"]["riley"]["name"] = "Alex"
    config.CONFIG.write_text(json.dumps(team_answers_any))
    click("approve")
    answer = to(RID)[-1]["text"]
    credit = CREDIT.replace("The card also went to Riley", "Sam handed this card to Riley") if handed else CREDIT
    assert "Riley approved it" in answer and credit in answer


@pytest.mark.parametrize("handed", [False, True])
def test_the_morning_summary_names_the_teammate_who_answered_someone_elses_send(team_answers_any, slack, handed):
    rec = card()
    if handed:
        c = rec["versions"][0]["card"]
        c["facts"] = [["Total", "$250"]]
        room = cards.BLOCKS_MAX - len(cards.card_blocks(rec, 1))
        c["sections"] = [{"title": f"Section {i}", "lines": ["Detail"]} for i in range(room)]
        assert cards.validate(c) == []
        store.save(rec)
        click("hand:riley", user="UAPPROVER", channel="CTEST")
    else:
        leave()
    listener.Listener().sweep()
    rec = store.load(RID)
    blocks = cards.card_blocks(rec, 1, core.mode_for(rec))
    assert f"{RID}|1|approve" in values(blocks) and len(blocks) <= cards.BLOCKS_MAX
    if handed:
        assert any(b.get("accessory", {}).get("value") == f"{RID}|1|mine" for b in blocks)
        assert all(f"*Section {i}*" in txt(blocks) for i in range(room))
    click("approve", user="UTEAM2", channel="CTEST")
    assert "Morgan is on Sam's team" in to(RID)[-1]["text"]
    recipient = "Riley · handed by you" if handed else "Riley"
    assert f"{recipient} · Morgan answered first" in txt(digest.summary(store.deputy(), NOW, [store.load(RID)]))


def test_the_dry_run_summary_names_a_teammate_and_does_not_count_an_approvers_yes(team_answers_any, slack):
    deputy = dict(store.deputy(), live=False)
    store.set_deputy(deputy)
    card()
    call(RID, "--approve", "--why", WHY)
    click("approve", channel="CTEST")
    summary = txt(digest.summary(deputy, NOW, [store.load(RID)]))
    assert "Riley approved it" in summary and "you approved 0 without a word, 1 had other answers" in summary
