"""A pod member is its tab: answers, the deputy's and reviewer's roles and the actor follow the session in it."""
import json
from types import SimpleNamespace

import pytest

from approvals import cli, core, pods, reach, router, store, transcripts
from samples import SAMPLES
from test_cards_store import make_rec
from test_router_listener import FakeHerdr, run, world  # noqa: F401  (fixture)

# What `./pod list` prints, as it stands (psbrain's list_members): the second copy runs without its pod name.
LIST = """\
content pod: runs on Mini 3; ./pod list content shows it there
b2 pod: "b2 pod agents" open (w1), 2 of 3 running
  writer    writer  opus xhigh  first "Take your next piece, then say "running in w9:p9, on x, session no, ok"."  running in w1:p1, on pro3, session SID-1, idle
  writer-2  writer  opus xhigh  running in w1:p2, without its pod name, on pro4, session sid-2, working
  editor    editor  sonnet high   not running
  thread-ab  "a fork"  open in w1:p4, on pro5, session sid-4, idle
"""


@pytest.fixture
def pod(tmp_path):
    """A pods root whose ./pod prints LIST, with the writer's folder in it."""
    root = tmp_path / "brain"
    (root / "pods" / "b2" / "writer" / "work").mkdir(parents=True)
    (root / "list.txt").write_text(LIST)
    cmd = root / "pod"
    cmd.write_text(f"#!/bin/sh\n[ \"$1\" = list ] && cat {root}/list.txt && echo \"$POD_HERDR_SESSION\" > {root}/session\n")
    cmd.chmod(0o755)
    return root


def test_a_member_is_found_by_its_tab_and_nothing_else_is(pod, monkeypatch):
    folder = pod / "pods" / "b2" / "writer"
    assert pods.command(folder / "work") == (str(pod / "pod"), "b2", str(folder))
    assert pods.command(pod / "pods" / "b2") is None
    assert pods.listed(str(pod / "pod")) == {("b2", "writer"): ("sid-1", "w1:p1"), ("b2", "writer-2"): ("sid-2", "w1:p2")}
    monkeypatch.chdir(folder / "work")
    monkeypatch.setenv("HERDR_SESSION", "mine")
    for pane, sid, seat in (("w1:p2", "sid-2", "writer-2"),   # the second copy, in its own tab, without its name
                            ("w5:p1", "sid-2", None),          # a chat in the folder, in another workspace
                            ("w1:p1", "sid-9", None)):         # a helper started from the member's shell
        monkeypatch.setenv("HERDR_PANE_ID", pane)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
        pods.here.cache_clear()
        got = pods.here()
        assert (got or {}).get("copy") == seat and (pods.name(got) == f"b2-{seat}" if seat else got is None)
    assert (pod / "session").read_text().strip() == "mine"     # ./pod reads the member's own Herdr session


SEAT = {"pod_command": "/b/pod", "herdr_session": "brain", "pod": "b2", "copy": "writer"}


@pytest.fixture
def asker():
    return {"runtime": "claude", "session_id": "sid-1", "host": "h", "herdr_session": "brain", "herdr_workspace": "w1",
            "herdr_pane": "w1:p1", "cwd": "/tmp/x", "agent": "B2 pod · writer"}


def in_tab(monkeypatch, tab):
    monkeypatch.setattr(pods, "listed", lambda cmd, hs=None: {("b2", "writer"): tab} if tab else {})


