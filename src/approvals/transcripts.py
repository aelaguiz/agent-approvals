"""Finding agent transcripts and live agent sessions on this machine."""
import glob
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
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
        hits += glob.glob(str(d / "projects" / "*" / f"{session_id}.jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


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


def contains(path, needle):
    if not path or _is_external_volume_symlink(path) or not os.path.exists(path):
        return False
    with open(path, "rb") as f:
        return needle.encode() in f.read()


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


def _lsof_lines(pid):
    try:
        return subprocess.run(["lsof", "-p", str(pid), "-Fn"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _cwd_from_lsof(out):
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line == "fcwd" and i + 1 < len(lines) and lines[i + 1].startswith("n/"):
            return lines[i + 1][1:]
    return None


def _pid_files_and_cwd(pid):
    """(open file paths, cwd) for pid, via /proc on Linux or lsof on macOS."""
    proc = Path(f"/proc/{pid}")
    if proc.is_dir():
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
    out = _lsof_lines(pid)
    cwd = _cwd_from_lsof(out)
    paths = [line[1:] for line in out.splitlines() if line.startswith("n") and len(line) > 1]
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


def codex_shell_started():
    """Codex starts each shell tool invocation in its own process group."""
    try:
        output = subprocess.check_output(["ps", "-o", "lstart=", "-p", str(os.getpgrp())],
                                         text=True, stderr=subprocess.DEVNULL, timeout=2,
                                         env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        return datetime.strptime(output.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def codex_sending_turn(path, session, *, turn=None, call=None, shell_started=None):
    """The settings written in the exact sending turn, if the rollout identifies it."""
    if not (turn or call):
        return None
    records = _codex_rollout(path)
    first, meta, _ = next(records, (None, {}, None))
    if first != "session_meta" or meta.get("id") != session:
        return None

    active = {}
    contexts = {}
    usage = {}
    usage_conflicts = set()
    match = None
    for kind, payload, timestamp in records:
        turn_id = payload.get("turn_id")
        if kind == "event_msg" and payload.get("type") == "task_started" and turn_id:
            if turn_id in active:
                return None
            active[turn_id] = timestamp
        elif kind == "event_msg" and payload.get("type") in ("task_complete", "turn_aborted"):
            if turn_id is None:
                active.clear()
            else:
                active.pop(turn_id, None)
        elif kind == "turn_context" and turn_id in active:
            values = tuple(payload.get(key) for key in ("model", "effort"))
            settings = tuple(value if isinstance(value, str) and value.strip() else None for value in values)
            contexts.setdefault(turn_id, set()).add(settings)
        elif kind == "token_usage_record" and turn_id in active:
            if payload.get("thread_id") != session or payload.get("session_id") != meta.get("session_id"):
                usage_conflicts.add(turn_id)
            model = payload.get("model")
            if isinstance(model, str) and model:
                usage.setdefault(turn_id, set()).add(model)
        elif (kind == "response_item" and call and payload.get("call_id") == call
              and payload.get("type") in ("function_call", "custom_tool_call")):
            if match is not None or len(active) != 1:
                return None
            matched = next(iter(active))
            if turn and turn != matched:
                return None
            match = matched, contexts.get(matched, set()).copy()

    if match:
        turn, evidence = match
        if set(active) != {turn}:
            return None
    elif not call and len(active) == 1 and turn in active:
        evidence = contexts.get(turn, set())
    elif shell_started and len(active) == 1:
        turn, timestamp = next(iter(active.items()))
        try:
            started = datetime.fromisoformat(timestamp)
        except (TypeError, ValueError):
            return None
        # The launch clock rounds down to whole seconds. Two starts in the same
        # second cannot prove which came first.
        if not started.tzinfo or not started < shell_started <= datetime.now(timezone.utc):
            return None
        seen_models = usage.get(turn, set())
        if len(seen_models) != 1 or turn in usage_conflicts:
            return None
        evidence = {settings for settings in contexts.get(turn, set()) if settings[0] in seen_models or not settings[0]}
        if evidence != contexts.get(turn, set()):
            return None
    else:
        return None
    if len(evidence) == 1:
        model, effort = evidence.pop()
        return turn, model, effort
    return None


def codex_session_for_pid(pid):
    """The Codex thread a process is writing, from the session file it holds open."""
    paths, _ = _pid_files_and_cwd(pid)
    return _codex_session_from_paths(paths)


def agy_session_for_pid(pid):
    """The Antigravity conversation a process holds open (presence lock or conversation DB, never subagent brain folders)."""
    paths, _ = _pid_files_and_cwd(pid)
    return _agy_session_from_paths(paths)


def live_codex_sessions():
    out = []
    ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in ps.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if _is_codex_cmd(cmd, interactive_only=True):
            pid = int(pid_s)
            paths, cwd = _pid_files_and_cwd(pid)
            sid = _codex_session_from_paths(paths)
            if sid:
                out.append((pid, sid, cwd))
    return out


def live_agy_sessions():
    out = []
    ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in ps.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if _is_agy_cmd(cmd, interactive_only=True):
            pid = int(pid_s)
            paths, cwd = _pid_files_and_cwd(pid)
            sid = _agy_session_from_paths(paths)
            if sid:
                out.append((pid, sid, cwd))
    return out


def live_sessions(runtime):
    if runtime == "claude":
        return live_claude_sessions()
    if runtime == "codex":
        return live_codex_sessions()
    if runtime == "agy":
        return live_agy_sessions()
    return []
