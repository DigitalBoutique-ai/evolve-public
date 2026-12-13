#!/usr/bin/env python3
"""evolve detect: deterministic signals from the normalized, redacted session records.

    detect.py [--run RUN_ID] [--since YYYY-MM-DD] [--dry-run] [--top N] [--config PATH]

Reads the records an ingest run wrote (~/.evolve/sessions/<account>/<agent>/*.jsonl, matched on
run_id), and writes one JSONL of signals per account to ~/.evolve/signals/<run>/<account>.jsonl.
Signals never mix accounts. Sessions with account "unknown" are counted and never mined.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from accounts import UNKNOWN
from evolve_config import evolve_home, load_config
from textsim import cluster, words

# ---------------------------------------------------------------- loading


def latest_run(home: Path) -> dict | None:
    runs = sorted((home / "runs").glob("*-ingest.json"))
    for p in reversed(runs):
        d = json.loads(p.read_text())
        if not d.get("dry_run"):
            return d
    return None


def load_run(home: Path, run_id: str | None) -> dict:
    if run_id:
        p = home / "runs" / f"{run_id}-ingest.json"
        if not p.exists():
            raise SystemExit(f"no ingest run {run_id} in {home / 'runs'}")
        return json.loads(p.read_text())
    d = latest_run(home)
    if not d:
        raise SystemExit(f"no ingest run in {home / 'runs'}: run ingest.py first")
    return d


def load_records(home: Path, run_id: str) -> dict[str, list[dict]]:
    """{account: [record]} for the records written by this ingest run."""
    out: dict[str, list[dict]] = defaultdict(list)
    for p in sorted((home / "sessions").glob("*/*/*.jsonl")):
        with p.open() as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("run_id") == run_id:
                    out[r["account"]].append(r)
    return out


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def in_window(turn: dict, since: datetime | None) -> bool:
    if since is None:
        return True
    ts = parse_ts(turn.get("ts"))
    return ts is None or ts >= since


# ---------------------------------------------------------------- user-turn classification

_INJECTED_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command",
    "<task-notification>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<user-prompt-submit-hook>",
    "<system-reminder>",
    "caveat: the messages below",
    "this session is being continued from a previous conversation",
    "[request interrupted",
    "base directory for this skill",
    "<environment_context>",
    "# agents.md instructions",
    "<heartbeat>",
    "<artifact-content-authored-by-others",
)
_AUTOMATION_OPENERS = ("<heartbeat>", "automation:", "<scheduled-task", "this is an automated run")


def is_injected(text: str) -> bool:
    """User-role turns the harness wrote (slash-command expansions, skill bodies, summaries, hooks)."""
    t = (text or "").lstrip().lower()
    return not t or t.startswith(_INJECTED_PREFIXES) or "base directory for this skill:" in t[:400]


def is_scheduled(rec: dict) -> bool:
    """Automated runs, not a person typing: Claude SDK entrypoints (claude -p, orchestrators), `codex exec`,
    Codex automations and heartbeats, and desktop scheduled tasks."""
    meta = rec.get("meta") or {}
    if str(meta.get("entrypoint") or "").startswith("sdk") or meta.get("originator") == "codex_exec":
        return True
    first = next((t.get("text") or "" for t in rec["turns"] if t["role"] == "user"), "")
    return first.lstrip().lower().startswith(_AUTOMATION_OPENERS)


# BUILD.md's openers, plus a few that real sessions use for the same thing ("still broken", "failed").
CORRECTION_OPENERS = ["no", "nope", "actually", "that's wrong", "that is wrong", "not what i", "i said", "i told you",
                      "again", "stop", "undo", "revert", "why did you", "wrong", "still", "that's not", "this is not",
                      "it's not", "doesn't work", "didn't work", "not working", "it failed", "failed", "you didn't",
                      "you forgot", "you missed"]  # fmt: skip
_LEAD_NOISE = re.compile(r"^(?:\s|\[image #\d+\]|<pasted_content[^>]*>.*?</pasted_content>|[\"'`>*_(])*", re.I | re.S)
_correction_re: re.Pattern | None = None


def set_correction_openers(openers: list[str] | None) -> None:
    global _correction_re
    ops = sorted(openers or CORRECTION_OPENERS, key=len, reverse=True)
    _correction_re = re.compile(r"^(?:" + "|".join(re.escape(o).replace("'", "'?") for o in ops) + r")\b", re.I)


def is_correction(text: str) -> bool:
    if is_injected(text):
        return False
    if _correction_re is None:
        set_correction_openers(None)
    t = _LEAD_NOISE.sub("", (text or "").replace("’", "'"), count=1)
    return bool(_correction_re.match(t))


# ---------------------------------------------------------------- helpers


def sig_id(kind: str, key: str) -> str:
    return hashlib.sha1(f"{kind}\x1f{key}".encode()).hexdigest()[:12]


def clip(s: str | None, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def prev_assistant(turns: list[dict], i: int) -> tuple[int | None, dict | None]:
    for j in range(i - 1, -1, -1):
        if turns[j]["role"] == "assistant" and (turns[j].get("text") or turns[j].get("tool_calls")):
            return j, turns[j]
        if turns[j]["role"] == "user" and not is_injected(turns[j].get("text", "")):
            break
    return None, None


def describe_assistant(t: dict | None, n: int = 600) -> str:
    if not t:
        return ""
    text = clip(t.get("text"), n)
    calls = [f"{tc['name']}({clip(tc.get('input'), 120)})" for tc in (t.get("tool_calls") or [])[:4]]
    return (text + ("\n" if text and calls else "") + "; ".join(calls)).strip()


def ref(rec: dict, turn: int | None = None, **extra) -> dict:
    d = {"session_id": rec["session_id"], "agent": rec["agent"], "project": rec.get("project"),
         "resume_cmd": rec.get("resume_cmd")}  # fmt: skip
    if turn is not None:
        d["turn"] = turn
        ts = rec["turns"][turn].get("ts")
        if ts:
            d["ts"] = ts
    d.update(extra)
    return d


def days_of(evidence: list[dict], recs_by_id: dict) -> int:
    days = set()
    for e in evidence:
        ts = e.get("ts") or (recs_by_id.get(e["session_id"]) or {}).get("started_at")
        if ts:
            days.add(ts[:10])
    return len(days)


def make_signal(kind: str, key: str, account: str, title: str, units: list[dict], recs_by_id: dict, **extra) -> dict:
    sessions = sorted({u["session_id"] for u in units})
    return {
        "id": sig_id(kind, f"{account}\x1f{key}"),
        "type": kind,
        "key": key,
        "account": account,
        "title": title,
        "count": len(units),
        "sessions": sessions,
        "n_sessions": len(sessions),
        "n_days": days_of(units, recs_by_id),
        "scheduled": all(is_scheduled(recs_by_id[s]) for s in sessions if s in recs_by_id),
        "evidence": units[:12],
        **extra,
    }


# ---------------------------------------------------------------- corrections


def correction_units(rec: dict, since: datetime | None) -> list[dict]:
    """Every correction in one session: the user's turn plus the assistant turn it reacted to."""
    out = []
    turns = rec["turns"]
    for i, t in enumerate(turns):
        if t["role"] != "user" or not in_window(t, since):
            continue
        if is_correction(t.get("text", "")):
            j, a = prev_assistant(turns, i)
            out.append(ref(rec, i, kind="user_correction", assistant_turn=j, before=describe_assistant(a),
                           after=clip(t.get("text"), 600)))  # fmt: skip
    for i, t in enumerate(turns):
        if t["role"] != "assistant" or not in_window(t, since):
            continue
        for tc in t.get("tool_calls") or []:
            if tc.get("rejected_by_user"):
                nxt = next((turns[k] for k in range(i + 1, min(i + 4, len(turns)))
                            if turns[k]["role"] == "user" and not is_injected(turns[k].get("text", ""))), None)  # fmt: skip
                out.append(ref(rec, i, kind="rejected_tool", assistant_turn=i,
                               before=f"{tc['name']}({clip(tc.get('input'), 200)})",
                               after=clip((nxt or {}).get("text"), 400)))  # fmt: skip
    return sorted(out, key=lambda u: u["turn"])


