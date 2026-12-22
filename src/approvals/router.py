"""Getting a message into the agent that asked: a pod member in its tab, any other session where it runs, resuming
that session through AI Manager when it's closed and the caller asks for that."""
import hashlib
import json
import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field

from . import config, pods, store, transcripts

CONFIRM_SECONDS = 90
READY_SECONDS = 180
TRUST_PROMPT = "Yes, I trust this folder"
IDENTITY_ENV = (
    "APPROVALS_FROM", "AGENT_ID",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
)


class HerdrError(RuntimeError):
    def __init__(self, reason, *, code=None):
        super().__init__(reason)
        self.code = code


class Herdr:
    """Every call names the Herdr session explicitly; launchd has no Herdr variables."""

    def __init__(self, session, run=subprocess.run):
        self.session = session
        self.run = run

    def call(self, *args, timeout=30):
        cmd = ["herdr", "--session", self.session, *args]
        try:
            r = self.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as e:
            # Not a HerdrError: callers that catch that would read a missing program as a closed pane and report
            # "its session isn't running", which tells nobody (one Mac, November 12 to 15, 2026).
            raise RuntimeError(f"herdr isn't on this service's PATH on {config.machine()}") from e
        if r.returncode != 0:
            try:
                code = json.loads(r.stderr)["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = None
            raise HerdrError((r.stderr or r.stdout or "").strip()[:400], code=code)
        out = (r.stdout or "").strip()
        try:
            return json.loads(out) if out else {}
        except json.JSONDecodeError:
            return {"raw": out}

    def pane(self, pane_id):
        try:
            return self.call("pane", "get", pane_id)["result"]["pane"]
        except (HerdrError, KeyError):
            return None

    def procs(self, pane_id):
        try:
            return self.call("pane", "process-info", "--pane", pane_id)["result"]["process_info"]["foreground_processes"]
        except (HerdrError, KeyError):
            return []

    def workspaces(self):
        try:
            return [w["workspace_id"] for w in self.call("workspace", "list")["result"]["workspaces"]]
        except (HerdrError, KeyError):
            return []

    def new_tab(self, workspace, cwd, label):
        r = self.call("tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label, "--no-focus")["result"]
        return r["root_pane"]["pane_id"], r["tab"]["tab_id"], workspace

    def new_workspace(self, cwd, label):
        r = self.call("workspace", "create", "--cwd", cwd, "--label", label, "--no-focus")["result"]
        return r["root_pane"]["pane_id"], r["tab"]["tab_id"], r["workspace"]["workspace_id"]

    def run_cmd(self, pane_id, text):
        self.call("pane", "run", pane_id, text)

    def close(self, pane_id):
        try:
            self.call("pane", "close", pane_id)
        except HerdrError:
            pass

    def read(self, pane_id, lines=40, source="recent-unwrapped"):
        try:
            args = ["pane", "read", pane_id, "--source", source]
            if source != "visible":
                args += ["--lines", str(lines)]
            r = self.call(*args)
            if "raw" in r:          # pane read prints the screen text, not JSON
                return r["raw"]
            res = r.get("result", {})
            text = res.get("text") or res.get("content")
            if text:
                return text
            if source != "visible":
                # Alternate-screen TUIs (such as agy) keep scrollback empty; read the visible viewport instead.
                return self.read(pane_id, lines=lines, source="visible")
            return ""
        except HerdrError:
            return ""

    def agent_status(self, pane_id):
        p = self.pane(pane_id)
        return (p or {}).get("agent_status", "unknown")

    def send(self, pane_id, text):
        """Type one line into the agent and press Enter."""
        try:
            self.call("agent", "prompt", pane_id, text, timeout=60)
        except HerdrError as e:
            if "agent_blocked" in str(e):
                raise
            self.run_cmd(pane_id, text)


@dataclass
class Result:
    status: str                      # delivered | sent (typed, not yet seen) | retry | inbox | waiting (the session isn't running)
    reason: str = ""
    reach: dict = field(default_factory=dict)   # fields to update on the record's reach
    moves: list = field(default_factory=list)   # [old_id, new_id] pairs seen
    elsewhere: bool = False          # inbox because the session isn't on this machine; another machine may have it
    before_typing: bool = False       # retry was returned before attempting to write the answer


def _claude_sid_in_pane(h, pane):
    for p in h.procs(pane):
        sid = transcripts.claude_session_for_pid(p.get("pid"))
        if sid:
            return sid
    return None


def _proc_cmd(p):
    return p.get("argv") or p.get("cmdline") or p.get("name") or ""


def _codex_in_pane(h, pane):
    return any("codex" in (p.get("cmdline") or p.get("name") or "") for p in h.procs(pane))


def _codex_sid_in_pane(h, pane):
    for p in h.procs(pane):
        if transcripts._is_codex_cmd(_proc_cmd(p), interactive_only=True):
            sid = transcripts.codex_session_for_pid(p.get("pid"))
            if sid:
                return sid
    return None


def _agy_in_pane(h, pane):
    return any(transcripts._is_agy_cmd(_proc_cmd(p), interactive_only=True) for p in h.procs(pane))


def _agy_sid_in_pane(h, pane):
    for p in h.procs(pane):
        if transcripts._is_agy_cmd(_proc_cmd(p), interactive_only=True):
            sid = transcripts.agy_session_for_pid(p.get("pid"))
            if sid:
                return sid
    return None


def _env_prefix(reach):
    parts = ["env", "-u", "CLAUDECODE", "-u", "CODEX_THREAD_ID", "-u", "ANTIGRAVITY_CONVERSATION_ID"]
    if reach.get("agent_identity_bin"):
        parts.append('PATH="$HOME/.local/share/agent-identity/bin:$PATH"')
    env = reach.get("env") or {}
    for key in IDENTITY_ENV:
        val = env.get(key)
        if val:
            parts.append(f"{key}={shlex.quote(str(val))}")
    return " ".join(parts)


def _seen(path, ref, needle=None):
    return transcripts.contains(path, needle) if needle is not None else transcripts.typed(path, ref)


def session_in_pane(h, pane, runtime):
    if runtime == "claude":
        return _claude_sid_in_pane(h, pane)
    if runtime == "codex":
        return _codex_sid_in_pane(h, pane)
    if runtime == "agy":
        return _agy_sid_in_pane(h, pane)
    return None


def herdr_sessions(run=subprocess.run):
    """Names of the running Herdr servers."""
    try:
        out = run(["herdr", "session", "list"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.split()[0] for line in out.splitlines()[1:] if len(line.split()) > 1 and line.split()[1] == "running"]


def _start(cmd, **kw):
    return subprocess.Popen(cmd, **kw)


def ensure_herdr(session, run=subprocess.run, popen=None, sleep=time.sleep):
    """Start a headless Herdr server for a session that isn't running, with a clean environment so its shells load
    the user's own profile rather than inheriting this service's."""
    if session in herdr_sessions(run):
        return
    keep = ("HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "SSH_AUTH_SOCK")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(TERM="xterm-256color", HERDR_SESSION=session, HERDR_STARTUP_CWD=os.path.expanduser("~"))
    (popen or _start)(["herdr", "server"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(40):
        sleep(0.25)
        if session in herdr_sessions(run):
            return
    raise HerdrError(f"the Herdr session {session} did not start")


def find_pane_for_pid(pid, first_session=None, run=subprocess.run):
    """(Herdr session, pane id) whose foreground processes include pid, or None."""
    names = herdr_sessions(run)
    if first_session in names:
        names.remove(first_session)
        names.insert(0, first_session)
    for name in names:
        h = Herdr(name, run=run)
        try:
            panes = h.call("pane", "list")["result"]["panes"]
        except (HerdrError, KeyError):
            continue
        for pane in panes:
            if any(p.get("pid") == pid for p in h.procs(pane["pane_id"])):
                return name, pane["pane_id"]
    return None


RUNTIMES = ("claude", "codex", "agy")


def resolve_runtime(runtime, sid):
    """Return the runtime whose transcript holds `sid` on this machine, preferring `runtime`."""
    if not sid:
        return None
    if runtime in RUNTIMES and transcripts.transcript(runtime, sid):
        return runtime
    for rt in RUNTIMES:
        if rt != runtime and transcripts.transcript(rt, sid):
            return rt
    return None


def has_transcript_here(reach):
    """True when any of `reach`'s current or earlier session transcripts lives on this machine."""
    runtime = reach.get("runtime")
    ids = [reach.get("session_id"), *reach.get("earlier_ids", [])]
    return any(resolve_runtime(runtime, i) for i in ids if i)


def already_delivered(reach, ref, needle=None):
    runtime = reach.get("runtime")
    ids = [reach.get("session_id")] + list(reach.get("earlier_ids", []))
    for i in ids:
        if not (i and store.same_family(reach.get("session_id"), i)):
            continue
        rt = resolve_runtime(runtime, i)
        if rt and _seen(transcripts.transcript(rt, i), ref, needle):
            return True
    return False


def job_decision_seen(target, ref):
    sid = target["provider_session"]
    runtime = resolve_runtime(None, sid)
    return bool(runtime and transcripts.typed(transcripts.transcript(runtime, sid), ref))


def job_decision_sender(target):
    match = registered_tab_sender(target)
    return match[0] if match else None


def registered_tab_sender(target):
    """Find the exact registered pane and runtime, without any seat or session fallback."""
    pane = target["pane"]
    sid = target["provider_session"]

    def same_tab(agent):
        if (agent.get("name"), agent.get("pane_id")) != (target["seat"], pane):
            return False
        terminal = agent.get("terminal_id")
        if digest := target.get("terminal_sha256"):
            return bool(terminal and hashlib.sha256(terminal.encode()).hexdigest() == digest)
        return terminal == target["terminal"]

    def matches(h):
        try:
            agent = h.call("agent", "get", pane, timeout=3)["result"]["agent"]
        except (HerdrError, KeyError):
            return None
        if not same_tab(agent):
            return None
        runtime = agent.get("agent")
        if runtime == "antigravity":
            runtime = "agy"
        if agent.get("launch_pending") or runtime not in RUNTIMES:
            return None
        provider = (agent.get("agent_session") or {}).get("value") or session_in_pane(h, pane, runtime)
        return runtime if provider == sid else None

    for session in herdr_sessions():
        h = Herdr(session)
        if runtime := matches(h):
            def send(text, authorized):
                if not authorized() or matches(h) != runtime:
                    return False
                try:
                    receipt = h.call("agent", "prompt", pane, text, timeout=5).get("result", {})
                except HerdrError as error:
                    # Herdr rejects these before writing to the pane. A
                    # different lead may take the untouched outbox item.
                    if error.code in ("agent_blocked", "agent_not_found", "agent_not_ready", "empty_agent_prompt"):
                        return False
                    raise
                if receipt.get("type") != "agent_prompted":
                    raise HerdrError("Job approval prompt did not return a receipt")
                agent = receipt.get("agent", {})
                if not same_tab(agent):
                    raise HerdrError("Job approval prompt returned a different terminal")
                provider = (agent.get("agent_session") or {}).get("value")
                if provider and provider != sid:
                    raise HerdrError("Job approval prompt returned a different runtime session")
                return True
            return send, runtime
    return None


def live_askers(reach, request_id, run=subprocess.run):
    """Every running session that is the asker under some id (itself, a moved copy, or a session that
    continues it), as (session id, Herdr session, pane); the recorded pane first. Herdr session and pane
    are None for a session running outside Herdr."""
    runtime, sid, cwd = reach.get("runtime"), reach.get("session_id"), reach.get("cwd")
    h = Herdr(reach.get("herdr_session") or config.settings()["default_herdr_session"], run=run)
    out, seen = [], set()
    pane = reach.get("herdr_pane")
    pane_info = h.pane(pane) if pane else None
    if pane and pane_info:
        found = session_in_pane(h, pane, runtime)
        if found and (found == sid or transcripts.is_copy(runtime, sid, found, request_id)):
            out.append((found, h.session, pane))
            seen.add(found)
        elif found is None and runtime == "codex" and _codex_in_pane(h, pane):
            return [(sid, h.session, pane)]   # Codex is in the recorded pane but its thread can't be read
        elif (found is None and runtime == "agy" and _agy_in_pane(h, pane)
              and pane_info.get("agent") == "agy" and pane_info.get("agent_status") in ("idle", "done", "working")):
            return [(sid, h.session, pane)]   # Antigravity is in the recorded pane but its conversation can't be read
    for pid, found, found_cwd in transcripts.live_sessions(runtime):
        if found in seen:
            continue
        if found == sid or ((found_cwd is None or found_cwd == cwd) and transcripts.is_copy(runtime, sid, found, request_id)):
            loc = find_pane_for_pid(pid, h.session, run=run)
            out.append((found, *(loc or (None, None))))
            seen.add(found)
    return out


def usage_menu_showing(h, pane):
    return transcripts.USAGE_MENU in h.read(pane, 15)


AGY_QUEUED = "(alt+m to send immediately)"


def queued_in_agy(h, pane, text):
    """Antigravity holds a message typed while it works as a queued line under its prompt, "▸ <the message's start>...
    (alt+m to send immediately)", and only writes it to the transcript when its turn ends. So the transcript check
    misses it, and typing it again queues a second copy: on AP-5919 (Dec 7, 2026) Amir's 11:56 am answer was typed at
    11:58, held behind the agent's running turn, typed again at 12:05 and taken in twice. When two queued messages
    show the same start, this can read the other one as this; that only waits a pass longer, it never loses one."""
    for line in h.read(pane, 40).splitlines():
        line = line.strip()
        if line.startswith("▸ ") and line.endswith(AGY_QUEUED):
            shown = line[2:-len(AGY_QUEUED)].rstrip().removesuffix("...").rstrip()
            if len(shown) >= 20 and text.startswith(shown):
                return True
    return False


STOPPED = "the agent's session is stopped at its usage limit, and no session continuing its work can take this yet; trying again later"


def deliver(reach, text, ref, request_id=None, run=subprocess.run, sleep=time.sleep, clock=time.monotonic,
            popen=None, resume=True, confirm=True, needle=None, prompt_only=False):
    """Type `text` into the session that asked. With resume=False a session that isn't running is left alone:
    the answer waits for it. Approvals answers that way; agent-email resumes, so its replies reach a closed session.
    A pod member is never resumed or started: whatever session runs in its tab now is the member (pods.py) and gets
    it, and with nothing running there it waits, since a session started anywhere else would be a second copy of it.
    With confirm=False it returns "sent" once the text is typed, and the caller watches the transcript itself.
    With prompt_only=True it uses only the agent prompt and never falls back to a pane command.
    When `needle` is set, transcript confirmation looks for that string instead of approvals' `(ref <ref>)` form."""
    runtime, sid = reach.get("runtime"), reach.get("session_id")
    if runtime not in ("claude", "codex", "agy") or not sid:
        return Result("inbox", "it wasn't asked from a Claude, Codex or Antigravity session")
    # A session whose transcript is here is here. Without one, a card that names its machine was asked from somewhere
    # else, wherever the record says; an older card names only the Mac, whose reported name follows its network.
    if not has_transcript_here(reach) and (reach.get("machine") or reach.get("host") != config.hostname()):
        return Result("inbox", f"that session isn't on {config.machine()}", elsewhere=True)

    moves = []
    updates, queued = {}, False
    if resolved := resolve_runtime(runtime, sid):
        if resolved != runtime:
            runtime = resolved
            updates["runtime"] = resolved
    if already_delivered(reach, ref, needle=needle):
        return Result("delivered", "already in the transcript", reach=updates)
    seat = pods.of(reach)
    if seat:
        try:
            tab = pods.now(seat)
        except pods.Unreadable as e:
            return Result("retry", f"couldn't read who runs in its tab: {e}", before_typing=True)
        if not tab:
            return Result("waiting", "nothing is running in its tab", reach={"seat": seat})
        found, pane = tab
        hs = seat.get("herdr_session") or reach.get("herdr_session") or config.settings()["default_herdr_session"]
        found = found or session_in_pane(Herdr(hs, run=run), pane, runtime)
        if not found:
            return Result("retry", "couldn't read which session runs in its tab", before_typing=True)
        if not store.same_family(sid, found):
            return Result("waiting", "its tab holds a session of another fork family", reach={"seat": seat})
        updates["seat"] = seat
        live = [(found, hs, pane)]
    else:
        live = live_askers(reach, request_id, run=run)
    working = [x for x in live if not transcripts.stopped_for_usage(runtime, x[0])]
    found, hs, pane = working[0] if working else (None, None, None)
    if found and found != sid:
        moves.append([sid, found])
        sid = found
    if resolved := resolve_runtime(runtime, sid):
        if resolved != runtime:
            runtime = resolved
            updates["runtime"] = resolved
    if found and not pane:
        return Result("retry", "the session is open outside Herdr, so it can't be typed into; trying again later",
                      moves=moves, before_typing=True)

    if pane:
        h = Herdr(hs, run=run)
        if usage_menu_showing(h, pane):
            return Result("retry", STOPPED, moves=moves, before_typing=True)
        queued = runtime == "agy" and queued_in_agy(h, pane, text)
        if not queued:
            if prompt_only:
                h.call("agent", "prompt", pane, text, timeout=5)
            else:
                h.send(pane, text)
        if pane != reach.get("herdr_pane") or hs != reach.get("herdr_session"):
            updates.update(herdr_session=hs, herdr_pane=pane, herdr_workspace=pane.split(":")[0], herdr_tab=None)
    else:
        if prompt_only or not resume or seat:
            if live:   # running, but stopped at its usage limit
                return Result("retry", STOPPED, moves=moves, before_typing=True)
            return Result("waiting", "its session isn't running", moves=moves)
        # The session it ran in, if that Herdr server is still up; else this tool's own, started if need be.
        default = config.settings()["default_herdr_session"]
        hs = reach.get("herdr_session")
        if not hs or hs not in herdr_sessions(run):
            hs = default
            try:
                ensure_herdr(hs, run=run, popen=popen, sleep=sleep)
            except HerdrError as e:
                return Result("retry", f"couldn't start Herdr: {e}", moves=moves, before_typing=True)
        h = Herdr(hs, run=run)
        running = {x[0] for x in live}
        choices = (transcripts.claude_copies(sid, reach.get("cwd"), request_id) if runtime == "claude" else []) + [sid]
        target = next((c for c in choices if c not in running and not transcripts.stopped_for_usage(runtime, c)), None)
        if not target:
            return Result("retry", STOPPED, moves=moves, before_typing=True)
        if target != sid:
            moves.append([sid, target])
        workspace = reach.get("herdr_workspace")
        prefix = reach.get("tab_label", "approvals")   # agent-email shares this code and names its own tabs
        label = f"{prefix}-{reach.get('agent', 'agent')}"[:40]
        cwd = reach.get("cwd") or str(config.HOME)
        try:
            recorded = reach.get("herdr_pane")
            if (hs == reach.get("herdr_session") and recorded and (info := h.pane(recorded))
                    and (procs := h.procs(recorded))
                    and all((p.get("name") or "").removeprefix("-") in ("zsh", "bash", "sh", "fish") for p in procs)):
                pane, tab, workspace = recorded, info["tab_id"], info["workspace_id"]
            elif workspace and workspace in h.workspaces():
                pane, tab, workspace = h.new_tab(workspace, cwd, label)
            else:
                pane, tab, workspace = h.new_workspace(cwd, label)
        except HerdrError as e:
            h = Herdr(default, run=run)
            try:
                ensure_herdr(default, run=run, popen=popen, sleep=sleep)
                pane, tab, workspace = h.new_workspace(cwd, label)
            except HerdrError:
                return Result("retry", f"couldn't open a Herdr pane: {e}", moves=moves, before_typing=True)
        if runtime == "claude":
            cmd = f"cd {shlex.quote(cwd)} && aim claude resume {target}"
        elif runtime == "codex":
            # resume-fresh clones the thread to a new id so moving accounts never links OpenAI accounts server-side;
            # pass saved identity env plus model/effort (from reach or the rollout's turn_context) so nothing is lost.
            t_model, t_effort = transcripts.codex_model_effort(transcripts.transcript("codex", target))
            model, effort = reach.get("model") or t_model, reach.get("effort") or t_effort
            extra = []
            if model:
                extra += ["-m", shlex.quote(str(model))]
            if effort:
                extra += ["-c", shlex.quote(f'model_reasoning_effort="{effort}"')]
            tail = f" -- {' '.join(extra)}" if extra else ""
            cmd = f"cd {shlex.quote(cwd)} && {_env_prefix(reach)} aim codex resume-fresh {shlex.quote(target)}{tail}"
        else:
            extra = []
            if reach.get("model"):
                extra += ["--model", shlex.quote(str(reach["model"]))]
            if reach.get("effort"):
                extra += ["--effort", shlex.quote(str(reach["effort"]))]
            flags = (" " + " ".join(extra)) if extra else ""
            cmd = (f"cd {shlex.quote(cwd)} && {_env_prefix(reach)} agy --conversation {shlex.quote(target)}"
                   f"{flags} --dangerously-skip-permissions")
        h.run_cmd(pane, cmd)
        start = clock()
        real = None
        while clock() - start < READY_SECONDS:
            sleep(3)
            if runtime == "claude":
                screen = h.read(pane, 15)
                if transcripts.USAGE_MENU in screen:
                    h.close(pane)   # the account is out of usage; this pane can't take the message
                    return Result("retry", STOPPED, moves=moves, before_typing=True)
                if TRUST_PROMPT in screen:
                    # The session worked in this folder already, but a run with no prompt never answered this.
                    h.call("pane", "send-keys", pane, "Down", "Enter")
                    continue
                real = _claude_sid_in_pane(h, pane)
                if real and "bypass permissions" in screen:
                    break
            elif runtime == "codex":
                # Herdr often can't classify Codex; its idle input screen is the reliable sign.
                screen = h.read(pane, 15)
                if "Trust this folder?" in screen and ("Trust and continue" in screen or "enter continue" in screen):
                    h.call("pane", "send-keys", pane, "Enter")
                    continue
                if _codex_in_pane(h, pane) and ("for shortcuts" in screen or "context left" in screen):
                    real = _codex_sid_in_pane(h, pane)
                    if real:
                        break
            else:
                screen = h.read(pane, 15)
                if "Do you trust the contents of this project?" in screen or (TRUST_PROMPT in screen and "Confirm" in screen):
                    h.call("pane", "send-keys", pane, "Enter")
                    continue
                real = _agy_sid_in_pane(h, pane)
                if real and (h.agent_status(pane) in ("idle", "done") or "? for shortcuts" in screen):
                    break
        else:
            timed_sid = real or session_in_pane(h, pane, runtime)
            retry_reach = {"herdr_session": h.session, "herdr_pane": pane, "herdr_tab": tab, "herdr_workspace": workspace}
            if timed_sid and store.same_family(target, timed_sid):
                retry_reach["session_id"] = timed_sid
                if timed_sid != target:
                    moves.append([target, timed_sid])
            return Result("retry", "the resumed session didn't come up: " + h.read(pane, 8)[-300:], moves=moves,
                          reach=retry_reach, before_typing=True)
        if real and not store.same_family(target, real):
            h.close(pane)
            return Result("waiting", "the resumed session belongs to a different fork family")
        if real and real != target:
            moves.append([target, real])
        sid = real or target
        sleep(2)
        h.send(pane, text)
        updates = {"herdr_session": h.session, "herdr_pane": pane, "herdr_tab": tab, "herdr_workspace": workspace}

    updates["session_id"] = sid
    if not confirm:
        return Result("sent", "already waiting in Antigravity's input, behind its running turn" if queued else "typed in",
                      reach=updates, moves=moves)
    start = clock()
    while clock() - start < CONFIRM_SECONDS:
        if _seen(transcripts.transcript(runtime, sid), ref, needle):
            return Result("delivered", "seen in the transcript", reach=updates, moves=moves)
        sleep(3)
    return Result("retry", "sent, but not seen in the transcript yet", reach=updates, moves=moves)
