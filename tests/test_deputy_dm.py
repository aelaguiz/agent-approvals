"""A learning card also reaches its leader as a direct message from their deputy's app."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from approvals import cards, config, core, deputy_dm, listener, store
from test_deputy import APPROVER, card, press
from test_kinds import slack  # noqa: F401 (a fixture)

RID = "AP-0001"


@pytest.fixture
def dm(monkeypatch, slack):
    """The deputy app's calls."""
    monkeypatch.setenv("APPROVALS_DEPUTY_SLACK_TOKENS", json.dumps({"": "made-up-deputy-token"}))
    calls = []

    def app(token):
        def method(name, answer=None):
            return lambda **kw: calls.append((name, token, kw)) or answer
        return SimpleNamespace(conversations_open=method("open", {"channel": {"id": "DLEADER"}}),
                               chat_postMessage=method("post", {"ts": "200.1"}), chat_update=method("update"),
                               chat_postEphemeral=method("ephemeral"),
                               auth_test=method("auth", {"bot_id": "BDEPUTY"}),
                               conversations_history=method("history", {"messages": []}))
    monkeypatch.setattr(deputy_dm, "_app", app)
    return SimpleNamespace(calls=calls, hub=listener.Listener(), channel=slack, app=app)


def learning():
    card()
    rec = store.load(RID)
    rec["versions"][0]["card"] = dict(rec["versions"][0]["card"], type="learning", title="Offer help early",
                                      quotes=[{"label": "The words", "text": "Offer help before it is asked for.",
                                               "edit": True}])
    store.save(rec)
    return RID


def buttons(blocks):
    return [e["text"]["text"] for b in blocks if b["type"] == "actions" for e in b["elements"] if e.get("value")]


def sent(dm, name):
    return [kw for method, _, kw in dm.calls if method == name]


def test_the_copy_is_posted_once_with_the_yes_the_no_and_no_change_button(dm):
    rid = learning()
    dm.hub.release_held()
    dm.hub.release_held()
    [post] = sent(dm, "post")
    assert sent(dm, "open") == [{"users": APPROVER}] and post["channel"] == "DLEADER"
    assert buttons(post["blocks"]) == ["Approve", "Drop it"]
    text = json.dumps(post["blocks"])
    assert "Offer help before it is asked for." in text and "Reply here to change it." in text
    assert sent(dm, "update") == []
    copy = store.load(rid)["deputy_dm"]
    assert (copy["target"], copy["channel"], copy["ts"]) == ("", "DLEADER", "200.1")


def test_an_answer_in_the_thread_redraws_the_copy(dm):
    rid = learning()
    dm.hub.release_held()
    press(rid, "approve")   # the card's own button, in the thread
    dm.hub.release_held()
    [update] = sent(dm, "update")
    assert (update["channel"], update["ts"]) == ("DLEADER", "200.1")
    assert buttons(update["blocks"]) == [] and "Reply here" not in json.dumps(update["blocks"])
    assert "Approved" in update["blocks"][0]["text"]["text"]


def test_a_press_redraws_the_copy_at_once(dm):
    """On December 23, 2026 the copy waited for the next sweep, 30 to 80 seconds after each yes, and looked dead."""
    rid = learning()
    dm.hub.release_held()
    dm.hub.later = lambda follow_up: follow_up()
    assert dm.hub.carry({"id": 1, "card": rid, "version": 1, "what": "approve", "via": "slack", "slack_user": APPROVER,
                         "detail": {"channel": "DLEADER"}}) is None
    [update] = sent(dm, "update")
    assert buttons(update["blocks"]) == [] and "Approved" in update["blocks"][0]["text"]["text"]
    dm.hub.release_held()
    assert len(sent(dm, "update")) == 1


def test_a_new_round_redraws_the_copy_with_the_new_words(dm):
    rid = learning()
    dm.hub.release_held()

    def revise(r):
        v = r["versions"][0]
        words = [{"label": "The words", "text": "Bring the work already done.", "edit": True}]
        r["versions"].append(dict(v, n=2, card=dict(v["card"], quotes=words)))
    store.update(rid, revise)
    dm.hub.release_held()
    [update] = sent(dm, "update")
    assert "Bring the work already done." in json.dumps(update["blocks"])
    [actions] = [b for b in update["blocks"] if b["type"] == "actions"]
    assert actions["elements"][0]["value"] == f"{rid}|2|approve"