# ---------------------------------------------------------------- reverted edits

_GIT_RESTORE_RE = re.compile(
    r"\bgit\s+(?:checkout|restore)\b([^\n;&|]*)|\bgit\s+reset\s+--hard\b|\bgit\s+stash\b(?!\s+(?:pop|apply|list|show))"
)


def revert_units(rec: dict, since: datetime | None) -> list[dict]:
    out = []
    edits: list[tuple[int, dict]] = []  # (turn, edit)
    touched: dict[str, int] = {}
    for i, t in enumerate(rec["turns"]):
        if t["role"] != "assistant":
            continue
        for tc in t.get("tool_calls") or []:
            for e in tc.get("edits") or []:
                path = e.get("path") or ""
                if in_window(t, since):
                    for j, prev in reversed(edits):
                        if prev.get("path") != path:
                            continue
                        restores = prev.get("old") and e.get("new") == prev.get("old")
                        rewrites = (
                            prev.get("old") is None
                            and e.get("old") is None
                            and j != i
                            and any(p2.get("new") == e.get("new") for k2, p2 in edits if p2.get("path") == path and k2 < j)
                        )
                        if restores or rewrites:
                            out.append(ref(rec, i, kind="edit_reverted", file=Path(path).name, reverted_turn=j))
                            break
                edits.append((i, e))
                touched.setdefault(path, i)
            cmd = tc.get("input") or ""
            if touched and in_window(t, since) and tc["name"] in ("Bash", "exec", "shell", "exec_command", "local_shell"):
                m = _GIT_RESTORE_RE.search(cmd)
                if m:
                    whole = m.group(0)
                    args = (m.group(1) or "").replace("--", " ").split()
                    if "reset" in whole or "stash" in whole or args in (["."], ["-p", "."]):
                        hit = list(touched)  # discards every uncommitted edit
                    else:
                        hit = [
                            p for p in touched if any(a == p or a.endswith("/" + Path(p).name) or a == Path(p).name for a in args)
                        ]
                    if hit:
                        names = sorted({Path(p).name for p in hit})[:5]
                        out.append(ref(rec, i, kind="git_restore", files=names, command=clip(cmd, 160)))
    return out


