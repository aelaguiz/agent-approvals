"""Closed-loop 1-tap Founder Undo / Train policy proposal builder (I-1361 / PL-1500 Step 3.1).

Turns a 1-tap Undo (on an auto-approved card / morning digest) or Train (on a NEEDS_HUMAN card)
into:
1. An in-place deepened POL-* diff (tightening `other_edge` on Undo or deepening `allow_when` /
   proposing a new POL-* candidate on Train — never silently duplicating an existing rule).
2. A golden-corpus replay summary (via `scripts/replay_auto_approval_golden.py` when available,
   or a caller-supplied replay runner in tests).
3. A ready-to-submit AP-* proposal card payload + formatted Slack thread note.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


def _default_replay_script() -> Path | None:
    env_repo = os.environ.get("POD_DASHBOARD_REPO", "").strip()
    candidates = []
    if env_repo:
        candidates.append(Path(env_repo) / "scripts/replay_auto_approval_golden.py")
    candidates.append(Path.home() / "workspace/pod-dashboard/scripts/replay_auto_approval_golden.py")
    for p in candidates:
        if p.is_file():
            return p
    return None


def run_golden_replay(proposal: dict, *, script: Path | None = None) -> dict:
    """Run the 32-case golden-corpus replay harness if available; returns a structured summary."""
    target = script if script is not None else _default_replay_script()
    if not target or not target.is_file():
        return {"ran": False, "passed": None, "total": None, "false_auto": None, "note": "replay harness not installed on this host"}
    try:
        proc = subprocess.run(
            ["python3", str(target), "--json"],
            cwd=str(target.parent.parent),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ran": False, "passed": None, "total": None, "false_auto": None, "note": f"replay unavailable: {exc}"}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"ran": False, "passed": None, "total": None, "false_auto": None, "note": (proc.stderr or proc.stdout).strip()[:200] or f"exit {proc.returncode}"}
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return {"ran": True, "passed": None, "total": None, "false_auto": None, "note": proc.stdout.strip()[:200]}
    return {
        "ran": True,
        "passed": data.get("passed"),
        "total": data.get("total"),
        "false_auto": data.get("false_auto", 0),
        "note": data.get("summary") or "ok",
    }


def build_policy_diff_proposal(
    rec: dict,
    *,
    kind: str,
    reason: str,
    pol_id: str | None = None,
    pol_version: int | None = None,
    replay_runner=None,
) -> dict:
    """Build an in-place deepened POL-* diff, run golden-corpus replay, and return a ready AP-* proposal."""
    if kind not in ("undo", "train"):
        raise ValueError(f"Unsupported policy training kind: {kind!r}")
    reason = " ".join((reason or "").split()).strip()
    card_id = rec["id"]
    card_title = " ".join(str(rec.get("title") or "").split())[:140]
    if kind == "undo":
        if pol_id is None and pol_version is None:
            decision = rec.get("decision") or {}
            pol_id, pol_version = decision.get("pol_id"), decision.get("pol_version")
        target_label = f"{pol_id} v{pol_version}" if pol_id and pol_version else (pol_id or "auto-approval policy")
        diff_lines = [
            f"Target: {target_label} (demoted_paused immediately on 1-strike Undo)",
            f"Turning case: {card_id} — {card_title}",
            f"+ other_edge: {reason}",
            f"+ must_ask_example: {card_id} ({reason})",
            "Action: tighten existing policy in place (never create a duplicate POL-*) and reactivate only when the founder approves that change.",
        ]
        proposal_title = f"Tighten {pol_id or 'auto-approval policy'} after {card_id} Undo"
        cli_hint = (
            f'pd policy set {pol_id} --turning-edge "<revised boundary>"'
            if pol_id else "pd policy list"
        )
    else:
        target_label = f"{pol_id} v{pol_version}" if pol_id and pol_version else f"candidate POL-* from {card_id}"
        diff_lines = [
            f"Target: {target_label} (NEEDS_HUMAN training from {card_id})",
            f"Source case: {card_id} — {card_title}",
            f"+ allow_when / edge: {reason}",
            f"+ example: {card_id}",
            "Action: deepen existing matching POL-* in place (or mint new POL-* if none fits) within the scope the founder approves for this policy.",
        ]
        proposal_title = f"Train deputy policy from {card_id}"
        cli_hint = (
            f'pd policy set {pol_id} --intuition "<full revised policy>" --agreed-in "<card>"'
            if pol_id else 'pd policy new --title "<policy title>" --intuition "<full policy>"'
        )

    proposal = {
        "kind": kind,
        "card_id": card_id,
        "pol_id": pol_id,
        "pol_version": pol_version,
        "reason": reason,
        "diff_lines": diff_lines,
        "cli_hint": cli_hint,
        "ap_card": {
            "type": "content",
            "about": pol_id or card_id,
            "title": proposal_title,
            "why": f"Closed-loop 1-tap founder {kind} on {card_id}: {reason}",
            "body": "\n".join(diff_lines),
        },
    }
    runner = replay_runner if replay_runner is not None else run_golden_replay
    replay = runner(proposal)
    proposal["replay"] = replay
    if replay.get("ran") and replay.get("total") is not None:
        replay_line = f"Golden-corpus replay: {replay.get('passed')}/{replay.get('total')} passed (FALSE_AUTO={replay.get('false_auto', 0)})."
    else:
        replay_line = f"Golden-corpus replay: {replay.get('note') or 'skipped'}."
    proposal["ap_card"]["body"] = "\n".join(diff_lines + ["", replay_line])
    proposal["thread_text"] = "\n".join([
        f"*Closed-loop policy proposal ({kind}) for {card_id}:*",
        *[f"• {line}" for line in diff_lines],
        f"• {replay_line}",
        "• To enable auto-approval or change an active policy’s intuition, use `--agreed-in` with the ID "
        "of the card where the founder approved that policy change. The example that prompted training "
        "doesn’t grant that authority.",
        f"• `{cli_hint}`",
    ])
    return proposal
