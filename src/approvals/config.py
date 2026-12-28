"""Paths, settings and Slack tokens.

Everything workspace-specific lives in ~/.approvals/config.json (see config.example.json). Another Slack
workspace gets its own folder inside it, ~/.approvals/<name>/, with its own config.json, records and service.
APPROVALS_HOME points the whole tool at one folder, which the services and the tests use.

A workspace whose settings name a `hub` keeps its records on that one machine; every other machine reaches them
at `hub_url`. ~/.approvals/machine.json names this machine, for every workspace.

Who decides, the team a card can be handed to and whether the team may answer any card are the hub's: from the pod
dashboard's record when the hub keeps its cards there (record_url), else from the hub's own settings. Every other
machine asks the hub for them. Each teammate's hours come with the team: from the record, which keeps each person's
days, working hours and zone (my_hours), or from a "team" entry's quiet and work in a hub's own settings.
"""
import hashlib
import hmac
import json
import os
import socket
import threading
import time
from urllib.parse import urlparse
from pathlib import Path

ROOT = Path.home() / ".approvals"


def use(home):
    """Point the tool at one Slack workspace's folder: its settings, records and log."""
    global HOME, REQUESTS, LOGS, LOCK, COUNTER, CONFIG, REVIEWER, DEPUTY, FORKS, COMMENT_POSTS
    HOME = Path(home)
    REQUESTS = HOME / "requests"
    LOGS = HOME / "logs"
    LOCK = HOME / "store.lock"
    COUNTER = HOME / "next_id"
    CONFIG = HOME / "config.json"
    REVIEWER = HOME / "reviewer.json"
    DEPUTY = HOME / "deputy.json"
    FORKS = HOME / "forks.json"
    COMMENT_POSTS = HOME / "comment_posts.json"   # a dashboard comment posted in Slack and not yet written (store)


use(os.environ.get("APPROVALS_HOME", ROOT))

REQUIRED = ["bot_token_file"]
# Who may answer, as the hub holds them: the record's lists, or the hub's own settings.
LISTS = ("channel", "approver", "approver_name", "approvers", "team", "team_answers_any")
LISTS_SECONDS = 15
HOURS = ("quiet", "work", "days", "zone")   # a teammate's hours, which travel with the team to every machine
SERVING = False   # this process serves the hub (hub.serve), so it holds the lists, never asks for them
_lists = {}
_lists_generation = {}
_lists_lock = threading.Lock()

DEFAULTS = {
    "approver_name": "the approver",
    "team": {},
    "team_answers_any": False,
    "handoff_hours": 3,
    "reader_rules": None,          # Markdown file, optionally #heading, for the card reader
    "reader_knows": None,          # what the card reader should assume the approver knows
    "bot_token_key": "SLACK_BOT_TOKEN",
    "app_token_key": "SLACK_APP_TOKEN",
    "timezone": "UTC",
    "default_herdr_session": "default",
    "video_share_command": None,   # e.g. ["bash", "/path/to/cf_share.sh"]; must print "URL: <url>"
    "page_share_command": None,    # a command that publishes a folder and prints "URL: <url>"
    "page_slug_flag": None,        # e.g. "--slug"; the publisher keeps the group page at the same URL
    "test_approver": None,         # a Slack user id whose "[test reply]" posts count, on TEST cards only
    "hold_minutes": None,          # on the hub: how long a new card waits for the deputy's call before the approver sees it; None: not at all
    "alarm": None,                 # channel and command for delivery failures
    "sweep_seconds": 30,
    "id_prefix": "AP",             # request numbers, AP-0001; each workspace needs its own
    "folders": [],                 # agents working in these folders use this workspace
    "hub": None,                   # the machine that holds the records and the Slack connection; None: this one
    "hub_url": None,               # where the other machines reach it, e.g. "http://hub-machine:8790"
    "public_record_url": None,     # optional public dashboard URL for Slack links; defaults to record_url
    "dashboard_review_links": False,  # opt-in per verified instance once /thing/<prefix>-<num> is live
    "pod_command": None,           # optional path to ./pod for external seat homes (~/pod-homes/<pod>/<member>)
}


class ConfigError(RuntimeError):
    pass


def sender(value, label="post_as"):
    if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not value["name"].strip() or len(value["name"]) > 80:
        raise ConfigError(f"{label} needs a nonempty name of at most 80 characters")
    url = value.get("icon_url")
    if not isinstance(url, str) or urlparse(url).scheme != "https" or not urlparse(url).netloc:
        raise ConfigError(f"{label} needs an https icon_url")
    return {"name": value["name"], "icon_url": url}