# ---------------------------------------------------------------- repeated context + repeat prompts

MIN_BLOCK_WORDS = 40


def user_blocks(rec: dict, since: datetime | None) -> list[tuple[int, str]]:
    out = []
    for i, t in enumerate(rec["turns"]):
        if t["role"] != "user" or not in_window(t, since):
            continue
        text = t.get("text") or ""
        if is_injected(text):
            continue
        cands = {text} if len(words(text)) >= MIN_BLOCK_WORDS else set()
        for para in re.split(r"\n\s*\n", text):
            if len(words(para)) >= MIN_BLOCK_WORDS:
                cands.add(para.strip())
        out.extend((i, c) for c in cands)
    return out


def first_prompt(rec: dict, since: datetime | None) -> tuple[int, str] | None:
    for i, t in enumerate(rec["turns"]):
        if t["role"] == "user" and not is_injected(t.get("text", "")):
            return (i, t["text"]) if in_window(t, since) else None
    return None


def _norm_prompt(text: str) -> str:
    return " ".join(words(text))


def split_scheduled(groups: list[list], by_id: dict, key) -> list[list]:
    """A person pasting a block and a job sending the same template are different findings: split each cluster."""
    out = []
    for g in groups:
        people = [k for k in g if not is_scheduled(by_id[key(k)])]
        jobs = [k for k in g if is_scheduled(by_id[key(k)])]
        out += [x for x in (people, jobs) if x]
    return out


