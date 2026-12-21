import json
import logging
from datetime import datetime, timedelta, timezone

from approvals import config, listener, record_outage, slackapi, store


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
FAILED = store.StoreError("read failed")


def observe(monkeypatch, monitor, seconds, error=None):
    at = START + timedelta(seconds=seconds)
    monkeypatch.setattr(store, "now", lambda: at)
    monitor.observe(error)
    monitor.process_observation()


def test_idle_and_brief_outage_do_not_post(monkeypatch, caplog):
    posts = []
    monkeypatch.setattr(slackapi, "post_outage_notice", lambda *args: posts.append(args))
    caplog.set_level(logging.INFO, logger="approvals")
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 0)
    observe(monkeypatch, monitor, 240)
    observe(monkeypatch, monitor, 241, FAILED)
    observe(monkeypatch, monitor, 420, FAILED)
    observe(monkeypatch, monitor, 421)
    assert posts == []
    assert "first failed at 2026-01-01T00:04:01+00:00" in caplog.text
    assert "resumed at 2026-01-01T00:07:01+00:00" in caplog.text
    assert store.record_outage_state() is None


def test_sustained_outage_and_recovery_each_post_once_across_restart(monkeypatch, caplog):
    posts = []

    def post(channel, text):
        posts.append((channel, text))
        return f"0000000000.{len(posts):06}"

    monkeypatch.setattr(slackapi, "post_outage_notice", post)
    caplog.set_level(logging.INFO, logger="approvals")
    observe(monkeypatch, record_outage.RecordOutage("CALARM"), 0, FAILED)
    restarted = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, restarted, 179, FAILED)
    assert posts == []
    observe(monkeypatch, restarted, 180, FAILED)
    again = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, again, 360, FAILED)
    observe(monkeypatch, again, 420)
    observe(monkeypatch, record_outage.RecordOutage("CALARM"), 450)

    assert len(posts) == 2
    assert [channel for channel, _ in posts] == ["CALARM", "CALARM"]
    assert "cannot read Pod Base" in posts[0][1]
    assert "2026-01-01T00:00:00+00:00" in posts[0][1]
    assert "can read Pod Base again" in posts[1][1]
    assert "2026-01-01T00:00:00+00:00" in posts[1][1]
    assert "2026-01-01T00:07:00+00:00" in posts[1][1]
    assert "outage notice confirmed at 2026-01-01T00:03:00+00:00 (Slack ts 0000000000.000001)" in caplog.text
    assert "recovery notice confirmed at 2026-01-01T00:07:00+00:00 (Slack ts 0000000000.000002)" in caplog.text


def test_uncertain_slack_post_is_logged_and_never_retried(monkeypatch, caplog):
    posts = []

    def post(channel, text):
        posts.append(text)
        if len(posts) == 1:
            raise TimeoutError("lost the Slack response")
        return "0000000000.000002"

    monkeypatch.setattr(slackapi, "post_outage_notice", post)
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 0, FAILED)
    observe(monkeypatch, monitor, 180, FAILED)
    assert "outage notice failed at 2026-01-01T00:03:00+00:00" in caplog.text
    assert "lost the Slack response" in caplog.text
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 181, FAILED)
    observe(monkeypatch, monitor, 182)
    observe(monkeypatch, monitor, 183)
    assert len(posts) == 2
    assert "can read Pod Base again" in posts[-1]
    assert "unconfirmed" in posts[-1]


def test_record_hub_starts_without_record_lists_and_observes_only_fresh_answer_reads(monkeypatch):
    settings = config.file_settings()
    settings.update(record_url="https://record.example.invalid", alarm={"channel": "CALARM", "via": "record"})
    config.CONFIG.write_text(json.dumps(settings))
    monkeypatch.setenv("APPROVALS_RECORD_TOKEN", "fake")
    record = store.record()

    def unexpected_lists():
        raise AssertionError("the hub's startup configuration queried the record")

    monkeypatch.setattr(record, "who", unexpected_lists)
    hub = listener.Listener()
    assert hub.s["alarm"]["channel"] == "CALARM"
    monitor = record_outage.RecordOutage("CALARM")
    hub.record_outage = monitor

    reads = []

    def call(method, path):
        reads.append((method, path))
        if len(reads) == 1:
            return 200, {"answers": {}}
        hub.stop.set()
        return 200, {"answers": []}

    monkeypatch.setattr(record, "call", call)
    monkeypatch.setattr(listener, "CARRY_RETRY_SECONDS", 0)
    hub.carrier()

    assert reads == [("GET", "/api/pod/cards/answers")] * 2
    assert monitor.observations.get_nowait()[1] == "StoreError"
    assert monitor.observations.get_nowait()[1] is None


