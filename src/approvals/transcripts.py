"""Finding agent transcripts and live agent sessions on this machine."""
import ctypes
import glob
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from . import store

HOME = Path.home()
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
AGY_USER_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
CODEX_ROLLOUT_RE = re.compile(r"(.*rollout-[^/\n]*?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl)$")
AGY_SESSION_RES = (
    re.compile(r"antigravity-cli/presence/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.lock$"),
    re.compile(r"antigravity-cli/conversations/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.db"),
)
_CODEX_NON_INTERACTIVE = {
    "exec", "e", "review", "login", "logout", "mcp", "plugin", "app-server", "remote-control", "app",
    "completion", "update", "doctor", "sandbox", "debug", "apply", "a", "queue", "archive", "delete",
    "migrate-rollouts", "migrate-nfs-db", "unarchive", "cloud", "exec-server", "features", "help",
}
_CODEX_VALUE_FLAGS = {
    "-c", "--config", "-m", "--model", "-p", "--profile", "-C", "--cd", "-s", "--sandbox",
    "-a", "--ask-for-approval", "-i", "--image", "--add-dir", "--local-provider", "--enable", "--disable",
}
_AGY_NON_INTERACTIVE_FLAGS = {"-p", "--print", "--prompt"}
_AGY_NON_INTERACTIVE_SUBS = {
    "acp", "agent", "agents", "changelog", "help", "install", "mcp", "mic-serve", "models",
    "plugin", "plugins", "remote-control", "update",
}
_AGY_VALUE_FLAGS = {
    "--add-dir", "--agent", "--conversation", "--effort", "-i", "--prompt-interactive", "--input-format",
    "--json-schema", "--log-file", "--mode", "--model", "--output-format", "--print-timeout", "--project", "--settings",
}


def claude_config_dirs():
    dirs = [HOME / ".claude"] + [Path(p) for p in glob.glob(str(HOME / ".aimgr/claude-homes/*/.claude"))]
    return [d for d in dirs if d.is_dir()]


def claude_transcript(session_id):
    """Newest file for a Claude session id across every account home."""
    hits = []
    for d in claude_config_dirs():
        for path in glob.glob(str(d / "projects" / "*" / f"{session_id}.jsonl")):
            try:
                hits.append((os.path.getmtime(path), path))
            except FileNotFoundError:
                continue
    return max(hits)[1] if hits else None