def repeated_context(recs: list[dict], account: str, since, by_id) -> list[dict]:
    items, meta = {}, {}
    for r in recs:
        for n, (i, block) in enumerate(user_blocks(r, since)):
            key = (r["session_id"], i, n)
            items[key], meta[key] = block, (r, i)
    sigs = []
    for group in split_scheduled(cluster(items, threshold=0.6, k=5), by_id, key=lambda k: k[0]):
        sessions = {k[0] for k in group}
        if len(sessions) < 3:
            continue
        rep = max(group, key=lambda k: len(items[k]))
        units, seen = [], set()
        for k in sorted(group, key=lambda k: meta[k][0].get("started_at") or ""):
            if k[0] in seen:
                continue
            seen.add(k[0])
            r, i = meta[k]
            units.append(ref(r, i, kind="pasted_block"))
        text = items[rep]
        sigs.append(make_signal("repeated_context", hashlib.sha1(_norm_prompt(text)[:2000].encode()).hexdigest()[:16],
                                account, f"Same {len(words(text))}-word block pasted into {len(sessions)} sessions",
                                units, by_id, block=clip(text, 900), words=len(words(text))))  # fmt: skip
    # a whole message and the paragraph inside it often cluster separately: keep the longer one
    sigs.sort(key=lambda s: -s["words"])
    kept: list[dict] = []
    for s in sigs:
        if any(set(s["sessions"]) <= set(k["sessions"]) and s["block"][:200] in k["block"] for k in kept):
            continue
        kept.append(s)
    return kept


def repeat_prompts(recs: list[dict], account: str, since, by_id) -> list[dict]:
    long_items, short_groups, meta = {}, defaultdict(list), {}
    for r in recs:
        fp = first_prompt(r, since)
        if not fp:
            continue
        i, text = fp
        key = r["session_id"]
        meta[key] = (r, i, text)
        if len(words(text)) >= 8:
            long_items[key] = text
        else:
            short_groups[_norm_prompt(text)].append(key)
    groups = cluster(long_items, threshold=0.6, k=5) + [g for g in short_groups.values() if len(g) > 1]
    groups = split_scheduled(groups, by_id, key=lambda k: k)
    sigs = []
    for g in groups:
        if len(g) < 3:
            continue
        units = [
            ref(meta[k][0], meta[k][1], kind="opening_prompt") for k in sorted(g, key=lambda k: meta[k][0].get("started_at") or "")
        ]
        text = max((meta[k][2] for k in g), key=len)
        sigs.append(make_signal("repeat_prompt", hashlib.sha1(_norm_prompt(text)[:2000].encode()).hexdigest()[:16],
                                account, f"Near-identical opening prompt in {len(g)} sessions", units, by_id,
                                prompt=clip(text, 600)))  # fmt: skip
    return sigs


# ---------------------------------------------------------------- time sinks

_SHELL_TOOLS = {"Bash", "exec", "shell", "exec_command", "local_shell", "js"}
_TWO_WORD = {"git", "npm", "pnpm", "yarn", "bun", "uv", "gh", "vercel", "docker", "npx", "brew", "cargo", "go", "make",
             "kubectl", "pip", "python", "python3", "node", "rtk", "claude", "codex", "supabase", "neonctl",
             "launchctl"}  # fmt: skip
_ENV_ASSIGN = re.compile(r"^[A-Z_][A-Z0-9_]*=\S*$")


def command_head(cmd: str) -> str:
    """'cd x && FOO=1 git push origin' → 'git push'."""
    cmd = re.sub(r"^(?:command|cmd)=", "", cmd or "").strip()
    for part in re.split(r"&&|\|\||;|\n", cmd):
        toks = part.strip().split()
        while toks and (_ENV_ASSIGN.match(toks[0]) or toks[0] in ("sudo", "time", "env", "exec", "rtk")):
            toks = toks[1:]
        if not toks or toks[0] in ("cd", "export", "set", "source", ".", "echo", "true"):
            continue
        head = Path(toks[0]).name
        if head in _TWO_WORD and len(toks) > 1 and not toks[1].startswith("-"):
            sub = toks[1]
            if head in ("python", "python3", "node") and sub not in ("-m", "-c"):
                sub = Path(sub).suffix or sub
            return f"{head} {sub}"[:40]
        return head[:40]
    return "?"


