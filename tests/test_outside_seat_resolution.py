"""Regression tests for Wave 8 [outside] seat resolution (e.g. machine-steward on Mini 5)."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from approvals import pods, reach


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "workspace" / "psbrain"
    (repo / "pods" / "system").mkdir(parents=True)
    (repo / "pods" / "core").mkdir(parents=True)
    (repo / "pods" / "core-dev").mkdir(parents=True)
    pod_cmd = repo / "pod"
    pod_cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    pod_cmd.chmod(pod_cmd.stat().st_mode | stat.S_IXUSR)
    (repo / "pod.toml").write_text(
        '[outside]\n'
        'machine-steward = { host = "mini-5", seat = "system-machine-steward" }\n'
        'qa-helper = { host = "mini-5", seat = "core-dev-qa-helper" }\n',
        encoding="utf-8",
    )
    return repo, pod_cmd


def test_command_and_here_resolve_outside_seat_from_pod_toml(monkeypatch, tmp_path):
    _, pod_cmd = _make_repo(tmp_path)
    steward_dir = tmp_path / "pod-homes" / "outside" / "machine-steward"
    steward_dir.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("POD_HOMES_DIR", raising=False)
    monkeypatch.setattr(pods, "_known_companies", lambda: set())
    monkeypatch.setattr(pods.config, "ROOT", tmp_path / ".approvals-empty")

    found = pods.command(steward_dir)
    assert found is not None
    assert Path(found[0]).resolve() == pod_cmd.resolve()
    assert found[1] == "system"
    assert Path(found[2]).resolve() == steward_dir.resolve()

    # Longest-prefix pod match: core-dev beats core.
    qa_dir = tmp_path / "pod-homes" / "outside" / "qa-helper"
    qa_dir.mkdir(parents=True)
    found_qa = pods.command(qa_dir)
    assert found_qa is not None
    assert found_qa[1] == "core-dev"

    # On Mini 5, `pod list` does not show system pod tabs locally; here() still resolves (system, machine-steward).
    monkeypatch.chdir(steward_dir)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-steward-1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setenv("HERDR_SESSION", "main")
    monkeypatch.delenv("APPROVALS_FROM", raising=False)
    monkeypatch.setattr(pods, "listed", lambda _cmd, _hs=None: {})
    pods.here.cache_clear()
    try:
        seat = pods.here()
        assert seat == {
            "pod_command": str(pod_cmd.resolve()),
            "herdr_session": "main",
            "pod": "system",
            "copy": "machine-steward",
        }
        me = reach.capture()
        assert me["agent"] == "system-machine-steward"
        assert me["seat"] == seat
    finally:
        pods.here.cache_clear()


def test_now_finds_outside_seat_session_that_pod_list_never_shows(monkeypatch, tmp_path):
    """AP-5985, Dec 8, 2026: `./pod list` never lists an [outside] seat, so its answers waited as "nothing is running
    in its tab" and then went to the pod's lead. The live session in the seat's home folder is the seat."""
    _, pod_cmd = _make_repo(tmp_path)
    steward_dir = tmp_path / "pod-homes" / "outside" / "machine-steward"
    steward_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(pods, "listed", lambda _cmd, _hs=None: {})
    live = {"claude": [(111, "sess-other", str(tmp_path)), (222, "sess-steward", str(steward_dir))]}
    monkeypatch.setattr(pods.transcripts, "live_sessions", lambda runtime: live.get(runtime, []))
    from approvals import router
    monkeypatch.setattr(router, "find_pane_for_pid", lambda pid, first=None, run=None: ("pods", f"wE:p{pid}"))
    seat = {"pod_command": str(pod_cmd.resolve()), "herdr_session": "pods", "pod": "system", "copy": "machine-steward"}
    assert pods.now(seat) == ("sess-steward", "wE:p222")
    # A pod seat that isn't an outside seat still reads as nothing running when ./pod list doesn't show it.
    assert pods.now(dict(seat, copy="lead")) is None
    # Nothing running in the outside seat's folder: nothing found.
    live["claude"] = [(111, "sess-other", str(tmp_path))]
    assert pods.now(seat) is None
