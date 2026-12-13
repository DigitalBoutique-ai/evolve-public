import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml
from planted import fill

FIX = Path(__file__).parent / "fixtures"
MAIN_SID = "aaaaaaaa-0000-4000-8000-000000000001"


def _put(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(fill(src.read_text()))
    return dest


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A fake machine: two Claude config dirs, one CODEX_HOME, a claude.ai inbox, and config."""
    home = tmp_path / "home"
    evolve = tmp_path / "evolve"
    monkeypatch.setenv("EVOLVE_HOME", str(evolve))
    monkeypatch.setenv("EVOLVE_MACHINE", "testbox")

    proj = home / ".claude-a" / "projects" / "-Users-test-Code-demo-app"
    _put(FIX / "claude/session_main.jsonl", proj / f"{MAIN_SID}.jsonl")
    _put(FIX / "claude/agent-sub1.jsonl", proj / "agent-sub1.jsonl")
    _put(FIX / "claude/agent-sub1.jsonl", proj / MAIN_SID / "subagents" / "agent-nested.jsonl")
    _put(FIX / "claude/session_unknown.jsonl", proj / "aaaaaaaa-0000-4000-8000-000000000002.jsonl")
    _put(FIX / "claude/session_glob.jsonl", proj / "aaaaaaaa-0000-4000-8000-000000000003.jsonl")

    codex = home / ".codex-t"
    _put(FIX / "codex/rollout-current.jsonl",
         codex / "sessions/2026/11/21/rollout-2026-11-21T10-00-00-bbbbbbbb-0000-4000-8000-000000000001.jsonl")  # fmt: skip
    legacy = _put(FIX / "codex/rollout-legacy.jsonl",
                  codex / "archived_sessions/rollout-2025-04-01T10-00-00-cccccccc-0000-4000-8000-000000000001.jsonl")  # fmt: skip
    if shutil.which("zstd"):
        subprocess.run(["zstd", "-q", "--rm", str(legacy)], check=True)

    inbox = tmp_path / "inbox"
    conv = _put(FIX / "claude_ai/conversations.json", inbox / "acme" / "conversations.json")
    with zipfile.ZipFile(inbox / "acme" / "export.zip", "w") as z:  # same convs again: must be idempotent
        z.write(conv, "data/conversations.json")

    cfg = {
        "this_machine": "testbox",
        "machines": {
            "testbox": {
                "primary": True,
                "home": "/Users/test",
                "sources": [
                    {"agent": "claude", "path": str(home / ".claude-a")},
                    {"agent": "codex", "path": str(codex), "account": "sam"},
                ],
            }
        },
        "accounts": {
            "ana": {
                "claude_account_uuids": ["11111111-1111-4111-8111-111111111111"],
                "codex_account_ids": ["acct-codex-test-1"],
            },  # fmt: skip
            "sam": {},
            "acme": {},
        },
        "project_globs": [{"machine": "*", "path": "~/Code/acme-*", "account": "acme"}],
        "allowlist": {"emails": ["team@ourteam.dev"], "phones": []},
        "paths": {"inbox": str(inbox)},
    }
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    return {"home": home, "evolve": evolve, "config": cfg_path, "tmp": tmp_path}
