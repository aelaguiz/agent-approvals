"""The card reader sees the card and the approver's rules, with no Slack or real agent."""
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from approvals import cli, config, reader


def test_card_drawing_keeps_the_words_and_table_whole():
    quote = "A long quote\n" + "word " * 300
    cell = "value " * 300
    card = {
        "type": "price", "title": "Choose a price", "why": "People can buy it.",
        "answers": '"What about Mexico?"', "changes": "Include Mexico.",
        "stands": {"state": "still-shaping", "whole": "New pricing", "his_latest": '"What about Mexico?" today in chat with Pricing.'},
        "facts": [["Markets", ["US", "UK"]]],
        "quotes": [{"label": "Customer", "text": quote, "note": "Exact"}],
        "table": {"columns": ["Today", "Proposed"], "rows": [["old", cell]]},
        "options": [{"name": "Lower the price", "title": "to $59.99 in the US"}], "pick": "Lower the price",
        "parts": [{"title": "First", "note": "Test", "facts": [["Where", "US"]],
                   "quotes": [{"label": "Reply", "text": quote}]}],
        "sections": [{"title": "Details", "lines": ["Plain", ["Who", "Sam"], {"text": "Ready", "tag": "today"}]}],
        "approves": "Change the price", "does_not_approve": "Other prices",
    }
    text = reader.card_text(card)
    assert ('WHERE HE STANDS (the sender\'s claim): still-shaping; whole: New pricing; '
            'his latest: "What about Mexico?" today in chat with Pricing.') in text
    for part in ('ANSWERS: "What about Mexico?"', "Markets:   - US\n  - UK", f"SHOWN WORD FOR WORD (Customer):\n{quote}",
                 f"TABLE: Today | Proposed\n  old | {cell}", "CHOICE BUTTON: Lower the price (the writer's pick)\n  (what it does: to $59.99 in the US)",
                 "ROW 1: First (Test)", f"SHOWN WORD FOR WORD (Reply):\n{quote}",
                 "SECTION Details:\n  - Plain\n  - Who: Sam\n  - Ready · today", "A YES COVERS: Change the price"):
        assert part in text
    for what in ("A YES COVERS: Change the price", "WHAT CHANGED IN THIS VERSION: Include Mexico.",
                 "SHOWN WORD FOR WORD (Customer)", "TABLE: Today | Proposed", "OPTIONS:", "CHOICE BUTTON: Lower the price",
                 "ROW 1: First (Test)", "SECTION Details"):
        assert text.index(what) < text.index("WHY:")
    assert text.index("WHY:") < text.index("Markets:")


def test_card_drawing_puts_batch_items_before_why():
    text = reader.card_text({"title": "Send two emails", "approves": "Send to these recipients",
                             "items": ["Jo", ["Lee", "with the follow-up link"]], "why": "They asked for an update."})
    assert text.index("A YES COVERS:") < text.index("ITEMS:") < text.index("  1. Jo")
    assert text.index("  1. Jo") < text.index("  2. Lee · with the follow-up link") < text.index("WHY:")


def test_card_drawing_labels_gallery_part_and_option_videos():
    card = {
        "type": "creative", "title": "Review clips", "why": "Decides which ad runs.",
        "gallery": [
            {"image": "/abs/a.png", "label": "Still frame"},
            {"video": "/abs/b.mp4", "label": "Video only"},
            {"image": "/abs/c.png", "video": "/abs/c.mp4", "label": "Still and clip"},
        ],
        "options": [
            {"name": "Run clip A", "video": "/abs/a.mp4"},
            {"name": "Run still B", "image": "/abs/b.png"},
            {"name": "Run both C", "image": "/abs/c.png", "video": "/abs/c.mp4"},
        ],
        "pick": "Run clip A",
        "parts": [
            {"title": "Ad 1", "video": "/abs/1.mp4"},
            {"title": "Ad 2", "note": "9:16", "image": "/abs/2.png"},
            {"title": "Ad 3", "image": "/abs/3.png", "video": "/abs/3.mp4"},
        ],
        "approves": "Each clip", "does_not_approve": "Anything else",
    }
    text = reader.card_text(card)
    for expected in (
        "PICTURE: Still frame",
        "VIDEO: Video only",
        "PICTURE + VIDEO: Still and clip",
        "CHOICE BUTTON: Run clip A (the writer's pick) (with video)",
        "CHOICE BUTTON: Run still B (with picture)",
        "CHOICE BUTTON: Run both C (with picture and video)",
        "ROW 1: Ad 1 (with video)",
        "ROW 2: Ad 2 (9:16) (with picture)",
        "ROW 3: Ad 3 (with picture and video)",
    ):
        assert expected in text