_INSPECT = {"cat", "grep", "rg", "sed", "head", "tail", "ls", "find", "wc", "awk", "jq", "file", "stat", "tree", "du", "pwd",
            "which", "nl", "sort", "uniq", "diff", "git status", "git log", "git diff", "git show", "git branch"}  # fmt: skip
_CODEX_JS_RE = re.compile(r'tools\.(\w+)\(\{\s*cmd:\s*"((?:[^"\\]|\\.){0,400})')
_CODEX_TOOL_RE = re.compile(r"tools\.(\w+)\(")


def shell_token(cmd: str) -> str:
    head = command_head(cmd)
    return "sh:inspect" if head in _INSPECT else f"sh:{head}"  # reading files is one habit, whatever the tool


def tool_token(tc: dict) -> str:
    name = tc["name"]
    inp = tc.get("input") or ""
    if name in ("exec", "js") and "tools." in inp[:200]:  # Codex's JS harness wraps the real tool call
        first = _CODEX_TOOL_RE.search(inp)
        if not first:
            return "codex:js"
        m = _CODEX_JS_RE.match(inp, first.start())
        if first.group(1) == "exec_command" and m:
            return shell_token(m.group(2).replace("\\n", "\n").replace('\\"', '"'))
        return f"codex:{first.group(1)}"
    if name in _SHELL_TOOLS:
        return shell_token(inp)
    if name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        m = re.search(r"(?:file_path|path)=(\S+)", inp)
        ext = Path(m.group(1)).suffix if m else ""
        return f"{name}:{ext or '-'}"
    if name.startswith("mcp__"):
        return name[5:]
    return name


def task_types_from_labels(home: Path, account: str) -> dict[str, str]:
    out = {}
    d = home / "labels" / account
    if d.exists():
        for p in d.glob("*.json"):
            try:
                lab = json.loads(p.read_text())
                out[lab["session_id"]] = lab["label"]["task_type"]
            except (KeyError, ValueError):
                continue
    return out


def time_sinks(recs: list[dict], account: str, by_id, task_types: dict[str, str]) -> list[dict]:
    def active(r):
        w = r.get("window")
        return int((w.get("active_s") if w else r.get("active_duration_s")) or 0)

    buckets: dict[str, list[dict]] = defaultdict(list)
    for r in recs:
        if active(r) > 0:
            buckets[task_types.get(r["session_id"], "unlabeled")].append(r)
    everyone = [r for r in recs if active(r) > 0]
    sigs = []
    for tt, rs in buckets.items():
        pool = rs if len(rs) >= 5 else everyone
        if len(pool) < 5:
            continue
        p90 = statistics.quantiles([active(r) for r in pool], n=10)[-1]
        for r in rs:
            a = active(r)
            if a > p90 and a >= 600:
                median = statistics.median(active(x) for x in pool)
                sigs.append(make_signal("time_sink", r["session_id"], account,
                                        f"{a // 60} active min on a {tt} session (p90 {int(p90) // 60} min)",
                                        [ref(r, None, kind="long_session")], by_id,
                                        task_type=tt, active_s=a, p90_s=int(p90), median_s=int(median),
                                        excess_s=int(a - median)))  # fmt: skip
    return sigs


_FILLER = {"sh:date", "sh:echo", "sh:sleep", "sh:for", "sh:while", "sh:if", "sh:printf", "sh:?", "sh:true", "codex:wait",
           "wait", "sleep", "TaskOutput", "ToolSearch"}  # fmt: skip