def test_an_answer_goes_to_the_session_in_the_members_tab_and_never_starts_one(asker, world, monkeypatch):
    world.pid_sid = {1: "sid-1", 2: "sid-2"}
    asked = dict(asker, seat=SEAT)
    # Restarted by hand in its tab: a fresh session with none of the old one's history
    in_tab(monkeypatch, ("sid-2", "w1:p2"))
    fake = FakeHerdr(panes={"w1:p2": {}}, procs={"w1:p2": [{"pid": 2}]})
    res = run(world, fake, asked)
    assert res.status == "delivered" and fake.sent_to("w1:p2") and res.moves == [["sid-1", "sid-2"]]
    assert res.reach["session_id"] == "sid-2" and res.reach["herdr_pane"] == "w1:p2" and not fake.resumes()
    # Its tab closed: a reply waits, even for agent-email, which resumes any other closed session
    in_tab(monkeypatch, None)
    fake = FakeHerdr(panes={"w1:p1": {}}, procs={"w1:p1": [{"pid": 1}]})
    res = run(world, fake, asked)
    assert res.status == "waiting" and not fake.calls
    # The old session still running elsewhere is not the member
    assert run(world, FakeHerdr(panes={}), asked, resume=True).status == "waiting"
    # A fork in the tab never takes its parent's answers
    in_tab(monkeypatch, ("sid-2", "w1:p2"))
    store.add_fork("sid-2")
    assert run(world, FakeHerdr(panes={"w1:p2": {}}, procs={"w1:p2": [{"pid": 2}]}), asked).status == "waiting"


def test_a_card_from_before_seats_finds_its_member_by_the_pane_it_was_asked_from(asker, world, pod):
    world.pid_sid = {2: "sid-2"}
    asked = dict(asker, cwd=str(pod / "pods" / "b2" / "writer"), herdr_pane="w1:p2")
    fake = FakeHerdr(panes={"w1:p2": {}}, procs={"w1:p2": [{"pid": 2}]})
    res = run(world, fake, asked)
    assert res.status == "delivered" and res.reach["seat"]["copy"] == "writer-2" and res.reach["session_id"] == "sid-2"


def member(monkeypatch, sid, seat, agent="B2 pod · writer"):
    me = {"agent": agent, "runtime": "claude", "session_id": sid, "cwd": "/b/pods/b2/writer", "machine": "testbox",
          "herdr_session": "brain", "herdr_pane": "w1:p1", "seat": seat}
    monkeypatch.setattr(reach, "capture", lambda agent=None: dict(me))
    return me


def test_the_member_in_the_tab_takes_its_waiting_answers_and_its_roles_and_a_chat_in_its_folder_does_not(monkeypatch, capsys):
    rec = make_rec(SAMPLES["money"], agent="B2 pod · writer",
                   reach={"runtime": "claude", "session_id": "sid-1", "agent": "B2 pod · writer", "seat": SEAT})
    core.enqueue(rec, "feedback", "Amir replied: make it $15,000")
    rec["outbox"][0].update(inbox_only=True, waiting_for_agent=True)
    store.save(rec)
    monkeypatch.setattr(cli.slackapi, "react", lambda *a, **k: None)
    store.set_deputy({"reach": {"agent": "B2 pod · writer", "runtime": "claude", "session_id": "sid-1", "seat": SEAT},
                      "live": True, "test": False, "since": store.iso(), "live_since": None})
    for sid, seat in (("sid-chat", None), ("sid-copy2", dict(SEAT, copy="writer-2"))):
        member(monkeypatch, sid, seat)
        cli.cmd_inbox(SimpleNamespace(agent=None, all=False, peek=False))
        assert "No approval answers waiting" in capsys.readouterr().out
        with pytest.raises(SystemExit):
            cli.cmd_call(SimpleNamespace(id="AP-0001", approve=True, his=False, why="fine", also=None, urgent=False))
    member(monkeypatch, "sid-2", dict(SEAT, pod_command="/elsewhere/pod"))
    cli.cmd_inbox(SimpleNamespace(agent=None, all=False, peek=False))
    assert "make it $15,000" in capsys.readouterr().out
    assert store.deputy()["reach"]["session_id"] == "sid-2" and store.deputy()["live"]


def test_a_command_from_the_session_in_the_tab_takes_the_card_and_a_chat_in_its_folder_is_only_noted():
    rec = make_rec(SAMPLES["money"], reach={"runtime": "claude", "session_id": "sid-1", "agent": "B2 pod · writer",
                                            "seat": SEAT, "herdr_pane": "w1:p1"})
    reach.refresh(rec, {"runtime": "claude", "session_id": "sid-chat", "agent": "B2 pod · writer", "seat": None})
    assert rec["reach"]["session_id"] == "sid-1" and rec["events"][-1]["kind"] == "used_by_other_session"
    reach.refresh(rec, {"runtime": "claude", "session_id": "sid-2", "agent": "B2 pod · writer", "seat": dict(SEAT)})
    assert rec["reach"]["session_id"] == "sid-2" and rec["reach"]["earlier_ids"] == ["sid-1"]
    assert rec["events"][-1]["kind"] == "taken_over"