def folder_sender(cwd=None):
    here = Path(cwd or os.getcwd()).resolve()
    for folder in (here, *here.parents):
        path = folder / ".approvals.json"
        if path.is_file():
            try:
                data = json.loads(path.read_text())
                if not isinstance(data, dict):
                    raise ValueError("expected an object")
                return sender(data["post_as"]) if "post_as" in data else None
            except (ValueError, OSError) as e:
                raise ConfigError(f"{path}: {e}") from e
    return None


_config_files = {}   # config.json's path -> (when and what size it was, its text)


def file_settings(home=None):
    """This machine's own settings for the workspace, as its config.json has them."""
    s = dict(DEFAULTS)
    path = Path(home) / "config.json" if home else CONFIG
    try:
        at = path.stat()
    except FileNotFoundError:
        return s
    # The hub's loops ask per card, thousands of times a pass, so the file is read again only once it has changed.
    changed, text = _config_files.get(path, (None, None))
    if changed != (at.st_mtime_ns, at.st_size, at.st_ino):
        text = path.read_text()
        _config_files[path] = (at.st_mtime_ns, at.st_size, at.st_ino), text
    s.update(json.loads(text))
    return s


def settings(home=None):
    """The workspace's settings, with who may answer as its hub holds them (another workspace's folder, named by
    home, is only this machine's file)."""
    s = file_settings(home)
    if home is None:
        held = lists()
        if held is not None:
            s.update({k: held[k] for k in LISTS if k != "team"})
            s["team"] = {key: held["team"][key] for key in held.get("team_order") or held["team"]}
    if os.environ.get("APPROVALS_CHANNEL"):
        s["channel"] = os.environ["APPROVALS_CHANNEL"]
    return s


def lists():
    """Who may answer as the hub holds them, read again every LISTS_SECONDS (forget_lists reads them at once): from
    the record on a hub that keeps its cards there, from the hub on any other machine, and None on a hub that keeps
    them in its own settings."""
    from . import hub, store
    record = store.record()
    if record is None and (is_hub() or SERVING):
        return None
    key = str(HOME)
    with _lists_lock:
        generation = _lists_generation.get(key)
        at, held, cached_generation = _lists.get(key, (None, None, None))
        if at is None or cached_generation is not generation or time.monotonic() - at >= LISTS_SECONDS:
            if record:
                held = record.who()
                held["team"] = {k: record_hours(p) for k, p in held["team"].items()}
                settings_file = file_settings()
                for name, person in (held.get("approvers") or {}).items():
                    local = (settings_file.get("approvers") or {}).get(name) or {}
                    if local.get("approver") == person["approver"]:
                        if local.get("compact_layout") is True:
                            person["compact_layout"] = True
                        if local.get("list_groups"):
                            person["list_groups"] = local["list_groups"]
                for name, local in (settings_file.get("team") or {}).items():
                    person = held["team"].get(name)
                    if person and local.get("user") == person["user"] and "remind_open" in local:
                        person["remind_open"] = local["remind_open"]
            else:
                held = hub.Client().who()
            _lists[key] = (time.monotonic(), held, generation)
        return held


def deputy_quiet(target=None):
    """This leader has their deputy quiet: it works as before, and nobody is shown what it thinks."""
    deputy = ((lists() or {}).get("deputies") or {}).get(target or "")
    return bool(deputy and deputy.get("quiet"))


def record_hours(person):
    """A teammate as the record gives them, with the hours it keeps for that person ("hours": days, from, to, zone;
    null when it keeps none) as the cards use them: working hours from to to, quiet hours to to from, on those days
    (ISO, 1 = Monday), in that zone."""
    person = dict(person)
    h = person.pop("hours", None)
    if h:
        person.update(work=[h["from"], h["to"]], quiet=[h["to"], h["from"]], days=h["days"], zone=h["zone"])
    return person


def forget_lists():
    # Invalidate without waiting for a record read holding _lists_lock. A fetch already in flight is tagged
    # with its earlier generation, so the next caller reads the new list.
    _lists_generation[str(HOME)] = object()


def target(name=None):
    """Resolve a card's target. Old records without a target use the workspace default."""
    s = settings()
    if name is None:
        return {k: s[k] for k in ("channel", "approver", "approver_name")}
    targets = s.get("approvers") or {}
    if name not in targets:
        names = ", ".join(sorted(targets)) or "none"
        raise ConfigError(f"Unknown approver {name!r}; configured names: {names}")
    return targets[name]