@pytest.mark.parametrize("tokens", ["", json.dumps({"someone-else": "made-up"})])
def test_there_is_no_copy_without_a_token_for_the_leader(dm, monkeypatch, tokens):
    monkeypatch.setenv("APPROVALS_DEPUTY_SLACK_TOKENS", tokens)
    rid = learning()
    dm.hub.release_held()
    assert dm.calls == [] and "deputy_dm" not in store.load(rid)


def test_other_cards_get_no_copy(dm):
    card()
    dm.hub.release_held()
    assert dm.calls == []


def test_a_failed_copy_leaves_the_card_answerable_and_is_tried_later(dm, monkeypatch):
    def down(token):
        raise RuntimeError("Slack is down")
    monkeypatch.setattr(deputy_dm, "_app", down)
    rid = learning()
    dm.hub.release_held()
    assert dm.hub.dm_after[rid] and press(rid, "approve") == "ok"


class DraftQueue:
    url = "https://record.example"

    def __init__(self):
        self.draft = {
            "id": "LN-123", "version": 4, "title": "Offer help early", "says": "Ask how you can help.",
            "state": "proposed", "target": None, "slack_user": APPROVER, "card": None,
            "channel": None, "ts": None, "attempted_at": None, "sent_version": None,
        }

    def who(self):
        return {"approvers": {}, **config.file_settings()}

    def learning_dms(self, learning=None):
        if learning:
            return [self.draft.copy()] if learning == self.draft["id"] else []
        d = self.draft
        outstanding = d["sent_version"] != d["version"] and (d["state"] == "proposed" or d["attempted_at"])
        return [d.copy()] if not d["card"] and outstanding else []

    def learning_dm_receipt(self, draft, channel, ts, *, card=None, missing=False):
        assert draft["id"] == self.draft["id"]
        if ts or missing:
            self.draft.update(channel=channel, ts=ts, sent_version=draft["version"])
        else:
            assert card == self.draft["card"]
            if attempted_at := self.draft["attempted_at"]:
                return {"ok": True, "claimed": False, "attempted_at": attempted_at}
            self.draft.update(channel=channel, attempted_at=store.iso())
        return {"ok": True, "claimed": ts is None}


@pytest.fixture
def queue(monkeypatch):
    cfg = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(cfg, public_record_url="https://pods.example")))
    monkeypatch.setattr(deputy_dm, "_settled_without_copy", set())
    return DraftQueue()


def test_draft_uses_the_leaders_deputy_and_edits_in_place(dm, queue, monkeypatch):
    queue.draft.update(target="named", slack_user="UNAMED")
    monkeypatch.setenv("APPROVALS_DEPUTY_SLACK_TOKENS", json.dumps({"named": "named-token", "": "default-token"}))
    monkeypatch.setattr(store, "record", lambda: queue)
    dm.hub.keep_draft_dms()
    dm.hub.keep_draft_dms()
    [post] = sent(dm, "post")
    assert sent(dm, "open") == [{"users": "UNAMED"}]
    assert {token for _, token, _ in dm.calls} == {"named-token"}
    assert buttons(post["blocks"]) == ["Use it", "Drop it"]
    actions = next(b["elements"] for b in post["blocks"] if b["type"] == "actions")
    assert [(b["value"], b["action_id"]) for b in actions] == [
        ("LN-123|4|use", "LN-123|4|use"), ("LN-123|4|drop", "LN-123|4|drop"),
    ]
    assert "https://pods.example/#/learnings/LN-123" in json.dumps(post["blocks"])
    assert not post["unfurl_links"] and not post["unfurl_media"]
    assert sent(dm, "history") == []

    queue.draft.update(version=5, says="Offer practical help.")
    dm.hub.keep_draft_dms()
    queue.draft.update(version=6, state="in use")
    dm.hub.keep_draft_dms()
    edit, settled = sent(dm, "update")
    assert all((u["channel"], u["ts"]) == ("DLEADER", "200.1") for u in (edit, settled))
    assert "Offer practical help." in edit["text"] and "LN-123|5|use" in json.dumps(edit["blocks"])
    assert buttons(settled["blocks"]) == [] and "Learning in use" in settled["text"]
    assert sent(dm, "post") == [post]


@pytest.mark.parametrize("posted_draft", [False, True])
def test_the_approval_card_takes_over_the_draft_message(dm, queue, monkeypatch, posted_draft):
    rec = store.load(learning())
    rec["versions"][-1]["card"]["about"] = "LN-123"
    if posted_draft:
        deputy_dm.keep_draft(queue, queue.draft)
    queue.draft["card"] = rec["id"]
    monkeypatch.setattr(store, "record", lambda: queue)
    monkeypatch.setattr(store, "update", lambda rid, f: f(rec))
    deputy_dm.keep(rec)
    deputy_dm.keep(rec)

    [post] = sent(dm, "post")
    copy = rec["deputy_dm"]
    assert (copy["channel"], copy["ts"]) == (queue.draft["channel"], queue.draft["ts"]) == ("DLEADER", "200.1")
    if posted_draft:
        [message] = sent(dm, "update")
        assert message["ts"] == "200.1"
    else:
        message = post
        assert sent(dm, "update") == []
    assert buttons(message["blocks"]) == ["Approve", "Drop it"]