SINGLE_LIST = """\
alpha pod: "alpha pod agents" open (w2), 2 of 2 running
  lead          lead          opus xhigh  running in w2:p9, on pro1, session sid-new, working
  lead-designer lead-designer opus xhigh  running in w2:p8, on pro2, session sid-other, idle
"""


@pytest.fixture
def pod_home_layout(tmp_path, monkeypatch):
    """A fake home with ~/pod-homes/alpha/lead and two workspace repos (only one owns alpha)."""
    home = tmp_path / "home"
    member_dir = home / "pod-homes" / "alpha" / "lead"
    (member_dir / "scratch").mkdir(parents=True)
    # Unrelated repo alphabetically first: must NOT be picked for alpha.
    other = home / "workspace" / "aaa-other"
    (other / "pods" / "beta").mkdir(parents=True)
    (other / "pod").write_text("#!/bin/sh\nexit 1\n")
    (other / "pod").chmod(0o755)
    # Owning repo with symlinked pods/alpha/lead -> ~/pod-homes/alpha/lead.
    repo = home / "workspace" / "zzz-pods"
    (repo / "pods" / "alpha").mkdir(parents=True)
    (repo / "pods" / "alpha" / "lead").symlink_to(member_dir)
    (repo / "list.txt").write_text(SINGLE_LIST)
    cmd = repo / "pod"
    cmd.write_text(f"#!/bin/sh\n[ \"$1\" = list ] && cat {repo}/list.txt\n")
    cmd.chmod(0o755)
    monkeypatch.delenv("POD_COMMAND", raising=False)
    monkeypatch.delenv("POD_HOMES_DIR", raising=False)
    monkeypatch.setattr(pods.config, "ROOT", home / ".approvals")
    return SimpleNamespace(home=home, member_dir=member_dir, repo=repo, cmd=cmd, other=other)


def test_command_resolves_pod_homes_symlinks_env_and_config(pod_home_layout, tmp_path, monkeypatch):
    ly = pod_home_layout
    # 1. ~/pod-homes/<pod>/<member> and subdirs via workspace scan (skips unrelated aaa-other).
    assert pods.command(ly.member_dir) == (str(ly.cmd.resolve()), "alpha", str(ly.member_dir.resolve()))
    assert pods.command(ly.member_dir / "scratch") == (str(ly.cmd.resolve()), "alpha", str(ly.member_dir.resolve()))
    # 2. Symlinked <root>/pods/<pod>/<member> returns canonical resolved member folder as tuple[2].
    link_dir = ly.repo / "pods" / "alpha" / "lead"
    assert pods.command(link_dir) == (str(ly.cmd.resolve()), "alpha", str(ly.member_dir.resolve()))
    # 3. Real dir in pods/<pod>/<member> (per-seat cutover) still resolves when symlink is absent.
    cutover = ly.home / "pod-homes" / "alpha" / "analyst"
    cutover.mkdir(parents=True)
    (ly.repo / "pods" / "alpha" / "analyst").mkdir()
    assert pods.command(cutover) == (str(ly.cmd.resolve()), "alpha", str(cutover.resolve()))
    # 4. $POD_HOMES_DIR outside home + POD_COMMAND env override.
    custom_homes = tmp_path / "ext-homes"
    ext_member = custom_homes / "gamma" / "lead"
    ext_member.mkdir(parents=True)
    custom_pod = tmp_path / "custom-pod"
    custom_pod.write_text("#!/bin/sh\nexit 0\n")
    custom_pod.chmod(0o755)
    monkeypatch.setenv("POD_HOMES_DIR", str(custom_homes))
    monkeypatch.setenv("POD_COMMAND", str(custom_pod))
    assert pods.command(ext_member) == (str(custom_pod.resolve()), "gamma", str(ext_member.resolve()))
    # 5. config.json pod_command fallback when POD_COMMAND is unset.
    monkeypatch.delenv("POD_COMMAND", raising=False)
    monkeypatch.setattr(pods.config, "settings", lambda home=None: {"folders": [], "pod_command": str(custom_pod)})
    assert pods.command(ext_member) == (str(custom_pod.resolve()), "gamma", str(ext_member.resolve()))


