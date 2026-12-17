"""Verify local_create reuses one read-only fresh snapshot and hub.Client.create uses CREATE_TIMEOUT
without retrying ambiguous POST timeouts."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import threading
import time
import types
from unittest import mock

import pytest

from approvals import cli, core, hub, reach, slackapi, store
from samples import SAMPLES
from test_hub import hubbox  # noqa: F401 (fixture)


def _draft(title, *, about="ST-383", submit_key="key-1"):
    card = dict(SAMPLES["money"], title=title, about=about)
    return {
        "type": "money",
        "title": title,
        "agent": "Research pod · Writer",
        "created": store.iso(),
        "deadline": store.iso(),
        "status": "pending",
        "submit_key": submit_key,
        "thread_ts": None,
        "versions": [{"n": 1, "card": card}],
        "events": [],
    }


def test_local_create_uses_single_fresh_read_only_snapshot_and_preserves_cross_cache_dedupe(monkeypatch):
    """local_create with both submit_key and target must perform exactly one GET /api/cards
    (shared=True, fresh=True), never mutate the shared snapshot, and reject cross-cache duplicates."""
    stored = {}
    calls = []
    next_num = [1]

    def make_record(label):
        rec_obj = store.Record("http://record.test", "tok")

        def fake_call(method, path, body=None, *, timeout=30):
            calls.append((label, method, path))
            if method == "GET" and path == "/api/cards":
                return 200, {"cards": [{"id": rid, "rev": rev} for rid, (rev, _doc) in stored.items()]}
            if method == "POST" and path == "/api/cards/read":
                ids = body["ids"]
                return 200, {"cards": [{"rev": stored[rid][0], "record": deepcopy(stored[rid][1])} for rid in ids if rid in stored]}
            if method == "POST" and path == "/api/cards":
                rid = f"AP-{next_num[0]:04d}"
                next_num[0] += 1
                doc = dict(body["record"], id=rid)
                stored[rid] = (1, deepcopy(doc))
                return 200, {"record": deepcopy(doc)}
            raise AssertionError((method, path))

        rec_obj.call = fake_call
        return rec_obj

    rec_a = make_record("A")
    rec_b = make_record("B")

    # Warm B's 2s cache while empty so cross-cache staleness is exercised.
    assert rec_b.all(shared=True) == []
    calls.clear()

    # Seed one unrelated open card so both _check_submit_key and _check_new_ask iterate real records.
    other = _draft("Other open card", about="ST-999", submit_key="other-key")
    other["id"] = "AP-0099"
    other["thread_ts"] = "1.1"
    stored["AP-0099"] = (1, deepcopy(other))
    before_shared_snap = deepcopy(other)

    with mock.patch.object(store, "record", return_value=rec_a):
        created = store.local_create(_draft("Primary card", about="ST-383", submit_key="same-key"))
    assert created["id"] == "AP-0001"

    # Exactly ONE GET /api/cards (not two) + one incremental read for AP-0099 + one POST /api/cards.
    get_all_calls = [c for c in calls if c == ("A", "GET", "/api/cards")]
    assert len(get_all_calls) == 1, f"Expected exactly 1 GET /api/cards, got {calls}"
    assert ("A", "POST", "/api/cards") in calls
    # Shared snapshot object for AP-0099 remained completely unmutated by both checks.
    assert rec_a.shared_map["AP-0099"] == before_shared_snap

    # Cross-cache duplicate on B (which still held a warm empty 2s cache) must still fail closed.
    with mock.patch.object(store, "record", return_value=rec_b):
        with pytest.raises(store.Refused, match="AP-0001"):
            store.local_create(_draft("Primary card", about="ST-383", submit_key="same-key"))
    assert len([rid for rid in stored if rid != "AP-0099"]) == 1


def test_real_http_client_handles_slow_create_and_create_lock_contention(hubbox, monkeypatch):
    """Through the real HTTP hub.Client, create() passes CREATE_TIMEOUT (while other calls keep
    default TIMEOUT), a shorter baseline timeout fails on the slow create, and a slow create plus
    a second concurrent create waiting behind _CREATE_LOCK both succeed under CREATE_TIMEOUT."""
    assert hub.TIMEOUT == 30
    assert hub.CREATE_TIMEOUT == 65
    seen_timeouts = []
    real_call = hub.Client.call

    def spy_call(self, method, path, body=None, answers=(), *, timeout=hub.TIMEOUT):
        seen_timeouts.append((method, path, timeout))
        return real_call(self, method, path, body, answers, timeout=timeout)

    monkeypatch.setattr(hub.Client, "call", spy_call)
    monkeypatch.setattr(hub, "CREATE_TIMEOUT", 2.0)
    monkeypatch.setattr(hub, "LATE_MARGIN", 0)

    real_local_create = store.local_create
    entered = threading.Event()
    baseline_done = threading.Event()

    def slow_local_create(rec, media=None):
        key = rec.get("submit_key")
        if key == "baseline-timeout":
            time.sleep(0.35)
            out = real_local_create(rec, media)
            baseline_done.set()
            return out
        if key == "slow-1":
            entered.set()
            time.sleep(0.35)
        return real_local_create(rec, media)

    monkeypatch.setattr(store, "local_create", slow_local_create)

    # Control: shorter baseline timeout (0.15s) fails on the 0.35s slow create.
    with pytest.raises(store.StoreError, match="isn't answering"):
        hub.Client().call("POST", "/records", {"record": _draft("Baseline timeout", about="ST-400", submit_key="baseline-timeout")}, timeout=0.15)
    assert baseline_done.wait(timeout=2.0)

    # Under CREATE_TIMEOUT, both the slow create and a concurrent create waiting on _CREATE_LOCK succeed.
    def create_one(title, about, key, *, wait_for_first=False):
        if wait_for_first:
            assert entered.wait(timeout=2.0)
        return hub.Client().create(_draft(title, about=about, submit_key=key))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(create_one, "Slow first card", "ST-401", "slow-1")
        f2 = pool.submit(create_one, "Contended second card", "ST-402", "contended-2", wait_for_first=True)
        r1 = f1.result(timeout=5.0)
        r2 = f2.result(timeout=5.0)

    assert r1["id"] != r2["id"]
    assert {r1["submit_key"], r2["submit_key"]} == {"slow-1", "contended-2"}
    assert len(store.local_all()) == 3
    # Non-create calls keep default TIMEOUT, while create() explicitly passes CREATE_TIMEOUT.
    assert hub.Client().read(r1["id"])[0]["id"] == r1["id"]
    assert seen_timeouts.count(("POST", "/records", 2.0)) == 2
    assert ("GET", f"/records/{r1['id']}", hub.TIMEOUT) in seen_timeouts


def test_ambiguous_post_timeout_never_retries_and_late_create_is_withdrawn(hubbox, monkeypatch):
    """When POST /records exceeds CREATE_TIMEOUT, hub.Client raises StoreError after exactly 1 POST
    (no auto-retry). The hub, finishing after the submitter stopped waiting, withdraws the card it saved
    (nobody would post it: AP-6879 to AP-6882), so submitting the same card again just works."""
    monkeypatch.setattr(hub, "CREATE_TIMEOUT", 0.15)
    monkeypatch.setattr(hub, "LATE_MARGIN", 0)
    real_local_create = store.local_create
    post_attempts = []
    finished = threading.Event()

    def slow_first_create(rec, media=None):
        post_attempts.append(rec.get("submit_key"))
        if len(post_attempts) == 1:
            time.sleep(0.35)
            created = real_local_create(rec, media)
            finished.set()
            return created
        return real_local_create(rec, media)

    monkeypatch.setattr(store, "local_create", slow_first_create)

    with pytest.raises(store.StoreError, match="isn't answering"):
        hub.Client().create(_draft("Timed out card", about="ST-501", submit_key="timeout-key"))
    assert len(post_attempts) == 1
    assert finished.wait(timeout=2.0)
    for _ in range(50):
        recs = store.local_all()
        if recs and recs[0]["status"] == "withdrawn":
            break
        time.sleep(0.05)
    assert len(recs) == 1 and recs[0]["thread_ts"] is None and recs[0]["status"] == "withdrawn"
    assert "stopped waiting" in recs[0]["withdrawn"]["text"]

    monkeypatch.setattr(hub, "CREATE_TIMEOUT", 2.0)
    resubmitted = hub.Client().create(_draft("Timed out card", about="ST-501", submit_key="timeout-key"))
    assert resubmitted["id"] != recs[0]["id"] and resubmitted["status"] == "pending"


def test_create_gives_up_before_saving_once_its_budget_is_spent(hubbox, monkeypatch):
    """A create still waiting when its budget runs out is answered with the stated reason and saves nothing."""
    monkeypatch.setattr(hub, "CREATE_BUDGET", 0.2)
    real_all = store.local_all

    def slow_look(*a, **kw):
        time.sleep(0.3)
        return real_all(*a, **kw)

    monkeypatch.setattr(store, "local_all", slow_look)
    with pytest.raises(store.GaveUp, match="nothing was saved"):
        hub.Client().create(_draft("Slow look card", about="ST-503", submit_key="slow-look"))
    monkeypatch.setattr(store, "local_all", real_all)
    assert store.local_all() == []


def test_unposted_cards_on_the_same_target(hubbox):
    """A card withdrawn before it reached Slack doesn't hold up a new submit; one still open sends you to recover."""
    first = store.local_create(_draft("First", about="ST-504", submit_key="k1"))
    with pytest.raises(store.Refused, match=f"approvals recover {first['id']}"):
        store.local_create(_draft("Second", about="ST-504", submit_key="k2"))
    store.update(first["id"], lambda r: store.withdraw_untouched(r, "test"))
    assert store.local_create(_draft("Second", about="ST-504", submit_key="k2"))["status"] == "pending"


