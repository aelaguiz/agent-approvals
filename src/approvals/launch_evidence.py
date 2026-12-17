"""Observe the native child of a direct cold read outside AI Manager."""
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4


SESSION = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
PARENTS = (("claude", "CLAUDE_CODE_SESSION_ID"), ("claude", "CLAUDE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"),
           ("agy", "ANTIGRAVITY_CONVERSATION_ID"))


def _read_local(file, limit):
    fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or not 0 < info.st_size <= limit):
            return None
        data = source.read(limit + 1)
        return json.loads(data) if 0 < len(data) <= limit else None


def _claude_session(pid, state, started):
    try:
        native = _read_local(state / "sessions" / f"{pid}.json", 4096)
        session = native.get("sessionId", "")
        native_start = native.get("startedAt")
        if native.get("pid") == pid and isinstance(native_start, int) and started <= native_start <= time.time() * 1000:
            if isinstance(session, str) and SESSION.fullmatch(session):
                return session.lower(), {}
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return None


def _writable_codex_files(pid):
    if sys.platform == "darwin":
        output = subprocess.check_output(["/usr/sbin/lsof", "-nPb", "-a", "-p", str(pid), "-F0pRfatDin"],
                                         timeout=1.5, stderr=subprocess.DEVNULL, text=True)
        process, *files = output.split("\0\n")
        if {f"p{pid}", f"R{os.getpid()}"} <= set(process.split("\0")):
            for entry in files:
                fields = {field[0]: field[1:] for field in entry.split("\0") if field}
                if fields.get("f", "").isdigit() and fields.get("a") in {"w", "u"} and fields.get("t") == "REG":
                    yield Path(fields["n"]), Path(fields["n"]), int(fields["D"], 16), int(fields["i"])
    elif sys.platform.startswith("linux"):
        proc = Path(f"/proc/{pid}")
        if re.search(rf"^PPid:\s+{os.getpid()}$", (proc / "status").read_text(), re.M):
            for fd in (proc / "fd").iterdir():
                try:
                    target = fd.readlink()
                    flags = re.search(r"^flags:\s+([0-7]+)$", (proc / "fdinfo" / fd.name).read_text(), re.M)
                    info = fd.stat()
                    if target.suffix == ".jsonl" and flags and (int(flags[1], 8) & os.O_ACCMODE) != os.O_RDONLY:
                        yield target, fd, info.st_dev, info.st_ino
                except OSError:
                    continue


def _codex_session(pid, state, started, directory):
    results = {}
    prefix = (state / "sessions").resolve()
    for name, handle, device, inode in _writable_codex_files(pid):
        match = re.fullmatch(r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl", name.name)
        if not (name.is_relative_to(prefix) and match and SESSION.fullmatch(match[1])):
            continue
        try:
            # Linux follows the verified process's /proc FD; on macOS lsof
            # gives a filename, so open it without following a symlink.
            flags = os.O_RDONLY | os.O_NONBLOCK
            if handle == name:
                flags |= os.O_NOFOLLOW
            with os.fdopen(os.open(handle, flags), "rb") as source:
                info = os.fstat(source.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or (info.st_dev, info.st_ino) != (device, inode)):
                    continue
                line = source.readline(1024 * 1024)
                if not line.endswith(b"\n"):
                    continue
                header = json.loads(line)
            native = header.get("payload", {})
            timestamp = datetime.fromisoformat(native.get("timestamp", ""))
            if not timestamp.tzinfo:
                continue
            created = timestamp.timestamp() * 1000
            if (header.get("type") == "session_meta" and native.get("id") == match[1] and directory == native.get("cwd")
                    and started <= created <= time.time() * 1000
                    and not any(native.get(key) for key in ("parent_thread_id", "forked_from_id"))):
                results[name, device, inode] = match[1].lower(), {"file_id": f"{device}:{inode}", "rollout_stem": name.stem}
        except (OSError, ValueError, OverflowError, AttributeError, TypeError, RecursionError):
            continue
    return next(iter(results.values())) if len(results) == 1 else None


def _observe(stop, pid, runtime, directory, env, started):
    home = Path.home()
    try:
        host = (home / ".devcluster/machine").read_text().strip()
    except OSError:
        return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", host):
        return
    state_key, binding = ("CLAUDE_CONFIG_DIR", "claude_process_session") if runtime == "claude" else ("CODEX_HOME", "codex_rollout_fd")
    state = (Path(directory) / Path(env.get(state_key) or (home / f".{runtime}")).expanduser()).resolve()
    directory = str(Path(directory).resolve())
    parents = {(family, env[key].lower()) for family, key in PARENTS if SESSION.fullmatch(env.get(key, ""))}
    launch = str(uuid4())

    def stamp(seconds):
        return datetime.fromtimestamp(seconds, UTC).isoformat()

    while not stop.is_set():
        try:
            observed = (_claude_session(pid, state, started) if runtime == "claude"
                        else _codex_session(pid, state, started, directory))
            if observed:
                session, native = observed
                record = {"session_id": session, "runtime": runtime, "launch_id": launch, "host": host,
                          "fleet_host": True, "binding_evidence": binding, "launch_kind": "approvals_cold_read",
                          "launch_mode": "headless", "operation": "start", "terminal": False,
                          "launched_at": stamp(started / 1000), "recorded_at": stamp(time.time()),
                          "owner_declared": bool(env.get("PD_OWNER_COMPANY")), **native}
                company = env.get("PD_OWNER_COMPANY", "")
                if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", company):
                    record["owner_company"] = company
                if len(parents) == 1:
                    parent_runtime, parent = next(iter(parents))
                    if parent != session:
                        record.update(parent_session_id=parent, parent_runtime=parent_runtime,
                                      parent_host=host, parent_source="launcher")
                elif len(parents) > 1:
                    record["parent_conflict"] = True
                folder = home / ".aimgr/session-owners" / runtime / "launch-evidence" / session
                folder.mkdir(mode=0o700, exist_ok=True, parents=True)
                temporary = folder / f".{launch}.tmp"
                try:
                    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                        json.dump(record, output)
                    os.link(temporary, folder / f"{launch}.json")
                finally:
                    temporary.unlink(missing_ok=True)
                return
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
        stop.wait(0.2)


def run_direct(command, *, cwd, input_text, env, timeout):
    started = time.time_ns() // 1_000_000
    stop = Event()
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, cwd=cwd, env=env) as child:
        try:
            Thread(target=_observe, args=(stop, child.pid, command[0], cwd, env, started), daemon=True).start()
        except RuntimeError:
            pass
        try:
            stdout, stderr = child.communicate(input_text, timeout=timeout)
        except BaseException:
            child.kill()
            child.wait()
            raise
        finally:
            stop.set()
        return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