def card_target(rec):
    return target(rec.get("target"))


def channel_args(rec):
    channel = card_target(rec)["channel"]
    return {"channel_id": channel} if rec.get("target") is not None else {}


def targets():
    return {None: target(), **{name: target(name) for name in (settings().get("approvers") or {})}}


def assignees(rec):
    """Who a named approver's card can be assigned to, by key: the workspace's other approvers, each with the hours the
    team list keeps for them. The default approver's key is "approver". A card for the default approver has none; it
    is handed to the team instead."""
    if rec.get("target") not in (settings().get("approvers") or {}):
        return {}
    own, team = card_target(rec)["approver"], list(settings()["team"].values())
    return {name or "approver": {**next((p for p in team if p["user"] == t["approver"]), {}),
                                 "user": t["approver"], "name": t["approver_name"]}
            for name, t in targets().items() if t["approver"] != own}


def own_channel(user):
    """The channel where this approver gets their cards, or None for anyone else."""
    return next((t["channel"] for t in targets().values() if t["approver"] == user), None)


def homes():
    """The main workspace's folder, then each workspace folder inside it."""
    return [ROOT] + sorted(p.parent for p in ROOT.glob("*/config.json"))


def reader_company(settings=None):
    """Only a selected, configured workspace can commission a reader launch."""
    try:
        if not CONFIG.is_file():
            return None
        if settings is None:
            # A direct caller has no CLI selection. The import-time default and
            # the parent agent's company are not evidence of a workspace.
            selected = os.environ.get("APPROVALS_HOME")
            if not selected or not HOME.samefile(selected):
                return None
            settings = file_settings()
        workspaces = ((ROOT, "AP", "pokerskill"), (ROOT / "cratejoy", "CJ", "cratejoy"))
        matches = [(prefix, company) for home, prefix, company in workspaces
                   if home.is_dir() and HOME.samefile(home)]
        if len(matches) == 1 and settings.get("id_prefix") == matches[0][0]:
            return matches[0][1]
    except (OSError, ValueError, TypeError):
        return None


def choose(request_id=None, cwd=None):
    """The folder of the workspace a command is for: the one whose numbers the request carries, else the one
    whose folders hold the agent's working folder, else session env signals, else fail closed on multi-tenant
    ambiguous paths (or when every workspace configures folders), else the main one."""
    found = [(h, settings(h)) for h in homes()]
    if request_id:
        prefix = request_id.split("-")[0]
        for h, s in found:
            if s["id_prefix"] == prefix:
                return h
        raise ConfigError(f"no Slack workspace on this machine numbers its requests {prefix}-")
    here = Path(os.path.realpath(cwd or os.getcwd()))
    for h, s in found:
        for f in s["folders"]:
            f = Path(os.path.realpath(os.path.expanduser(f)))
            if here == f or f in here.parents:
                return h
    if len(found) > 1:
        root_real = Path(os.path.realpath(ROOT))
        subs = [(h, s) for h, s in found if Path(os.path.realpath(h)) != root_real]
        env_herdr = (os.environ.get("HERDR_SESSION") or "").strip().lower()
        env_email_name = Path(os.path.expanduser(os.environ["AGENT_EMAIL_HOME"])).name.lower() if os.environ.get("AGENT_EMAIL_HOME") else ""
        env_dash = (os.environ.get("POD_DASHBOARD_URL") or "").strip().lower()
        for h, s in subs:
            name = Path(os.path.realpath(h)).name.lower()
            ws_herdr = (s.get("default_herdr_session") or "").strip().lower()
            if env_herdr and ((ws_herdr and env_herdr == ws_herdr) or env_herdr == name or env_herdr.startswith(name + "-")):
                return h
            if env_email_name and env_email_name == name:
                return h
            if env_dash and (f".{name}." in env_dash or f"//{name}." in env_dash):
                return h
        user_home = Path(os.path.realpath(Path.home()))
        outside_home = here != user_home and user_home not in here.parents
        all_have_folders = all(bool(s.get("folders")) for _, s in found)
        if all_have_folders or outside_home:
            raise ConfigError(f"no Slack workspace covers {here}; set APPROVALS_HOME explicitly")
    return ROOT