def test_cmd_recover_no_receipt_diagnostic_matches_positional_withdraw_parser(hubbox, monkeypatch):
    """When recover finds no local or hub receipt, its Refused message names positional
    `approvals withdraw <id> "<why>"` (not invalid `--why`), independent Slack verification,
    no in-flight submit, and withdrawal verification — and the suggested command parses cleanly."""
    rec = store.local_create(_draft("Unlinked draft", about="ST-502", submit_key="unlinked-diag-key"))
    rid = rec["id"]

    with pytest.raises(store.Refused) as exc_info:
        cli.cmd_recover(types.SimpleNamespace(id=rid, ts=None))
    msg = str(exc_info.value)

    assert "--why" not in msg
    assert f'approvals withdraw {rid} "<why>"' in msg
    assert "Independently check the target Slack channel" in msg
    assert "no submit is still in flight" in msg
    assert f"approvals show {rid}" in msg
    assert "withdrawn" in msg

    # Verify the parser accepts the suggested positional withdraw syntax (and rejects invalid --why).
    monkeypatch.setattr(reach, "capture", lambda agent=None: {"agent": "Research pod · Writer", "session_id": "sid-1"})
    with pytest.raises(SystemExit) as bad_exit:
        cli.main(["withdraw", rid, "--why", "Invalid flag syntax."])
    assert bad_exit.value.code == 2
    assert store.load(rid)["status"] == "pending"

    cli.main(["withdraw", rid, "Verified never posted and no submit in flight."])
    assert store.load(rid)["status"] == "withdrawn"


def test_a_proxy_503_on_records_is_still_retried_or_reported(monkeypatch):
    """Only the hub's own JSON gave_up is a give-up; a proxy's page while the hub restarts keeps the old handling."""
    assert hub._gave_up('{"gave_up": "why"}') == "why"
    assert hub._gave_up("<html>503</html>") is None
    assert hub._gave_up('["x"]') is None
    assert hub._gave_up("") is None


def test_a_record_failure_before_the_save_is_a_give_up(hubbox, monkeypatch):
    def broken(*a, **kw):
        raise store.StoreError("the record refused GET /api/cards: 502")

    monkeypatch.setattr(store, "local_all", broken)
    with pytest.raises(store.GaveUp, match="502.*nothing was saved"):
        hub.Client().create(_draft("Broken look", about="ST-505", submit_key="broken"))
