"""A learning card also reaches its leader as a direct message from their deputy's app."""
import json
from types import SimpleNamespace

import pytest

from approvals import cards, core, deputy_dm, listener, store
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
                               chat_postEphemeral=method("ephemeral"))
    monkeypatch.setattr(deputy_dm, "_app", app)
    return SimpleNamespace(calls=calls, hub=listener.Listener(), channel=slack)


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