def test_a_lost_slack_response_is_recovered_even_after_the_draft_is_dropped(dm, queue, monkeypatch):
    monkeypatch.setattr(store, "record", lambda: queue)
    slack_messages = []

    def app(token):
        web = dm.app(token)
        post = web.chat_postMessage

        def lose_response(**kw):
            slack_messages.append(dict(post(**kw), bot_id="BDEPUTY", blocks=kw["blocks"]))
            raise TimeoutError("lost response after Slack stored the message")

        def history(**kw):
            assert kw["channel"] == "DLEADER" and float(kw["oldest"]) > 0
            return {"messages": [dict(slack_messages[0], ts="300.1", bot_id="BOTHER"), *slack_messages]}

        web.chat_postMessage = lose_response
        web.conversations_history = history
        return web

    monkeypatch.setattr(deputy_dm, "_app", app)
    dm.hub.keep_draft_dms()
    assert queue.draft["ts"] is None and dm.hub.dm_after["LN-123"]
    draft = queue.draft
    draft.update(state="dropped", version=5, attempted_at=store.iso(store.now() - timedelta(minutes=1)))
    dm.hub.dm_after.clear()
    dm.hub.keep_draft_dms()
    [update] = sent(dm, "update")
    assert buttons(update["blocks"]) == [] and "Learning dropped" in update["text"]
    assert (update["ts"], draft["ts"], draft["sent_version"]) == ("200.1", "200.1", 5)
    assert len(sent(dm, "post")) == 1


def test_old_record_and_old_hub_card_keep_their_existing_copy(dm, queue, monkeypatch):
    rec = store.load(learning())
    rec["versions"][-1]["card"]["about"] = "LN-123"
    record = store.Record(queue.url, "dummy")
    monkeypatch.setattr(record, "call", lambda method, path, **kw:
                        (200, queue.who()) if path.endswith("/who") else (404, {"error": "no route"}))
    monkeypatch.setattr(store, "record", lambda: record)
    monkeypatch.setattr(store, "update", lambda rid, f: f(rec))
    dm.hub.keep_draft_dms()
    deputy_dm.keep(rec)
    queue.draft["card"] = rec["id"]
    monkeypatch.setattr(store, "record", lambda: queue)
    dm.hub.keep_draft_dms()
    deputy_dm.keep(rec)
    assert len(sent(dm, "post")) == 1 and sent(dm, "update") == []


def test_a_card_that_settles_before_taking_over_also_clears_the_buttons(dm, queue, monkeypatch):
    rid = learning()
    assert press(rid, "approve") == "ok"
    rec = store.load(rid)
    rec["versions"][-1]["card"]["about"] = queue.draft["id"]
    deputy_dm.keep_draft(queue, queue.draft)
    queue.draft.update(card=rid, target="")  # empty and null both denote the workspace approver
    monkeypatch.setattr(store, "record", lambda: queue)
    monkeypatch.setattr(store, "update", lambda rid, f: f(rec))
    deputy_dm.keep(rec)
    [update] = sent(dm, "update")
    assert buttons(update["blocks"]) == [] and "Approved" in update["blocks"][0]["text"]["text"]
    assert update["ts"] == queue.draft["ts"] and len(sent(dm, "post")) == 1


def test_a_long_learning_fits_in_slack_and_keeps_its_full_text_link(dm, queue):
    queue.draft.update(title="A" * 180, says="Keep the full words. " * 450)
    deputy_dm.keep_draft(queue, queue.draft)
    [post] = sent(dm, "post")
    assert len(post["text"]) <= 4000 and len(post["blocks"]) <= 50
    blocks = post["blocks"]
    assert all(len(b["text"]["text"]) <= (150 if b["type"] == "header" else 3000) for b in blocks if "text" in b)
    assert "".join(b["text"]["text"] for b in blocks if b["type"] == "section" and
                   b["text"]["type"] == "plain_text") == queue.draft["title"] + "\n\n" + queue.draft["says"]
    assert "https://pods.example/#/learnings/LN-123" in json.dumps(blocks)
