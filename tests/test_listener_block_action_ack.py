"""Verify block_actions acks Slack Socket Mode immediately and notifies user on error."""

import threading
from types import SimpleNamespace
from unittest import mock

from approvals import listener, store


def test_block_action_acks_before_handle_click_and_runs_follow_up():
    events = []
    done = threading.Event()

    class FakeClient:
        def send_socket_mode_response(self, resp):
            events.append(("ack", resp.envelope_id, resp.payload))

    svc = listener.Listener.__new__(listener.Listener)

    def fake_click(payload):
        events.append(("click", store.ACTOR.get()))

        def follow_up():
            events.append(("follow_up", store.ACTOR.get()))
            done.set()

        return follow_up

    svc.handle_click = fake_click
    req = SimpleNamespace(
        type="interactive",
        envelope_id="env-1",
        payload={"type": "block_actions", "user": {"id": "U07B7J4DA8P"}},
    )
    svc.on_socket(FakeClient(), req)
    assert done.wait(timeout=3.0)
    assert events[0] == ("ack", "env-1", None)
    assert events[1] == ("click", "U07B7J4DA8P")
    assert events[2] == ("follow_up", "U07B7J4DA8P")


def test_block_action_exception_sends_ephemeral_notice():
    done = threading.Event()
    ephemerals = []

    class FakeClient:
        def send_socket_mode_response(self, resp):
            pass

    svc = listener.Listener.__new__(listener.Listener)

    def boom(payload):
        raise store.StoreError("record unavailable")

    svc.handle_click = boom
    req = SimpleNamespace(
        type="interactive",
        envelope_id="env-2",
        payload={
            "type": "block_actions",
            "user": {"id": "U07B7J4DA8P"},
            "channel": {"id": "C0CJ6MU0J8Z"},
            "container": {"thread_ts": "1796683878.474839"},
        },
    )

    def fake_ephemeral(user, text, thread_ts, channel_id=None):
        ephemerals.append((user, text, thread_ts, channel_id))
        done.set()

    with mock.patch("approvals.listener.slackapi.ephemeral", side_effect=fake_ephemeral):
        svc.on_socket(FakeClient(), req)
        assert done.wait(timeout=3.0)

    assert len(ephemerals) == 1
    assert ephemerals[0][0] == "U07B7J4DA8P"
    assert ephemerals[0][2] == "1796683878.474839"
    assert ephemerals[0][3] == "C0CJ6MU0J8Z"
