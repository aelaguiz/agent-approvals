"""Only a known unsent decision follows a lead change during a prompt."""
import json
from subprocess import CompletedProcess

import pytest

from approvals import config, core, listener, router, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec


@pytest.mark.parametrize("response_code, transferred", [
    ("agent_not_found", True),
    ("timeout", False),
])
def test_prompt_result_controls_delivery_after_handoff(monkeypatch, response_code, transferred):
    settings = config.settings() | {"hub": "previous"}
    monkeypatch.setattr(config, "settings", lambda *args, **kwargs: settings)
    monkeypatch.setattr(config, "hub", lambda: "previous")
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(slackapi, "react", lambda *args, **kwargs: None)
    original = {"machine": "previous", "session_id": "original"}
    rec = make_rec(dict(SAMPLES["reply"], about="ST-980"), reach=original)
    assert core.decide(rec, 1, "approved", "UAPPROVER", words="Use this scope") == "ok"
    item = core.next_item(rec)
    ref = item["ref"]
    decision = rec["events"][item["decision_event"]].copy()
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, apply: apply(rec))

    previous = dict(machine="previous", member="M-982", lead_revision=1, seat="old-lead", pane="w1:p1",
                    terminal="original-term", provider_session="original", work="ST-980",
                    version=1, signer="Sam", verdict="approved")
    current = previous | dict(machine="current", member="M-986", lead_revision=2, seat="new-lead",
                              pane="w1:p2", terminal="current-term", provider_session="current-provider")
    route = {f"{rec['id']}:{ref}": previous}
    monkeypatch.setattr(store, "decision_routes", lambda _: route)

    targets = {target["pane"]: target for target in (previous, current)}
    native_prompts = []
    def run(argv, **_):
        _, _, _, namespace, action, pane, *args = argv
        assert namespace == "agent"
        expected = targets[pane]
        agent = dict(name=expected["seat"], pane_id=pane, terminal_id=expected["terminal"], agent="codex",
                     agent_session={"value": expected["provider_session"]})
        if action == "get":
            return CompletedProcess(argv, 0, stdout=json.dumps({"result": {"agent": agent}}), stderr="")
        assert action == "prompt"
        if expected == previous:
            route[f"{rec['id']}:{ref}"] = current
            response = {"id": "cli:agent:prompt", "error": {"code": response_code, "message": "Herdr response"}}
            return CompletedProcess(argv, 1, stderr=json.dumps(response), stdout="")
        native_prompts.append(args[0])
        return CompletedProcess(argv, 0, stdout=json.dumps({"result": {"type": "agent_prompted", "agent": agent}}),
                                stderr="")

    herdr = router.Herdr
    monkeypatch.setattr(router, "Herdr", lambda session: herdr(session, run=run))
    monkeypatch.setattr(router, "herdr_sessions", lambda: ["fixture"])
    monkeypatch.setattr(router, "job_decision_seen", lambda *_: False)
    old_worker = object.__new__(listener.Listener)
    old_worker.me = "previous"
    if transferred:
        old_worker.deliver_one(rec["id"], ref)
        assert "job_decision_target" not in item and "sent_at" not in item
    else:
        with pytest.raises(router.HerdrError) as raised:
            old_worker.deliver_one(rec["id"], ref)
        assert raised.value.code == "timeout"
        assert item["job_decision_target"] == previous and item["sent_at"]

    due = core.to_deliver([rec], "current", decision_routes=route)
    new_worker = object.__new__(listener.Listener)
    new_worker.me = "current"
    if transferred:
        assert due == ([[rec["id"], ref]], [])
        new_worker.deliver_one(rec["id"], ref)
        assert item["job_decision_target"] == current and item["delivered_at"]
        assert native_prompts == [f"[Approvals] AP-0001 v1: Sam approved this version. You lead ST-980. "
                                  f"Read the signed decision and its scope on the original card. (ref {ref})"]
    else:
        assert due == ([], [])
        assert not native_prompts and not item.get("delivered_at")
    assert rec["reach"] == original and rec["events"][item["decision_event"]] == decision
