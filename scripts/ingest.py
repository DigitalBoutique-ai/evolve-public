#!/usr/bin/env python3
"""evolve ingest: read agent sessions, redact them, and write normalized records.

    ingest.py [--since YYYY-MM-DD] [--pull] [--dry-run] [--sample N] [--config PATH]

Raw session text is never written to ~/.evolve/. Files pulled from other machines land in
~/.evolve/raw/<machine>/ only long enough to be parsed and are deleted straight after, even
on failure.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import logging
import os
import random
import shlex
import shutil
import subprocess
import sys
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from accounts import UNKNOWN, AccountResolver, realpath_key
from evolve_config import (
    SCHEMA_VERSION,
    evolve_home,
    expand,
    load_config,
    load_state,
    primary_machine,
    resolve_window,
    save_state,
    this_machine,
)
from parsers import MAX_INPUT, MAX_RESULT, MAX_TEXT, PARSERS, RawSession, Source, truncate
from redact import Redactor

log = logging.getLogger("evolve.ingest")
REPO = Path(__file__).resolve().parent.parent
DEFAULT_HOMES = {"claude": os.path.expanduser("~/.claude"), "codex": os.path.expanduser("~/.codex")}


# --------------------------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------------------------


def _history_ids(root: Path) -> set[str]:
    """Session IDs listed in a Claude config dir's history.jsonl (only the IDs are kept)."""
    ids: set[str] = set()
    p = root / "history.jsonl"
    if not p.exists():
        return ids
    with open(p, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                sid = json.loads(line).get("sessionId")
            except (json.JSONDecodeError, AttributeError):
                continue
            if sid:
                ids.add(sid)
    return ids


def local_sources(cfg: dict, machine: str) -> list[Source]:
    m = (cfg.get("machines") or {}).get(machine) or {}
    out = []
    for s in m.get("sources") or []:
        root = Path(expand(s["path"]))
        src = Source(agent=s["agent"], root=root, machine=machine, account=s.get("account"),
                     label=s.get("label") or root.name)  # fmt: skip
        if src.agent == "claude":
            src.history_ids = _history_ids(root)
        out.append(src)
    return out


def inbox_sources(cfg: dict, machine: str) -> list[Source]:
    inbox = Path(expand(cfg["paths"].get("inbox")) or REPO / "inbox")
    if not inbox.exists():
        return []
    return [Source(agent="claude_ai", root=d, machine=machine, account=d.name, label=f"inbox/{d.name}")
            for d in sorted(inbox.iterdir()) if d.is_dir()]  # fmt: skip


def _ssh(host: str, cmd: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, cmd],
                          capture_output=True, text=True, timeout=timeout)  # fmt: skip


def pull_state_path(home: Path) -> Path:
    return home / "pull-state.json"


def load_pull_state(home: Path) -> dict:
    p = pull_state_path(home)
    return json.loads(p.read_text()) if p.exists() else {}


def save_pull_state(home: Path, st: dict) -> None:
    p = pull_state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(p)


def machine_since(entry: dict | None, run_since: datetime, floor: datetime) -> datetime:
    """Where one machine's pull starts: the run's window, or earlier if the machine missed pulls (never before
    the window.max_days floor). A machine never pulled yet starts with the run."""
    last = (entry or {}).get("last_ok")
    if not last:
        return run_since
    return max(min(run_since, datetime.fromisoformat(last)), floor)