def test_job_host_home_resolves_the_company_and_still_requires_the_members_tab(pod_home_layout, monkeypatch):
    ly = pod_home_layout
    monkeypatch.setattr(pods.Path, "home", staticmethod(lambda: ly.home))
    company_config = ly.home / ".approvals" / "exampleco"
    company_config.mkdir(parents=True)
    (company_config / "config.json").write_text(json.dumps({"pod_command": str(ly.cmd)}))
    (ly.repo / "pod.toml").write_text('company_slug = "exampleco"\n')
    (ly.repo / "pods" / "alpha" / "roster.toml").touch()
    jobs = ly.home / ".config" / "pod-dashboard" / "jobs"
    homes = jobs / "exampleco" / "homes"
    folder = homes / "alpha" / "lead"
    (folder / "scratch").mkdir(parents=True)
    assert pods.command(folder / "scratch") == (str(ly.cmd), "alpha", str(folder))
    assert pods.command(jobs / "unknown" / "homes" / "alpha" / "lead") is None
    for non_roster in (homes / "pod-42" / "job-eng", homes / "process-owners" / "M-42"):
        non_roster.mkdir(parents=True)
        assert pods.command(non_roster) is None

    monkeypatch.chdir(folder)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "sid-new")
    monkeypatch.setenv("HERDR_PANE_ID", "w2:p9")
    pods.here.cache_clear()
    assert pods.name(pods.here()) == "alpha-lead"
    monkeypatch.setenv("HERDR_PANE_ID", "w2:p8")
    pods.here.cache_clear()
    assert pods.here() is None
    pods.here.cache_clear()


@pytest.mark.parametrize("fields, accepted", [
    ({}, True),
    ({"handle": "area-product"}, False),
    ({"retired": True}, False),
    ({"seat_off": True}, False),
])
def test_registry_member_requires_the_exact_active_handle(monkeypatch, fields, accepted):
    member = {"member": "M-195", "handle": "area-tech-lead", "retired": False, "seat_off": False, **fields}

    def show(command, **kwargs):
        assert command == ["pd", "registry", "show", "area-tech-lead", "--json"]
        assert kwargs["check"]
        return SimpleNamespace(stdout=json.dumps(member))

    monkeypatch.setattr(pods.subprocess, "run", show)
    if accepted:
        assert pods.registry_member("area-tech-lead") == member
    else:
        with pytest.raises(pods.Unreadable, match="one active Pod Base seat"):
            pods.registry_member("area-tech-lead")


def test_of_single_copy_fallback_heals_rotated_pane_and_refuses_multi_copy(pod, pod_home_layout):
    ly = pod_home_layout
    # Single-copy seat rotated from old pane w2:p1 to w2:p9 (lead-designer is a different role, not a numbered copy).
    old_reach = {"cwd": str(ly.member_dir), "herdr_pane": "w2:p1", "herdr_session": "pods", "seat": None}
    seat = pods.of(old_reach)
    assert seat == {"pod_command": str(ly.cmd.resolve()), "herdr_session": "pods", "pod": "alpha", "copy": "lead"}
    # Multi-copy role (writer + writer-2 in LIST): old pane w1:p99 gone -> must NOT guess.
    multi_reach = {"cwd": str(pod / "pods" / "b2" / "writer"), "herdr_pane": "w1:p99", "herdr_session": "pods", "seat": None}
    assert pods.of(multi_reach) is None


def test_in_folder_works_for_pod_homes_and_symlinked_pods_dir(pod_home_layout, monkeypatch):
    ly = pod_home_layout
    monkeypatch.setattr(transcripts, "live_sessions",
                        lambda runtime: [(42, "sid-new", str(ly.member_dir))] if runtime == "agy" else [])
    expected_seat = {"pod_command": str(ly.cmd.resolve()), "herdr_session": None, "pod": "alpha", "copy": "lead"}
    assert pods.in_folder(ly.member_dir) == [(expected_seat, "agy", "sid-new", 42)]
    assert pods.in_folder(ly.repo / "pods" / "alpha" / "lead") == [(expected_seat, "agy", "sid-new", 42)]