def _required_tokens(s=None):
    """Token files this machine needs: bot_token_file unless SLACK_BOT_TOKEN is set, plus app_token_file only on a
    Socket Mode hub (a hub without record_url; a hub using record_url takes answers from the record without Socket
    Mode)."""
    s = file_settings() if s is None else s
    req = []
    if not os.environ.get("SLACK_BOT_TOKEN", "").strip():
        req.extend(REQUIRED)
    if is_hub() and not s.get("record_url") and not os.environ.get("SLACK_APP_TOKEN", "").strip():
        req.append("app_token_file")
    return req


def missing():
    """What this machine's settings lack: the token files, and who decides on a hub that keeps him in its settings."""
    s = file_settings()
    from . import store
    own = ["channel", "approver"] if is_hub() and not s.get("record_url") and not store.record() else []
    return [k for k in _required_tokens(s) + own if not s.get(k)]


def _tokens():
    s = file_settings()
    gaps = [k for k in _required_tokens(s) if not s.get(k)]
    if gaps:
        raise ConfigError(f"{CONFIG} needs: {', '.join(gaps)} (see config.example.json)")
    return s


def require(*, local=False):
    """Validate settings, optionally reading only the local file for startup configuration."""
    gaps = missing()
    if gaps:
        raise ConfigError(f"{CONFIG} needs: {', '.join(gaps)} (see config.example.json)")
    return file_settings() if local else settings()


def test_approver():
    return os.environ.get("APPROVALS_TEST_APPROVER") or settings().get("test_approver")


def is_test_run():
    return os.environ.get("APPROVALS_TEST") == "1"


def _read_env_file(path, key):
    path = Path(os.path.expanduser(path))
    if not path.exists():
        raise ConfigError(f"token file not found: {path}")
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise ConfigError(f"{key} not found in {path}")


def bot_token():
    tok = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if tok:
        return tok
    s = _tokens()
    return _read_env_file(s["bot_token_file"], s["bot_token_key"])


def app_token():
    tok = os.environ.get("SLACK_APP_TOKEN", "").strip()
    if tok:
        return tok
    s = _tokens()
    if not s.get("app_token_file"):
        raise ConfigError(f"{CONFIG} needs: app_token_file (see config.example.json)")
    return _read_env_file(s["app_token_file"], s["app_token_key"])


def record_token():
    """The token the pod dashboard's record takes from the hub: APPROVALS_RECORD_TOKEN or POD_DASHBOARD_HUB_TOKEN from
    the environment, else record_token_file/record_token_key, or a raw record_token in this machine's own settings.
    Read from the file alone: the full settings ask the record who may answer, which needs this token."""
    for env in ("APPROVALS_RECORD_TOKEN", "POD_DASHBOARD_HUB_TOKEN"):
        tok = os.environ.get(env, "").strip()
        if tok:
            return tok
    s = file_settings()
    if s.get("record_token_file"):
        return _read_env_file(s["record_token_file"], s.get("record_token_key", "APPROVALS_RECORD_TOKEN"))
    if s.get("record_token"):
        return s["record_token"]
    raise ConfigError("record_url is set but neither APPROVALS_RECORD_TOKEN, POD_DASHBOARD_HUB_TOKEN, "
                      "record_token_file nor record_token is")


def hostname():
    return socket.gethostname().split(".")[0]


def machine():
    """This machine's name as the fleet knows it (`make machine_file MACHINE=<name>`). A Mac's own name follows its
    network, so it is only the fallback."""
    if os.environ.get("APPROVALS_MACHINE"):
        return os.environ["APPROVALS_MACHINE"]
    try:
        return json.loads((ROOT / "machine.json").read_text())["name"]
    except (OSError, ValueError, KeyError):
        return hostname()


def hub():
    """The machine holding this workspace's records: the one named in its settings, else this one."""
    return file_settings().get("hub") or machine()


def is_hub():
    return hub() == machine()


def hub_url():
    url = file_settings().get("hub_url")
    if not url:
        raise ConfigError(f"{CONFIG} names {hub()} as the hub but gives no hub_url")
    return url.rstrip("/")


def hub_token():
    """Every machine that can post as the bot may use the hub, so the bot token is the shared secret, without
    sending it: the hub and its callers both derive this from it."""
    return hmac.new(bot_token().encode(), b"agent-approvals hub", hashlib.sha256).hexdigest()


def ensure_dirs():
    for d in (HOME, REQUESTS, LOGS):
        d.mkdir(parents=True, exist_ok=True)
