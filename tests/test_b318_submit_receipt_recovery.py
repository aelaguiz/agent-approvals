"""Regression tests for B-318: Approvals submit receipt gap, races, sets, and safe recovery by ID."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, hub, slackapi, store


def _stub_submit_helpers(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cli.reach, "capture", lambda *a, **kw: {"agent": "Test · eng", "session_id": "sess-1", "seat": {"pod": "test", "copy": "eng"}})
    monkeypatch.setattr(cli, "_approval_asker", lambda *a, **kw: {})
    monkeypatch.setattr(cli, "_enforce_submit_prep_gate", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_check_cited_attribution", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_check_human_routing", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_unnamed_corrections", lambda *a, **kw: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_publish_journey", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_share_pictures", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_video_in_thread", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_post_evidence", lambda *a, **kw: None)
    monkeypatch.setattr(cli.cards, "validate", lambda *a, **kw: [])
    monkeypatch.setattr(core, "refresh_and_clear", lambda *a, **kw: None)
    monkeypatch.setattr(config, "channel_args", lambda r: {"channel_id": "C1TEST"})
    monkeypatch.setattr(config, "card_target", lambda r: {"approver": "U1APPROVER", "approver_name": "Approver"})
    monkeypatch.setattr(config, "is_test_run", lambda: True)
    monkeypatch.setattr(store, "record", lambda: None)


@contextmanager
def _isolated_hub(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.setenv("APPROVALS_HUB_TOKEN", "test-tok")
    monkeypatch.delenv("APPROVALS_HUB", raising=False)
    monkeypatch.setattr(config, "HOME", tmp_path)
    config.SERVING = False
    _stub_submit_helpers(monkeypatch)
    srv = hub.serve(port=0)
    srv.token = "test-tok"
    config.SERVING = False  # Exercise the real CLI -> HTTP -> Hub -> store.local_create path.
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("APPROVALS_HUB", base)
    try:
        yield base, srv
    finally:
        srv.shutdown()
        srv.server_close()


def _card_file(tmp_path, name: str, title: str, why: str = "Verify receipt safety"):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({
        "type": "budget",
        "title": title,
        "why": why,
        "approves": f"Approve {title}",
        "amount": "$10",
        "facts": [["Scope", "Isolated test"]],
    }))
    return path


def test_exhausted_receipt_writes_block_duplicate_submit_and_recover_without_repost(tmp_path, monkeypatch, capsys):
    with _isolated_hub(tmp_path, monkeypatch):
        slack_posts = []
        monkeypatch.setattr(
            slackapi, "post",
            lambda blocks, text, **kw: (slack_posts.append(text), f"179720000{len(slack_posts)}.000100")[1],
        )
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        orig_update = store.update
        fail_receipt = [True]

        def flaky_update(rid, fn, *a, **kw):
            if fail_receipt[0]:
                raise store.StoreError("hub 503 during receipt write")
            return orig_update(rid, fn, *a, **kw)

        monkeypatch.setattr(store, "update", flaky_update)

        card_path = _card_file(tmp_path, "c1", "Receipt failure card")
        with pytest.raises(SystemExit) as exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(card_path)])
        assert exc.value.code == 1
        err_msg = capsys.readouterr().err
        assert len(slack_posts) == 1

        records = store.all_records()
        assert len(records) == 1
        rid = records[0]["id"]
        assert records[0]["thread_ts"] is None
        assert rid in err_msg
        assert "1797200001.000100" in err_msg
        assert f"approvals recover {rid}" in err_msg
        assert cli._pending_receipt_path(rid).is_file()

        # Hub is healthy again: duplicate submit MUST be refused (422) and NEVER post a 2nd Slack card.
        fail_receipt[0] = False
        with pytest.raises(SystemExit) as dup_exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(card_path)])
        assert dup_exc.value.code == 1
        assert rid in capsys.readouterr().err
        assert len(slack_posts) == 1

        # Before Hub has thread_ts, recover --ts with a DIFFERENT timestamp MUST refuse without clearing local receipt!
        with pytest.raises(SystemExit) as pre_conflict_exc:
            cli.main(["recover", rid, "--ts", "1797200999.000999"])
        assert pre_conflict_exc.value.code == 1
        assert "conflicts" in capsys.readouterr().err
        assert cli._pending_receipt_path(rid).is_file()
        assert store.load(rid)["thread_ts"] is None

        # Passing --link is refused by CLI argument parsing without mutating the record or clearing local receipt.
        with pytest.raises(SystemExit) as bad_link_exc:
            cli.main(["recover", rid, "--link", "https://slack.test/archives/C1TEST/p1797200999000999"])
        assert bad_link_exc.value.code == 2
        assert "unrecognized arguments: --link" in capsys.readouterr().err
        assert cli._pending_receipt_path(rid).is_file()
        assert store.load(rid)["thread_ts"] is None
        assert store.load(rid).get("link") is None

        # Concurrent deputy approval arrives before recover runs: recover MUST preserve it!
        def _deputy_approve(r):
            r["status"] = "approved"
            r["decision"] = {"verdict": "approved", "at": store.iso(), "by": "Deputy", "version": 1, "auto": True}
            r.setdefault("calls", []).append({"at": store.iso(), "by": "Deputy", "call": "approve", "live": True, "version": 1})

        orig_update(rid, _deputy_approve)

        # Safe recovery by original ID attaches receipt without calling slackapi.post again.
        capsys.readouterr()
        cli.main(["recover", rid])
        out = capsys.readouterr().out
        assert rid in out
        assert "https://slack.test/p/1797200001.000100" in out
        assert len(slack_posts) == 1
        assert not cli._pending_receipt_path(rid).exists()

        recovered = store.load(rid)
        assert recovered["thread_ts"] == "1797200001.000100"
        assert recovered["versions"][0]["ts"] == "1797200001.000100"
        assert recovered["status"] == "approved"
        assert recovered["decision"]["verdict"] == "approved"
        assert any(e.get("kind") == "submitted" for e in recovered["events"])

        # Re-running recover is idempotent and never posts a second card.
        cli.main(["recover", rid])
        assert len(slack_posts) == 1

        # Conflicting --ts is refused without overwriting.
        with pytest.raises(SystemExit) as conflict_exc:
            cli.main(["recover", rid, "--ts", "1799999999.000999"])
        assert conflict_exc.value.code == 1
        assert "refusing to overwrite" in capsys.readouterr().err


def test_crash_without_local_receipt_blocks_duplicate_and_recovers_with_explicit_ts(tmp_path, monkeypatch, capsys):
    with _isolated_hub(tmp_path, monkeypatch):
        slack_posts = []
        monkeypatch.setattr(
            slackapi, "post",
            lambda blocks, text, **kw: (slack_posts.append(text), "1797200002.000200")[1],
        )
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        # Simulate crash immediately after slackapi.post before even saving local pending-receipt.
        monkeypatch.setattr(cli, "_save_pending_receipt", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated SIGKILL")))

        card_path = _card_file(tmp_path, "crash", "Crash after post card")
        with pytest.raises(RuntimeError, match="simulated SIGKILL"):
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(card_path)])
        assert len(slack_posts) == 1

        rid = store.all_records()[0]["id"]
        assert not cli._pending_receipt_path(rid).exists()

        # Duplicate submit is refused.
        with pytest.raises(SystemExit) as dup_exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(card_path)])
        assert dup_exc.value.code == 1
        assert rid in capsys.readouterr().err
        assert len(slack_posts) == 1

        # Recover without --ts or local file refuses cleanly instead of posting a duplicate.
        with pytest.raises(SystemExit) as no_ts_exc:
            cli.main(["recover", rid])
        assert no_ts_exc.value.code == 1
        assert "no saved Slack receipt" in capsys.readouterr().err
        assert len(slack_posts) == 1

        # Missing local receipt + --ts MUST verify Slack root, structured card ID, and channel before attaching.
        # (a) Real card_blocks for AP-9999 titled "Related to AP-0001" in same channel/root/ts -> REFUSED!
        spoof_rec = {
            "id": "AP-9999", "type": "budget", "title": f"Related to {rid}", "agent": "Test · eng",
            "status": "pending", "deadline": store.iso(), "created": store.iso(),
            "versions": [{"n": 1, "card": {
                "type": "budget", "title": f"Related to {rid}", "why": f"Mentions {rid}",
                "approves": "Approve spoof", "amount": "$10", "facts": [["Ref", rid]],
            }}],
        }
        spoof_blocks = cli.cards.card_blocks(spoof_rec, 1, "open")
        spoof_text = cli.cards.card_text(spoof_rec, 1)
        monkeypatch.setattr(
            slackapi, "replies",
            lambda ts, **kw: [{"ts": ts, "thread_ts": ts, "channel": "C1TEST", "text": spoof_text, "blocks": spoof_blocks}],
        )
        with pytest.raises(SystemExit) as bad_id_exc:
            cli.main(["recover", rid, "--ts", "1797200002.000200"])
        assert bad_id_exc.value.code == 1
        assert "does not structurally belong" in capsys.readouterr().err
        assert store.load(rid)["thread_ts"] is None

        # (b) Thread reply instead of root -> refused.
        real_rec = store.load(rid)
        real_blocks = cli.cards.card_blocks(real_rec, 1, "open")
        real_text = cli.cards.card_text(real_rec, 1)
        monkeypatch.setattr(
            slackapi, "replies",
            lambda ts, **kw: [{"ts": ts, "thread_ts": "1797200001.000001", "channel": "C1TEST", "text": real_text, "blocks": real_blocks}],
        )
        with pytest.raises(SystemExit) as non_root_exc:
            cli.main(["recover", rid, "--ts", "1797200002.000200"])
        assert non_root_exc.value.code == 1
        assert "not a thread root" in capsys.readouterr().err
        assert store.load(rid)["thread_ts"] is None

        # (c) Wrong Slack channel -> refused.
        monkeypatch.setattr(
            slackapi, "replies",
            lambda ts, **kw: [{"ts": ts, "thread_ts": ts, "channel": "C9WRONG", "text": real_text, "blocks": real_blocks}],
        )
        with pytest.raises(SystemExit) as bad_ch_exc:
            cli.main(["recover", rid, "--ts", "1797200002.000200"])
        assert bad_ch_exc.value.code == 1
        assert "C9WRONG" in capsys.readouterr().err
        assert store.load(rid)["thread_ts"] is None

        # (d) Verified root in expected channel with genuine structured card_blocks for rid -> attaches receipt!
        monkeypatch.setattr(
            slackapi, "replies",
            lambda ts, **kw: [{"ts": ts, "thread_ts": ts, "channel": "C1TEST", "text": real_text, "blocks": real_blocks}],
        )
        cli.main(["recover", rid, "--ts", "1797200002.000200"])
        assert len(slack_posts) == 1
        saved = store.load(rid)
        assert saved["thread_ts"] == "1797200002.000200"
        assert saved["link"] == "https://slack.test/p/1797200002.000200"


def test_simultaneous_retries_on_hub_allow_only_one_create_and_one_slack_post(tmp_path, monkeypatch):
    with _isolated_hub(tmp_path, monkeypatch) as (base, _srv):
        headers = {"Authorization": "Bearer test-tok", "Content-Type": "application/json"}
        rec = {
            "type": "budget", "title": "Race test", "agent": "Test · eng",
            "created": store.iso(), "deadline": store.iso(), "status": "pending",
            "test": True, "versions": [{"n": 1, "card": {"type": "budget", "title": "Race test"}, "posted_at": store.iso()}],
            "thread_ts": None, "events": [], "outbox": [], "submit_key": "racekey123456789",
        }
        barrier = threading.Barrier(4)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            req = urllib.request.Request(f"{base}/records", json.dumps({"record": rec}).encode(), headers, method="POST")
            try:
                with urllib.request.urlopen(req) as resp:
                    with lock:
                        results.append((resp.status, json.loads(resp.read())["record"]["id"]))
            except urllib.error.HTTPError as err:
                with lock:
                    results.append((err.code, json.loads(err.read())["refused"]))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        oks = [r for r in results if r[0] == 200]
        refused = [r for r in results if r[0] == 422]
        assert len(oks) == 1
        assert len(refused) == 3
        assert len(store.all_records()) == 1


def test_definite_slack_rejection_still_withdraws_and_allows_fresh_retry(tmp_path, monkeypatch):
    with _isolated_hub(tmp_path, monkeypatch):
        attempts = [0]

        class _DefiniteSlackError(RuntimeError):
            def __init__(self):
                super().__init__("channel_not_found")
                self.response = SimpleNamespace(status_code=200, get=lambda k, d=None: False if k == "ok" else d)

        def flaky_slack(blocks, text, **kw):
            attempts[0] += 1
            if attempts[0] == 1:
                raise _DefiniteSlackError()
            return "1797200003.000300"

        monkeypatch.setattr(slackapi, "post", flaky_slack)
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        card_path = _card_file(tmp_path, "defrej", "Definite rejection card")
        with pytest.raises(_DefiniteSlackError):
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(card_path)])
        first = store.all_records()[0]
        assert first["status"] == "withdrawn"
        assert first.get("post_uncertain") is None

        # Retry after definite rejection succeeds cleanly with a fresh card.
        cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(card_path)])
        all_recs = store.all_records()
        assert len(all_recs) == 2
        posted = [r for r in all_recs if r["status"] == "pending"]
        assert len(posted) == 1
        assert posted[0]["thread_ts"] == "1797200003.000300"


def test_set_partial_receipt_failure_reports_posted_cards_and_recovers_without_duplicates(tmp_path, monkeypatch, capsys):
    with _isolated_hub(tmp_path, monkeypatch):
        slack_posts = []
        monkeypatch.setattr(
            slackapi, "post",
            lambda blocks, text, **kw: (slack_posts.append(text), f"179720001{len(slack_posts)}.000100")[1],
        )
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        orig_update = store.update
        update_calls = [0]

        def fail_on_card2(rid, fn, *a, **kw):
            update_calls[0] += 1
            # Card 1 receipt update succeeds (call 1); Card 2 fails all 3 attempts (calls 2, 3, 4).
            if 2 <= update_calls[0] <= 4:
                raise store.StoreError("hub 503 on card 2 receipt")
            return orig_update(rid, fn, *a, **kw)

        monkeypatch.setattr(store, "update", fail_on_card2)

        c1 = _card_file(tmp_path, "set1", "Set card one")
        c2 = _card_file(tmp_path, "set2", "Set card two")
        with pytest.raises(SystemExit) as set_exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated set test", str(c1), str(c2)])
        assert set_exc.value.code == 1

        err_out = capsys.readouterr().err
        recs = sorted(store.all_records(), key=lambda r: r["id"])
        assert len(recs) == 2
        assert len(slack_posts) == 2
        assert recs[0]["thread_ts"] == "1797200011.000100"
        assert recs[1]["thread_ts"] is None
        assert recs[0]["set_id"] == recs[1]["set_id"]
        assert recs[0]["id"] in err_out
        assert recs[0]["set_id"] in err_out
        assert "approvals recover" in err_out

        # Blind retry of the set refuses Card 1 and NEVER double-posts Card 1 or Card 2.
        with pytest.raises(SystemExit) as retry_exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated set test", str(c1), str(c2)])
        assert retry_exc.value.code == 1
        assert recs[0]["id"] in capsys.readouterr().err
        assert len(slack_posts) == 2

        # Recover Card 2 by original ID attaches its receipt with zero additional Slack posts.
        cli.main(["recover", recs[1]["id"]])
        assert len(slack_posts) == 2
        rec2 = store.load(recs[1]["id"])
        assert rec2["thread_ts"] == "1797200012.000100"
        assert rec2["set_id"] == recs[0]["set_id"]


def test_revise_refuses_unlinked_submit_and_post_uncertain_without_mutating_record(tmp_path, monkeypatch):
    with _isolated_hub(tmp_path, monkeypatch):
        slack_posts = []
        monkeypatch.setattr(
            slackapi, "post",
            lambda blocks, text, **kw: (slack_posts.append(text), f"179720009{len(slack_posts)}.000100")[1],
        )
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        # Case A: submit succeeds in Slack, all 3 receipt updates fail (no post_uncertain), and we simulate
        # another machine (no local pending receipt). cmd_revise MUST refuse WITHOUT writing v2 or posting again.
        orig_update = store.update
        fail_receipt = [True]
        monkeypatch.setattr(
            store, "update",
            lambda rid, fn, *a, **kw: (_ for _ in ()).throw(store.StoreError("hub 503")) if fail_receipt[0] else orig_update(rid, fn, *a, **kw),
        )
        c1 = _card_file(tmp_path, "rev_unlinked", "Unlinked revise card")
        with pytest.raises(SystemExit):
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated test", str(c1)])
        assert len(slack_posts) == 1
        rid = store.all_records()[0]["id"]
        cli._clear_pending_receipt(rid)  # Simulate revise from a different machine without local receipt.
        fail_receipt[0] = False

        v2_path = tmp_path / "v2.json"
        v2_path.write_text(json.dumps({
            "type": "budget", "title": "Unlinked revise v2", "why": "Test", "approves": "Ship v2",
            "amount": "$10", "facts": [["What", "Test"]], "answers": "Retry",
        }))
        with pytest.raises(store.Refused, match="no saved Slack receipt"):
            cli.cmd_revise(SimpleNamespace(id=rid, card=str(v2_path), answer=None))
        assert len(slack_posts) == 1
        unchanged = store.load(rid)
        assert len(unchanged["versions"]) == 1
        assert unchanged["events"] == []
        assert unchanged["thread_ts"] is None

        # Case B: post_uncertain set -> cmd_revise ALSO refuses BEFORE writing v2 or revised event.
        orig_update(rid, lambda r: r.update(post_uncertain={"at": store.iso(), "error": "timed out"}))
        with pytest.raises(store.Refused, match="no saved Slack receipt"):
            cli.cmd_revise(SimpleNamespace(id=rid, card=str(v2_path), answer=None))
        assert len(slack_posts) == 1
        unchanged2 = store.load(rid)
        assert len(unchanged2["versions"]) == 1
        assert unchanged2["events"] == []


def test_failed_set_card1_blocks_standalone_and_reordered_set_while_allowing_independent_card(tmp_path, monkeypatch, capsys):
    with _isolated_hub(tmp_path, monkeypatch):
        slack_posts = []
        monkeypatch.setattr(
            slackapi, "post",
            lambda blocks, text, **kw: (slack_posts.append(text), f"179720020{len(slack_posts)}.000100")[1],
        )
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        orig_update = store.update
        fail_receipt = [True]
        monkeypatch.setattr(
            store, "update",
            lambda rid, fn, *a, **kw: (_ for _ in ()).throw(store.StoreError("hub 503")) if fail_receipt[0] else orig_update(rid, fn, *a, **kw),
        )

        c1 = _card_file(tmp_path, "s_c1", "Set alpha card")
        c2 = _card_file(tmp_path, "s_c2", "Set beta card")
        c3 = _card_file(tmp_path, "s_c3", "Independent gamma card")

        # Card 1 of 2-card set posts to Slack, then fails all 3 receipt updates.
        with pytest.raises(SystemExit) as set_fail:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated set test", str(c1), str(c2)])
        assert set_fail.value.code == 1
        capsys.readouterr()
        assert len(slack_posts) == 1
        card1_id = store.all_records()[0]["id"]

        # Restore Hub: submitting identical Card 1 ALONE must be refused (same submit_key, zero 2nd Slack root).
        fail_receipt[0] = False
        with pytest.raises(SystemExit) as solo_exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated solo test", str(c1)])
        assert solo_exc.value.code == 1
        assert card1_id in capsys.readouterr().err
        assert len(slack_posts) == 1

        # Submitting reordered set [c2, c1]: c2 posts cleanly, then c1 is refused (zero 2nd Slack root for c1).
        with pytest.raises(SystemExit) as reordered_exc:
            cli.main(["submit", "--test", "--unlinked-reason", "Isolated reordered set", str(c2), str(c1)])
        assert reordered_exc.value.code == 1
        assert card1_id in capsys.readouterr().err
        assert len(slack_posts) == 2

        # Submitting a legitimate independent request c3 succeeds cleanly.
        cli.main(["submit", "--test", "--unlinked-reason", "Isolated independent", str(c3)])
        assert len(slack_posts) == 3
        assert len(store.all_records()) == 3


def test_record_adapter_bypasses_2s_snapshot_on_create_and_across_independent_caches(tmp_path, monkeypatch):
    """Prove real store.Record + local_create never misses a committed row due to a 2s fresh snapshot race,
    even when a concurrent list refills fresh mid-POST or across two independent Record caches,
    while ordinary shared=True polling still reuses the 2s cache."""
    monkeypatch.setenv("APPROVALS_HOME", str(tmp_path))
    monkeypatch.setattr(config, "HOME", tmp_path)

    server_cards: dict[str, tuple[int, dict]] = {}
    get_cards_calls = [0]
    mid_post_hook = [None]

    class _FakeResp:
        def __init__(self, payload: dict):
            self.status = 200
            self._data = json.dumps(payload).encode()

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=30):
        method = req.get_method()
        url = req.full_url
        body = json.loads(req.data.decode()) if req.data else None
        if method == "GET" and url.endswith("/api/cards"):
            get_cards_calls[0] += 1
            return _FakeResp({"cards": [{"id": rid, "rev": rev} for rid, (rev, _) in sorted(server_cards.items())]})
        if method == "POST" and url.endswith("/api/cards/read"):
            ids = body["ids"]
            return _FakeResp({
                "cards": [{"id": rid, "rev": server_cards[rid][0], "record": server_cards[rid][1]} for rid in ids if rid in server_cards]
            })
        if method == "POST" and url.endswith("/api/cards"):
            if mid_post_hook[0]:
                hook = mid_post_hook[0]
                mid_post_hook[0] = None
                hook()
            rid = f"AP-{len(server_cards) + 1:04d}"
            rec = dict(body["record"], id=rid)
            server_cards[rid] = (1, rec)
            return _FakeResp({"record": rec, "rev": 1})
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    rec1 = store.Record("https://record.test", "tok")
    rec2 = store.Record("https://record.test", "tok")
    active = [rec1]
    monkeypatch.setattr(store, "record", lambda: active[0])

    # 1. Warm rec2's independent 2s snapshot cache with 0 rows.
    assert rec2.all(shared=True) == []
    before_poll = get_cards_calls[0]
    # Ordinary shared=True polling within 2s still reuses the 2s cache (0 extra GET /api/cards).
    assert rec2.all(shared=True) == []
    assert get_cards_calls[0] == before_poll

    # 2. During rec1's POST /api/cards (after pre-write invalidation, before server commit),
    #    a concurrent store.local_all(shared=True) runs and sees 0 rows, attempting to refill rec1.fresh.
    mid_post_hook[0] = lambda: store.local_all(shared=True)
    draft = {
        "type": "budget", "title": "Record cache race", "agent": "Test · eng",
        "created": store.iso(), "deadline": store.iso(), "status": "pending", "test": True,
        "versions": [{"n": 1, "card": {"type": "budget", "title": "Record cache race"}, "posted_at": store.iso()}],
        "thread_ts": None, "events": [], "outbox": [], "submit_key": "recrace123456789",
    }
    created = store.local_create(draft)
    assert created["id"] == "AP-0001"
    assert rec1.fresh is None

    # 3. Same cache (rec1): immediate local_create(same submit_key) MUST refuse AP-0001, NOT create AP-0002.
    with pytest.raises(store.Refused, match="AP-0001"):
        store.local_create(draft)
    assert list(server_cards.keys()) == ["AP-0001"]

    # 4. Independent cache (rec2, whose 2s snapshot still had 0 rows): local_create(same submit_key)
    #    MUST bypass its 2s snapshot under the creation lock and refuse AP-0001!
    active[0] = rec2
    with pytest.raises(store.Refused, match="AP-0001"):
        store.local_create(draft)
    assert list(server_cards.keys()) == ["AP-0001"]


def test_set_resubmit_after_16_minutes_blocks_member_repeat_while_preserving_valid_siblings(tmp_path, monkeypatch, capsys):
    from datetime import timedelta

    with _isolated_hub(tmp_path, monkeypatch):
        slack_posts = []
        monkeypatch.setattr(
            slackapi, "post",
            lambda blocks, text, **kw: (slack_posts.append(text), f"179720030{len(slack_posts)}.000100")[1],
        )
        monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p/{ts}")

        orig_now = store.now
        base_time = orig_now()
        clock = [base_time]
        monkeypatch.setattr(store, "now", lambda: clock[0])

        orig_update = store.update
        update_calls = [0]

        def fail_card2_only(rid, fn, *a, **kw):
            update_calls[0] += 1
            if 2 <= update_calls[0] <= 4:
                raise store.StoreError("hub 503 on card 2 receipt")
            return orig_update(rid, fn, *a, **kw)

        monkeypatch.setattr(store, "update", fail_card2_only)

        c1 = tmp_path / "f1.json"
        c1.write_text(json.dumps({
            "type": "budget", "title": "Set F-1 card", "about": "F-1", "why": "First sibling",
            "approves": "Approve F-1", "amount": "$10", "facts": [["Scope", "F-1"]],
        }))
        c2 = tmp_path / "f2.json"
        c2.write_text(json.dumps({
            "type": "budget", "title": "Set F-2 card", "about": "F-2", "why": "Second sibling",
            "approves": "Approve F-2", "amount": "$20", "facts": [["Scope", "F-2"]],
        }))

        # Post both; card 1 receipt succeeds, card 2 receipt fails all 3 updates.
        with pytest.raises(SystemExit) as exc:
            cli.main(["submit", "--test", str(c1), str(c2)])
        assert exc.value.code == 1
        capsys.readouterr()
        recs = sorted(store.all_records(), key=lambda r: r["id"])
        assert len(recs) == 2
        assert len(slack_posts) == 2

        # Advance clock by 16 minutes (past 15-minute window) and resubmit the same set:
        # Card 1 MUST be refused instead of creating a 3rd pending card!
        clock[0] = base_time + timedelta(minutes=16)
        with pytest.raises(SystemExit) as late_exc:
            cli.main(["submit", "--test", str(c1), str(c2)])
        assert late_exc.value.code == 1
        assert recs[0]["id"] in capsys.readouterr().err
        assert len(store.all_records()) == 2
        assert len(slack_posts) == 2

        # Distinct valid siblings sharing the same target F-3 in a fresh set still both succeed!
        s1 = tmp_path / "f3_a.json"
        s1.write_text(json.dumps({
            "type": "budget", "title": "F-3 sibling A", "about": "F-3", "why": "Part A",
            "approves": "Approve A", "amount": "$10", "facts": [["Scope", "A"]],
        }))
        s2 = tmp_path / "f3_b.json"
        s2.write_text(json.dumps({
            "type": "budget", "title": "F-3 sibling B", "about": "F-3", "why": "Part B",
            "approves": "Approve B", "amount": "$20", "facts": [["Scope", "B"]],
        }))
        cli.main(["submit", "--test", str(s1), str(s2)])
        assert len(store.all_records()) == 4
        assert len(slack_posts) == 4