def test_successor_and_is_agent_heal_seat_null_card_for_single_copy_only(pod, pod_home_layout):
    ly = pod_home_layout
    new_seat = {"pod_command": str(ly.cmd.resolve()), "herdr_session": "pods", "pod": "alpha", "copy": "lead"}
    old = {"runtime": "agy", "session_id": "sid-old", "cwd": str(ly.member_dir), "machine": "m4",
           "herdr_session": "pods", "herdr_pane": "w2:p1", "seat": None, "agent": "Alpha pod · lead",
           "updated": "2026-12-01T10:00:00+00:00"}
    new = {"runtime": "agy", "session_id": "sid-new", "cwd": str(ly.member_dir), "machine": "m4",
           "herdr_session": "pods", "herdr_pane": "w2:p9", "seat": new_seat, "agent": "Alpha pod · lead",
           "updated": "2026-12-02T10:00:00+00:00"}
    assert reach.is_agent(old, new)
    rec_old = make_rec(SAMPLES["money"], id="AP-0010", reach=old)
    rec_new = make_rec(SAMPLES["money"], id="AP-0011", reach=new)
    assert core.successor(rec_old, [rec_old, rec_new]) == new
    # Cross-fork-family handoff is still refused.
    store.add_fork("sid-new")
    assert not reach.is_agent(old, new)
    assert core.successor(rec_old, [rec_old, rec_new]) is None
    # Multi-copy role (writer + writer-2) with rotated pane is refused by both is_agent and successor.
    writer_seat = {"pod_command": str((pod / "pod").resolve()), "herdr_session": "pods", "pod": "b2", "copy": "writer"}
    old_multi = dict(old, cwd=str(pod / "pods" / "b2" / "writer"), herdr_pane="w1:p99", session_id="sid-m1")
    new_multi = dict(new, cwd=str(pod / "pods" / "b2" / "writer"), herdr_pane="w1:p1", seat=writer_seat, session_id="sid-m2")
    assert not reach.is_agent(old_multi, new_multi)
    rec_m1 = make_rec(SAMPLES["money"], id="AP-0012", reach=old_multi)
    rec_m2 = make_rec(SAMPLES["money"], id="AP-0013", reach=new_multi)
    assert core.successor(rec_m1, [rec_m1, rec_m2]) is None


def _make_pod_repo(workspace, name, pod_names, company_slug=None):
    repo = workspace / name
    for p_name, members in pod_names.items():
        for m in members:
            (repo / "pods" / p_name / m).mkdir(parents=True, exist_ok=True)
    if company_slug is not None:
        (repo / "pod.toml").write_text(f'company_slug = "{company_slug}"\n')
    cmd = repo / "pod"
    cmd.write_text("#!/bin/sh\nexit 0\n")
    cmd.chmod(0o755)
    return repo, cmd