def codex_transcript(thread_id):
    hits = glob.glob(str(HOME / ".codex/sessions/*/*/*" / f"rollout-*{thread_id}.jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


def agy_brain_dirs():
    dirs = [HOME / ".gemini/antigravity-cli/brain"]
    dirs += [Path(p) for p in glob.glob(str(HOME / ".aimgr/agy/*/home/.gemini/antigravity-cli/brain"))]
    return [d for d in dirs if d.is_dir()]


def agy_transcript(conversation_id):
    if not conversation_id or "/" in conversation_id or "\\" in conversation_id or conversation_id in (".", ".."):
        return None
    logs = [d / conversation_id / ".system_generated/logs" for d in agy_brain_dirs()]
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        hits = [d / name for d in logs if (d / name).is_file()]
        if hits:
            return str(max(hits, key=os.path.getmtime))
    return None


def transcript(runtime, session_id):
    if not session_id:
        return None
    if runtime == "claude":
        return claude_transcript(session_id)
    if runtime == "codex":
        return codex_transcript(session_id)
    if runtime == "agy":
        return agy_transcript(session_id)
    return None


def _is_external_volume_symlink(path):
    """On macOS, launchd daemons lack TCC RemovableVolumes permission: calling open() on an archived transcript
    symlinked onto /Volumes/<drive>/... blocks __open() indefinitely waiting for a headless GUI prompt, freezing
    the listener's single delivery_worker thread (CJ-1861 / CJ-2183 / CJ-2184, Dec 11, 2026)."""
    if sys.platform != "darwin" or not path:
        return False
    p = str(path)
    if not os.path.islink(p):
        return False
    try:
        return os.path.realpath(p).startswith("/Volumes/")
    except OSError:
        return False


_PIECE = 4 * 1024 * 1024


def contains(path, needle):
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return False
    # In pieces, newest first: a long session's transcript passes 1 GB, and reading it whole left the listener holding
    # 3 GB of a shared Mac's memory (January 1, 2027). What we look for was nearly always typed a moment ago.
    needle, later = needle.encode(), b""
    with open(path, "rb") as f:
        end = f.seek(0, os.SEEK_END)
        while end > 0:
            start = max(0, end - _PIECE)
            f.seek(start)
            piece = f.read(end - start) + later
            if needle in piece:
                return True
            later, end = piece[:len(needle) - 1], start
    return False


def typed(path, ref):
    """Whether the message typed with this ref shows in the transcript. A typed message ends "(ref <ref>)"; the ref's
    six characters alone turn up by chance inside the ids and hashes a long transcript is full of, which marked
    messages delivered that were never typed."""
    return contains(path, f"(ref {ref})")


def claude_session_for_pid(pid):
    """Claude writes <config dir>/sessions/<pid>.json naming the session the process is running."""
    for d in claude_config_dirs():
        p = d / "sessions" / f"{pid}.json"
        if p.exists():
            try:
                rec = json.loads(p.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            if rec.get("pid") == pid and rec.get("sessionId"):
                return rec["sessionId"].lower()
    return None


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def first_user_text(path, limit=400):
    """The first real prompt in a Claude transcript; AI Manager keeps it when it copies a session."""
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("type") != "user" or e.get("isMeta"):
                continue
            text = _text_of((e.get("message") or {}).get("content")).strip()
            if text and not text.startswith("<"):
                return " ".join(text.split())[:limit]
    return None


def opening(path, limit=400):
    """The first prompt and the agent's first reply. A copy AI Manager made of a session carries both word
    for word, except for session ids, which it rewrites everywhere; another run started from the same
    prompt writes its own first reply."""
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return None
    user = agent = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            p = e.get("payload") or {}
            if e.get("type") in ("user", "assistant"):            # Claude Code
                role, content, meta = e["type"], (e.get("message") or {}).get("content"), e.get("isMeta")
            elif p.get("type") == "message":                       # Codex
                role, content, meta = p.get("role"), p.get("content"), False
            elif e.get("type") == "USER_INPUT" and e.get("source") == "USER_EXPLICIT":    # Antigravity
                raw = e.get("content") or ""
                m = AGY_USER_RE.search(raw)
                role, content, meta = "user", (m.group(1) if m else raw), False
            elif e.get("type") == "PLANNER_RESPONSE" and (e.get("content") or "").strip():  # Antigravity
                role, content, meta = "assistant", e.get("content"), False
            else:
                continue
            if meta:
                continue
            text = (_text_of(content) if role != "assistant" or not isinstance(content, list)
                    else " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") in ("text", "output_text"))).strip()
            if isinstance(content, list) and role == "user" and not text:
                text = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "input_text").strip()
            if not text or text.startswith("<"):
                continue
            text = UUID_RE.sub("<id>", " ".join(text.split()))
            if role == "user" and user is None:
                user = text[:limit]
            elif role == "assistant" and user is not None and agent is None:
                agent = text[:limit]
            if user and agent:
                return user, agent
    return None


SUMMARY_RE = re.compile(r"full transcript at:\s*`?(\S+?\.jsonl)")


def continues(path):
    """The session a continued Claude session picks up from, or None for a fresh start. When AI Manager
    carries work into a new session (after a usage limit, for one), the new session opens with a summary
    that names the transcript it continues."""
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("type") != "user" or e.get("isMeta"):
                continue
            if not e.get("isCompactSummary"):
                return None
            m = SUMMARY_RE.search(_text_of((e.get("message") or {}).get("content")))
            prev = Path(m.group(1)).stem if m else None
            return prev if prev and prev != Path(path).stem else None
    return None



def lineage(session_id, depth=12):
    """The Claude sessions this one continues, nearest first."""
    out, seen, sid = [], {session_id}, session_id
    for _ in range(depth):
        prev = continues(claude_transcript(sid))
        if not prev or prev in seen:
            break
        out.append(prev)
        seen.add(prev)
        sid = prev
    return out


def claude_copies(session_id, cwd, request_id=None):
    """The asker under other ids, newest first: moved copies and sessions that continue it, in the same
    work folder."""
    src = claude_transcript(session_id)
    if not src:
        return []
    src_mtime = os.path.getmtime(src)
    slug = cwd.replace("/", "-").replace(".", "-") if cwd else "*"
    found = []
    for d in claude_config_dirs():
        for p in glob.glob(str(d / "projects" / slug / "*.jsonl")):
            if Path(p).stem == session_id or os.path.getmtime(p) <= src_mtime:
                continue
            if is_copy("claude", session_id, Path(p).stem, request_id):
                found.append(p)
    found.sort(key=os.path.getmtime, reverse=True)
    return [Path(p).stem for p in found]


def _moved_copy(runtime, asker, candidate, request_id):
    """AI Manager rewrote the asker's ids when it moved it: same opening word for word, and it holds the request."""
    first = opening(transcript(runtime, asker))
    cand = transcript(runtime, candidate)
    return bool(first) and first == opening(cand) and (not request_id or contains(cand, request_id))


