"""Synthetic normalized records for Phase 2 tests. Never built from real data."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

RUN = "20261120T000000Z-test01"
SINCE = datetime(2026, 11, 20, tzinfo=UTC)


def ts(minutes: float) -> str:
    return (SINCE + timedelta(minutes=minutes)).isoformat()


def tc(name: str, inp: str = "", exit_code=0, error=None, rejected=False, permission=None, edits=None) -> dict:
    d = {"name": name, "input": inp, "exit_code": exit_code, "error": error, "rejected_by_user": rejected,
         "permission": permission}  # fmt: skip
    if edits:
        d["edits"] = edits
    return d


def turn(role: str, minute: float, text: str = "", calls=None) -> dict:
    return {"role": role, "ts": ts(minute), "text": text, "tool_calls": calls or []}


def record(sid: str, account: str, turns: list[dict], agent="claude", project="demo", entrypoint="cli", active_s=600,
           start=0.0) -> dict:  # fmt: skip
    return {
        "schema_version": 2, "session_id": sid, "agent": agent, "account": account, "account_method": "account_id",
        "machine": "testbox", "project": project, "cwd": f"/Users/test/Code/{project}", "git_branch": "main",
        "started_at": ts(start), "ended_at": ts(start + 30), "duration_s": 1800, "active_duration_s": active_s,
        "turns": turns, "tokens": {}, "tokens_in": 0, "tokens_out": 0,
        "resume_cmd": f"cd /Users/test/Code/{project} && claude --resume {sid}",
        "window": {"since": SINCE.isoformat(), "active_s": active_s, "tokens_in": 0, "tokens_out": 0, "turns": len(turns)},
        "meta": {"entrypoint": entrypoint}, "run_id": RUN, "ingested_at": ts(0), "redactions": {},
    }  # fmt: skip


def write_world(home: Path, recs: list[dict]) -> None:
    (home / "runs").mkdir(parents=True, exist_ok=True)
    (home / "runs" / f"{RUN}-ingest.json").write_text(json.dumps({
        "run_id": RUN, "dry_run": False,
        "window": {"since": SINCE.isoformat(), "until": ts(60 * 24 * 7), "reason": "test"},
    }))  # fmt: skip
    for r in recs:
        p = home / "sessions" / r["account"] / r["agent"] / f"{r['session_id']}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r) + "\n")


PASTED = (
    "Context for this repo: we deploy with the Vercel CLI from the main branch only after typecheck passes, the "
    "database is Neon Postgres with Drizzle migrations in the drizzle folder, secrets live in the macOS keychain and "
    "never in env files, and every pull request needs a reviewer who did not write it before it can be merged."
)