def test_brief_selects_heading_and_includes_optional_knowledge(tmp_path):
    path = tmp_path / "rules.md"
    path.write_text("# Other\nIgnore\n## Writing to Sam\nRead once.\n### More\nDetails.\n## Next\nNot included.\n")
    settings = {"approver_name": "Sam", "reader_rules": f"{path}#Writing to Sam", "reader_knows": "poker and software."}
    brief = reader.brief({"title": "A card"}, settings)
    assert "approver, Sam, will" in brief
    assert "<how_he_reads>\n## Writing to Sam\nRead once.\n### More\nDetails.\n</how_he_reads>" in brief
    assert "Ignore" not in brief and "Not included" not in brief
    assert "What he already knows, so never count it: poker and software. He does not know" in brief
    assert brief.endswith(reader.ASK_TEXT)
    assert 'SHOULD THIS CARD EXIST YET: <yes, or "no: " and why, judged only from the sender\'s claim' in brief
    settings["reader_rules"] = str(path)
    assert "# Other\nIgnore" in reader.brief({}, settings)


def test_brief_without_optional_settings():
    brief = reader.brief({}, {"approver_name": "Sam"})
    assert "<how_he_reads>" not in brief and "What he already knows" not in brief
    assert "He does not know anything that happened inside the writer's work" in brief
    assert "does not remember approval cards by their numbers" in brief


@pytest.mark.parametrize("rules", ["missing.md", "rules.md#Missing"])
def test_missing_rules_fail_before_any_reader(rules, tmp_path, monkeypatch, capsys):
    (tmp_path / "rules.md").write_text("# Writing\nHere\n")
    (tmp_path / "card.json").write_text("{}")
    monkeypatch.setattr(reader, "run", lambda *args: pytest.fail("reader started"))
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Sam", "reader_rules": rules, "id_prefix": "AP"})
    with pytest.raises(SystemExit) as exc:
        cli.main(["read", "card.json"])
    assert exc.value.code == 2
    assert rules.split("#")[0] in capsys.readouterr().err


@pytest.mark.parametrize("which", ["claude", "codex", "codex through AI Manager"])
def test_reader_command_and_isolation(which, monkeypatch):
    calls = []
    result = SimpleNamespace(returncode=0, stdout="read\n")
    managed = which == "codex through AI Manager"
    monkeypatch.setattr(reader.shutil, "which", lambda name: "/somewhere/aim" if managed or which == "claude" else None)
    which, start = ("codex", ["aim", "codex", "run", "--"]) if managed else (which, ["codex"])
    monkeypatch.setenv("CLAUDE_CODE_REMOTE_MEMORY_DIR", "saved-memory")
    def fake_run(cmd, **kw):
        assert Path(kw["cwd"]).is_dir() and list(Path(kw["cwd"]).iterdir()) == []
        calls.append((cmd, kw))
        return result
    monkeypatch.setattr(reader.subprocess, "run", fake_run)
    monkeypatch.setattr(reader, "run_direct", lambda cmd, input_text, **kw:
                        fake_run(cmd, input=input_text, capture_output=True, text=True, **kw))
    assert reader.run("the brief", which) is result
    assert len(calls) == 1
    cmd, kw = calls[0]
    assert kw["input"] == "the brief" and kw["timeout"] == 300 and kw["capture_output"] and kw["text"]
    assert not Path(kw["cwd"]).exists()
    if which == "claude":
        assert cmd == ["claude", "-p", "--model", "opus", "--effort", "medium", "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--permission-mode", "manual", "--permission-prompts", "none"]
        assert "CLAUDE_CODE_REMOTE_MEMORY_DIR" not in kw["env"]
    else:
        assert cmd == start + ["exec", "--skip-git-repo-check", "-m", "gpt-6.1-terra", "-c", 'model_reasoning_effort="xhigh"', "-"]