def tool_sequences(recs: list[dict], account: str, since, by_id, nmin=4, nmax=8) -> list[dict]:
    occ: dict[tuple, list[tuple[str, float]]] = defaultdict(list)  # ngram → [(session, seconds)]
    for r in recs:
        seq: list[tuple[str, datetime | None]] = []
        for t in r["turns"]:
            if t["role"] != "assistant" or not in_window(t, since):
                continue
            for tc in t.get("tool_calls") or []:
                tok = tool_token(tc)
                if tok in _FILLER or (seq and seq[-1][0] == tok):
                    continue
                seq.append((tok, parse_ts(t.get("ts"))))
        per_session: Counter = Counter()
        for n in range(nmin, nmax + 1):
            for i in range(len(seq) - n + 1):
                gram = tuple(s[0] for s in seq[i : i + n])
                if len(set(gram)) < 3 or len({g for g in gram if g != "sh:inspect"}) < 2:
                    continue
                per_session[gram] += 1
                if per_session[gram] > 25:  # one runaway loop must not dominate
                    continue
                t0, t1 = seq[i][1], seq[i + n - 1][1]
                secs = (t1 - t0).total_seconds() if t0 and t1 else 0.0
                occ[gram].append((r["session_id"], secs))
    cands = []
    for gram, hits in occ.items():
        sessions = {s for s, _ in hits}
        if len(hits) >= 3 and len(sessions) >= 2:
            cands.append((gram, hits, sessions))
    # keep maximal sequences: drop a sub-sequence of a kept longer one with about the same support
    cands.sort(key=lambda c: (-len(c[0]), -len(c[1])))
    kept: list = []
    for gram, hits, sessions in cands:
        g = " > ".join(gram)
        if any(g in " > ".join(k[0]) and len(hits) <= 1.25 * len(k[1]) for k in kept):
            continue
        kept.append((gram, hits, sessions))
    kept.sort(key=lambda c: (-len(c[2]), -len(c[1])))
    # orderings of the same habit (same sessions, shuffled steps) become one signal with variants
    merged: list[tuple] = []
    for gram, hits, sessions in kept:
        home_ = next((m for m in merged if len(sessions & m[2]) / len(sessions | m[2]) >= 0.5), None)
        if home_:
            home_[3].append(" > ".join(gram))
        else:
            merged.append((gram, hits, sessions, []))
    sigs = []
    for gram, hits, sessions, variants in merged[:25]:
        secs = [s for _, s in hits if s > 0]
        units = []
        for sid in sorted(sessions):
            units.append(ref(by_id[sid], None, kind="tool_sequence", times=sum(1 for s, _ in hits if s == sid)))
        sigs.append(make_signal("tool_sequence", " > ".join(gram), account,
                                f"{len(gram)}-step tool sequence run {len(hits)}× in {len(sessions)} sessions",
                                units, by_id, sequence=list(gram), occurrences=len(hits), variants=variants[:8],
                                median_s=int(statistics.median(secs)) if secs else 0))  # fmt: skip
    return sigs


# ---------------------------------------------------------------- tool friction

_BLOCKED_RE = re.compile(
    r"timed?\s*out|timeout|\bblocked\b|denied|not permitted|operation not allowed|EACCES|rate.?limit|403|401", re.I
)
_NOISE_LINE = re.compile(r"^(exit code \d+|script completed|wall time|output:|\{|\[|process exited)", re.I)


_INNER_OUTPUT_RE = re.compile(r'"output":"((?:[^"\\]|\\.){1,400})')


def error_class(err: str) -> str:
    m = _INNER_OUTPUT_RE.search(err or "")  # Codex wraps the command's own output in JSON
    if m:
        err = m.group(1).replace("\\n", "\n")
    for line in (err or "").splitlines():
        line = line.strip()
        if not line or _NOISE_LINE.match(line):
            continue
        line = re.sub(r"(/[\w.\-@]+)+/?", "<path>", line)
        line = re.sub(r"\b[0-9a-f]{7,}\b", "<id>", line)
        line = re.sub(r"\d+", "#", line)
        line = re.sub(r"(['\"`]).*?\1", "<s>", line)
        return line[:90]
    m = re.search(r"exit code (\d+)", err or "", re.I)
    return f"exit {m.group(1)}" if m else "error"


_ASKS_USER = {"AskUserQuestion", "ExitPlanMode", "EnterPlanMode", "request_user_input", "request_user_input_async"}


