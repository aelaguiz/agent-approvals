"""Regression tests for CJ-1480 #3: orphaned thread_ts=None cards on hub submit retry and revise."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, hub, slackapi, store


def test_hub_resumes_unposted_submit_key_and_refuses_posted(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.setenv("APPROVALS_HUB_TOKEN", "test-tok")
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    config.SERVING = False
    srv = hub.serve(port=0)
    srv.token = "test-tok"
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    headers = {"Authorization": "Bearer test-tok", "Content-Type": "application/json"}

    try:
        rec = {
            "type": "budget", "title": "Orphan test", "agent": "exec-eng",
            "created": store.iso(), "deadline": store.iso(), "status": "pending",
            "test": True, "versions": [{"n": 1, "card": {"type": "budget", "title": "Orphan test"}, "posted_at": store.iso()}],
            "thread_ts": None, "events": [], "outbox": [], "submit_key": "deadbeef12345678",
        }
        req1 = urllib.request.Request(f"{base}/records", json.dumps({"record": rec}).encode(), headers, method="POST")
        with urllib.request.urlopen(req1) as r1:
            created = json.loads(r1.read())["record"]
        assert created["thread_ts"] is None

        # Retry with same submit_key while thread_ts is still None -> refused (422) naming the original ID
        # so an in-flight, crashed, or failed-receipt submit can never double-post to Slack.
        req2 = urllib.request.Request(f"{base}/records", json.dumps({"record": rec}).encode(), headers, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_unlinked:
            urllib.request.urlopen(req2)
        assert exc_unlinked.value.code == 422
        body_unlinked = json.loads(exc_unlinked.value.read())
        assert created["id"] in body_unlinked["refused"]
        assert f"approvals recover {created['id']}" in body_unlinked["refused"]

        # Once thread_ts is recorded, retry with same submit_key is also refused (422).
        created["thread_ts"] = "1700000001.000100"
        req_put = urllib.request.Request(
            f"{base}/records/{created['id']}", json.dumps({"record": created}).encode(), headers, method="PUT"
        )
        with urllib.request.urlopen(req_put) as rp:
            assert rp.status == 200

        req3 = urllib.request.Request(f"{base}/records", json.dumps({"record": rec}).encode(), headers, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req3)
        assert exc.value.code == 422
    finally:
        srv.shutdown()
        srv.server_close()


def test_revise_heals_orphaned_card_without_thread_ts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    rec = {
        "type": "content", "title": "Orphan v1", "agent": "exec-eng",
        "created": store.iso(), "deadline": store.iso(), "status": "pending",
        "test": True,
        "versions": [{"n": 1, "card": {"type": "content", "title": "Orphan v1", "why": "Test", "approves": "Ship"}, "posted_at": store.iso()}],
        "thread_ts": None, "last_seen": None, "events": [], "outbox": [],
        "reach": {"agent": "exec-eng", "session_id": "sess-1", "seat": "exec-eng"},
    }
    saved = store.local_create(rec)
    rid = saved["id"]

    card_v2 = {"type": "content", "title": "Orphan v2", "why": "Test", "approves": "Ship v2", "facts": [["What", "Test"]], "answers": "Fixed missing post"}
    card_path = tmp_path / "v2.json"
    card_path.write_text(json.dumps(card_v2))

    posted_calls = []
    monkeypatch.setattr(cli.reach, "capture", lambda *a, **kw: {"agent": "exec-eng", "session_id": "sess-1", "seat": "exec-eng"})
    monkeypatch.setattr(cli.cards, "validate", lambda *a, **kw: [])
    monkeypatch.setattr(cli, "_check_cited_attribution", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_publish_journey", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_share_pictures", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_video_in_thread", lambda *a, **kw: None)
    monkeypatch.setattr(core, "refresh_and_clear", lambda *a, **kw: None)
    monkeypatch.setattr(config, "channel_args", lambda r: {"channel_id": "C1TEST"})
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: (posted_calls.append(kw), "1700000099.000200")[1])
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

    cli.cmd_revise(SimpleNamespace(id=rid, card=str(card_path), answer=None))

    out = capsys.readouterr().out
    assert "posted to Slack (card had no prior Slack thread)" in out
    assert "posted in the thread" not in out
    assert len(posted_calls) == 1
    assert "thread_ts" not in posted_calls[0]

    healed = store.load(rid)
    assert healed["thread_ts"] == "1700000099.000200"
    assert healed["link"] == "https://slack.test/p/1700000099.000200"
    assert any(ev.get("kind") == "submitted" for ev in healed["events"])
