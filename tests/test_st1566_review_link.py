"""ST-1566: Direct plain dashboard review link near the top of normal Slack card renders."""
import json

from approvals import cards, config


def _rec(rid="CJ-2018", status="pending", *, part_of="I-28", versions=1, extra_sections=0):
    card = {
        "title": "Fix Slack approval fallback",
        "approves": "shipping the direct review link",
        "facts": [["Scope", "Direct authenticated dashboard link"]],
        "type": "account",
    }
    if part_of is not None:
        card["part_of"] = part_of
    if extra_sections:
        card["sections"] = [{"title": f"Section {i}", "lines": [f"Line {i}"]} for i in range(extra_sections)]
    vs = [{"n": i, "card": dict(card)} for i in range(1, versions + 1)]
    rec = {
        "id": rid,
        "agent": "system-dashboard-engineer",
        "status": status,
        "deadline": "2026-12-15T18:00:00+00:00",
        "link": "https://example.slack.com/archives/C1/p1",
        "versions": vs,
    }
    if status == "approved":
        rec["decision"] = {"verdict": "approved", "at": "2026-12-13T09:00:00+00:00", "by": "U1"}
    return rec


def _write_settings(data):
    base = {"channel": "C1", "approver": "U1", "approver_name": "Amir"}
    base.update(data)
    config.CONFIG.write_text(json.dumps(base))


def _block_texts(blocks):
    out = []
    for b in blocks:
        if b.get("type") == "context":
            out.append(" ".join(e.get("text", "") for e in b.get("elements") or []))
        elif b.get("type") == "section":
            out.append((b.get("text") or {}).get("text", ""))
        elif b.get("type") == "header":
            out.append((b.get("text") or {}).get("text", ""))
    return out


def test_review_link_on_full_final_compact_also_and_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG", tmp_path / "config.json")
    _write_settings({
        "public_record_url": "https://pods.cratejoy.com/",
        "id_prefix": "CJ",
        "dashboard_review_links": True,
    })
    expected = "<https://pods.cratejoy.com/thing/CJ-2018|Open on dashboard>"

    # Full open card (with frame_line: attached near top at block index 1, zero extra blocks)
    rec = _rec()
    blocks = cards.card_blocks(rec, 1, "open")
    assert blocks[1]["type"] == "context"
    assert expected in blocks[1]["elements"][0]["text"]
    assert len(blocks) <= cards.BLOCKS_MAX

    # Full open card without frame_line: inserted right below header at block index 1
    rec_noframe = _rec(part_of=None)
    blocks_nf = cards.card_blocks(rec_noframe, 1, "open")
    assert blocks_nf[1]["type"] == "context"
    assert expected in blocks_nf[1]["elements"][0]["text"]

    # Modal view omits the review link
    view_blocks = cards.card_blocks(rec, 1, "view")
    assert all(expected not in t for t in _block_texts(view_blocks))

    # Closed / final card keeps the review link near the top
    closed = _rec(status="approved")
    final_blocks = cards.card_blocks(closed, 1, "final")
    assert final_blocks[1]["type"] == "context"
    assert expected in final_blocks[1]["elements"][0]["text"]

    # Compact thread card (open & closed) keeps the review link at the top
    small_open = cards.small_blocks(rec)
    assert expected in small_open[0]["elements"][0]["text"]
    small_closed = cards.small_blocks(closed)
    assert expected in small_closed[1]["elements"][0]["text"]

    # Teammate / also card (open & closed) includes the review link
    send = {"name": "Dan", "user": "U2", "version": 1, "sent_at": "2026-12-13T09:00:00+00:00", "why": "check"}
    also_open = cards.also_blocks(rec, send)
    assert any(expected in t for t in _block_texts(also_open)[:3])
    also_closed = cards.also_blocks(closed, send)
    assert any(expected in t for t in _block_texts(also_closed))

    # Version changes: v1 replaced and v2 open both point to the same version-independent approval URL
    v2_rec = _rec(versions=2)
    replaced = cards.card_blocks(v2_rec, 1, "replaced")
    assert any(expected in t for t in _block_texts(replaced))
    v2_open = cards.card_blocks(v2_rec, 2, "open")
    assert expected in v2_open[1]["elements"][0]["text"]


def test_review_url_strict_id_prefix_and_opt_in_gating(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG", tmp_path / "config.json")

    # Default-off: even with https public_record_url and matching prefix, no link unless opted in
    _write_settings({"public_record_url": "https://pods.cratejoy.com", "id_prefix": "CJ"})
    assert cards.review_url(_rec(rid="CJ-2018")) is None
    assert all("Open on dashboard" not in t for t in _block_texts(cards.card_blocks(_rec(rid="CJ-2018"), 1, "open")))

    # Opted in with CJ prefix: strict 1..12 ASCII digit ID check matching destination
    _write_settings({
        "public_record_url": "https://pods.cratejoy.com",
        "id_prefix": "CJ",
        "dashboard_review_links": True,
    })
    assert cards.review_url(_rec(rid="CJ-2018")) == "https://pods.cratejoy.com/thing/CJ-2018"
    for bad in ("CJ-bad", "CJ-2018/other", "CJ-2018?action=yes", "CJ-", "CJ-1234567890123", "CJ-٢٠١٨", "AP-2018"):
        assert cards.review_url(_rec(rid=bad)) is None, f"should reject {bad!r}"

    # Empty or missing id_prefix -> rejected even when opted in
    _write_settings({
        "public_record_url": "https://pods.cratejoy.com",
        "id_prefix": "",
        "dashboard_review_links": True,
    })
    assert cards.review_url(_rec(rid="AP-2018")) is None
    assert cards.review_url(_rec(rid="CJ-2018")) is None

    # Unset public_record_url with internal record_url -> omitted cleanly
    _write_settings({
        "record_url": "http://web.process.cj-pods.internal:8477",
        "id_prefix": "AP",
        "dashboard_review_links": True,
    })
    assert cards.review_url(_rec(rid="AP-9999")) is None

    # Non-HTTPS public_record_url -> omitted cleanly
    _write_settings({
        "public_record_url": "http://pods.example.test",
        "id_prefix": "AP",
        "dashboard_review_links": True,
    })
    assert cards.review_url(_rec(rid="AP-9999")) is None


def test_legacy_noframe_card_at_50_block_cap_never_exceeds_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG", tmp_path / "config.json")
    # Build a legacy no-frame card that lands at exactly BLOCKS_MAX (50) without review links.
    _write_settings({"public_record_url": "https://pods.cratejoy.com", "id_prefix": "CJ", "dashboard_review_links": False})
    n_sections = next(
        k for k in range(1, 50)
        if len(cards.card_blocks(_rec(part_of=None, extra_sections=k), 1, "open")) == cards.BLOCKS_MAX
    )
    rec = _rec(part_of=None, extra_sections=n_sections)
    assert len(cards.card_blocks(rec, 1, "open")) == cards.BLOCKS_MAX

    # Enabling dashboard_review_links must keep len(blocks) <= BLOCKS_MAX AND preserve the link.
    _write_settings({"public_record_url": "https://pods.cratejoy.com", "id_prefix": "CJ", "dashboard_review_links": True})
    blocks = cards.card_blocks(rec, 1, "open")
    assert len(blocks) <= cards.BLOCKS_MAX
    expected = "<https://pods.cratejoy.com/thing/CJ-2018|Open on dashboard>"
    assert any(expected in t for t in _block_texts(blocks))