def pull_machine(name: str, m: dict, since: datetime, raw_root: Path) -> tuple[list[Source], dict]:
    """rsync *.jsonl newer than `since` from one machine. Returns local Sources + realpath keys."""
    if m.get("os", "macos") == "windows":
        log.warning("machine %s: Windows is out of scope for v1, skipped", name)
        return [], {}
    host = m["ssh_host"]
    stamp = since.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    sources, keys = [], {}
    for i, s in enumerate(m.get("sources") or []):
        rroot = s["path"]
        # an absolute remote path: rsync 3.x (Homebrew, first on launchd's PATH) quotes remote args, so a "~" would
        # reach the other machine literally; the machine's configured home makes it work with either rsync
        rabs = expand(rroot, m.get("home")) if m.get("home") else rroot
        dest = raw_root / name / f"{i}-{s['agent']}"
        dest.mkdir(parents=True, exist_ok=True)
        dirs = "projects" if s["agent"] == "claude" else "sessions archived_sessions"
        q = shlex.quote
        find = (
            f'cd {rroot} 2>/dev/null && for d in {dirs}; do [ -e "$d" ] && '
            f"find -L \"$d\" \\( -name '*.jsonl' -o -name '*.jsonl.zst' \\) -newermt {q(stamp)} "
            f"-not -path '*/subagents/*' -not -name 'agent-*'; done; "
            f"[ -f history.jsonl ] && echo history.jsonl; "
            f"echo __REAL__ $(cd {dirs.split()[0]} 2>/dev/null && pwd -P)"
        )
        r = _ssh(host, find)
        if r.returncode not in (0, 1):
            raise RuntimeError(f"ssh {host} failed ({r.returncode}): {r.stderr.strip()[:300]}")
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        real = next((ln.split(" ", 1)[1] for ln in lines if ln.startswith("__REAL__ ")), rroot)
        files = [ln for ln in lines if not ln.startswith("__REAL__")]
        if s["agent"] != "claude":
            files = [f for f in files if f != "history.jsonl"]
        listing = dest / ".files"
        listing.write_text("\n".join(files) + "\n")
        if files:
            rs = subprocess.run(["rsync", "-a", "--files-from", str(listing), f"{host}:{rabs}/", str(dest)],
                                capture_output=True, text=True, timeout=1800)  # fmt: skip
            if rs.returncode != 0:
                raise RuntimeError(f"rsync from {host} failed: {rs.stderr.strip()[:300]}")
        src = Source(agent=s["agent"], root=dest, machine=name, account=s.get("account"),
                     label=f"{name}:{rroot}")  # fmt: skip
        if src.agent == "claude":
            src.history_ids = _history_ids(dest)
            (dest / "history.jsonl").unlink(missing_ok=True)  # raw prompts: drop immediately
        sources.append(src)
        keys[id(src)] = f"{name}:{real}"
        log.info("pulled %d files from %s:%s", len(files), name, rroot)
    return sources, keys


# --------------------------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------------------------


def project_of(cwd: str | None) -> str | None:
    if not cwd:
        return None
    parts = Path(cwd).parts
    if "Code" in parts:
        i = parts.index("Code")
        if i + 1 < len(parts):
            return parts[i + 1]
    return Path(cwd).name or cwd


def active_seconds(ts: list[datetime], gap_s: int) -> int:
    if len(ts) < 2:
        return 0
    s = sorted(ts)
    gaps = ((b - a).total_seconds() for a, b in zip(s, s[1:], strict=False))
    return int(sum(g for g in gaps if g <= gap_s))


def resume_cmd(sess: RawSession, src: Source, shared: bool) -> str:
    if sess.agent == "claude_ai":
        return f"https://claude.ai/chat/{sess.session_id}"
    sid = sess.meta.get("orig_session_id") or sess.session_id
    if sess.agent == "claude":
        base = f"claude --resume {sid}"
        env = "CLAUDE_CONFIG_DIR"
    else:
        base = f"codex resume {sid}"
        env = "CODEX_HOME"
    prefix = ""
    root = os.path.realpath(src.root)
    if not shared and src.label and ":" not in src.label and root != os.path.realpath(DEFAULT_HOMES[sess.agent]):
        prefix = f"{env}={src.root} "
    if sess.cwd:
        return f"cd {shlex.quote(sess.cwd)} && {prefix}{base}"
    return prefix + base