def test_three_level_pod_homes_allowlist_and_negative_growth_edge(tmp_path, monkeypatch):
    """3-level ~/pod-homes/<company>/<pod>/<member> matches ONLY when <company> is in the ~/.approvals/*/config.json
    allowlist; ~/pod-homes/growth/lead/sub MUST fall through to legacy 2-level (pod='growth', member='lead')."""
    home = tmp_path / "home"
    approvals_root = home / ".approvals"
    (approvals_root / "cratejoy").mkdir(parents=True)
    ws = home / "workspace"

    cj_repo, cj_cmd = _make_pod_repo(ws, "aaa-agentspace", {"exec": ["lead"]}, company_slug="cratejoy")
    ps_repo, ps_cmd = _make_pod_repo(ws, "zzz-psbrain", {"growth": ["lead"], "exec": ["lead"]}, company_slug="pokerskill")

    (approvals_root / "config.json").write_text(json.dumps({"id_prefix": "AP", "folders": []}))
    (approvals_root / "cratejoy" / "config.json").write_text(json.dumps({
        "id_prefix": "CJ",
        "folders": [str(home / "pod-homes" / "cratejoy")],
    }))

    monkeypatch.setattr(pods.config, "ROOT", approvals_root)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("POD_COMMAND", raising=False)
    monkeypatch.delenv("POD_HOMES_DIR", raising=False)

    # 1) Allowlisted 3-level: ~/pod-homes/cratejoy/exec/lead and subdirs -> (cj_cmd, "exec", .../cratejoy/exec/lead)
    cj_member = home / "pod-homes" / "cratejoy" / "exec" / "lead"
    (cj_member / "scratch").mkdir(parents=True)
    assert pods.command(cj_member) == (str(cj_cmd.resolve()), "exec", str(cj_member.resolve()))
    assert pods.command(cj_member / "scratch") == (str(cj_cmd.resolve()), "exec", str(cj_member.resolve()))
    # Pod directory alone under an allowlisted company must NOT fall through to 2-level (pod="cratejoy", member="exec").
    assert pods.command(home / "pod-homes" / "cratejoy" / "exec") is None

    # 2) CRITICAL negative edge: 'growth' is NOT in allowlist -> ~/pod-homes/growth/lead/sub is 2-level pod='growth', member='lead'!
    growth_sub = home / "pod-homes" / "growth" / "lead" / "sub"
    growth_sub.mkdir(parents=True)
    assert pods.command(growth_sub) == (str(ps_cmd.resolve()), "growth", str((home / "pod-homes" / "growth" / "lead").resolve()))

    # 3) 2-level ~/pod-homes/exec/lead skips aaa-agentspace (company_slug="cratejoy") and picks zzz-psbrain!
    ps_exec_lead = home / "pod-homes" / "exec" / "lead"
    ps_exec_lead.mkdir(parents=True)
    assert pods.command(ps_exec_lead) == (str(ps_cmd.resolve()), "exec", str(ps_exec_lead.resolve()))


def test_pod_command_for_home_prefers_workspace_config_and_fails_closed(tmp_path, monkeypatch):
    """_pod_command_for_home prefers matching workspace config pod_command and fails closed when no repo's
    pod.toml matches company_slug (never picking another company's ./pod or leaking default ROOT pod_command)."""
    home = tmp_path / "home"
    approvals_root = home / ".approvals"
    (approvals_root / "cratejoy").mkdir(parents=True)
    ws = home / "workspace"

    # Only Poker Skill's repo exists (alphabetically before/after doesn't matter; wrong company_slug).
    _, ps_cmd = _make_pod_repo(ws, "psbrain", {"exec": ["lead"]}, company_slug="pokerskill")
    # And an untagged repo (no pod.toml) that also happens to have pods/exec/lead.
    _make_pod_repo(ws, "untagged", {"exec": ["lead"]}, company_slug=None)

    # Default ROOT config has PS pod_command; cratejoy config has NO pod_command yet.
    (approvals_root / "config.json").write_text(json.dumps({
        "id_prefix": "AP",
        "folders": [],
        "pod_command": str(ps_cmd),
    }))
    (approvals_root / "cratejoy" / "config.json").write_text(json.dumps({
        "id_prefix": "CJ",
        "folders": [str(home / "pod-homes" / "cratejoy")],
    }))

    monkeypatch.setattr(pods.config, "ROOT", approvals_root)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("POD_COMMAND", raising=False)
    monkeypatch.delenv("POD_HOMES_DIR", raising=False)

    cj_member = home / "pod-homes" / "cratejoy" / "exec" / "lead"
    cj_member.mkdir(parents=True)
    # Fail closed: neither psbrain (wrong slug) nor untagged (no pod.toml) matches company_slug='cratejoy',
    # and ROOT's ps_cmd must NEVER leak into cratejoy!
    assert pods.command(cj_member) is None

    # Even if folders didn't list ~/pod-homes/cratejoy, ROOT's pod_command must NOT leak into cratejoy.
    (approvals_root / "cratejoy" / "config.json").write_text(json.dumps({"id_prefix": "CJ", "folders": []}))
    assert pods.command(cj_member) is None

    # Once cratejoy's workspace config declares pod_command, it is preferred directly.
    custom_cj_cmd = tmp_path / "custom-cj-pod"
    custom_cj_cmd.write_text("#!/bin/sh\nexit 0\n")
    custom_cj_cmd.chmod(0o755)
    (approvals_root / "cratejoy" / "config.json").write_text(json.dumps({
        "id_prefix": "CJ",
        "folders": [str(home / "pod-homes" / "cratejoy")],
        "pod_command": str(custom_cj_cmd),
    }))
    assert pods.command(cj_member) == (str(custom_cj_cmd.resolve()), "exec", str(cj_member.resolve()))


