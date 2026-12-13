"""ST-1568: Direct dashboard card & waiting-queue links in morning digests and deputy summaries."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from approvals import cards, config, digest, slackapi

CT = ZoneInfo("America/Chicago")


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
    }
    blocks, _, _ = digest.render(st, records)
    joined = "\n".join(_texts(blocks))
    assert "Open on dashboard" not in joined
    assert "Open all waiting on dashboard" not in joined
    assert "/thing/" not in joined
    assert "/approvals/waiting" not in joined
    assert cards.waiting_queue_url() is None

    # Deputy summary also emits zero dashboard links when off
    dep = [_rec("CJ-2100", now=now, approved_by_deputy=True)]
    sblocks, _ = digest.summary({"live": True, "reach": {"agent": "Exec pod · approver"}}, now - timedelta(days=1), dep, until=now)
    sjoined = "\n".join(_texts(sblocks))
    assert "Open on dashboard" not in sjoined
    assert "/thing/" not in sjoined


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
        }
        blocks, text, _ = digest.render(st, all_recs)
        assert len(blocks) <= cards.BLOCKS_MAX
        assert f"<@{expected_user}>" in text

        texts = _texts(blocks)
        joined = "\n".join(texts)
        # Subtitle includes queue link
        assert queue_link in texts[1]
        # Overflow line includes queue link
        overflow_lines = [t for t in texts if "…and " in t]
        assert len(overflow_lines) == 1
        assert queue_link in overflow_lines[0]
        # Named waiting cards preserve Slack permalink AND add dashboard link
        assert "<https://example.slack.com/archives/" in joined
        assert "|CJ-3000>" in joined
        assert "<https://pods.cratejoy.com/thing/CJ-3000|Open on dashboard>" in joined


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
    }
    blocks, _, _ = digest.render(st, [settled, team_rec, closed, wrong_prefix])
    assert len(blocks) <= cards.BLOCKS_MAX
    joined = "\n".join(_texts(blocks))

    for cid in ("CJ-4001", "CJ-4002", "CJ-4003"):
        assert f"|{cid}>" in joined
        assert f"<https://pods.cratejoy.com/thing/{cid}|Open on dashboard>" in joined
    # Wrong-prefix card keeps Slack permalink, emits no dashboard link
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

    # Linked card has Slack permalink + dashboard link
    assert "|CJ-5001>" in joined
    assert "<https://pods.cratejoy.com/thing/CJ-5001|Open on dashboard>" in joined
    # Unlinked card (B-258) stays plain CJ-5002 (no Slack permalink) AND still gets its direct dashboard link
    assert "• CJ-5002 " in joined
    assert "|CJ-5002>" not in joined
    assert "<https://pods.cratejoy.com/thing/CJ-5002|Open on dashboard>" in joined
    # Team summary line keeps Slack permalink + dashboard link
    assert "|CJ-5003>" in joined
    assert "<https://pods.cratejoy.com/thing/CJ-5003|Open on dashboard>" in joined


def test_waiting_queue_url_config_guards_and_empty_list(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    _stub_slack_url(monkeypatch)

    # False / http / empty prefix all return None
    for kwargs in (
        {"enabled": False},
        {"enabled": True, "extra": {"public_record_url": "http://pods.cratejoy.com"}},
        {"enabled": True, "extra": {"id_prefix": ""}},
    ):
        cfg_path = _write_cratejoy_like_config(tmp_path, **kwargs)
        monkeypatch.setattr(config, "CONFIG", cfg_path)
        assert cards.waiting_queue_url() is None

    # Valid config returns exact path without trailing slash
    cfg_path = _write_cratejoy_like_config(tmp_path, enabled=True, extra={"public_record_url": "https://pods.cratejoy.com/"})
    monkeypatch.setattr(config, "CONFIG", cfg_path)
    assert cards.waiting_queue_url() == "https://pods.cratejoy.com/approvals/waiting"

    # Empty waiting list does not attach "Open all waiting on dashboard" to subtitle
    now = datetime(2026, 12, 13, 8, 0, tzinfo=CT)
    st = {"date": "2026-12-13", "listed": [], "team": [], "closed": [], "posted_at": now.isoformat()}
    blocks, _, _ = digest.render(st, [])
    assert "Open all waiting on dashboard" not in "\n".join(_texts(blocks))