@pytest.mark.parametrize("folder,prefix,expected", [
    ("cratejoy", "CJ", "cratejoy"), ("", "AP", "pokerskill"),
    ("other", "CJ", None), ("cratejoy", "AP", None),
])
def test_read_fallbacks_keep_the_selected_workspace_and_standalone_seat(folder, prefix, expected, monkeypatch):
    root = config.HOME
    monkeypatch.setattr(config, "ROOT", root)
    config.use(root / folder)
    config.HOME.mkdir(exist_ok=True)
    config.CONFIG.write_text(json.dumps({"id_prefix": prefix, "approver_name": "Sam"}))
    monkeypatch.setenv("APPROVALS_HOME", str(config.HOME))
    monkeypatch.setenv("PD_OWNER_COMPANY", "pokerskill")
    monkeypatch.setenv("AIMGR_CLAUDE_LAUNCH_SCOPE", "parent's launch")
    monkeypatch.setenv("PD_FOR", "ST-123")
    monkeypatch.setenv("PD_PROCESS", "PV-4")
    monkeypatch.setenv("PD_OWNER_MEMBER", "M-4")
    monkeypatch.setenv("PD_OWNER_SEAT", "area-editor")
    monkeypatch.setenv("AGENT_ID", "other-seat")
    monkeypatch.setenv("POD_DASHBOARD_AGENT_TOKEN_FILE", "/cache/other-seat.txt")
    monkeypatch.setenv("PD_PARENT_SESSION_ID", "parent-session")
    monkeypatch.delenv("PD_OWNER_POD", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setattr(reader.shutil, "which", lambda name: "aim")
    calls = []

    def run(cmd, *, env, cwd, **kw):
        assert not list(Path(cwd).iterdir())
        assert env["PD_LAUNCH_KIND"] == "approvals_cold_read"
        assert env.get("PD_OWNER_COMPANY") == expected
        same_company = expected == "pokerskill"
        assert env.get("PD_FOR") == ("ST-123" if same_company else None)
        assert env.get("PD_PROCESS") == ("PV-4" if same_company else None)
        if cmd[0] == "claude":
            assert "AIMGR_CLAUDE_LAUNCH_SCOPE" not in env
        assert env.get("PD_OWNER_MEMBER") == ("M-4" if same_company else None)
        assert env.get("PD_OWNER_SEAT") == ("area-editor" if same_company else None)
        assert env.get("PD_OWNER_POD") is None
        assert env.get("PD_PARENT_SESSION_ID") == "parent-session"
        calls.append(cmd[0])
        return subprocess.CompletedProcess(cmd, int(cmd[0] != "claude"), stdout="read\n", stderr="")

    monkeypatch.setattr(reader.subprocess, "run", run)
    monkeypatch.setattr(reader, "run_direct", run)
    Path("card.json").write_text("{}")
    cli.main(["read", "card.json"])
    assert calls == ["aim", "codex", "claude"]


def test_codex_reader_uses_the_machines_own_login_when_ai_manager_refuses(monkeypatch):
    calls = []
    pooled = SimpleNamespace(returncode=1, stdout="pooled output", stderr="pooled error")
    direct = SimpleNamespace(returncode=0, stdout="read\n", stderr="")
    monkeypatch.setattr(reader.shutil, "which", lambda name: "/somewhere/aim")
    times = iter([100, 112])
    monkeypatch.setattr(reader.time, "monotonic", lambda: next(times))
    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return pooled if cmd[0] == "aim" else direct
    monkeypatch.setattr(reader.subprocess, "run", fake_run)
    monkeypatch.setattr(reader, "run_direct", lambda cmd, input_text, **kw:
                        fake_run(cmd, input=input_text, capture_output=True, text=True, **kw))
    assert reader.run("the brief", "codex") is direct
    assert len(calls) == 2
    assert [cmd[0] for cmd, _ in calls] == ["aim", "codex"] and calls[0][0][4:] == calls[1][0][1:]
    assert calls[0][1]["timeout"] == 300 and calls[1][1]["timeout"] == 288
    assert direct.stdout == "read\n" and direct.stderr == ""


def test_codex_reader_reports_both_failures(monkeypatch):
    pooled = subprocess.CompletedProcess(["aim"], 1, stdout="pooled output", stderr="pooled error")
    direct = subprocess.CompletedProcess(["codex"], 2, stdout="direct output", stderr="direct error")
    results = iter([pooled, direct])
    monkeypatch.setattr(reader.shutil, "which", lambda name: "aim")
    monkeypatch.setattr(reader.subprocess, "run", lambda *args, **kwargs: next(results))
    monkeypatch.setattr(reader, "run_direct", lambda *args, **kwargs: next(results))
    result = reader.run("the brief", "codex")
    assert result is direct and result.returncode == 2
    assert result.stderr.index("pooled output") < result.stderr.index("direct output")
    assert "pooled error" in result.stderr and "direct error" in result.stderr


def test_codex_reader_does_not_fallback_when_budget_is_gone(monkeypatch):
    pooled = subprocess.CompletedProcess(["aim"], 1, stdout="", stderr="failed")
    times = iter([100, 400])
    monkeypatch.setattr(reader.shutil, "which", lambda name: "aim")
    monkeypatch.setattr(reader.time, "monotonic", lambda: next(times))
    calls = []
    def fake_run(cmd, **kw):
        calls.append(cmd)
        return pooled
    monkeypatch.setattr(reader.subprocess, "run", fake_run)
    monkeypatch.setattr(reader, "run_direct", lambda cmd, input_text, **kw:
                        fake_run(cmd, input=input_text, capture_output=True, text=True, **kw))
    assert reader.run("the brief", "codex") is pooled
    assert len(calls) == 1


@pytest.mark.parametrize("attempt", [0, 1])
def test_codex_reader_propagates_timeout(monkeypatch, attempt):
    error = subprocess.TimeoutExpired("codex", 300)
    calls = []
    monkeypatch.setattr(reader.shutil, "which", lambda name: "aim")
    def fake_run(cmd, **kw):
        calls.append(cmd)
        if len(calls) == attempt + 1:
            raise error
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed")
    monkeypatch.setattr(reader.subprocess, "run", fake_run)
    monkeypatch.setattr(reader, "run_direct", lambda cmd, input_text, **kw:
                        fake_run(cmd, input=input_text, capture_output=True, text=True, **kw))
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        reader.run("the brief", "codex")
    assert exc.value is error and len(calls) == attempt + 1


def test_all_cards_are_checked_before_starting(tmp_path, monkeypatch, capsys):
    (tmp_path / "good.json").write_text("{}")
    (tmp_path / "bad.json").write_text("[]")
    monkeypatch.setattr(reader, "run", lambda *args: pytest.fail("reader started"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["read", "good.json", "bad.json"])
    assert exc.value.code == 2
    assert "bad.json" in capsys.readouterr().err


def test_readers_run_together_and_results_are_in_file_order(tmp_path, monkeypatch, capsys):
    for name in ("a", "b"):
        (tmp_path / f"{name}.json").write_text(json.dumps({"title": name}))
    barrier = threading.Barrier(2, timeout=5)
    calls = []
    directories = set()
    def fake_run(cmd, *, input, env, cwd, **kw):
        assert env["PD_OWNER_COMPANY"] == "pokerskill"
        assert not list(Path(cwd).iterdir())
        directories.add(cwd)
        calls.append(cmd[0])
        barrier.wait()
        return SimpleNamespace(returncode=0, stdout="first\n" if "TITLE: a" in input else "second\n")
    monkeypatch.setattr(config, "ROOT", config.HOME)
    monkeypatch.setattr(reader.shutil, "which", lambda name: None)
    monkeypatch.setattr(reader.subprocess, "run", fake_run)
    monkeypatch.setattr(reader, "run_direct", lambda cmd, input_text, **kw: fake_run(cmd, input=input_text, **kw))
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    cli.main(["read", "a.json", "b.json"])
    assert calls == ["claude", "claude"]
    assert capsys.readouterr().out == "a.json:\nfirst\nb.json:\nsecond\n"
    cli.main(["read", "a.json", "b.json", "--with", "codex"])
    assert calls[-2:] == ["codex", "codex"]
    assert len(directories) == 4 and not any(Path(d).exists() for d in directories)


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("codex", 300, output=b"partial output"),
                                   subprocess.CalledProcessError(1, "codex", output="partial output", stderr="failed")])
