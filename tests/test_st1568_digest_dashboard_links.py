"""ST-1568: Direct dashboard card & waiting-queue links in morning digests and deputy summaries."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from approvals import cards, config, digest, slackapi, store

CT = ZoneInfo("America/Chicago")

LINKED_FOOTER = "Open on dashboard to review and answer. Tap a card number for its Slack thread."
UNLINKED_FOOTER = (
    "Approve, Deny or Remove answers a card right here; tap its number to read it first. "
    "Each line crosses off when you answer it."
)


def _write_cratejoy_like_config(tmp_path, *, enabled=True, extra=None):
    cfg = {
        "channel": "C0CC7JSEN8Z",
        "approver": "U02ABHQ8K",
        "approver_name": "Amir",
        "timezone": "America/Chicago",
        "id_prefix": "CJ",
        "public_record_url": "https://pods.cratejoy.com",
        "approvers": {
            "dan": {"channel": "C0CEGCTQ622", "approver": "U0517S66E", "approver_name": "Dan"},
            "leo": {"channel": "C0CJ6MU0J8Z", "approver": "U07B7J4DA8P", "approver_name": "Leo"},
        },
    }
    if enabled is not None:
        cfg["dashboard_review_links"] = enabled
    if extra:
        cfg.update(extra)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return path


def _rec(
    rid,
    *,
    status="pending",
    thread_ts="1797100000.000100",
    target=None,
    deadline_hours=6,
    now=None,
    handed=False,
    approved_by_deputy=False,
):
    now = now or datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    created = now - timedelta(hours=2)
    deadline = now + timedelta(hours=deadline_hours)
    rec = {
        "id": rid,
        "title": f"Action for {rid}",
        "agent": "System pod · engineer",
        "status": status,
        "created": created.isoformat(),
        "deadline": deadline.isoformat(),
        "thread_ts": thread_ts,
        "last_seen": thread_ts,
        "versions": [
            {
                "n": 1,
                "card": {"type": "account", "title": f"Action for {rid}", "facts": [["Scope", "Test"]]},
                "posted_at": created.isoformat(),
            }
        ],
        "events": [],
    }
    if target is not None:
        rec["target"] = target
    if status == "expired":
        rec["events"].append({"kind": "expired", "at": (now - timedelta(hours=1)).isoformat()})
    if status == "approved":
        rec["decision"] = {"verdict": "approved", "at": (now - timedelta(minutes=30)).isoformat(), "by": "U02ABHQ8K", "version": 1}
    if handed:
        rec["also"] = [
            {
                "name": "Dan",
                "user": "U0517S66E",
                "version": 1,
                "at": (now - timedelta(hours=1)).isoformat(),
                "sent_at": (now - timedelta(hours=1)).isoformat(),
                "return_at": (now + timedelta(hours=4)).isoformat(),
                "handed": True,
                "why": "Check details",
            }
        ]
    if approved_by_deputy:
        rec["status"] = "done"
        rec["decision"] = {
            "verdict": "approved",
            "at": (now - timedelta(hours=1)).isoformat(),
            "by": "Exec pod · approver",
            "version": 1,
            "auto": True,
        }
        rec["calls"] = [
            {
                "at": (now - timedelta(hours=1)).isoformat(),
                "by": "Exec pod · approver",
                "why": "Within rules.",
                "call": "approve",
                "live": True,
                "version": 1,
            }
        ]
        rec["done"] = {"at": (now - timedelta(minutes=50)).isoformat(), "text": "Done"}
    return rec


def _texts(blocks):
    out = []
    for b in blocks:
        if b.get("type") == "context":
            out.append(" ".join(e.get("text", "") for e in b.get("elements") or []))
        elif b.get("type") in ("section", "header"):
            out.append((b.get("text") or {}).get("text", ""))
    return out


def _stub_slack_url(monkeypatch):
    monkeypatch.setattr(
        slackapi,
        "message_url",
        lambda ts, channel_id=None, **kw: f"https://example.slack.com/archives/{channel_id or 'C0CC7JSEN8Z'}/p{ts.replace('.', '')}",
    )


def test_digest_default_off_emits_zero_dashboard_links(tmp_path, monkeypatch):
    cfg_path = _write_cratejoy_like_config(tmp_path, enabled=None)
    monkeypatch.setattr(config, "CONFIG", cfg_path)
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    now = datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    records = [_rec(f"CJ-{2000 + i}", now=now, deadline_hours=i + 1) for i in range(20)]
    st = {
        "date": "2026-12-13",
        "listed": [r["id"] for r in records],
        "team": [],
        "closed": [],
        "posted_at": now.isoformat(),
        "dashboard_links": True,  # still gated by config opt-in
    }
    blocks, _, _ = digest.render(st, records)
    joined = "\n".join(_texts(blocks))
    assert "Open on dashboard" not in joined
    assert "Open all waiting on dashboard" not in joined
    assert "/thing/" not in joined
    assert "/approvals/waiting" not in joined
    assert UNLINKED_FOOTER in joined
    assert LINKED_FOOTER not in joined
    assert cards.waiting_queue_url() is None

    dep = [_rec("CJ-2100", now=now, approved_by_deputy=True)]
    sblocks, _ = digest.summary({"live": True, "reach": {"agent": "Exec pod · approver"}}, now - timedelta(days=1), dep, until=now)
    sjoined = "\n".join(_texts(sblocks))
    assert "Open on dashboard" not in sjoined
    assert "/thing/" not in sjoined


def test_existing_states_keep_prior_hashes_zero_upgrade_edits_and_ordinary_updates(tmp_path, monkeypatch):
    """Prove prior digest states for Amir, Dan, and Leo have identical hashes after upgrade,
    trigger zero upgrade-only posts/edits on tick(), and still perform ordinary status updates
    in their original unlinked format while new scheduled and requested lists opt in cleanly."""
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    posted = []
    updated = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: (posted.append((blocks, text, kw)), f"179720000{len(posted)}.000100")[1])
    monkeypatch.setattr(slackapi, "update", lambda ts, blocks, text, **kw: updated.append((ts, blocks, text, kw)))
    monkeypatch.setattr(store, "deputy", lambda: None)

    prev_morning = datetime(2026, 12, 12, 8, 0, tzinfo=CT)
    post_upgrade_tick = datetime(2026, 12, 13, 5, 30, tzinfo=CT)
    next_morning = datetime(2026, 12, 13, 8, 1, tzinfo=CT)
    requested_later = datetime(2026, 12, 13, 10, 0, tzinfo=CT)

    # Build pre-upgrade records and capture exact pre-upgrade hashes with dashboard_review_links OFF
    cfg_off = _write_cratejoy_like_config(tmp_path, enabled=False)
    monkeypatch.setattr(config, "CONFIG", cfg_off)

    all_records = []
    for idx, target in enumerate((None, "dan", "leo")):
        base = 6000 + idx * 100
        recs = [
            _rec(f"CJ-{base + i}", target=target, now=prev_morning, deadline_hours=24 + i, thread_ts=f"17971{base + i}.000100")
            for i in range(20)
        ]
        all_records.extend(recs)
        prior_st = {
            "date": "2026-12-12",
            "asked": False,
            "target": target,
            "listed": [r["id"] for r in recs],
            "team": [],
            "closed": [],
            "posted_at": prev_morning.isoformat(),
            "updated_at": None,
            "ts": f"179700000{idx}.000100",
        }
        prior_blocks, _, prior_hash = digest.render(prior_st, recs)
        assert UNLINKED_FOOTER in "\n".join(_texts(prior_blocks))
        prior_st["content"] = prior_hash
        digest._save_state(prior_st, target)

    monkeypatch.setattr(store, "all_records", lambda **kwargs: all_records)

    # Now enable dashboard_review_links (simulating upgrade/restart on Cratejoy hub)
    cfg_on = _write_cratejoy_like_config(tmp_path, enabled=True)
    monkeypatch.setattr(config, "CONFIG", cfg_on)

    # 1. Restart tick before 8 am CT: ZERO posts and ZERO edits for all three recipients
    for target in (None, "dan", "leo"):
        digest.tick(now=post_upgrade_tick, target=target)
    assert posted == []
    assert updated == []

    # 2. Ordinary status update on Amir's existing list (one card answered): updates in original unlinked format
    # A changed record produces a new immutable shared snapshot.
    answered = dict(all_records[0], status="approved", decision={"verdict": "approved", "at": post_upgrade_tick.isoformat(), "by": "U02ABHQ8K", "version": 1})
    all_records = [answered, *all_records[1:]]
    digest.tick(now=post_upgrade_tick, target=None)
    assert posted == []
    assert len(updated) == 1
    upd_ts, upd_blocks, _, _ = updated[0]
    assert upd_ts == "1797000000.000100"
    upd_text = "\n".join(_texts(upd_blocks))
    assert "Open on dashboard" not in upd_text
    assert "Open all waiting on dashboard" not in upd_text
    assert UNLINKED_FOOTER in upd_text
    assert LINKED_FOOTER not in upd_text

    # 3. Next scheduled 8 am CT morning lists for all three recipients: post new linked lists + normal retirement
    updated.clear()
    for target in (None, "dan", "leo"):
        digest.tick(now=next_morning, target=target)
    assert len(posted) == 3
    assert len(updated) == 3  # exact 3 normal _retire() updates of the previous lists
    for idx, (target, expected_user) in enumerate(((None, "U02ABHQ8K"), ("dan", "U0517S66E"), ("leo", "U07B7J4DA8P"))):
        p_blocks, p_text, _ = posted[idx]
        assert len(p_blocks) <= cards.BLOCKS_MAX
        assert f"<@{expected_user}>" in p_text
        p_texts = _texts(p_blocks)
        p_joined = "\n".join(p_texts)
        assert "<https://pods.cratejoy.com/approvals/waiting|Open all waiting on dashboard>" in p_texts[1]
        overflow = [t for t in p_texts if "…and " in t]
        assert len(overflow) == 1
        assert "<https://pods.cratejoy.com/approvals/waiting|Open all waiting on dashboard>" in overflow[0]
        assert "Open on dashboard>" in p_joined
        assert LINKED_FOOTER in p_joined
        assert UNLINKED_FOOTER not in p_joined
        assert digest.load_state(target).get("dashboard_links") is True
        # Previous list retired normally
        r_ts, r_blocks, _, _ = updated[idx]
        assert r_ts == f"179700000{idx}.000100"
        assert "Replaced by" in "\n".join(_texts(r_blocks))

    # 4. On-demand requested list (asked=True) also gets links + retires morning list normally
    posted.clear()
    updated.clear()
    digest.tick(now=requested_later, asked=True, target="dan")
    assert len(posted) == 1
    assert len(updated) == 1
    req_blocks, _, _ = posted[0]
    req_joined = "\n".join(_texts(req_blocks))
    assert len(req_blocks) <= cards.BLOCKS_MAX
    assert "<https://pods.cratejoy.com/approvals/waiting|Open all waiting on dashboard>" in req_joined
    assert LINKED_FOOTER in req_joined
    assert "Replaced by" in "\n".join(_texts(updated[0][1]))


def test_digest_enabled_adds_per_card_and_overflow_links_across_all_three_targets(tmp_path, monkeypatch):
    cfg_path = _write_cratejoy_like_config(tmp_path, enabled=True)
    monkeypatch.setattr(config, "CONFIG", cfg_path)
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    now = datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    queue_link = "<https://pods.cratejoy.com/approvals/waiting|Open all waiting on dashboard>"

    for target, expected_user in ((None, "U02ABHQ8K"), ("dan", "U0517S66E"), ("leo", "U07B7J4DA8P")):
        waiting_recs = [
            _rec(f"CJ-{3000 + i}", target=target, now=now, deadline_hours=i + 1, thread_ts=f"179710000{i}.000100")
            for i in range(25)
        ]
        team_rec = _rec("CJ-3100", target=target, now=now, handed=True, thread_ts="1797100100.000100")
        closed_rec = _rec("CJ-3101", target=target, now=now, status="expired", thread_ts="1797100101.000100")
        all_recs = waiting_recs + [team_rec, closed_rec]
        st = {
            "date": "2026-12-13",
            "target": target,
            "listed": [r["id"] for r in waiting_recs],
            "team": [team_rec["id"]],
            "closed": [closed_rec["id"]],
            "posted_at": now.isoformat(),
            "dashboard_links": True,
        }
        blocks, text, _ = digest.render(st, all_recs)
        assert len(blocks) <= cards.BLOCKS_MAX
        assert f"<@{expected_user}>" in text

        texts = _texts(blocks)
        joined = "\n".join(texts)
        assert queue_link in texts[1]
        overflow_lines = [t for t in texts if "…and " in t]
        assert len(overflow_lines) == 1
        assert queue_link in overflow_lines[0]
        assert "waiting on you (plus 1 with your team, 1 closed)" in overflow_lines[0]
        assert "<https://example.slack.com/archives/" in joined
        assert "|CJ-3000>" in joined
        assert "<https://pods.cratejoy.com/thing/CJ-3000|Open on dashboard>" in joined
        assert LINKED_FOOTER in joined
        assert UNLINKED_FOOTER not in joined


def test_digest_settled_team_closed_and_wrong_prefix_handling(tmp_path, monkeypatch):
    cfg_path = _write_cratejoy_like_config(tmp_path, enabled=True)
    monkeypatch.setattr(config, "CONFIG", cfg_path)
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    now = datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    settled = _rec("CJ-4001", status="approved", now=now, thread_ts="1797104001.000100")
    team_rec = _rec("CJ-4002", handed=True, now=now, thread_ts="1797104002.000100")
    closed = _rec("CJ-4003", status="expired", now=now, thread_ts="1797104003.000100")
    wrong_prefix = _rec("AP-9999", status="pending", now=now, thread_ts="1797109999.000100")

    st = {
        "date": "2026-12-13",
        "listed": ["CJ-4001", "AP-9999"],
        "team": ["CJ-4002"],
        "closed": ["CJ-4003"],
        "posted_at": now.isoformat(),
        "dashboard_links": True,
    }
    blocks, _, _ = digest.render(st, [settled, team_rec, closed, wrong_prefix])
    assert len(blocks) <= cards.BLOCKS_MAX
    joined = "\n".join(_texts(blocks))

    for cid in ("CJ-4001", "CJ-4002", "CJ-4003"):
        assert f"|{cid}>" in joined
        assert f"<https://pods.cratejoy.com/thing/{cid}|Open on dashboard>" in joined
    assert "|AP-9999>" in joined
    assert "AP-9999|Open on dashboard" not in joined
    assert "/thing/AP-9999" not in joined


def test_deputy_summary_preserves_unlinked_and_linked_cards_with_dashboard_links(tmp_path, monkeypatch):
    cfg_path = _write_cratejoy_like_config(tmp_path, enabled=True)
    monkeypatch.setattr(config, "CONFIG", cfg_path)
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    now = datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    linked_yes = _rec("CJ-5001", now=now, thread_ts="1797105001.000100", approved_by_deputy=True)
    unlinked_yes = _rec("CJ-5002", now=now, thread_ts=None, approved_by_deputy=True)
    team_sent = _rec("CJ-5003", now=now, thread_ts="1797105003.000100", handed=True)

    blocks, _ = digest.summary(
        {"live": True, "reach": {"agent": "Exec pod · approver"}},
        now - timedelta(days=1),
        [linked_yes, unlinked_yes, team_sent],
        until=now,
    )
    assert len(blocks) <= cards.BLOCKS_MAX
    joined = "\n".join(_texts(blocks))

    assert "|CJ-5001>" in joined
    assert "<https://pods.cratejoy.com/thing/CJ-5001|Open on dashboard>" in joined
    assert "• CJ-5002 " in joined
    assert "|CJ-5002>" not in joined
    assert "<https://pods.cratejoy.com/thing/CJ-5002|Open on dashboard>" in joined
    assert "|CJ-5003>" in joined
    assert "<https://pods.cratejoy.com/thing/CJ-5003|Open on dashboard>" in joined


def test_waiting_queue_url_config_guards_and_empty_list(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    for kwargs in (
        {"enabled": False},
        {"enabled": True, "extra": {"public_record_url": "http://pods.cratejoy.com"}},
        {"enabled": True, "extra": {"id_prefix": ""}},
    ):
        cfg_path = _write_cratejoy_like_config(tmp_path, **kwargs)
        monkeypatch.setattr(config, "CONFIG", cfg_path)
        assert cards.waiting_queue_url() is None

    cfg_path = _write_cratejoy_like_config(tmp_path, enabled=True, extra={"public_record_url": "https://pods.cratejoy.com/"})
    monkeypatch.setattr(config, "CONFIG", cfg_path)
    assert cards.waiting_queue_url() == "https://pods.cratejoy.com/approvals/waiting"

    now = datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    st = {"date": "2026-12-13", "listed": [], "team": [], "closed": [], "posted_at": now.isoformat(), "dashboard_links": True}
    blocks, _, _ = digest.render(st, [])
    assert "Open all waiting on dashboard" not in "\n".join(_texts(blocks))
