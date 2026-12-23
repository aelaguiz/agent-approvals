"""Offline regression tests for unlinked deputy approvals in the morning summary and
safe missing-post handling during submit (accepted + permalink error, ambiguous timeout,
and definite Slack rejection). Uses purely synthetic fixtures.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from slack_sdk.errors import SlackApiError

from approvals import cli, config, digest, hub, slackapi, store

CT = ZoneInfo("America/Chicago")


def _make_card(
    rid,
    *,
    thread_ts,
    approved_at,
    status="done",
    test=False,
    target=None,
    title="Test card",
    post_uncertain=None,
):
    rec = {
        "id": rid,
        "type": "email",
        "title": title,
        "agent": "Ops pod · lead",
        "created": (approved_at - timedelta(minutes=5)).isoformat(),
        "deadline": (approved_at + timedelta(hours=24)).isoformat(),
        "status": status,
        "test": test,
        "versions": [
            {
                "n": 1,
                "card": {"type": "email", "title": title},
                "posted_at": (approved_at - timedelta(minutes=5)).isoformat(),
            }
        ],
        "thread_ts": thread_ts,
        "last_seen": thread_ts,
        "open_question": None,
        "decision": {
            "verdict": "approved",
            "at": approved_at.isoformat(),
            "by": "Exec pod · approver",
            "version": 1,
            "auto": True,
        },
        "calls": [
            {
                "at": approved_at.isoformat(),
                "by": "Exec pod · approver",
                "why": "Confirmed in writing.",
                "call": "approve",
                "live": True,
                "version": 1,
            }
        ],
        "done": {"at": (approved_at + timedelta(minutes=2)).isoformat(), "text": "Sent"} if status == "done" else None,
        "events": [],
        "outbox": [],
        "reach": {"agent": "Ops pod · lead", "machine": "host-1"},
        "moves": [],
        "card_dirty": False,
    }
    if target is not None:
        rec["target"] = target
    if post_uncertain is not None:
        rec["post_uncertain"] = post_uncertain
    return rec


def _synthetic_card_file(tmp_path):
    card = {
        "type": "email",
        "title": "Confirm schedule date",
        "why": "Customer requested the updated date",
        "approves": "Send confirmation email",
        "facts": [["Recipient", "Alex"]],
        "to": "alex@example.com",
        "subject": "Date confirmed",
        "body": "Confirmed for Dec 14.",
        "test": True,
    }
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card))
    return path


def _stub_submit_helpers(monkeypatch):
    monkeypatch.setattr(cli.reach, "capture", lambda *a, **kw: {"agent": "Ops pod · lead", "session_id": "s1", "machine": "host-1"})
    monkeypatch.setattr(cli.cards, "validate", lambda *a, **kw: [])
    monkeypatch.setattr(cli, "_check_cited_attribution", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_publish_journey", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_share_pictures", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_video_in_thread", lambda *a, **kw: None)
    monkeypatch.setattr(config, "channel_args", lambda r: {"channel_id": "C0TEST"})


def test_morning_summary_includes_unlinked_deputy_approvals_and_preserves_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    monkeypatch.setattr(
        config,
        "settings",
        lambda: {
            "timezone": "America/Chicago",
            "approver_name": "Approver",
            "approver": "UAPPROVER",
            "channel": "C0APPROVALS",
            "team_answers_any": False,
            "list_as": None,
        },
    )
    monkeypatch.setattr(
        config,
        "target",
        lambda t=None: {"approver": "UAPPROVER", "approver_name": "Approver", "channel": "C0APPROVALS"},
    )
    monkeypatch.setattr(config, "channel_args", lambda r: {"channel_id": "C0APPROVALS"})
    monkeypatch.setattr(
        slackapi,
        "message_url",
        lambda ts, **kw: f"https://slack.test/archives/C0APPROVALS/p{ts.replace('.', '')}",
    )

    now_ct = datetime(2026, 12, 12, 8, 0, 5, tzinfo=CT)
    in_window_1 = datetime(2026, 12, 11, 16, 40, 0, tzinfo=CT).astimezone(timezone.utc)
    in_window_2 = datetime(2026, 12, 11, 22, 41, 23, tzinfo=timezone.utc)
    in_window_3 = datetime(2026, 12, 11, 23, 10, 0, tzinfo=timezone.utc)
    before_window = datetime(2026, 12, 11, 7, 59, 59, tzinfo=CT).astimezone(timezone.utc)
    after_window = datetime(2026, 12, 12, 8, 0, 1, tzinfo=CT).astimezone(timezone.utc)

    records = [
        _make_card("AP-1001", thread_ts="1797000001.000100", approved_at=in_window_1, title="Linked card"),
        _make_card("AP-1002", thread_ts=None, approved_at=in_window_2, title="Unlinked card"),
        _make_card(
            "AP-1003",
            thread_ts=None,
            approved_at=in_window_3,
            title="Uncertain post card",
            post_uncertain={"at": in_window_3.isoformat(), "error": "timed out"},
        ),
        _make_card("AP-1004", thread_ts=None, approved_at=in_window_2, test=True, title="Test workspace card"),
        _make_card("AP-1005", thread_ts=None, approved_at=in_window_2, target="partner", title="Other target card"),
        _make_card("AP-1000", thread_ts="1797000000.000100", approved_at=before_window, title="Too early card"),
        _make_card("AP-1006", thread_ts="1797000005.000100", approved_at=after_window, title="After 8am card"),
    ]
    deputy_doc = {"live": True, "reach": {"agent": "Exec pod · approver"}}

    monkeypatch.setattr(store, "all_records", lambda shared=False, **kwargs: records)
    monkeypatch.setattr(store, "deputy", lambda target=None: deputy_doc)

    posted = []

    def fake_post(blocks, text, **kw):
        posted.append((blocks, text, kw))
        return f"179708400{len(posted)}.000100"

    monkeypatch.setattr(slackapi, "post", fake_post)

    digest._tick(now_ct.astimezone(timezone.utc), asked=False, target=None)

    assert len(posted) == 2
    summary_blocks, summary_text, _ = posted[1]
    assert "3 cards were approved for you since yesterday morning" in summary_text

    full_body = json.dumps(summary_blocks)
    assert "AP-1001" in full_body
    assert "https://slack.test/archives/C0APPROVALS/p1797000001000100" in full_body
    assert "AP-1002 _(Slack link unavailable)_" in full_body
    assert "AP-1003 _(Slack link unavailable; post uncertain)_" in full_body
    assert "AP-1004" not in full_body
    assert "AP-1005" not in full_body
    assert "AP-1000" not in full_body
    assert "AP-1006" not in full_body


def test_submit_accepted_with_permalink_error_preserves_thread_ts_and_concurrent_decision(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "is_test_run", lambda: True)
    _stub_submit_helpers(monkeypatch)
    card_path = _synthetic_card_file(tmp_path)

    slack_posts = []

    def fake_post(blocks, text, **kw):
        slack_posts.append((text, kw))
        rid = store.all_records()[0]["id"]

        def _deputy_approve(r):
            r["status"] = "approved"
            r["decision"] = {"verdict": "approved", "at": store.iso(), "by": "Deputy", "version": 1, "auto": True}
            r.setdefault("calls", []).append({"at": store.iso(), "by": "Deputy", "why": "OK", "call": "approve", "live": True, "version": 1})

        store.update(rid, _deputy_approve)
        return "1797009999.000100"

    monkeypatch.setattr(slackapi, "post", fake_post)
    monkeypatch.setattr(slackapi, "permalink", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("permalink timeout")))

    cli.main(["submit", "--test", "--unlinked-reason", "Synthetic test for permalink failure", str(card_path)])

    assert len(slack_posts) == 1
    saved = store.all_records()[0]
    assert saved["thread_ts"] == "1797009999.000100"
    assert saved.get("link") is None
    assert saved.get("post_uncertain") is None
    assert saved["status"] == "approved"
    assert saved["decision"]["verdict"] == "approved"
    assert len(saved["calls"]) == 1
    assert any(ev.get("kind") == "submitted" for ev in saved["events"])


def test_submit_ambiguous_timeout_preserves_record_and_blocks_duplicate_retry_on_hub(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.setenv("APPROVALS_HUB_TOKEN", "test-tok")
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "is_test_run", lambda: True)
    config.SERVING = False
    _stub_submit_helpers(monkeypatch)
    card_path = _synthetic_card_file(tmp_path)

    srv = hub.serve(port=0)
    srv.token = "test-tok"
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("APPROVALS_HUB", base)

    try:
        slack_posts = []

        def fake_post_timeout(blocks, text, **kw):
            slack_posts.append((text, kw))
            # Simulate a concurrent deputy approval while Slack post timed out ambiguously.
            rid = store.local_all(shared=True)[0]["id"]

            def _deputy_approve(r):
                r["status"] = "approved"
                r["decision"] = {"verdict": "approved", "at": store.iso(), "by": "Deputy", "version": 1, "auto": True}
                r.setdefault("calls", []).append({"at": store.iso(), "by": "Deputy", "why": "OK", "call": "approve", "live": True, "version": 1})

            store.update(rid, _deputy_approve)
            raise TimeoutError("read timed out after Slack accepted")

        monkeypatch.setattr(slackapi, "post", fake_post_timeout)

        with pytest.raises(TimeoutError):
            cli.main(["submit", "--test", "--unlinked-reason", "Synthetic test for ambiguous timeout", str(card_path)])

        assert len(slack_posts) == 1
        recs = store.local_all(shared=True)
        assert len(recs) == 1
        saved = recs[0]
        assert saved["thread_ts"] is None
        assert saved.get("post_uncertain") is not None
        assert saved["status"] == "approved"
        assert saved["decision"]["verdict"] == "approved"

        # Retry with the same submit_key on the Hub MUST be refused (422) even if the card is now
        # `done` or was created >15 minutes ago, preventing any duplicate Slack post or second card.
        headers = {"Authorization": "Bearer test-tok", "Content-Type": "application/json"}
        retry_rec = {**saved}
        retry_rec.pop("id", None)

        for label, mutate in (
            ("approved_recent", lambda r: None),
            ("done_status", lambda r: r.update(status="done", done={"at": store.iso(), "text": "Sent"})),
            ("older_than_15m", lambda r: r.update(
                status="approved",
                created=(datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat(),
            )),
            ("approved_without_post_uncertain", lambda r: (r.pop("post_uncertain", None), r.update(status="approved"))),
            ("done_without_post_uncertain", lambda r: (r.pop("post_uncertain", None), r.update(status="done", done={"at": store.iso(), "text": "Sent"}))),
        ):
            store.update(saved["id"], mutate)
            req = urllib.request.Request(f"{base}/records", json.dumps({"record": retry_rec}).encode(), headers, method="POST")
            with pytest.raises(urllib.error.HTTPError, match="422") as exc:
                urllib.request.urlopen(req)
            assert exc.value.code == 422, label
            assert len(store.local_all(shared=True)) == 1, label
        assert len(slack_posts) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_submit_definite_slack_rejection_deletes_undecided_record_but_preserves_concurrent_decision(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "is_test_run", lambda: True)
    _stub_submit_helpers(monkeypatch)
    card_path = _synthetic_card_file(tmp_path)

    class _FakeResp(dict):
        status_code = 200

    # 1. Undecided card + definite rejection -> atomically withdrawn (not deleted, not pending, not post_uncertain),
    #    so a subsequent fixed retry submits cleanly without hitting duplicate-submit refusal.
    monkeypatch.setattr(
        slackapi,
        "post",
        lambda *a, **kw: (_ for _ in ()).throw(SlackApiError("invalid_blocks", _FakeResp(ok=False, error="invalid_blocks"))),
    )
    with pytest.raises(SlackApiError):
        cli.main(["submit", "--test", "--unlinked-reason", "Synthetic test for definite rejection", str(card_path)])
    after_reject = store.all_records()
    assert len(after_reject) == 1
    assert after_reject[0]["status"] == "withdrawn"
    assert after_reject[0].get("post_uncertain") is None

    # Fixed retry succeeds cleanly as a new posted card.
    monkeypatch.setattr(slackapi, "post", lambda *a, **kw: "1797010001.000100")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")
    cli.main(["submit", "--test", "--unlinked-reason", "Synthetic test for definite rejection", str(card_path)])
    after_retry = [r for r in store.all_records() if r["status"] != "withdrawn"]
    assert len(after_retry) == 1
    assert after_retry[0]["thread_ts"] == "1797010001.000100"

    # 2. Concurrent deputy approval + definite rejection -> decision preserved, NOT withdrawn/deleted.
    def fake_post_reject_after_deputy(blocks, text, **kw):
        rid = [r for r in store.all_records() if r["status"] == "pending" and r.get("thread_ts") is None][0]["id"]

        def _deputy_approve(r):
            r["status"] = "approved"
            r["decision"] = {"verdict": "approved", "at": store.iso(), "by": "Deputy", "version": 1, "auto": True}
            r.setdefault("calls", []).append({"at": store.iso(), "by": "Deputy", "why": "OK", "call": "approve", "live": True, "version": 1})

        store.update(rid, _deputy_approve)
        raise SlackApiError("invalid_blocks", _FakeResp(ok=False, error="invalid_blocks"))

    monkeypatch.setattr(slackapi, "post", fake_post_reject_after_deputy)
    with pytest.raises(SlackApiError):
        cli.main([
            "submit", "--test", "--idempotency-key", "part-2-deputy-rejection",
            "--unlinked-reason", "Synthetic test for rejection after deputy yes", str(card_path),
        ])

    approved = [r for r in store.all_records() if r["status"] == "approved"]
    assert len(approved) == 1
    assert approved[0]["decision"]["verdict"] == "approved"
    assert approved[0].get("post_uncertain") is not None
