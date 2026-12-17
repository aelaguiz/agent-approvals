import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from approvals.launch_evidence import _claude_session, run_direct


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("conflicting_parent", [False, True])
def test_actual_child_id_is_observed_without_changing_native_command(runtime, conflicting_parent, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".devcluster").mkdir(parents=True)
    (home / ".devcluster" / "machine").write_text("m5\n")
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    session = str(uuid4())
    fake_runtime = tmp_path / runtime
    fake_runtime.write_text(f"#!{sys.executable}\n" + '''
import datetime
import json
import os
import pathlib
import sys
import time
runtime = pathlib.Path(sys.argv[0]).name
home = pathlib.Path.home()
session = os.environ["TEST_SESSION"]
assert sys.argv[1:] == ["one", "two"]
assert sys.stdin.read() == "the brief"
if runtime == "claude":
    directory = home / ".claude" / "sessions"
    directory.mkdir(parents=True)
    (directory / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": session, "startedAt": time.time_ns() // 1000000}))
else:
    directory = home / ".codex" / "sessions"
    directory.mkdir(parents=True)
    stream = (directory / f"rollout-2026-12-12T00-00-00-{session}.jsonl").open("w")
    stream.write(json.dumps({"type": "session_meta", "payload": {"timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                     "id": session, "cwd": os.getcwd()}}) + "\\n")
    stream.flush()
time.sleep(1)
print("response")
''')
    fake_runtime.chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(home), "TEST_SESSION": session,
           "PD_OWNER_COMPANY": "example", "CODEX_THREAD_ID": str(uuid4())}
    if conflicting_parent:
        env["CLAUDE_CODE_SESSION_ID"] = str(uuid4())
    command = [runtime, "one", "two"]
    result = run_direct(command, cwd=str(workdir), input_text="the brief", env=env, timeout=5)
    assert result.args == command and result.returncode == 0 and result.stdout == "response\n" and result.stderr == ""
    files = list((home / ".aimgr/session-owners" / runtime / "launch-evidence" / session).glob("*.json"))
    assert len(files) == 1
    proof = json.loads(files[0].read_text())
    assert proof["session_id"] == session and proof["runtime"] == runtime and proof["host"] == "m5"
    assert proof["launch_kind"] == "approvals_cold_read"
    if conflicting_parent:
        assert proof["parent_conflict"] is True and "parent_session_id" not in proof
    else:
        assert proof["parent_session_id"] == env["CODEX_THREAD_ID"]
    assert (files[0].stat().st_mode & 0o777) == 0o600
    assert ("file_id" in proof) == (runtime == "codex")


def test_claude_session_rejects_stale_clock_and_extra_data(tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    pid = os.getpid()
    path = folder / f"{pid}.json"
    data = json.dumps({"pid": pid, "sessionId": str(uuid4()), "startedAt": 2})
    path.write_text(data)
    assert _claude_session(pid, tmp_path, 3) is None
    path.write_text(data + "\n{}")
    assert _claude_session(pid, tmp_path, 1) is None
    path.write_text(data + "\n" + " " * 4096)
    assert _claude_session(pid, tmp_path, 1) is None