def tool_friction(recs: list[dict], account: str, since, by_id) -> list[dict]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in recs:
        calls = []
        for i, t in enumerate(r["turns"]):
            if t["role"] == "assistant" and in_window(t, since):
                calls.extend((i, tc) for tc in t.get("tool_calls") or [])
        for n, (i, tc) in enumerate(calls):
            tok = tool_token(tc)
            failed = (tc.get("exit_code") not in (None, 0)) or bool(tc.get("error"))
            err = tc.get("error") or ""
            perm = tc.get("permission") or ""
            if failed and _BLOCKED_RE.search(err):
                groups[("blocked", tok, error_class(err))].append(ref(r, i, input=clip(tc.get("input"), 160), error=clip(err, 240)))
            elif failed:
                groups[("nonzero_exit", tok, error_class(err))].append(
                    ref(r, i, input=clip(tc.get("input"), 160), error=clip(err, 240))
                )
            if tc["name"] in _ASKS_USER:
                pass  # asking the user is these tools' job, not friction
            elif perm and not perm.endswith((":config", ":hook")) or perm.startswith("reject"):
                groups[("permission", tok, perm)].append(ref(r, i, input=clip(tc.get("input"), 160)))
            if failed:
                for _, nxt in calls[n + 1 : n + 4]:
                    if nxt["name"] == tc["name"] and (nxt.get("input") or "") == (tc.get("input") or ""):
                        groups[("retried", tok, "")].append(ref(r, i, input=clip(tc.get("input"), 160)))
                        break
    sigs = []
    labels = {"blocked": "blocked or timed out", "nonzero_exit": "failed", "permission": "needed a permission decision",
              "retried": "retried unchanged after failing"}  # fmt: skip
    for (kind, tok, cls), units in groups.items():
        if kind == "nonzero_exit" and len(units) < 2:
            continue
        title = f"{tok} {labels[kind]} {len(units)}×" + (f": {cls}" if cls and kind != "permission" else "")
        sigs.append(make_signal("tool_friction", f"{kind}\x1f{tok}\x1f{cls}", account, title, units, by_id,
                                subtype=kind, tool=tok, error_class=cls))  # fmt: skip
    sigs.sort(key=lambda s: -s["count"])
    return sigs


# ---------------------------------------------------------------- run


def score(s: dict) -> float:
    """Ordering for the demo and for label sampling only. Phase 3 ranks by hours saved."""
    base = {"correction": 3.0, "revert": 2.5, "repeated_context": 2.0, "repeat_prompt": 1.5,
            "time_sink": 1.2, "tool_sequence": 1.0, "tool_friction": 0.8}.get(s["type"], 1.0)  # fmt: skip
    v = base * math.log2(1 + s["count"]) * (1 + 0.5 * (s["n_sessions"] - 1)) * (1 + 0.25 * (s["n_days"] - 1))
    if s.get("scheduled"):  # a job re-sending its own template isn't a person repeating themselves
        v *= 0.1 if s["type"] in ("repeated_context", "repeat_prompt") else 0.3
    return round(v, 2)


def detect_account(recs: list[dict], account: str, since: datetime | None, home: Path) -> list[dict]:
    by_id = {r["session_id"]: r for r in recs}
    sigs: list[dict] = []
    corr_by_project: dict[str, list[dict]] = defaultdict(list)
    rev_by_project: dict[str, list[dict]] = defaultdict(list)
    for r in recs:
        for u in correction_units(r, since):
            corr_by_project[r.get("project") or "?"].append(u)
        for u in revert_units(r, since):
            rev_by_project[r.get("project") or "?"].append(u)
    for proj, units in corr_by_project.items():
        rej = sum(1 for u in units if u["kind"] == "rejected_tool")
        title = f"{len(units)} corrections in {proj}" + (f" ({rej} rejected tool calls)" if rej else "")
        sigs.append(make_signal("correction", proj, account, title, units, by_id, project=proj))
    for proj, units in rev_by_project.items():
        sigs.append(make_signal("revert", proj, account, f"{len(units)} edits undone in {proj}", units, by_id, project=proj))
    sigs += repeated_context(recs, account, since, by_id)
    sigs += repeat_prompts(recs, account, since, by_id)
    sigs += time_sinks(recs, account, by_id, task_types_from_labels(home, account))
    sigs += tool_sequences(recs, account, since, by_id)
    sigs += tool_friction(recs, account, since, by_id)
    for s in sigs:
        s["score"] = score(s)
    sigs.sort(key=lambda s: -s["score"])
    return sigs