def test_reader_failure_names_card_and_output(tmp_path, monkeypatch, capsys, error):
    (tmp_path / "card.json").write_text("{}")
    def fake_run(*args):
        raise error
    monkeypatch.setattr(reader, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        cli.main(["read", "card.json"])
    assert exc.value.code == 1
    error_text = capsys.readouterr().err
    assert "card.json" in error_text and "partial output" in error_text


@pytest.mark.parametrize("card_type", ["content", "experiment", "page", "player_message", "price"])
def test_read_prints_primitive_questions_for_product_cards(card_type, tmp_path, monkeypatch, capsys):
    (tmp_path / "card.json").write_text(json.dumps({"type": card_type, "title": "Build a thing"}))
    monkeypatch.setattr(reader, "run", lambda *args: SimpleNamespace(returncode=0, stdout="HE WOULD STOP AT:\nnowhere\n"))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    cli.main(["read", "card.json"])
    out = capsys.readouterr().out
    assert "Name every new thing this would give users or change for them" in out
    assert "Does this change anything for anyone it isn't for?" in out


@pytest.mark.parametrize("card_type", ["budget", "reply", "email", "meta_action", "creative", "money", "purchase", "account"])
def test_read_omits_primitive_questions_for_non_product_cards(card_type, tmp_path, monkeypatch, capsys):
    (tmp_path / "card.json").write_text(json.dumps({"type": card_type, "title": "Ops action"}))
    monkeypatch.setattr(reader, "run", lambda *args: SimpleNamespace(returncode=0, stdout="HE WOULD STOP AT:\nnowhere\n"))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    cli.main(["read", "card.json"])
    out = capsys.readouterr().out
    assert "Name every new thing this would give users or change for them" not in out


@pytest.mark.parametrize("card_type", ["content", "experiment", "page", "player_message", "price"])
def test_guide_prints_primitive_questions_for_product_cards(card_type, monkeypatch, capsys):
    monkeypatch.setattr(cli.store, "corrections", lambda _: [])
    cli.main(["guide", card_type])
    out = capsys.readouterr().out
    assert "Before writing this card, answer these four questions in writing" in out
    assert "Name every new thing this would give users or change for them" in out
    assert "Does this change anything for anyone it isn't for?" in out


@pytest.mark.parametrize("card_type", ["budget", "reply", "email", "meta_action", "creative", "money", "purchase", "account"])
def test_guide_omits_primitive_questions_for_non_product_cards(card_type, monkeypatch, capsys):
    monkeypatch.setattr(cli.store, "corrections", lambda _: [])
    cli.main(["guide", card_type])
    out = capsys.readouterr().out
    assert "Before writing this card, answer these four questions in writing" not in out


def test_ask_text_includes_cold_decider_background_stakes_and_tradeoff_stop_criteria():
    prompt = reader.ASK_TEXT
    assert '(missing from the card)' in prompt
    assert "omits plain-English background" in prompt
    assert "omits why it matters to users, the product, or the team" in prompt
    assert "genuine downside or consequential alternative on a non-trivial proposal" in prompt
    assert "do not stop for a missing tradeoff on an obvious zero-downside repair" in prompt
    assert "never ask for a second option button on a plain Approve/No proposal" in prompt


@pytest.mark.parametrize("folder,prefix,company", [("", "AP", "pokerskill"), ("cratejoy", "CJ", "cratejoy")])
def test_direct_reader_binds_only_the_explicit_workspace(tmp_path, monkeypatch, folder, prefix, company):
    root = config.HOME
    monkeypatch.setattr(config, "ROOT", root)
    selected = root / folder
    selected.mkdir(exist_ok=True)
    (selected / "config.json").write_text(json.dumps({"id_prefix": prefix}))
    alias = tmp_path / "linked"
    alias.symlink_to(selected, target_is_directory=True)
    config.use(alias)
    monkeypatch.setenv("APPROVALS_HOME", str(selected))
    monkeypatch.setenv("PD_OWNER_COMPANY", "other")
    monkeypatch.setenv("PD_OWNER_MEMBER", "M-9")
    monkeypatch.setenv("PD_FOR", "ST-7")
    monkeypatch.setattr(reader, "run_direct", lambda cmd, **kw: kw["env"])

    assert config.reader_company(config.file_settings()) == company
    env = reader.run("brief", "claude")
    assert env["PD_OWNER_COMPANY"] == company
    assert "PD_OWNER_MEMBER" not in env and "PD_FOR" not in env
    assert "PD_OWNER_COMPANY" not in reader.run("brief", "claude", None)
    monkeypatch.delenv("APPROVALS_HOME")
    assert "PD_OWNER_COMPANY" not in reader.run("brief", "claude")

    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "config.json").write_bytes(config.CONFIG.read_bytes())
    monkeypatch.setenv("APPROVALS_HOME", str(copy))
    assert "PD_OWNER_COMPANY" not in reader.run("brief", "claude")
    config.use(copy)
    assert "PD_OWNER_COMPANY" not in reader.run("brief", "claude")