def is_copy(runtime, asker, candidate, request_id):
    """Is `candidate` the asker under another id? Two kinds qualify. A moved copy carries the asker's
    history word for word, so it opens with the same prompt and first reply and holds the request. A
    continuation opens with a summary naming the asker's transcript (or a moved copy of it). A later run
    of the same scheduled agent may start from the same prompt and even read the request number, but it
    writes its own first reply and continues nothing."""
    if not candidate or not request_id:
        return False
    if candidate == asker:
        return True
    if not store.same_family(asker, candidate):
        return False
    if _moved_copy(runtime, asker, candidate, request_id):
        return True
    if runtime != "claude":
        return False
    return any(prev == asker or _moved_copy(runtime, asker, prev, request_id) for prev in lineage(candidate))


USAGE_STOP_RE = re.compile(r"hit your .*limit", re.I)
USAGE_MENU = "Switch to usage credits"


def stopped_for_usage(runtime, session_id):
    """Claude ends a turn with "You've hit your weekly limit · resets ..." when its account runs out.
    Until the work continues somewhere else, nothing typed into that session gets an answer."""
    path = transcript(runtime, session_id) if runtime == "claude" else None
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return False
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 262144))
        lines = f.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "assistant":
            content = (e.get("message") or {}).get("content")
            text = content if isinstance(content, str) else " ".join(
                c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")
            return bool(e.get("isApiErrorMessage") and USAGE_STOP_RE.search(text))
    return False


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


def live_claude_sessions():
    """(pid, session id, cwd) for every running Claude process, from its per-process record."""
    out = []
    for d in claude_config_dirs():
        for p in glob.glob(str(d / "sessions" / "*.json")):
            try:
                rec = json.loads(Path(p).read_text())
            except (json.JSONDecodeError, OSError):
                continue
            pid, sid = rec.get("pid"), (rec.get("sessionId") or "").lower()
            if sid and _alive(pid):
                out.append((pid, sid, rec.get("cwd")))
    return out


def _split_cmd(cmd):
    if isinstance(cmd, (list, tuple)):
        return [str(x) for x in cmd if x]
    if not cmd:
        return []
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def _first_positional(args, value_flags):
    skip = False
    for tok in args:
        if skip:
            skip = False
            continue
        if tok == "--":
            return None
        if tok in value_flags:
            skip = True
            continue
        if tok.startswith("-"):
            continue
        return tok
    return None


def _first_word_is(cmd, name):
    """A cheap look at a ps line's program before shlex parses it all: shlex is pure Python, and an agent's
    `zsh -c` with a long script on its command line cost 13 s a sweep, every 30 s."""
    if isinstance(cmd, (list, tuple)) or not cmd:
        return True
    return os.path.basename(cmd.split(None, 1)[0]) == name


def _is_codex_cmd(cmd, interactive_only=False):
    if not _first_word_is(cmd, "codex"):
        return False
    args = _split_cmd(cmd)
    if not args or os.path.basename(args[0]) != "codex":
        return False
    if not interactive_only:
        return True
    sub = _first_positional(args[1:], _CODEX_VALUE_FLAGS)
    return sub not in _CODEX_NON_INTERACTIVE


def _is_agy_cmd(cmd, interactive_only=False):
    if not _first_word_is(cmd, "agy"):
        return False
    args = _split_cmd(cmd)
    if not args or os.path.basename(args[0]) != "agy":
        return False
    if not interactive_only:
        return True
    for tok in args[1:]:
        if tok == "--":
            break
        if tok in _AGY_NON_INTERACTIVE_FLAGS or tok.startswith(("--print=", "--prompt=")):
            return False
    sub = _first_positional(args[1:], _AGY_VALUE_FLAGS)
    return sub not in _AGY_NON_INTERACTIVE_SUBS


def _lsof_by_pid(pids):
    """{pid: its lsof lines}, from one lsof for all of them: one lsof each cost over a second of processor per look
    at 47 sessions, every 30 s. -nP skips looking up host and port names, which nobody here reads."""
    if not pids:
        return {}
    try:
        out = subprocess.run(["lsof", "-nP", "-p", ",".join(map(str, pids)), "-Fn"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    found, lines = {}, []
    for line in out.splitlines():
        if line.startswith("p"):
            lines = found.setdefault(int(line[1:]), [])
        lines.append(line)
    return found


def _cwd_from_lsof(lines):
    for i, line in enumerate(lines):
        if line == "fcwd" and i + 1 < len(lines) and lines[i + 1].startswith("n/"):
            return lines[i + 1][1:]
    return None


def _files_and_cwds(pids):
    """{pid: (open file paths, cwd)}, via /proc on Linux or lsof on macOS."""
    if sys.platform.startswith("linux"):
        return {pid: _proc_files_and_cwd(Path(f"/proc/{pid}")) for pid in pids}
    by_pid = _lsof_by_pid(pids)
    return {pid: ([line[1:] for line in by_pid.get(pid, []) if line.startswith("n") and len(line) > 1],
                  _cwd_from_lsof(by_pid.get(pid, []))) for pid in pids}


def _proc_files_and_cwd(proc):
    cwd = None
    try:
        cwd = os.readlink(proc / "cwd")
    except OSError:
        pass
    paths = []
    try:
        for entry in os.listdir(proc / "fd"):
            try:
                paths.append(os.readlink(proc / "fd" / entry))
            except OSError:
                pass
    except OSError:
        pass
    return paths, cwd


def _is_codex_subagent_rollout(path):
    if _is_external_volume_symlink(path):
        return False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            first = json.loads(f.readline())
    except (OSError, json.JSONDecodeError):
        return False
    source = (first.get("payload") or {}).get("source")
    return isinstance(source, dict) and "subagent" in source


def _codex_session_from_paths(paths):
    hits = []
    seen = set()
    for path in paths:
        m = CODEX_ROLLOUT_RE.match(path)
        if m and m.group(2) not in seen:
            seen.add(m.group(2))
            hits.append((m.group(1), m.group(2)))
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0][1]
    for path, sid in hits:
        if os.path.isfile(path) and not _is_codex_subagent_rollout(path):
            return sid
    return hits[0][1]


def _agy_session_from_paths(paths):
    for pattern in AGY_SESSION_RES:
        for path in paths:
            m = pattern.search(path)
            if m:
                return m.group(1)
    return None


def _codex_rollout(path, *, only=None):
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if only and f'"{only}"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and isinstance(event.get("payload"), dict):
                    yield event.get("type"), event["payload"], event.get("timestamp")
    except OSError:
        return


def codex_model_effort(path):
    """(model, effort) from the newest turn_context entry in a Codex rollout, or (None, None)."""
    model = effort = None
    for kind, payload, _ in _codex_rollout(path, only="turn_context"):
        if kind == "turn_context":
            model = payload.get("model") or model
            effort = payload.get("effort") or effort
    return model, effort


def codex_session_for_pid(pid):
    """The Codex thread a process is writing, from the session file it holds open."""
    paths, _ = _files_and_cwds([pid])[pid]
    return _codex_session_from_paths(paths)


def agy_session_for_pid(pid):
    """The Antigravity conversation a process holds open (presence lock or conversation DB, never subagent brain folders)."""
    paths, _ = _files_and_cwds([pid])[pid]
    return _agy_session_from_paths(paths)


def _live_sessions(is_cmd, session_from_paths):
    ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    commands = (line.strip().partition(" ") for line in ps.splitlines())
    pids = [int(pid) for pid, _, cmd in commands if is_cmd(cmd, interactive_only=True)]
    found = ((pid, session_from_paths(paths), cwd) for pid, (paths, cwd) in _files_and_cwds(pids).items())
    return [(pid, sid, cwd) for pid, sid, cwd in found if sid]


def live_codex_sessions():
    return _live_sessions(_is_codex_cmd, _codex_session_from_paths)


def live_agy_sessions():
    return _live_sessions(_is_agy_cmd, _agy_session_from_paths)


def process_values(pid, names):
    """These variables from a running process's own environment. The rest of it is never returned: it can hold secrets."""
    try:
        if sys.platform.startswith("linux"):
            entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        else:
            libc = ctypes.CDLL(None, use_errno=True)
            mib = (ctypes.c_int * 3)(1, 49, pid)      # CTL_KERN, KERN_PROCARGS2: argc, path, arguments, environment
            size = ctypes.c_size_t()
            if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0):
                return {}
            buffer = ctypes.create_string_buffer(size.value)
            if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) or size.value < 4:
                return {}
            raw = buffer.raw[:size.value]
            argc = int.from_bytes(raw[:4], sys.byteorder)
            entries = raw[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")[argc:]
    except (OSError, AttributeError):
        return {}
    found = (os.fsdecode(entry).partition("=") for entry in entries)
    return {name: value for name, _, value in found if name in names}


def live_sessions(runtime):
    if runtime == "claude":
        return live_claude_sessions()
    if runtime == "codex":
        return live_codex_sessions()
    if runtime == "agy":
        return live_agy_sessions()
    return []
