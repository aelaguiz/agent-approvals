"""Which session a pod member is now. A pod member is its place: the tab labelled for it in its pod's workspace, with a
session running in its folder. Whatever starts it again (its pod, the agent watcher's move to another account, Amir by
hand, a fresh session typed into the tab), the session in that tab is the member, so its answers go there. Its session
id and its name prove nothing: a chat opened in the member's folder somewhere else is not the member, and two copies of
one role share a folder and a name. The rule is the pods' own `./pod` (its copy_tabs), read here from `./pod list`, so
it is kept in one place; nothing here decides who a member is.

A seat is how a card, a role or a sent email names the member: {"pod_command", "herdr_session", "pod", "copy"}, the
copy being the tab's label (writer, writer-2)."""
import functools
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

from . import config, transcripts

POD = re.compile(r"(\S+) pod: ")
# `./pod list`'s line for a copy running in its tab: "  writer  ...  running in w1:p2, ..., on pro3, session <id>, idle"
RUNNING = re.compile(r"  (\S+)\s.*\brunning in ([^\s,]+).*, session ([^\s,]+), ")


class Unreadable(RuntimeError):
    """`./pod` couldn't say who runs in the pod's tabs (its Herdr session down, say): nobody is known, not gone."""


def _executable(path):
    try:
        p = Path(os.path.expanduser(str(path))).resolve()
    except (TypeError, OSError):
        return None
    return str(p) if p.is_file() and os.access(p, os.X_OK) else None


def _workspace_names(home):
    """Company/workspace names declared by one workspace folder under config.ROOT."""
    names = set()
    if home != config.ROOT and home.parent == config.ROOT:
        names.add(home.name)
    try:
        s = config.file_settings(home)
    except (config.ConfigError, OSError, ValueError):
        return names
    for key in ("company_slug", "workspace", "company"):
        val = s.get(key)
        if isinstance(val, str) and val.strip():
            names.add(val.strip())
    return names


def _known_companies():
    """Allowlist of company workspace names eligible for 3-level ~/pod-homes/<company>/<pod>/<member>,
    derived from ~/.approvals/*/config.json and explicit workspace names in configured workspaces."""
    names = set()
    try:
        homes = config.homes()
    except OSError:
        return names
    for h in homes:
        names.update(_workspace_names(h))
    return names


def _repo_company_slug(repo):
    """Top-level company_slug from <repo>/pod.toml if present, else None."""
    path = repo / "pod.toml"
    if not path.is_file():
        return None
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        return None
    slug = data.get("company_slug")
    return slug.strip() if isinstance(slug, str) and slug.strip() else None


def _workspace_for(folder, company=None):
    """Return (workspace_home, workspace_settings) for `folder`/`company`, never leaking the default workspace's
    settings into a known non-default company seat."""
    try:
        chosen = config.choose(cwd=str(folder))
    except (config.ConfigError, OSError):
        chosen = None
    if company:
        if chosen is not None and company in _workspace_names(chosen):
            try:
                return chosen, config.settings(chosen)
            except (config.ConfigError, OSError):
                return chosen, {}
        try:
            for h in config.homes():
                if company in _workspace_names(h):
                    return h, config.settings(h)
        except (config.ConfigError, OSError):
            pass
        if chosen is not None and chosen != config.ROOT:
            try:
                return chosen, config.settings(chosen)
            except (config.ConfigError, OSError):
                return chosen, {}
        return None, {}
    if chosen is None:
        return None, {}
    try:
        return chosen, config.settings(chosen)
    except (config.ConfigError, OSError):
        return chosen, {}


