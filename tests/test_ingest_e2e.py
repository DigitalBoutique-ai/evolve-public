import argparse
import json

import ingest
from conftest import MAIN_SID
from planted import must_not_survive


def _args(world, **kw):
    base = dict(since=None, pull=False, dry_run=False, sample=0, seed=None, config=str(world["config"]),
                json=False, verbose=False)  # fmt: skip
    base.update(kw)
    return argparse.Namespace(**base)


def _records(evolve):
    return {p.stem: json.loads(p.read_text()) for p in (evolve / "sessions").rglob("*.jsonl")}


def test_full_run(world):
    res = ingest.run(_args(world))
    evolve = world["evolve"]
    recs = _records(evolve)
    by = {r["session_id"]: r for r in recs.values()}

    main = by[MAIN_SID]
    assert main["account"] == "ana" and main["account_method"] == "account_id"
    assert main["schema_version"] == 2 and main["agent"] == "claude"
    assert main["project"] == "demo-app"
    assert main["resume_cmd"].endswith(f"claude --resume {MAIN_SID}")
    assert main["duration_s"] == 40 * 60
    assert main["active_duration_s"] == 8 * 60  # the 32-minute gap is removed
    assert main["tokens_in"] == 1180 and main["tokens_out"] == 55
    assert main["window"]["active_s"] == 8 * 60 and main["window"]["tokens_in"] == 1180
    assert (evolve / "sessions/ana/claude" / f"{MAIN_SID}.jsonl").exists()

    assert by["bbbbbbbb-0000-4000-8000-000000000001"]["account"] == "ana"  # codex account id
    legacy = by["cccccccc-0000-4000-8000-000000000001"]
    assert legacy["account"] == "sam" and legacy["account_method"] == "config_dir"
    assert by["aaaaaaaa-0000-4000-8000-000000000003"]["account"] == "acme"  # glob

    unk = by["aaaaaaaa-0000-4000-8000-000000000002"]
    assert unk["account"] == "unknown" and unk["turns"] == [] and unk["turn_count"] == 2
    assert res["summary"]["unknown_sessions"] == 1

    ai = by["dddddddd-0000-4000-8000-000000000001"]
    assert ai["agent"] == "claude_ai" and ai["account"] == "acme"
    assert ai["resume_cmd"] == "https://claude.ai/chat/dddddddd-0000-4000-8000-000000000001"
    assert "dddddddd-0000-4000-8000-000000000002" not in by  # outside window

    assert res["summary"]["redactions"]["anthropic_key"] >= 2
    st = json.loads((evolve / "state.json").read_text())
    assert st["last_run_id"] == res["summary"]["run_id"]
    assert not (evolve / "raw").exists()


def test_no_planted_secret_survives(world):
    """Regression: grep everything under ~/.evolve/ for every planted secret."""
    ingest.run(_args(world))
    evolve = world["evolve"]
    blobs = {p: p.read_text(errors="replace") for p in evolve.rglob("*") if p.is_file()}
    assert blobs, "fixture run wrote nothing"
    leaks = [(str(p.relative_to(evolve)), s[:12]) for p, txt in blobs.items() for s in must_not_survive() if s in txt]
    assert not leaks, f"planted secrets survived redaction: {leaks}"
    everything = "\n".join(blobs.values())
    for marker in ("SIDECHAIN_MARKER", "AGENT_FILE_MARKER", "UNKNOWN_ACCOUNT_MARKER", "ENV_CONTEXT_MARKER",
                   "jane.private"):  # fmt: skip
        assert marker not in everything, marker
    assert "team@ourteam.dev" in everything  # allowlisted email kept
    assert "1000234567891232" in everything  # order number not mistaken for a card


def test_dry_run_writes_nothing(world):
    res = ingest.run(_args(world, dry_run=True))
    assert res["summary"]["sessions"] >= 5
    assert not world["evolve"].exists()


def test_since_does_not_advance_state(world):
    ingest.run(_args(world, since="2026-01-01"))
    assert not (world["evolve"] / "state.json").exists()


def test_idempotent_rerun(world):
    ingest.run(_args(world))
    first = set(_records(world["evolve"]))
    ingest.run(_args(world, since="2020-01-01"))
    assert set(_records(world["evolve"])) == first


def test_demo_output(world, capsys):
    ingest.print_demo(ingest.run(_args(world)), sample=2, seed=1)
    out = capsys.readouterr().out
    assert "TOTAL" in out and "Unknown-account sessions: 1" in out and '"schema_version": 2' in out


def test_window_clips_old_activity(world):
    from datetime import UTC, datetime, timedelta

    since = (datetime.now(UTC) - timedelta(days=1) + timedelta(minutes=5)).date().isoformat()
    res = ingest.run(_args(world, since=since))
    for r in res["records"]:
        assert r["window"]["active_s"] <= r["active_duration_s"]
        assert r["window"]["tokens_in"] <= r["tokens_in"]


