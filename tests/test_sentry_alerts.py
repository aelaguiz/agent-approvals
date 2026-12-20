import io
import json
from datetime import timedelta
from urllib.error import HTTPError

import pytest

from approvals import core, listener, record_outage, sentry_alerts, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec
from test_record_outage import FAILED, observe


DSN = "https://public-key@example.invalid/sentry/42"


@pytest.fixture
def ingestion(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", DSN)
    requests = []

    class Response(io.BytesIO):
        status = 200

    def accept(req, timeout):
        assert req.full_url == "https://example.invalid/sentry/api/42/envelope/"
        assert req.get_method() == "POST"
        assert req.headers["Content-type"] == "application/x-sentry-envelope"
        assert timeout == 5
        header, item, event = map(json.loads, req.data.splitlines())
        assert header == {"dsn": DSN, "event_id": event["event_id"]}
        assert item == {"type": "event"}
        requests.append(event)
        return Response()

    monkeypatch.setattr(sentry_alerts, "urlopen", accept)
    return requests


def test_card_alarms_send_only_safe_sentry_events_and_still_wake_owner(ingestion, monkeypatch):
    now = store.now()
    monkeypatch.setattr(store, "now", lambda: now)
    private = "private card contents and raw delivery error"
    failed = make_rec(SAMPLES["money"], title=private, agent=private, reach={"machine": "private-machine"})
    core.enqueue(failed, "feedback", private)
    failed["outbox"][0].update(created=store.iso(now - timedelta(seconds=75)), last_error=private)
    unposted = make_rec(SAMPLES["money"], id="AP-0002", title=private, thread_ts=None,
                        created=store.iso(now - timedelta(minutes=11)))
    test_card = make_rec(SAMPLES["money"], id="AP-0003", test=True, thread_ts=None,
                         created=store.iso(now - timedelta(minutes=11)))
    for rec in (failed, unposted, test_card):
        store.save(rec)
    posts, wakes = [], []
    monkeypatch.setattr(slackapi, "post", lambda *args, **kw: posts.append(args))
    monkeypatch.setattr(listener.subprocess, "run", lambda cmd, **kw: wakes.append(kw["input"]))
    hub = listener.Listener()
    hub.s["alarm"] = {"channel": "CALARM", "wake": ["wake"]}
    hub.alarm()
    hub.alarm()

    assert posts == []
    assert len(wakes) == len(ingestion) == 2
    assert all(private in wake for wake in wakes)
    assert store.load(failed["id"])["outbox"][0]["alarmed_at"]
    assert {event["tags"]["approval_id"]: event["tags"]["reason"] for event in ingestion} == {
        "AP-0001": "answer_delivery_failed", "AP-0002": "card_unposted",
    }
    for event in ingestion:
        assert event["level"] == "error"
        assert event["environment"] == "production"
        assert event["tags"]["component"] == "approvals"
        assert event["tags"]["approval_id"] in event["logentry"]["formatted"]
        assert event["fingerprint"] == ["approvals", event["tags"]["reason"], event["tags"]["approval_id"]]
        assert set(event) == {"event_id", "timestamp", "platform", "level", "logger", "environment", "logentry", "tags", "fingerprint"}
        assert private not in json.dumps(event) and "private-machine" not in json.dumps(event)


@pytest.mark.parametrize("error", [HTTPError("https://example.invalid", 429, "too many requests", {}, None),
                                   TimeoutError(DSN)])
def test_rejected_sentry_alarm_falls_back_to_slack_and_wakes_owner(ingestion, monkeypatch, caplog, error):
    rec = make_rec(SAMPLES["money"])
    core.enqueue(rec, "feedback", "answer")
    rec["outbox"][0].update(created=store.iso(store.now() - timedelta(seconds=75)), last_error="failed")
    store.save(rec)
    requests, posts, wakes = [], [], []

    def reject(req, timeout):
        requests.append(req)
        raise error

    monkeypatch.setattr(sentry_alerts, "urlopen", reject)
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: "link")
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, channel_id: posts.append((text, channel_id)))
    monkeypatch.setattr(listener.subprocess, "run", lambda cmd, **kw: wakes.append(kw["input"]))
    hub = listener.Listener()
    hub.s["alarm"] = {"channel": "CALARM", "wake": ["wake"]}
    hub.alarm()
    hub.alarm()
    assert len(requests) == len(posts) == len(wakes) == 1
    assert posts[0][1] == "CALARM" and rec["id"] in posts[0][0]
    assert rec["id"] in wakes[0]
    assert "Sentry" in caplog.text and DSN not in caplog.text


def test_record_outage_sends_sentry_once_and_still_posts_recovery(ingestion, monkeypatch):
    posts = []
    monkeypatch.setattr(slackapi, "post_outage_notice", lambda *args: posts.append(args) or "ts")
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 0, FAILED)
    observe(monkeypatch, monitor, 179, FAILED)
    assert not ingestion and not posts
    observe(monkeypatch, monitor, 180, FAILED)
    restarted = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, restarted, 240, FAILED)
    assert not posts and len(ingestion) == 1
    assert ingestion[0]["tags"] == {"component": "approvals", "reason": "record_read_outage"}
    assert store.record_outage_state()["confirmed"]
    observe(monkeypatch, restarted, 300)
    assert len(posts) == 1
    assert posts[0][0] == "CALARM" and "can read Pod Base again" in posts[0][1]
    assert "2026-01-01T00:00:00+00:00" in posts[0][1]
    assert store.record_outage_state() is None
    observe(monkeypatch, restarted, 301, FAILED)
    observe(monkeypatch, restarted, 481, FAILED)
    assert len(ingestion) == 2
    assert ingestion[0]["fingerprint"] != ingestion[1]["fingerprint"]


def test_sentry_still_reports_each_unposted_card_if_the_record_alarm_fails(ingestion, monkeypatch):
    now = store.now()
    cards = [make_rec(SAMPLES["money"], id=rid, thread_ts=None, created=store.iso(now - timedelta(minutes=11)))
             for rid in ("AP-0001", "AP-0002")]
    hub = listener.Listener()
    alarms = []

    class Record:
        def alarm(self, payload):
            alarms.append(payload)
            if len(alarms) == 1:
                raise store.StoreError("the record refused the alarm")

    monkeypatch.setattr(store, "record", lambda: Record())
    failure = hub.alarm_unposted({"via": "record", "target_seat": "operator"}, cards, now)
    assert isinstance(failure, store.StoreError)
    assert [alarm["card_id"] for alarm in alarms] == ["AP-0001", "AP-0002"]
    assert all(alarm["target_seat"] == "operator" for alarm in alarms)
    assert [event["tags"]["approval_id"] for event in ingestion] == ["AP-0001", "AP-0002"]
    hub.alarm_unposted({"via": "record", "target_seat": "operator"}, cards, now)
    assert len(ingestion) == len(alarms) == 2