def _pod_command_for_home(base, pod, member, member_dir, folder, company=None):
    """Resolve the executable `./pod` for an external seat home (<base>/pod-homes/<company>/<pod>/<member>,
    <base>/pod-homes/<pod>/<member>, or $POD_HOMES_DIR/...): POD_COMMAND env -> matching workspace config.json
    pod_command -> <base>/pod -> scan of workspace/<repo>/pod filtered by company_slug in <repo>/pod.toml (failing
    closed instead of picking another company's `./pod`)."""
    if env_cmd := os.environ.get("POD_COMMAND"):
        if hit := _executable(env_cmd):
            return hit
    ws_home, ws_cfg = _workspace_for(folder, company=company)
    if cfg_cmd := ws_cfg.get("pod_command"):
        if hit := _executable(cfg_cmd):
            return hit
    ws_slug = ws_cfg.get("company_slug")
    expected_company = (
        (ws_slug.strip() if isinstance(ws_slug, str) and ws_slug.strip() else None)
        or company
        or (ws_home.name if ws_home is not None and ws_home != config.ROOT else None)
    )
    other_companies = set()
    if not expected_company:
        try:
            for h in config.homes():
                if h != ws_home:
                    other_companies.update(_workspace_names(h))
        except OSError:
            pass
    if hit := _executable(base / "pod"):
        slug = _repo_company_slug(base)
        if expected_company:
            if slug == expected_company:
                return hit
        elif slug is None or slug not in other_companies:
            return hit
    roots = []
    for parent in dict.fromkeys((base, Path.home().resolve())):
        ws = parent / "workspace"
        if not ws.is_dir():
            continue
        try:
            children = sorted(ws.iterdir())
        except OSError:
            continue
        for repo in children:
            if not (repo.is_dir() and (cmd := _executable(repo / "pod"))):
                continue
            slug = _repo_company_slug(repo)
            if expected_company:
                if slug != expected_company:
                    continue
            elif slug is not None and slug in other_companies:
                continue
            roots.append((repo, cmd))
    # Pass 1: exact symlink match (<repo>/pods/<pod>/<member> resolves to member_dir).
    for repo, cmd in roots:
        link = repo / "pods" / pod / member
        try:
            if link.exists() and link.resolve() == member_dir:
                return cmd
        except OSError:
            continue
    # Pass 2: pod directory with member folder or roster.toml (per-seat cutover where pods/<pod>/<member> is real).
    for repo, cmd in roots:
        pod_dir = repo / "pods" / pod
        if pod_dir.is_dir() and ((pod_dir / member).exists() or (pod_dir / "roster.toml").is_file()):
            return cmd
    # Pass 3: any workspace repo carrying pods/<pod>.
    for repo, cmd in roots:
        if (repo / "pods" / pod).is_dir():
            return cmd
    # Pass 4: [outside] seats declared in <repo>/pod.toml (e.g. ~/pod-homes/outside/machine-steward).
    if pod == "outside":
        for repo, cmd in roots:
            if _resolve_outside_seat(cmd, member) is not None:
                return cmd
    return None


def _resolve_outside_seat(cmd, name):
    """Resolve an [outside].<name> entry in pod.toml beside `cmd` to (pod, copy), else None."""
    try:
        repo = Path(cmd).resolve().parent
        pod_toml = repo / "pod.toml"
        if not pod_toml.is_file():
            return None
        outside = tomllib.loads(pod_toml.read_text(encoding="utf-8")).get("outside") or {}
    except (OSError, tomllib.TOMLDecodeError, AttributeError):
        return None
    spec = outside.get(name)
    seat = spec.get("seat").strip() if isinstance(spec, dict) and isinstance(spec.get("seat"), str) else ""
    if not seat:
        return None
    pods_dir = repo / "pods"
    if not pods_dir.is_dir():
        return None
    try:
        pod_names = sorted((p.name for p in pods_dir.iterdir() if p.is_dir()), key=len, reverse=True)
    except OSError:
        return None
    for pod_name in pod_names:
        prefix = pod_name + "-"
        if seat.startswith(prefix) and len(seat) > len(prefix):
            return pod_name, seat[len(prefix):]
    return None


def command(folder):
    """(the ./pod that runs it, pod, resolved member folder) for a folder inside a pod member's folder
    (<root>/pods/<pod>/<member>, including symlinked member dirs, allowlisted 3-level
    ~/pod-homes/<company>/<pod>/<member>, a configured company's job-host homes,
    or legacy 2-level ~/pod-homes/<pod>/<member> / $POD_HOMES_DIR/...), else None."""
    if not folder:
        return None
    try:
        raw = Path(os.path.abspath(os.path.expanduser(str(folder))))
        resolved = raw.resolve()
    except (TypeError, OSError):
        return None
    # Unresolved path first: catches both legacy <root>/pods/<pod>/<member> and symlinked <root>/pods/<pod>/<member>
    # while returning the canonical resolved member folder as tuple[2].
    for d in (raw, *raw.parents):
        if d.parent.parent.name == "pods" and (cmd := _executable(d.parent.parent.parent / "pod")):
            try:
                member_dir = str(d.resolve())
            except OSError:
                member_dir = str(d)
            return cmd, d.parent.name, member_dir
    # External seat homes: allowlisted 3-level <homes>/<company>/<pod>/<member> BEFORE legacy 2-level <homes>/<pod>/<member>.
    homes_env = os.environ.get("POD_HOMES_DIR")
    homes_root = None
    if homes_env:
        try:
            homes_root = Path(os.path.expanduser(homes_env)).resolve()
        except OSError:
            homes_root = None
    companies = _known_companies()
    job_hosts = Path.home().resolve() / ".config" / "pod-dashboard" / "jobs"
    for d in (resolved, *resolved.parents):
        if d == d.parent or d.parent == d.parent.parent:
            continue
        root = d.parent.parent.parent
        comp = d.parent.parent.name
        if comp in companies and ((homes_root is not None and root == homes_root) or root.name == "pod-homes"):
            cmd = _pod_command_for_home(root.parent, d.parent.name, d.name, d, resolved, company=comp)
            return (cmd, d.parent.name, str(d)) if cmd else None
    for d in (resolved, *resolved.parents):
        if d == d.parent or d.parent == d.parent.parent:
            continue
        root = d.parent.parent
        company = root.parent.name
        if company in companies and root == job_hosts / company / "homes":
            pod = d.parent.name
            cmd = _pod_command_for_home(root.parent, pod, d.name, d, resolved, company=company)
            if cmd and (Path(cmd).parent / "pods" / pod / "roster.toml").is_file():
                return cmd, pod, str(d)
            return None
        if (homes_root is not None and root == homes_root) or root.name == "pod-homes":
            if d.parent.name in companies:
                continue
            comp = root.name if (homes_root is not None and root == homes_root and root.name in companies) else None
            cmd = _pod_command_for_home(root.parent, d.parent.name, d.name, d, resolved, company=comp)
            if cmd:
                pod_name = d.parent.name
                if pod_name == "outside":
                    mapped = _resolve_outside_seat(cmd, d.name)
                    if mapped:
                        pod_name = mapped[0]
                return cmd, pod_name, str(d)
    return None