def test_skip_rules(world):
    import yaml

    cfg = yaml.safe_load(world["config"].read_text())
    cfg["skip"] = [{"cwd_glob": "*/elsewhere"}]
    world["config"].write_text(yaml.safe_dump(cfg))
    res = ingest.run(_args(world))
    assert res["summary"]["stats"]["skipped_by_config"] == 1
    assert res["summary"]["unknown_sessions"] == 0


def test_skip_rule_keys():
    from parsers import RawSession, Turn

    s = RawSession(session_id="x", agent="codex", machine="m", source_path="p", cwd="/u/.claude-mem/observer-sessions")
    s.turns = [Turn(role="assistant", ts=None, text="[external_agent_tool_call: Read]")]
    assert ingest.skipped_by_config(s, {"skip": [{"cwd_glob": "*/observer-sessions*"}]})
    mirror = {"skip": [{"agent": "codex", "zero_tokens": True, "text_marker": "[external_agent_tool_call"}]}
    assert ingest.skipped_by_config(s, mirror)
    s.tokens = {"input": 5}
    assert not ingest.skipped_by_config(s, mirror)


def test_secret_at_truncation_boundary_is_redacted(world):
    """Truncation happens after redaction: a key straddling the cut must not leave a fragment."""
    from parsers import MAX_TEXT
    from planted import SECRETS

    proj = next((world["home"] / ".claude-a" / "projects").iterdir())
    key = SECRETS["ANTHROPIC_KEY"]
    pad = "x " * ((MAX_TEXT - 20) // 2)
    line = {"type": "user", "sessionId": "aaaaaaaa-0000-4000-8000-0000000000ff", "cwd": "/Users/test/Code/acme-x",
            "timestamp": json.loads((proj / f"{MAIN_SID}.jsonl").read_text().splitlines()[1])["timestamp"],
            "message": {"role": "user", "content": pad + key + " tail"}}  # fmt: skip
    (proj / "aaaaaaaa-0000-4000-8000-0000000000ff.jsonl").write_text(json.dumps(line) + "\n")
    ingest.run(_args(world))
    out = (world["evolve"] / "sessions/acme/claude/aaaaaaaa-0000-4000-8000-0000000000ff.jsonl").read_text()
    assert key[:16] not in out


def test_an_unreachable_machine_is_skipped_and_caught_up_next_run(world, monkeypatch):
    """A sleeping laptop must not fail the run: the pull is skipped, the rest is ingested, and the next pull from that
    machine reaches back to its own last good pull."""
    from datetime import UTC, datetime, timedelta

    import yaml

    cfg = yaml.safe_load(world["config"].read_text())
    cfg["machines"]["laptop"] = {"ssh_host": "laptop-lan", "sources": [{"agent": "claude", "path": "~/.claude"}]}
    cfg["machines"]["studio"] = {"ssh_host": "studio-lan", "sources": [{"agent": "claude", "path": "~/.claude"}]}
    world["config"].write_text(yaml.safe_dump(cfg))
    asked = []
    down = {"laptop"}

    def fake_pull(name, m, since, raw_root):
        asked.append((name, since))
        if name in down:
            raise RuntimeError("ssh: connect to host laptop-lan port 22: Operation timed out")
        return [], {}

    monkeypatch.setattr(ingest, "pull_machine", fake_pull)
    first = ingest.run(_args(world, pull=True))
    assert first["summary"]["pull_failures"].keys() == {"laptop"}
    assert any(r["session_id"] == MAIN_SID for r in first["records"])  # local sessions still ingested
    st = ingest.load_pull_state(world["evolve"])
    assert st["laptop"]["ok"] is False and "last_ok" not in st["laptop"]
    assert st["studio"]["ok"] is True and st["studio"]["last_ok"] == first["summary"]["window"]["until"]

    # dry run: pull state untouched
    before = ingest.pull_state_path(world["evolve"]).read_text()
    ingest.run(_args(world, pull=True, dry_run=True))
    assert ingest.pull_state_path(world["evolve"]).read_text() == before

    # studio succeeded once, then misses a run; when it's back, it reads from its last good pull, not the run's window
    down = {"studio"}
    ingest.run(_args(world, pull=True))
    st = ingest.load_pull_state(world["evolve"])
    assert st["studio"]["ok"] is False and st["studio"]["last_ok"] == first["summary"]["window"]["until"]
    missed = datetime.now(UTC) - timedelta(days=3)  # as if studio's last good pull was three days ago
    st["studio"]["last_ok"] = missed.isoformat()
    ingest.save_pull_state(world["evolve"], st)
    down = set()
    asked.clear()
    since = datetime.now(UTC).date().isoformat()
    ingest.run(_args(world, pull=True, since=since))
    got = dict(asked)
    assert got["studio"] == missed
    assert got["laptop"] == datetime.fromisoformat(since).astimezone().astimezone(UTC)  # never pulled: the run's window
    st = ingest.load_pull_state(world["evolve"])
    assert st["studio"]["ok"] and st["laptop"]["ok"]

    floor = datetime(2026, 1, 1, tzinfo=UTC)
    old = {"last_ok": (floor - timedelta(days=5)).isoformat()}
    assert ingest.machine_since(old, floor + timedelta(days=9), floor) == floor  # never before window.max_days