def window_stats(sess: RawSession, since: datetime, gap_s: int) -> dict:
    """Activity inside the window only: long-lived threads otherwise count weeks of history."""
    ts = [t for t in sess.timestamps if t >= since]
    ev = [e for e in sess.usage_events if e[0] >= since]
    return {
        "since": since.isoformat(),
        "active_s": active_seconds(ts, gap_s),
        "tokens_in": sum(e[1] for e in ev),
        "tokens_out": sum(e[2] for e in ev),
        "turns": sum(1 for t in sess.turns if t.ts and datetime.fromisoformat(t.ts) >= since),
    }


def skipped_by_config(sess: RawSession, cfg: dict) -> bool:
    """`skip:` rules drop sessions that aren't your agents' work (e.g. a memory plugin's observer)."""
    for rule in cfg.get("skip") or []:
        checks = []
        if "agent" in rule:
            checks.append(sess.agent == rule["agent"])
        if "zero_tokens" in rule:
            checks.append((sum((sess.tokens or {}).values()) == 0) == bool(rule["zero_tokens"]))
        if "text_marker" in rule:
            checks.append(any(rule["text_marker"] in (t.text or "") for t in sess.turns[:6]))
        if "entrypoint" in rule:
            checks.append(sess.meta.get("entrypoint") == rule["entrypoint"])
        if "cwd_glob" in rule:
            checks.append(fnmatch.fnmatch(sess.cwd or "", expand(rule["cwd_glob"]) or ""))
        if checks and all(checks):
            return True
    return False


def text_hash(s: str | None) -> str | None:
    """Short hash of redacted text, whitespace-normalized. Lets detect match edits without keeping their text."""
    if s is None:
        return None
    return hashlib.sha1(" ".join(s.split()).encode()).hexdigest()[:16]


def edit_fingerprint(e: tuple[str, str | None, str], r) -> dict:
    path, old, new = e
    return {"path": r(path, tool_output=True), "old": text_hash(r(old)) if old else None, "new": text_hash(r(new))}