def listed(pod_command, herdr_session=None):
    """{(pod, copy): (session id or None, pane)} for every copy `./pod list` shows running on this machine, in roster
    order. Raises Unreadable when it can't read them."""
    env = dict(os.environ, POD_HERDR_SESSION=herdr_session) if herdr_session else None
    try:
        # `pod list` asks herdr about every running pane; on a Mac at three to four times its cores in load it has
        # taken more than a minute, and each timeout cost a delivery its next retry, minutes later.
        r = subprocess.run([pod_command, "list"], capture_output=True, text=True, timeout=180, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unreadable(str(e)) from e
    if r.returncode:
        raise Unreadable((r.stderr or r.stdout).strip()[-300:])
    out, pod = {}, None
    for line in r.stdout.splitlines():
        if m := POD.match(line):
            pod = m.group(1)
        elif pod and (m := RUNNING.match(line)):
            sid = m.group(3).lower()
            out[(pod, m.group(1))] = (None if sid == "unknown" else sid, m.group(2))
    return out


def same(a, b):
    return bool(a and b) and (a["pod"], a["copy"]) == (b["pod"], b["copy"])


def name(seat):
    """The name the pods give the member's session, and the pod dashboard knows it by: <pod>-<copy>."""
    return f"{seat['pod']}-{seat['copy']}" if seat else None


@functools.cache
def here():
    """The calling session's seat when it is a pod member running in its own tab, else None. Read once per command."""
    env = os.environ
    sid = env.get("CLAUDE_CODE_SESSION_ID") or env.get("CODEX_THREAD_ID") or env.get("ANTIGRAVITY_CONVERSATION_ID")
    pane = env.get("HERDR_PANE_ID")
    if not sid or not pane:
        return None
    # The shell may be in a work folder; the folder the session started in is the member's.
    runtime = "claude" if env.get("CLAUDE_CODE_SESSION_ID") else "codex" if env.get("CODEX_THREAD_ID") else "agy"
    found = command(os.getcwd()) or command(next((cwd for _, s, cwd in transcripts.live_sessions(runtime)
                                                  if s == sid.lower()), None))
    if not found:
        return None
    cmd, pod, member_dir = found
    try:
        rows = listed(cmd, env.get("HERDR_SESSION"))
    except Unreadable:
        rows = None
    if rows is not None:
        hit = next(({"pod_command": cmd, "herdr_session": env.get("HERDR_SESSION"), "pod": p, "copy": copy}
                    for (p, copy), (s, pn) in rows.items() if p == pod and pn == pane and s in (sid.lower(), None)), None)
        if hit:
            return hit
    member_path = Path(member_dir)
    if member_path.parent.name == "outside":
        mapped = _resolve_outside_seat(cmd, member_path.name)
        if mapped:
            return {"pod_command": cmd, "herdr_session": env.get("HERDR_SESSION"), "pod": mapped[0], "copy": mapped[1]}
    return None


def of(reach, listings=None):
    """The seat answers to `reach` go to: the one it recorded, or for one recorded before seats were, the copy whose tab
    holds the pane it was recorded in, now; if that old pane is gone, a safe single-copy fallback matching (pod, member)
    only when no numbered sibling copies (e.g. writer-2) are running. None for a session that isn't a pod member."""
    if reach.get("seat"):
        return reach["seat"]
    found, pane = command(reach.get("cwd")), reach.get("herdr_pane")
    if not found:
        return None
    key = (found[0], reach.get("herdr_session"))
    if listings is not None and key in listings:
        rows = listings[key]
    else:
        try:
            rows = listed(*key)
        except Unreadable:
            rows = None
        if listings is not None:
            # One `pod list` per pass: pod_lead_fallback asks about every reach on every card, and a call per reach
            # held the delivery worker for hours (mini-4, Dec 12, 2026: Amir's AP-6642 answer sat behind AP-6603).
            listings[key] = rows
    if rows is None:
        return None
    if pane:
        hit = next(({"pod_command": found[0], "herdr_session": reach.get("herdr_session"), "pod": p, "copy": copy}
                    for (p, copy), (_, pn) in rows.items() if p == found[1] and pn == pane), None)
        if hit:
            return hit
    member = Path(found[2]).name
    numbered = re.compile(rf"{re.escape(member)}-\d+$")
    copies = [copy for (p, copy) in rows if p == found[1] and (copy == member or numbered.match(copy))]
    if copies == [member]:
        return {"pod_command": found[0], "herdr_session": reach.get("herdr_session"), "pod": found[1], "copy": member}
    member_path = Path(found[2])
    if member_path.parent.name == "outside":
        mapped = _resolve_outside_seat(found[0], member_path.name)
        if mapped:
            return {"pod_command": found[0], "herdr_session": reach.get("herdr_session"), "pod": mapped[0], "copy": mapped[1]}
    return None


def registry_member(handle):
    """A named Pod Base seat exists independently of a running session."""
    try:
        result = subprocess.run(["pd", "registry", "find", handle, "--json"],
                                capture_output=True, text=True, timeout=30, check=True)
        matches = [row for row in json.loads(result.stdout)["agents"]
                   if row["handle"] == handle and not row["retired"] and not row["seat_off"]]
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
        raise Unreadable(f"Could not verify {handle} with Pod Base.") from exc
    if len(matches) != 1:
        raise Unreadable(f"Can't find one active Pod Base seat named {handle}.")
    return matches[0]


def now(seat):
    """(session id or None when ./pod can't read it, pane) of the session running in the seat's tab now, or None when
    nothing runs there. Raises Unreadable."""
    if seat.get("registry_member"):
        return None  # Only the card service can route to a registered terminal.
    key = (seat["pod"], seat["copy"])
    hs = seat.get("herdr_session")
    hit = listed(seat["pod_command"], hs).get(key)
    if hit is None and hs:
        hit = listed(seat["pod_command"], None).get(key)
    if hit is None:
        hit = _outside_now(seat)
    return hit


def _outside_now(seat):
    """(session id, pane) of an [outside] seat (pod.toml) running here, else None. An outside seat runs in its own tab
    on its own Mac, outside every pod's roster, so `./pod list` never shows it; the session whose folder is the seat's
    home (~/pod-homes/outside/<name>) is it. Without this, every answer to the machine steward waited as "nothing is
    running in its tab" and then went to the system pod's lead instead (AP-5985, Dec 8, 2026)."""
    from . import router   # router imports this module
    try:
        repo = Path(seat["pod_command"]).resolve().parent
        outside = tomllib.loads((repo / "pod.toml").read_text(encoding="utf-8")).get("outside") or {}
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        return None
    names = [n for n in outside if _resolve_outside_seat(seat["pod_command"], n) == (seat["pod"], seat["copy"])]
    homes = {os.path.realpath(Path.home() / "pod-homes" / "outside" / n) for n in names}
    if not homes:
        return None
    for runtime in ("claude", "codex", "agy"):
        for pid, sid, cwd in transcripts.live_sessions(runtime):
            if cwd and os.path.realpath(cwd) in homes and (loc := router.find_pane_for_pid(pid, seat.get("herdr_session"))):
                return sid, loc[1]
    return None


def in_folder(folder):
    """For a pod member's folder: [(seat, runtime, session id, pid)] for each of its copies running in its tab, first
    copy first (none when nothing runs in them). None for a folder that isn't a pod member's. Raises Unreadable."""
    found = command(folder)
    if not found or Path(found[2]) != Path(folder).resolve():
        return None
    cmd, pod, member = found
    live = {s: (runtime, pid, os.path.realpath(cwd or "")) for runtime in ("claude", "codex", "agy")
            for pid, s, cwd in transcripts.live_sessions(runtime)}
    return [({"pod_command": cmd, "herdr_session": None, "pod": p, "copy": copy}, live[s][0], s, live[s][1])
            for (p, copy), (s, _) in listed(cmd).items()
            if p == pod and s in live and live[s][2] == os.path.realpath(member)]