def run(args: argparse.Namespace) -> dict:
    cfg = load_config(args.config)
    set_correction_openers((cfg.get("detect") or {}).get("correction_openers"))
    home = evolve_home()
    ingest_run = load_run(home, args.run)
    run_id = ingest_run["run_id"]
    since = parse_ts(args.since + "T00:00:00+00:00") if args.since else parse_ts(ingest_run["window"]["since"])
    by_account = load_records(home, run_id)
    out_dir = home / "signals" / run_id
    result = {"run_id": run_id, "since": since.isoformat() if since else None, "accounts": {}, "dry_run": args.dry_run}
    for account, recs in sorted(by_account.items()):
        if account == UNKNOWN:
            result["unknown_sessions"] = len(recs)
            continue
        sigs = detect_account(recs, account, since, home)
        result["accounts"][account] = {
            "sessions": len(recs),
            "signals": len(sigs),
            "by_type": dict(Counter(s["type"] for s in sigs)),
        }
        if not args.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp = out_dir / f".{account}.jsonl.tmp"
            with tmp.open("w") as f:
                for s in sigs:
                    f.write(json.dumps(s, ensure_ascii=False) + "\n")
            tmp.replace(out_dir / f"{account}.jsonl")
        result["accounts"][account]["top"] = sigs[: args.top]
        result["accounts"][account]["all"] = sigs
    return result


def diverse(sigs: list[dict], k: int, per_type: int = 3) -> list[dict]:
    """Top k by score, at most per_type of each signal type, so one noisy detector can't fill the list."""
    out, seen = [], Counter()
    for s in sigs:
        if seen[s["type"]] < per_type:
            out.append(s)
            seen[s["type"]] += 1
        if len(out) == k:
            return out
    return out + [s for s in sigs if s not in out][: k - len(out)]


def print_demo(result: dict, top: int) -> None:
    print(f"\nevolve detect  run={result['run_id']}  since={result['since']}  dry_run={result['dry_run']}")
    print(f"unknown-account sessions (not mined): {result.get('unknown_sessions', 0)}")
    for account, a in result["accounts"].items():
        print(f"\n== {account}: {a['sessions']} sessions, {a['signals']} signals  {a['by_type']}")
        people = [s for s in a["all"] if not s.get("scheduled")]
        jobs = [s for s in a["all"] if s.get("scheduled")]
        if jobs:
            print(f"   ({len(jobs)} more come only from scheduled or headless jobs; top 2 listed after the 10)")
        for n, s in enumerate(diverse(people, top) + jobs[:2], 1):
            sched = "  [scheduled job]" if s.get("scheduled") else ""
            print(
                f"{n:>2}. [{s['type']}] {s['title']}  (score {s['score']}, {s['n_sessions']} sessions, {s['n_days']} days){sched}"
            )
            for e in s["evidence"][:2]:
                if "before" in e:
                    print(f"      agent: {clip(e['before'], 160)!r}")
                    print(f"      user:  {clip(e['after'], 160)!r}")
                elif "block" in s and e is s["evidence"][0]:
                    print(f"      block: {clip(s['block'], 200)!r}")
                elif "prompt" in s and e is s["evidence"][0]:
                    print(f"      prompt: {clip(s['prompt'], 200)!r}")
                elif "error" in e:
                    print(f"      {clip(e.get('input'), 100)!r} → {clip(e['error'], 120)!r}")
                elif "sequence" in s and e is s["evidence"][0]:
                    print(f"      {' > '.join(s['sequence'])}  (median {s['median_s']}s)")
                print(f"      ↳ {e.get('resume_cmd')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", help="ingest run ID (default: the latest non-dry-run)")
    ap.add_argument("--since", help="only turns on or after this date (default: the ingest run's window)")
    ap.add_argument("--dry-run", action="store_true", help="compute and print, write nothing")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    args = ap.parse_args(argv)
    result = run(args)
    if args.json:
        json.dump(result, sys.stdout, indent=1, default=str)
    else:
        print_demo(result, args.top)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
