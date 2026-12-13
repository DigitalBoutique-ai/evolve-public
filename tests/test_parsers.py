import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import MAIN_SID
from parsers import ClaudeAIParser, ClaudeCodeParser, CodexParser, Source, WindowsAdapter

EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


def _src(agent, root, account=None):
    return Source(agent=agent, root=Path(root), machine="testbox", account=account)


def test_claude_discover_skips_subagent_files(world):
    src = _src("claude", world["home"] / ".claude-a")
    files = ClaudeCodeParser().discover(src, EPOCH)
    names = {f.name for f in files}
    assert f"{MAIN_SID}.jsonl" in names
    assert not any(n.startswith("agent-") for n in names)
    assert not any("subagents" in f.parts for f in files)


def test_claude_parse(world):
    root = world["home"] / ".claude-a"
    path = next(root.glob(f"projects/*/{MAIN_SID}.jsonl"))
    s = ClaudeCodeParser().parse(path, _src("claude", root))
    assert s.session_id == MAIN_SID
    assert s.cwd == "/Users/test/Code/demo-app" and s.git_branch == "main"
    assert s.malformed_lines == 1
    assert s.unknown_types["claude:brand-new-record-type"] == 1
    assert s.account_hints["claude_account_uuids"] == {"11111111-1111-4111-8111-111111111111"}
    alltext = " ".join(t.text for t in s.turns)
    assert "SIDECHAIN_MARKER" not in alltext
    assert "injected context" not in alltext  # system-reminder stripped
    # msg_1 split over two records -> one assistant turn, usage counted once (last record wins)
    a1 = [t for t in s.turns if t.msg_id == "msg_1"]
    assert len(a1) == 1 and a1[0].tool_calls[0].name == "Bash"
    assert s.tokens == {"input": 130, "cache_creation": 50, "cache_read": 1000, "output": 55}
    bash = a1[0].tool_calls[0]
    assert bash.exit_code == 1 and bash.error
    calls = {tc.name: tc for t in s.turns for tc in t.tool_calls}
    assert "SUBAGENT_SUMMARY" in calls["Agent"].result_summary  # parent keeps subagent summary
    assert calls["Edit"].rejected_by_user and calls["Edit"].permission == "deny:user"
    users = [t for t in s.turns if t.role == "user"]
    assert users[1].text.startswith("no, that's wrong")
    assert (s.ended_at - s.started_at) == timedelta(minutes=40)


def test_claude_parse_refuses_subagent_path(world, tmp_path):
    p = tmp_path / "agent-x.jsonl"
    p.write_text('{"type":"user","message":{"content":"x"},"timestamp":"2026-01-01T00:00:00Z"}\n')
    assert ClaudeCodeParser().parse(p, _src("claude", tmp_path)) is None


def test_codex_current(world):
    root = world["home"] / ".codex-t"
    path = next(root.glob("sessions/*/*/*/*.jsonl"))
    s = CodexParser().parse(path, _src("codex", root))
    assert s.session_id == "bbbbbbbb-0000-4000-8000-000000000001"
    assert s.git_branch == "feature/x" and s.cwd == "/Users/test/Code/codex-app"
    assert s.account_hints["codex_account_ids"] == {"acct-codex-test-1"}
    assert s.malformed_lines == 1 and s.unknown_types["codex:brand_new_codex_type"] == 1
    texts = [t.text for t in s.turns]
    assert not any("ENV_CONTEXT_MARKER" in t for t in texts)
    assert not any("developer instructions" in t for t in texts)
    calls = [tc for t in s.turns for tc in t.tool_calls]
    assert calls[0].name == "exec" and calls[0].exit_code == 2 and calls[0].error
    assert calls[1].exit_code == 0 and calls[1].input_summary == "cmd=git status"
    assert s.tokens == {"input": 1000, "cache_read": 4000, "cache_creation": 0, "output": 300}


def test_codex_legacy_archived(world):
    root = world["home"] / ".codex-t"
    files = CodexParser().discover(_src("codex", root), EPOCH)
    legacy = [f for f in files if "archived_sessions" in f.parts]
    assert len(legacy) == 1
    if shutil.which("zstd"):
        assert legacy[0].suffix == ".zst"
    s = CodexParser().parse(legacy[0], _src("codex", root))
    assert s.session_id == "cccccccc-0000-4000-8000-000000000001"
    assert s.turns[0].role == "user" and "LEGACY_MARKER" in s.turns[0].text
    tc = s.turns[1].tool_calls[0]
    assert tc.name == "shell" and tc.exit_code == 0 and "bash -lc ls" in tc.input_summary
    assert s.turns[-1].text == "Listed."


def test_claude_ai_window_and_zip(world):
    root = world["tmp"] / "inbox" / "acme"
    p = ClaudeAIParser()
    files = p.discover(_src("claude_ai", root, "acme"), EPOCH)
    assert {f.name for f in files} == {"conversations.json", "export.zip"}
    since = datetime.now(UTC) - timedelta(days=4)
    for f in files:
        sessions = list(p.parse_all(f, _src("claude_ai", root, "acme"), since))
        assert [s.session_id for s in sessions] == ["dddddddd-0000-4000-8000-000000000001"]


def test_windows_stub():
    with pytest.raises(NotImplementedError):
        WindowsAdapter().pull({})
