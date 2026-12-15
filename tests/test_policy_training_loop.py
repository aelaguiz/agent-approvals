"""Unit tests for closed-loop 1-tap Founder Undo / Train policy loop (I-1361 / PL-1500 Step 3.1)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from approvals import cards, config, core, digest, hub, listener, policy_training, slackapi, store
from test_hub import hubbox  # noqa: F401 (a fixture)


def _sample_auto_approved_rec():
    return {
        "id": "AP-9001",
        "type": "content",
        "title": "Publish tutorial short",
        "agent": "Content · writer",
        "status": "approved",
        "thread_ts": "1796560000.000100",
        "versions": [{"n": 1, "card": {"type": "content", "title": "Publish tutorial short", "why": "Ready"}}],
        "decision": {
            "version": 1,
            "verdict": "approved",
            "where": "deputy",
            "by": "Chief of staff",
            "pol_id": "POL-3",
            "pol_version": 2,
        },
        "calls": [{
            "at": datetime.now(timezone.utc).isoformat(),
            "version": 1,
            "call": "approve",
            "live": True,
            "by": "Chief of staff",
            "why": "Matches POL-3",
        }],
        "events": [],
        "outbox": [],
    }


def _sample_needs_human_rec():
    return {
        "id": "AP-9002",
        "type": "content",
        "title": "New sponsor callout",
        "agent": "Growth · lead",
        "status": "pending",
        "thread_ts": "1796560000.000200",
        "versions": [{"n": 1, "card": {"type": "content", "title": "New sponsor callout", "why": "Partner ask"}}],
        "decision": None,
        "calls": [{
            "at": datetime.now(timezone.utc).isoformat(),
            "version": 1,
            "call": "his",
            "live": True,
            "by": "Chief of staff",
            "why": "Sponsor terms need founder eyes",
        }],
        "events": [],
        "outbox": [],
    }


def test_take_back_row_includes_1tap_pol_undo_button():
    rec = _sample_auto_approved_rec()
    row = cards.take_back_row(rec, 1)
    values = [el["value"] for el in row["elements"]]
    assert "AP-9001|1|pol_undo" in values
    assert "AP-9001|1|takeback" in values
    assert row["elements"][0]["style"] == "danger"


def test_needs_human_train_row_and_modals():
    rec = _sample_needs_human_rec()
    row = cards.needs_human_train_row(rec, 1)
    assert row["elements"][0]["value"] == "AP-9002|1|pol_train"
    undo_modal = cards.policy_undo_view(_sample_auto_approved_rec(), 1)
    assert undo_modal["private_metadata"] == "AP-9001|1|pol_undo"
    train_modal = cards.policy_train_view(rec, 1)
    assert train_modal["private_metadata"] == "AP-9002|1|pol_train"


def test_digest_summary_renders_1tap_undo_button_in_live_mode():
    rec = _sample_auto_approved_rec()
    d = {"live": True, "reach": {"agent": "Chief of staff"}}
    since = datetime.now(timezone.utc) - timedelta(hours=12)
    with patch("approvals.slackapi.message_url", return_value="https://slack.example/p1"), \
         patch("approvals.config.is_test_run", return_value=False):
        blocks, _ = digest.summary(d, since, [rec])
    undo_blocks = [b for b in blocks if b.get("block_id") == "deputy-undo"]
    assert len(undo_blocks) == 1
    assert undo_blocks[0]["elements"][0]["value"] == "AP-9001|1|pol_undo"


def test_build_policy_diff_proposal_undo_and_train_with_replay():
    fake_replay = lambda prop: {"ran": True, "passed": 32, "total": 32, "false_auto": 0, "note": "all green"}
    undo_prop = policy_training.build_policy_diff_proposal(
        _sample_auto_approved_rec(),
        kind="undo",
        reason="Never auto-approve when a sponsor is mentioned",
        replay_runner=fake_replay,
    )
    assert undo_prop["pol_id"] == "POL-3"
    assert "demoted_paused" in undo_prop["thread_text"]
    assert "32/32 passed (FALSE_AUTO=0)" in undo_prop["thread_text"]
    assert "pd policy set POL-3" in undo_prop["cli_hint"]

    train_prop = policy_training.build_policy_diff_proposal(
        _sample_needs_human_rec(),
        kind="train",
        reason="Auto-approve routine sponsor-free partner recaps under $0 spend",
        replay_runner=fake_replay,
    )
    assert train_prop["kind"] == "train"
    assert "32/32 passed (FALSE_AUTO=0)" in train_prop["thread_text"]
    assert "NEEDS_HUMAN training" in train_prop["thread_text"]


def test_undo_auto_approval_demotes_policy_before_reverting_card():
    rec = _sample_auto_approved_rec()
    called = []
    with patch.object(store, "demote_policy", side_effect=lambda *a, **kw: called.append((a, kw)) or {"demoted": True}):
        res = core.undo_auto_approval(rec, "Amir", "Sponsor mention must ask founder")
    assert res == "ok"
    assert len(called) == 1
    assert called[0][0][0] == "POL-3"
    assert rec["status"] == "pending"
    assert rec["decision"] is None
    assert rec["outbox"] and "POL-3 has been immediately demoted" in rec["outbox"][-1]["text"]


@pytest.mark.parametrize("channel", ["CPOKERSKILL", "CCRATEJOY"])
@pytest.mark.parametrize("action", ["train-stamped", "train-candidate", "undo", "undo-failed-post"])
def test_policy_action_posts_the_saved_version_in_the_original_thread(monkeypatch, channel, action):
    undo = action.startswith("undo")
    rec = _sample_auto_approved_rec() if undo else _sample_needs_human_rec()
    rec["calls"][0].update(pol_id="POL-3", pol_version=2)
    if action == "train-candidate":
        rec["versions"].append(dict(rec["versions"][0], n=2))
        rec["calls"].append(dict(rec["calls"][0], version=2, pol_id=None, pol_version=None))
    version = len(rec["versions"])
    store.save(rec)
    monkeypatch.setattr(config, "card_target", lambda _: {
        "approver": "UAPPROVER", "approver_name": "Approver", "channel": channel,
    })
    refreshed, demotions, sent, notices = [], [], [], []
    monkeypatch.setattr(core, "refresh_and_clear", refreshed.append)
    monkeypatch.setattr(store, "demote_policy", lambda *_, **kwargs: demotions.append(kwargs) or {"demoted": True})
    monkeypatch.setattr(policy_training, "run_golden_replay", lambda _: {"ran": False})

    def post(**request):
        if action == "undo-failed-post":
            raise OSError("Slack unavailable")
        sent.append(request)
        return {"ts": "456.789"}

    monkeypatch.setattr(slackapi, "client", lambda: SimpleNamespace(
        chat_postMessage=post, chat_postEphemeral=lambda **request: notices.append(request),
    ))
    worker = listener.Listener.__new__(listener.Listener)
    view = cards.policy_undo_view(rec, version) if undo else cards.policy_train_view(rec, version)
    view["state"] = {"values": {"words": {"words": {"value": "Keep sponsored requests with the approver"}}}}
    answer, follow_up = worker.handle_submission({"user": {"id": "UAPPROVER"}, "view": view})
    assert answer is None
    saved = store.load(rec["id"])
    if not undo:
        assert saved["events"][-1]["version"] == version
        if action == "train-stamped":
            assert (saved["events"][-1]["pol_id"], saved["events"][-1]["pol_version"]) == ("POL-3", 2)
        saved["versions"].append(dict(saved["versions"][-1], n=version + 1))
        saved.update(title="A newer title", decision={"pol_id": "POL-4", "pol_version": 7})
        store.save(saved)
        stale, repeat = worker.handle_submission({"user": {"id": "UAPPROVER"}, "view": view})
        assert stale["errors"]["words"] == worker.REFUSED["stale"] and repeat is None
    proposal = follow_up()
    expected = (None, None) if action == "train-candidate" else ("POL-3", 2)
    assert (proposal["pol_id"], proposal["pol_version"]) == expected
    assert refreshed == ([rec["id"]] if undo else [])
    if undo:
        assert len(demotions) == 1 and demotions[0]["card_version"] == version
        assert len([item for item in saved["outbox"] if item["kind"] == "feedback"]) == 1
    if action == "undo-failed-post":
        assert not sent and len(notices) == 1
        assert notices[0]["channel"] == channel and "could not be posted" in notices[0]["text"]
        failed = store.load(rec["id"])["events"][-1]
        assert failed["kind"] == "policy_proposal_post_failed"
        assert (failed["version"], failed["channel"], failed["thread_ts"]) == (version, channel, rec["thread_ts"])
        assert proposal["thread_text"] in failed["text"]
    else:
        assert len(sent) == 1 and not notices
        assert (sent[0]["channel"], sent[0]["thread_ts"]) == (channel, rec["thread_ts"])
        assert f"{rec['id']} v{version}\n" in sent[0]["text"]
        assert proposal["thread_text"] in sent[0]["text"] and "POL-4" not in sent[0]["text"]


@pytest.mark.parametrize(("prefix", "channel"), [("AP", "CPOKERSKILL"), ("CJ", "CCRATEJOY")])
@pytest.mark.parametrize("first_post_fails", [False, True])
def test_train_retries_acknowledge_the_same_view_once(hubbox, monkeypatch, prefix, channel, first_post_fails):
    rec = dict(_sample_needs_human_rec(), id=f"{prefix}-9002", calls=[], created=store.iso())
    assert core.call(rec, "his", "Sponsor terms need the approver", "Deputy", True, pol_id="POL-3", pol_version=2) == "ok"
    store.save(rec)
    monkeypatch.setattr(config, "card_target", lambda _: {
        "approver": "UAPPROVER", "approver_name": "Approver", "channel": channel,
    })
    monkeypatch.setattr(policy_training, "run_golden_replay", lambda _: {"ran": False})

    barrier, lock = Barrier(2), Lock()
    write, first_revisions, writes = hub.Client.put, [], []

    def overlapping_write(client, card, rev=None, media=None):
        with lock:
            overlap = len(first_revisions) < 2
            if overlap:
                first_revisions.append(rev)
        if overlap:
            barrier.wait(timeout=5)
        saved = write(client, card, rev, media)
        writes.append(saved)
        return saved

    monkeypatch.setattr(hub.Client, "put", overlapping_write)
    acknowledgments, scheduled, attempted, posted, notices = [], [], [], [], []
    socket = SimpleNamespace(send_socket_mode_response=lambda response: acknowledgments.append(response.payload))

    def listener_with_queue():
        worker = listener.Listener.__new__(listener.Listener)
        worker.later = scheduled.append
        return worker

    def deliver(worker, envelope, view_id):
        view = cards.policy_train_view(rec, 1)
        view.update(id=view_id, state={"values": {"words": {"words": {"value": "Keep sponsored work with the approver"}}}})
        worker.on_socket(socket, SimpleNamespace(type="interactive", envelope_id=envelope, payload={
            "type": "view_submission", "user": {"id": "UAPPROVER"}, "view": view,
        }))

    def post(**request):
        attempted.append(request)
        if first_post_fails and len(attempted) == 1:
            raise OSError("Slack unavailable")
        posted.append(request)
        return {"ts": "456.789"}

    monkeypatch.setattr(slackapi, "client", lambda: SimpleNamespace(
        chat_postMessage=post, chat_postEphemeral=lambda **request: notices.append(request),
    ))
    worker = listener_with_queue()
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(deliver, worker, "envelope-1", "VFIRST")
        retry = pool.submit(deliver, worker, "envelope-2", "VFIRST")
        initial.result()
        retry.result()
    assert first_revisions[0] == first_revisions[1] and False in writes
    assert acknowledgments == [None, None] and len(scheduled) == 1
    scheduled.pop()()

    restarted = listener_with_queue()
    deliver(restarted, "envelope-3", "VFIRST")
    assert acknowledgments == [None, None, None] and not scheduled
    assert len(attempted) == 1
    deliver(restarted, "envelope-4", "VSECOND")
    assert acknowledgments == [None, None, None, None] and len(scheduled) == 1
    scheduled.pop()()

    events = store.load(rec["id"])["events"]
    requests = [event for event in events if event["kind"] == "policy_training_requested"]
    assert [event["submission_key"] for event in requests] == ["view:VFIRST", "view:VSECOND"]
    assert all((event["version"], event["pol_id"], event["pol_version"]) == (1, "POL-3", 2) for event in requests)
    assert len(attempted) == 2 and attempted[0] == attempted[1]
    assert (attempted[0]["channel"], attempted[0]["thread_ts"]) == (channel, rec["thread_ts"])
    assert len(posted) == (1 if first_post_fails else 2)
    if first_post_fails:
        failed, = [event for event in events if event["kind"] == "policy_proposal_post_failed"]
        assert (failed["channel"], failed["thread_ts"], failed["text"]) == (channel, rec["thread_ts"], attempted[0]["text"])
        assert len(notices) == 1