def test_outage_post_uses_only_the_configured_channel_and_no_slack_retries(monkeypatch):
    def unexpected_settings():
        raise AssertionError("posting an outage notice must work without the record")

    class Slack:
        def __init__(self, *, token, retry_handlers):
            assert token == "xoxb-made-up"
            assert retry_handlers == []

        def chat_postMessage(self, *, channel, text, unfurl_links, unfurl_media):
            assert channel == "CALARM"
            assert text == "test notice"
            assert not unfurl_links and not unfurl_media
            return {"ts": "0000000000.000001"}

    monkeypatch.setattr(config, "settings", unexpected_settings)
    monkeypatch.setattr(slackapi, "WebClient", Slack)
    assert slackapi.post_outage_notice("CALARM", "test notice") == "0000000000.000001"


def test_unobserved_gap_is_not_continuous_failure(monkeypatch):
    posts = []
    monkeypatch.setattr(slackapi, "post_outage_notice", lambda *args: posts.append(args) or "ts")
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 0, FAILED)
    observe(monkeypatch, monitor, 10, FAILED)
    restarted = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, restarted, 21600, FAILED)
    observe(monkeypatch, restarted, 21603)
    assert not posts
    observe(monkeypatch, restarted, 22000, FAILED)
    observe(monkeypatch, restarted, 22180, FAILED)
    again = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, again, 44000, FAILED)
    observe(monkeypatch, again, 44180, FAILED)
    observe(monkeypatch, again, 44183)
    assert len(posts) == 4
    assert "Closing the alert" in posts[1][1]
    assert "cannot read" in posts[2][1]
    assert "12:13:20" in posts[2][1] and "12:13:20" in posts[3][1]
    assert "unconfirmed" not in posts[-1][1]


def test_invalid_state_resumes_observation(monkeypatch, caplog):
    posts = []
    monkeypatch.setattr(slackapi, "post_outage_notice", lambda *args: posts.append(args) or "ts")
    config.ensure_dirs()
    (config.HOME / "record_outage.json").write_text("{")
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 0, FAILED)
    observe(monkeypatch, monitor, 180, FAILED)
    assert "invalid approvals outage state" in caplog.text
    assert len(posts) == 1

def test_regular_failures_keep_one_alarm_through_a_long_outage(monkeypatch):
    posts = []
    monkeypatch.setattr(slackapi, "post_outage_notice", lambda *args: posts.append(args) or "ts")
    for at in range(0, 721, 60):
        observe(monkeypatch, record_outage.RecordOutage("CALARM"), at, FAILED)
    observe(monkeypatch, record_outage.RecordOutage("CALARM"), 722)
    assert len(posts) == 2
    assert "00:00:00" in posts[-1][1]
    assert "00:12:02" in posts[-1][1]


def test_gap_closes_alert_even_if_next_failure_is_brief(monkeypatch):
    posts = []

    def post(channel, text):
        posts.append(text)
        raise TimeoutError("lost response")

    monkeypatch.setattr(slackapi, "post_outage_notice", post)
    for at in (0, 90, 180, 1000):
        observe(monkeypatch, record_outage.RecordOutage("CALARM"), at, FAILED)
    observe(monkeypatch, record_outage.RecordOutage("CALARM"), 1003)
    assert len(posts) == 2
    assert "Closing the alert" in posts[1]
    assert "00:00:00" in posts[1] and "00:03:00" in posts[1] and "00:16:40" in posts[1]
    assert "cannot tell whether" in posts[1] and "unconfirmed" in posts[1]
    assert store.record_outage_state() is None


def test_success_after_gap_bounds_recovery_time(monkeypatch):
    posts = []
    monkeypatch.setattr(slackapi, "post_outage_notice", lambda channel, text: posts.append(text) or "ts")
    monitor = record_outage.RecordOutage("CALARM")
    observe(monkeypatch, monitor, 0, FAILED)
    observe(monkeypatch, monitor, 180, FAILED)
    observe(monkeypatch, monitor, 1000)
    assert len(posts) == 2
    assert "succeeded again by 2026-01-01T00:16:40" in posts[-1]
    assert "unconfirmed" not in posts[-1]