def normalize(sess: RawSession, src: Source, account: str, method: str, red: Redactor, run_id: str,
              gap_s: int, shared: bool, since: datetime | None = None) -> dict:  # fmt: skip
    before = Counter(red.counts)
    r = red.redact
    turns = []
    for t in sess.turns:
        turns.append({
            "role": t.role,
            "ts": t.ts,
            "text": truncate(r(t.text), MAX_TEXT),
            "tool_calls": [
                {
                    "name": tc.name,
                    "input": truncate(r(tc.input_summary, tool_output=True), MAX_INPUT),
                    "exit_code": tc.exit_code,
                    "error": truncate(r(tc.error, tool_output=True), MAX_RESULT // 4) or None,
                    "rejected_by_user": tc.rejected_by_user,
                    "permission": tc.permission,
                    **({"result_summary": truncate(r(tc.result_summary), MAX_RESULT)} if tc.result_summary else {}),
                    **({"edits": [edit_fingerprint(e, r) for e in tc.edits]} if tc.edits else {}),
                }
                for tc in t.tool_calls
            ],
        })  # fmt: skip
    st, en = sess.started_at, sess.ended_at
    tok = sess.tokens or {}
    rec = {
        "schema_version": SCHEMA_VERSION,
        "session_id": sess.session_id,
        "agent": sess.agent,
        "account": account,
        "account_method": method,
        "machine": sess.machine,
        "project": r(project_of(sess.cwd)),
        "cwd": r(sess.cwd),
        "git_branch": r(sess.git_branch),
        "started_at": st.isoformat() if st else None,
        "ended_at": en.isoformat() if en else None,
        "duration_s": int((en - st).total_seconds()) if st and en else 0,
        "active_duration_s": active_seconds(sess.timestamps, gap_s),
        "turns": turns,
        "tokens": tok,
        "tokens_in": int(tok.get("input", 0)) + int(tok.get("cache_creation", 0)) + int(tok.get("cache_read", 0)),
        "tokens_out": int(tok.get("output", 0)),
        "resume_cmd": r(resume_cmd(sess, src, shared)),
        "window": window_stats(sess, since, gap_s) if since else None,
        "meta": red.redact_obj({k: v for k, v in sess.meta.items() if v is not None}),
        "run_id": run_id,
        "ingested_at": datetime.now(UTC).isoformat(),
    }
    rec["redactions"] = dict(Counter(red.counts) - before)
    return rec


def write_record(rec: dict) -> Path:
    out = evolve_home() / "sessions" / rec["account"] / rec["agent"] / f"{rec['session_id']}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(out)
    return out


# --------------------------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------------------------


def run(args: argparse.Namespace) -> dict:
    cfg = load_config(args.config)
    machine = this_machine(cfg)
    prim = primary_machine(cfg)
    win = resolve_window(cfg, args.since)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    home = evolve_home()
    red = Redactor.from_config(cfg)
    gap_s = int(cfg.get("idle_gap_minutes", 10)) * 60

    sources = local_sources(cfg, machine) + inbox_sources(cfg, machine)
    group_keys: dict[int, str] = {}
    for s in sources:
        sub = "projects" if s.agent == "claude" else "sessions"
        group_keys[id(s)] = f"{machine}:{realpath_key(s.root / sub)}"

    raw_root = home / "raw"
    pulled_any = False
    pull_failures: dict[str, str] = {}
    try:
        if args.pull:
            if prim and prim != machine:
                log.warning("this machine (%s) is not the primary (%s)", machine, prim)
            pst = load_pull_state(home)
            floor = win.until - timedelta(days=int(cfg["window"]["max_days"]))
            for name, m in (cfg.get("machines") or {}).items():
                if name == machine or not m.get("ssh_host"):
                    continue
                since = machine_since(pst.get(name), win.since, floor)
                if args.dry_run:
                    log.info("[dry-run] would pull from %s (%s) since %s", name, m["ssh_host"], since.isoformat())
                    continue
                attempt = datetime.now(UTC).isoformat()
                try:
                    ps, keys = pull_machine(name, m, since, raw_root)
                    pulled_any = True
                except (RuntimeError, subprocess.SubprocessError, OSError) as e:
                    # one asleep or unreachable Mac must not stop the run: skip it, and pull its missed window next time
                    log.error("pull from %s failed, skipped this run: %s", name, e)
                    pull_failures[name] = str(e)[:300]
                    pst[name] = {**pst.get(name, {}), "last_attempt": attempt, "ok": False, "error": str(e)[:300]}
                    continue
                for src in ps:
                    src.since = since
                sources += ps
                group_keys.update(keys)
                pst[name] = {"last_ok": win.until.isoformat(), "last_attempt": attempt, "ok": True}
            if not args.dry_run:
                save_pull_state(home, pst)

        groups: dict[str, list[Source]] = defaultdict(list)
        for s in sources:
            if s.agent != "claude_ai":
                groups[group_keys[id(s)]].append(s)
        resolver = AccountResolver(cfg, groups)

        seen_files: set[str] = set()
        seen_sessions: set[tuple[str, str]] = set()
        records: list[dict] = []
        unknown_types: Counter = Counter()
        stats = Counter()
        for src in sources:
            parser = PARSERS[src.agent]
            gk = group_keys.get(id(src))
            shared = len(groups.get(gk, [])) > 1
            since = src.since or win.since
            files = parser.discover(src, since)
            for f in files:
                key = f"{src.machine}:{realpath_key(f)}"
                if key in seen_files:
                    continue
                seen_files.add(key)
                try:
                    if src.agent == "claude_ai":
                        sessions = list(parser.parse_all(f, src, since))
                    else:
                        s = parser.parse(f, src)
                        sessions = [s] if s else []
                except Exception as e:  # noqa: BLE001 - a bad file must never kill the run
                    stats["parse_errors"] += 1
                    log.warning("could not parse %s: %s", f.name, type(e).__name__)
                    continue
                for sess in sessions:
                    unknown_types.update(sess.unknown_types)
                    stats["malformed_lines"] += sess.malformed_lines
                    if sess.is_subagent:
                        stats["skipped_subagent"] += 1
                        continue
                    if not sess.ended_at or sess.ended_at < since:
                        stats["outside_window"] += 1
                        continue
                    if (sess.agent, sess.session_id) in seen_sessions:
                        stats["duplicate_sessions"] += 1  # e.g. the same claude.ai export twice
                        continue
                    seen_sessions.add((sess.agent, sess.session_id))
                    if src.agent == "claude_ai":
                        account, method = src.account, "inbox_folder"
                    else:
                        account, method = resolver.resolve(sess, src, gk)
                    if skipped_by_config(sess, cfg):
                        stats["skipped_by_config"] += 1
                        continue
                    rec = normalize(sess, src, account, method, red, run_id, gap_s, shared, since)
                    if account == UNKNOWN:
                        # Unknown sessions are counted, never mined: keep metadata only.
                        rec["turns"] = []
                        rec["turn_count"] = len(sess.turns)
                    records.append(rec)
                    if not args.dry_run:
                        write_record(rec)
    finally:
        if pulled_any or raw_root.exists():
            shutil.rmtree(raw_root, ignore_errors=True)

    summary = {
        "run_id": run_id,
        "machine": machine,
        "primary": prim,
        "window": {"since": win.since.isoformat(), "until": win.until.isoformat(), "reason": win.reason},
        "dry_run": args.dry_run,
        "sessions": len(records),
        "unknown_sessions": sum(1 for r in records if r["account"] == UNKNOWN),
        "account_conflicts": resolver.conflicts,
        "redactions": dict(red.counts),
        "unknown_record_types": dict(unknown_types),
        "stats": dict(stats),
        "pull_failures": pull_failures,
    }
    if not args.dry_run:
        runs = home / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{run_id}-ingest.json").write_text(json.dumps(summary, indent=2))
        if not args.since:
            st = load_state()
            st["last_success"] = win.until.isoformat()
            st["last_run_id"] = run_id
            save_state(st)
    return {"summary": summary, "records": records}


# --------------------------------------------------------------------------------------------
# Report to terminal
# --------------------------------------------------------------------------------------------


def _fmt(n: int) -> str:
    return f"{n:,}"


def print_demo(result: dict, sample: int, seed: int | None) -> None:
    s, recs = result["summary"], result["records"]
    w = s["window"]
    print(f"\nevolve ingest  run={s['run_id']}  machine={s['machine']}  dry_run={s['dry_run']}")
    print(f"window: {w['since']} → {w['until']}  ({w['reason']})\n")
    for name, err in (s.get("pull_failures") or {}).items():
        print(f"pull from {name} FAILED, skipped this run (its missed window is pulled next time): {err}")

    table = Counter((r["account"], r["agent"], r["machine"]) for r in recs)
    toks: dict = defaultdict(Counter)
    for r in recs:
        toks[(r["account"], r["agent"], r["machine"])].update(
            {"in": r["window"]["tokens_in"], "out": r["window"]["tokens_out"], "active": r["window"]["active_s"]}
        )
    hdr = f"{'account':<14}{'agent':<11}{'machine':<16}{'sessions':>9}{'tokens in':>16}{'tokens out':>13}{'active h':>10}"
    print("(tokens and active hours count only activity inside the window)")
    print(hdr)
    print("-" * len(hdr))
    tot = Counter()
    for k in sorted(table):
        t = toks[k]
        print(f"{k[0]:<14}{k[1]:<11}{k[2]:<16}{table[k]:>9}{_fmt(t['in']):>16}{_fmt(t['out']):>13}"
              f"{t['active'] / 3600:>10.1f}")  # fmt: skip
        tot.update({"n": table[k], **t})
    print("-" * len(hdr))
    print(f"{'TOTAL':<41}{tot['n']:>9}{_fmt(tot['in']):>16}{_fmt(tot['out']):>13}{tot['active'] / 3600:>10.1f}")

    print("\nRedactions this run:")
    for k, v in sorted(s["redactions"].items(), key=lambda x: -x[1]):
        print(f"  {k:<24}{v:>8}")
    if not s["redactions"]:
        print("  (none)")
    meth = Counter(r["account_method"] for r in recs)
    print(f"\nAccount resolved by: {dict(meth)}")
    print(f"Unknown-account sessions: {s['unknown_sessions']}  (fix with config: accounts / project_globs)")
    if s["account_conflicts"]:
        print(f"Config-dir vs account-ID disagreements (account ID won): {s['account_conflicts']}")
    if s["unknown_record_types"]:
        top = sorted(s["unknown_record_types"].items(), key=lambda x: -x[1])[:8]
        print(f"Unknown record types skipped: {dict(top)}")
    print(f"Other: {s['stats']}")

    pool = [r for r in recs if r["account"] != UNKNOWN and r["turns"]]
    if sample and pool:
        rng = random.Random(seed)
        print(f"\n{sample} random normalized records (turns trimmed for display):")
        for r in rng.sample(pool, min(sample, len(pool))):
            d = dict(r)
            d["turns"] = [{**t, "text": (t["text"] or "")[:240], "tool_calls": t["tool_calls"][:3]} for t in r["turns"][:4]]
            d["turns_total"] = len(r["turns"])
            print(json.dumps(d, indent=2, ensure_ascii=False))


def discover_ids(cfg: dict) -> None:
    """Print the account IDs found in each local source, to fill in `accounts:` in config."""
    machine = this_machine(cfg)
    since = datetime.now(UTC) - timedelta(days=int(cfg["window"]["max_days"]))
    for src in local_sources(cfg, machine):
        ids: Counter = Counter()
        last: dict[str, str] = {}
        for f in PARSERS[src.agent].discover(src, since):
            try:
                sess = PARSERS[src.agent].parse(f, src)
            except Exception:  # noqa: BLE001
                continue
            if not sess:
                continue
            found = sess.account_hints.get("claude_account_uuids") or sess.account_hints.get("codex_account_ids")
            for i in found or {"(none recorded)"}:
                ids[i] += 1
                if sess.ended_at:
                    last[i] = max(last.get(i, ""), sess.ended_at.date().isoformat())
        print(f"{src.agent:<7} {src.root}  (configured account: {src.account or '-'})")
        for i, n in ids.most_common():
            print(f"    {i:<40} {n:>5} sessions  last {last.get(i, '?')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ingest and redact agent sessions into ~/.evolve/")
    ap.add_argument("--since", help="YYYY-MM-DD; overrides the window (still capped at max_days)")
    ap.add_argument("--pull", action="store_true", help="rsync new sessions from other machines first")
    ap.add_argument("--dry-run", action="store_true", help="parse and redact, write nothing")
    ap.add_argument("--sample", type=int, default=0, help="print N random normalized records")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--config", help="config path (default ~/.evolve/config.yaml)")
    ap.add_argument("--json", action="store_true", help="print the run summary as JSON")
    ap.add_argument("--discover-ids", action="store_true", help="list account IDs per source and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    home = evolve_home()
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if not args.dry_run and not args.discover_ids:
        (home / "logs").mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(home / "logs" / "ingest.log"))
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")  # fmt: skip
    if args.discover_ids:
        discover_ids(load_config(args.config))
        return 0
    result = run(args)
    if args.json:
        print(json.dumps(result["summary"], indent=2))
    else:
        print_demo(result, args.sample, args.seed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
