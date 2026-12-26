"""Each person a card can be addressed to has their own deputy, which reads that person's cards and no one else's."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from approvals import cards, config, core, digest, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec
from test_deputy import ASKER, DEPUTY, as_session, call, to
from test_kinds import slack  # noqa: F401 (a fixture)

LEARNING = {"type": "learning", "title": "Bring the work already done", "why": "Lee said this about last week's outreach.",
            "part_of": None, "about": "LN-12", "approves": "agents working by these words.",
            "does_not_approve": "any message.", "facts": [["From", "Lee's reply"]],
            "quotes": [{"label": "The learning", "edit": True, "text": "Bring the work already done."}]}


@pytest.fixture(autouse=True)
def two_deputies():
    s = json.loads(config.CONFIG.read_text())
    s["approvers"] = {"lee": {"channel": "CLEE", "approver": "ULEE", "approver_name": "Lee"}}
    config.CONFIG.write_text(json.dumps(s))
    store.set_deputy({"reach": DEPUTY, "live": True, "test": False})
    store.set_deputy({"reach": dict(DEPUTY, agent="Lee's deputy", session_id="sid-lee"), "live": True, "test": False}, "lee")


def add(rid, target, sample=SAMPLES["money"], **kw):
    store.save(make_rec(sample, id=rid, target=target, thread_ts=f"{rid[-1]}.1", reach=dict(ASKER), **kw))
    store.update(rid, core.ensure_submitted)


def test_each_deputy_is_told_only_of_its_own_leaders_cards():
    add("AP-0001", None)
    add("AP-0002", "lee")
    assert len(to("AP-0001", "deputy")) == len(to("AP-0002", "deputy")) == 1
    store.set_deputy(None, "lee")
    add("AP-0003", "lee")
    assert not to("AP-0003", "deputy") and store.deputy()
    assert store.local_inbox_count("sid-lee") == 0 and store.local_inbox_count("sid-dep") == 1


def test_each_deputys_notice_is_delivered_where_that_deputy_is():
    store.set_deputy({"reach": dict(DEPUTY, agent="Lee's deputy", machine="leebox"), "live": True, "test": False}, "lee")
    config.CONFIG.write_text(json.dumps(dict(json.loads(config.CONFIG.read_text()), hub="testbox")))
    add("AP-0001", None)
    add("AP-0002", "lee")
    records = store.all_records()
    deputies = {target: store.deputy(target) for target in core.deputy_targets(records)}
    for machine, rid in (("testbox", "AP-0001"), ("leebox", "AP-0002")):
        due = core.to_deliver(records, machine, deputies=deputies)[0]
        assert [card for card, ref in due if ref == to(card, "deputy")[0]["ref"]] == [rid]


def test_a_named_leaders_deputy_approves_with_nothing_but_its_why(monkeypatch, slack):
    monkeypatch.setattr(slackapi, "note", lambda ts, text, **kw: "9.1")
    monkeypatch.setattr(slackapi, "update", lambda *a, **kw: None)
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: "u")
    add("AP-0001", "lee")
    as_session(monkeypatch, "sid-dep")   # the default approver's deputy is not Lee's
    with pytest.raises(SystemExit):
        call("AP-0001", "--approve", "--why", "Routine.")
    as_session(monkeypatch, "sid-lee", agent="Lee's deputy")
    call("AP-0001", "--approve", "--why", "Lee has said yes to these.")
    rec = store.load("AP-0001")
    assert rec["status"] == "approved" and rec["decision"]["by"] == "Lee's deputy"
    assert "approved for Lee" in to("AP-0001")[-1]["text"]


def test_a_deputy_is_not_told_of_a_card_it_sent():
    add("AP-0001", "lee")
    store.update("AP-0001", lambda r: r.update(outbox=[], events=[], reach={"session_id": "sid-lee"}))
    store.update("AP-0001", core.ensure_submitted)
    assert not to("AP-0001", "deputy")


def test_a_learning_is_its_leaders_to_approve(monkeypatch, slack, capsys):
    assert cards.validate(dict(LEARNING, stands={"whole": "nothing larger", "his_latest": "Checked.", "state": "new-to-him"})) == []
    add("AP-0001", "lee", LEARNING)
    as_session(monkeypatch, "sid-lee", agent="Lee's deputy")
    with pytest.raises(SystemExit):
        call("AP-0001", "--approve", "--why", "Sounds right.")
    assert "A learning is its leader's to approve. Leave it with them." in capsys.readouterr().err
    assert store.load("AP-0001")["status"] == "pending" and not store.load("AP-0001").get("calls")


def test_a_learning_never_names_a_closing_time(monkeypatch, slack):
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: "u")
    add("AP-0001", "lee", LEARNING)
    rec = store.load("AP-0001")
    assert "It waits for an answer" in json.dumps(cards.card_blocks(rec, 1, "open"))
    assert "expires" not in json.dumps(digest._line(rec, store.now().date()))


def quiet_in_record(monkeypatch, quiet):
    """The record saying whether Lee has their deputy quiet."""
    s = config.file_settings()
    held = {**{k: s[k] for k in config.LISTS}, "deputies": {"lee": {"quiet": quiet}}}
    monkeypatch.setattr(store, "record", lambda: SimpleNamespace(who=lambda: dict(held)))
    config.forget_lists()


@pytest.mark.parametrize("quiet", [True, False])
def test_a_quiet_deputys_words_are_not_drawn_and_where_the_card_went_still_is(monkeypatch, quiet):
    def rec(call, **send):
        return {"id": "AP-0001", "target": "lee", "versions": [{"card": {}}],
                "calls": [{"version": 1, "call": call, "why": "New spend.", "by": "Morgan"}],
                "also": [{"version": 1, "name": "Riley", **send}] if send else []}

    quiet_in_record(monkeypatch, quiet)
    said = "🤖 Morgan left this for you: New spend."
    assert cards.call_line(rec("his"), 1) == (None if quiet else cards.ctx(said))
    also = "Also goes to Riley"
    assert cards.call_line(rec("his", send_after=None), 1) == cards.ctx(also if quiet else f"{said} · {also}")
    assert (cards.call_line(rec("approve"), 1) is None) == quiet
    assert "sent this back to its maker" in cards.call_line(rec("bounce"), 1)["elements"][0]["text"]


def test_a_quiet_deputy_posts_no_morning_summary(monkeypatch):
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: "u")
    add("AP-0001", "lee")
    at = store.iso()
    store.update("AP-0001", lambda r: r.update(calls=[{"version": 1, "call": "approve", "why": "Routine.",
                                                       "by": "Lee's deputy", "at": at, "live": True}]))
    since = datetime.fromisoformat(at) - timedelta(hours=1)
    d, records = store.deputy("lee"), store.all_records()
    assert digest.summary(d, since, records, named=True)
    assert digest.summary(dict(d, quiet=True), since, records, named=True) is None
