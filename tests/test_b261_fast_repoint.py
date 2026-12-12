"""Offline proof for B-261: fast, bounded `approvals repoint` without transferring
all closed/unrelated records or scanning live runtimes twice."""
from __future__ import annotations

import pytest

from approvals import cli, hub, reach, router, store, transcripts
from samples import SAMPLES
from test_cards_store import make_rec
from test_hub import hubbox  # noqa: F401


def test_b261_hub_repoint_filters_open_and_session_and_scans_runtimes_once(hubbox, monkeypatch, capsys):
    old = "11111111-0000-0000-0000-000000000001"
    new = "22222222-0000-0000-0000-000000000002"
    other = "33333333-0000-0000-0000-000000000003"

    asked_old = {"runtime": "claude", "session_id": old, "agent": "Seller tech lead", "cwd": "/pods/seller/tech-lead", "herdr_pane": "w1:p1"}
    asked_other = {"runtime": "claude", "session_id": other, "agent": "Other lead", "cwd": "/pods/other/lead", "herdr_pane": "w2:p1"}

    # Seed matching open, closed (done/declined/withdrawn), and other-session open cards on the real loopback hub.
    r_open_1 = make_rec(SAMPLES["creative"], reach=dict(asked_old))
    r_open_1.pop("id")
    id_open_1 = store.create(r_open_1)["id"]

    r_open_2 = make_rec(SAMPLES["creative"], reach=dict(asked_old))
    r_open_2.pop("id")
    id_open_2 = store.create(r_open_2)["id"]

    r_done = make_rec(SAMPLES["creative"], reach=dict(asked_old), status="done")
    r_done.pop("id")
    id_done = store.create(r_done)["id"]

    r_other = make_rec(SAMPLES["creative"], reach=dict(asked_other))
    r_other.pop("id")
    id_other = store.create(r_other)["id"]

    store.set_reviewer({"types": ["money"], "reach": dict(asked_old)})
    store.set_deputy({"reach": dict(asked_old), "live": True, "test": False})

    # Track live_sessions scans and Hub HTTP paths.
    runtime_scans = []
    def fake_live(rt):
        runtime_scans.append(rt)
        return [(4242, new, "/pods/seller/tech-lead")] if rt == "claude" else []

    monkeypatch.setattr(transcripts, "live_sessions", fake_live)
    monkeypatch.setattr(router, "find_pane_for_pid", lambda pid: ("cratejoy-pods", "w9:p1") if pid == 4242 else None)

    seen_calls = []
    orig_call = hub.Client.call
    def spy_call(self, method, path, *args, **kwargs):
        seen_calls.append((method, path))
        return orig_call(self, method, path, *args, **kwargs)
    monkeypatch.setattr(hub.Client, "call", spy_call)

    # Run repoint through CLI against loopback Hub.
    cli.main(["repoint", old, new])
    out = capsys.readouterr().out

    # 1. Each runtime scanned ONCE (not twice for new + old).
    assert runtime_scans == ["claude", "codex", "agy"]

    # 2. Hub received filtered GET /records?open=1&session=<old>, NEVER unfiltered GET /records.
    record_gets = [p for m, p in seen_calls if m == "GET" and p.startswith("/records")]
    assert any("open=1" in p and f"session={old}" in p for p in record_gets)
    assert "/records" not in record_gets

    # 3. Matching open cards + reviewer + deputy moved; done and other-session cards untouched.
    assert id_open_1 in out and id_open_2 in out
    assert store.load(id_open_1)["reach"]["session_id"] == new
    assert store.load(id_open_2)["reach"]["session_id"] == new
    assert store.load(id_done)["reach"]["session_id"] == old
    assert store.load(id_other)["reach"]["session_id"] == other
    assert store.reviewer()["reach"]["session_id"] == new
    assert store.deputy()["reach"]["session_id"] == new


def test_b261_open_records_client_side_filter_handles_older_hub_ignoring_session_param(monkeypatch):
    """If an older Hub honors open=1 but ignores session=, store.open_records still filters
    client-side so repoint only touches open records belonging to `old`."""
    old = "11111111-0000-0000-0000-000000000011"
    other = "33333333-0000-0000-0000-000000000033"

    class LegacyHub:
        def records(self, waiting=False, open_only=False, session=None):
            assert open_only is True
            assert session == old
            # Simulate legacy Hub ignoring `session=` and returning all open records (plus a stray done).
            return [
                {"id": "CJ-0001", "status": "pending", "reach": {"session_id": old}},
                {"id": "CJ-0002", "status": "pending", "reach": {"session_id": other}},
                {"id": "CJ-0003", "status": "done", "reach": {"session_id": old}},
            ]

    monkeypatch.setattr(store, "hub_client", lambda: LegacyHub())
    got = store.open_records(session_id=old)
    assert [r["id"] for r in got] == ["CJ-0001"]


def test_b261_repoint_cas_rechecks_open_status_and_skips_newly_closed_card(hubbox, monkeypatch, capsys):
    """If a card closes between open_records() and store.update(), the CAS callback
    re-checks r['status'] in store.OPEN and leaves the newly closed card untouched."""
    old = "11111111-0000-0000-0000-000000000044"
    new = "22222222-0000-0000-0000-000000000055"
    asked_old = {"runtime": "claude", "session_id": old, "agent": "Seller tech lead", "cwd": "/pods/seller/tech-lead", "herdr_pane": "w1:p1"}

    r = make_rec(SAMPLES["creative"], reach=dict(asked_old))
    r.pop("id")
    rid = store.create(r)["id"]

    monkeypatch.setattr(reach, "running", lambda sid: {"runtime": "claude", "session_id": new, "cwd": "/pods/seller/tech-lead", "herdr_pane": "w9:p1", "machine": "testbox"} if sid == new else None)

    orig_update = store.update
    def closing_then_update(card_id, fn):
        if card_id == rid:
            # Close the card concurrently before repoint's CAS callback runs.
            orig_update(rid, lambda rec: rec.__setitem__("status", "done") or True)
        return orig_update(card_id, fn)

    monkeypatch.setattr(store, "update", closing_then_update)
    cli.main(["repoint", old, new])
    final = store.load(rid)
    assert final["status"] == "done"
    assert final["reach"]["session_id"] == old
    assert rid not in capsys.readouterr().out