def test_now_falls_back_once_when_saved_herdr_session_misses(monkeypatch):
    """pods.now() falls back once to listed(pod_command, None) when saved herdr_session misses, and never loops."""
    calls = []

    def fake_listed(cmd, hs=None):
        calls.append((cmd, hs))
        if hs == "old-session":
            return {}
        if hs is None:
            return {("exec", "lead"): ("sid-live", "w2:p1")}
        return {("exec", "lead"): ("sid-saved", "w1:p1")}

    monkeypatch.setattr(pods, "listed", fake_listed)

    # 1) Saved session misses -> falls back ONCE to hs=None and finds the live tab.
    seat_missed = {"pod_command": "/p/pod", "herdr_session": "old-session", "pod": "exec", "copy": "lead"}
    assert pods.now(seat_missed) == ("sid-live", "w2:p1")
    assert calls == [("/p/pod", "old-session"), ("/p/pod", None)]

    # 2) Saved session hits -> single call, no fallback.
    calls.clear()
    seat_hit = {"pod_command": "/p/pod", "herdr_session": "good-session", "pod": "exec", "copy": "lead"}
    assert pods.now(seat_hit) == ("sid-saved", "w1:p1")
    assert calls == [("/p/pod", "good-session")]

    # 3) herdr_session is already None and misses -> single call only (no redundant second call).
    calls.clear()
    seat_none = {"pod_command": "/p/pod", "herdr_session": None, "pod": "exec", "copy": "missing"}
    assert pods.now(seat_none) is None
    assert calls == [("/p/pod", None)]


def test_refresh_preserves_seat_when_copied_session_has_no_seat(monkeypatch):
    """ST-12379: revising/refreshing from a non-seat cwd (repo root / job folder) never drops an existing seat."""
    from approvals import reach, transcripts

    monkeypatch.setattr(transcripts, "is_copy", lambda *a, **kw: True)
    seat = {"pod": "feature", "copy": "lead", "pod_command": "/p/pod", "herdr_session": "pods"}
    rec = {
        "id": "AP-4054",
        "events": [],
        "reach": {"runtime": "claude", "session_id": "sess-1", "agent": "Feature pod · lead", "seat": seat},
    }
    reach.refresh(rec, {"runtime": "claude", "session_id": "sess-2", "agent": "psbrain", "seat": None})
    assert rec["reach"]["seat"] == seat
    assert rec["reach"]["session_id"] == "sess-2"


def test_delivered_event_records_to_for_deputy_not_owner():
    """ST-12379: delivered events tag deputy/reviewer deliveries with `to` so they aren't confused with owner delivery."""
    from approvals import listener, router

    rec = {
        "id": "AP-4054",
        "events": [],
        "outbox": [
            {"ref": "795d18", "to": "deputy", "kind": "deputy"},
            {"ref": "0e2496", "kind": "feedback"},
        ],
    }
    listener.Listener._after(rec, "795d18", router.Result("delivered", "seen in the transcript"))
    listener.Listener._after(rec, "0e2496", router.Result("delivered", "seen in the transcript"))
    assert rec["events"][0]["kind"] == "delivered"
    assert rec["events"][0]["ref"] == "795d18"
    assert rec["events"][0]["to"] == "deputy"
    assert rec["events"][1]["kind"] == "delivered"
    assert rec["events"][1]["ref"] == "0e2496"
    assert "to" not in rec["events"][1]
