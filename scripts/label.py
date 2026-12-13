#!/usr/bin/env python3
"""evolve label: label a sample of sessions with an LLM, through headless Claude Code.

    label.py [--run RUN_ID] [--per-account 40] [--dry-run] [--yes] [--config PATH]

For each account, picks up to 40 sessions from the ingest run (sessions with signals first) and asks
`claude -p --model sonnet` for strict JSON: task_type, friction[] with turn references, outcome, and
which existing rules the agent broke. Only redacted turns are sent, capped at 30k tokens per session,
one session per call, so nothing crosses accounts. Results are cached by session hash in
~/.evolve/labels/<account>/<session_id>.json and never relabeled.

The estimated cost is printed first. If it's over `label_budget_usd`, the run aborts.
The `claude -p` calls run with --safe-mode, no setting sources, no tools, no MCP and no session
persistence, so hooks and memory plugins never see the data and evolve never ingests its own calls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path

from accounts import UNKNOWN
from detect import clip, correction_units, in_window, is_injected, load_records, load_run, parse_ts
from evolve_config import evolve_home, load_config
from textsim import words

FRICTION = ["misunderstood", "wrong_approach", "buggy_code", "rejected", "blocked", "scope_creep", "repeated_context",
            "tool_failure"]  # fmt: skip
OUTCOMES = ["done", "partial", "abandoned"]
DEFAULT_TASK_TYPES = ["build_feature", "fix_bug", "deploy", "refactor", "research", "content", "ops", "data", "config"]
CHARS_PER_TOKEN = 3.5  # conservative: overestimates tokens, so the cost estimate errs high
MAX_TOKENS = 30_000
OVERHEAD_TOKENS = 2_500  # system prompt, schema, harness
EST_OUTPUT_TOKENS = 1_500
DEFAULT_FACTOR = 2.5  # first run, before there's history to calibrate from: real calls cost ~2.2× the bare estimate
DEFAULT_PRICING = {"input_per_mtok": 2.00, "output_per_mtok": 10.00}  # Claude Sonnet 5.5, Anthropic list price

SYSTEM = """You label one coding-agent session for a private self-improvement report.
The transcript is redacted: [REDACTED:…], [EMAIL] and [PHONE] are placeholders, not errors.
Turns are numbered [#n]. Cite those numbers exactly. Judge only what the transcript shows.

task_type: the main kind of work, from the allowed list ("other" if none fits).
summary: one plain sentence, under 25 words, on what the user wanted.
friction: each distinct problem, with the turns where it shows:
- misunderstood: the agent misread what the user asked for
- wrong_approach: a workable but wrong plan, method or tool choice the user had to steer away from
- buggy_code: code or commands the agent wrote that were broken
- rejected: the user rejected a tool call or a proposed change
- blocked: permissions, sandbox, auth, missing access or rate limits stopped progress
- scope_creep: the agent did more than asked, or changed things nobody asked it to touch
- repeated_context: the user had to restate context or instructions the agent should already have had
- tool_failure: tools or the environment failed for reasons that weren't the agent's logic
Leave friction empty if the session went smoothly. Don't pad it.
outcome: done (the user's goal was met), partial, or abandoned.
violated_rules: only from the numbered RULES list given, and only where the agent clearly broke one. Usually empty."""


def schema(task_types: list[str]) -> dict:
    turns = {"type": "array", "items": {"type": "integer"}, "maxItems": 12}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_type", "summary", "friction", "outcome", "violated_rules"],
        "properties": {
            "task_type": {"type": "string", "enum": task_types + ["other"]},
            "summary": {"type": "string", "maxLength": 300},
            "friction": {
                "type": "array",
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "turns", "note"],
                    "properties": {
                        "type": {"type": "string", "enum": FRICTION},
                        "turns": turns,
                        "note": {"type": "string", "maxLength": 300},
                    },  # fmt: skip
                },
            },
            "outcome": {"type": "string", "enum": OUTCOMES},
            "violated_rules": {
                "type": "array",
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["rule", "turns", "why"],
                    "properties": {"rule": {"type": "integer"}, "turns": turns, "why": {"type": "string", "maxLength": 300}},
                },
            },
        },
    }


def validate(obj, task_types: list[str], n_turns: int, n_rules: int) -> list[str]:
    """Hand-rolled check of the schema above, plus range checks the schema can't express."""
    errs = []
    if not isinstance(obj, dict):
        return ["not an object"]
    req = {"task_type", "summary", "friction", "outcome", "violated_rules"}
    if set(obj) != req:
        errs.append(f"keys {sorted(obj)} != {sorted(req)}")
    if obj.get("task_type") not in task_types + ["other"]:
        errs.append(f"task_type {obj.get('task_type')!r}")
    if not isinstance(obj.get("summary"), str):
        errs.append("summary")
    if obj.get("outcome") not in OUTCOMES:
        errs.append(f"outcome {obj.get('outcome')!r}")
    for f in obj.get("friction") if isinstance(obj.get("friction"), list) else [None]:
        if not isinstance(f, dict) or f.get("type") not in FRICTION or not isinstance(f.get("note"), str):
            errs.append(f"friction item {f!r}")
            continue
        if not isinstance(f.get("turns"), list) or not all(isinstance(t, int) and 0 <= t < n_turns for t in f["turns"]):
            errs.append(f"friction turns {f.get('turns')!r}")
    for v in obj.get("violated_rules") if isinstance(obj.get("violated_rules"), list) else [None]:
        if not isinstance(v, dict) or not isinstance(v.get("rule"), int) or not 1 <= v["rule"] <= n_rules:
            errs.append(f"violated rule {v!r}")
    return errs


# ---------------------------------------------------------------- rendering


def render(rec: dict, since: datetime | None, max_chars: int, priority: set[int]) -> str:
    head = (f"SESSION agent={rec['agent']} project={rec.get('project')} entrypoint={(rec.get('meta') or {}).get('entrypoint')} "
            f"turns={len(rec['turns'])} active_min={((rec.get('window') or {}).get('active_s') or 0) // 60}")  # fmt: skip
    blocks: list[tuple[int, str]] = []
    for i, t in enumerate(rec["turns"]):
        text = t.get("text") or ""
        if t["role"] == "user" and is_injected(text):
            m = re.search(r"<command-name>(/[^<]+)</command-name>", text)
            text = f"(ran {m.group(1)})" if m else "(harness-injected text omitted)"
        lines = [f"[#{i} {t['role']}] {clip(text, 2500)}"]
        for tc in (t.get("tool_calls") or [])[:12]:
            s = f"   → {tc['name']} {clip(tc.get('input'), 180)}"
            if tc.get("rejected_by_user"):
                s += "  [REJECTED BY USER]"
            elif tc.get("error") or tc.get("exit_code") not in (None, 0):
                s += f"  [exit {tc.get('exit_code')}: {clip(tc.get('error'), 200)}]"
            lines.append(s)
        blocks.append((i, "\n".join(lines)))
    total = sum(len(b) + 1 for _, b in blocks)
    if total <= max_chars:
        return head + "\n" + "\n".join(b for _, b in blocks)
    # Over the cap: keep the opening, the turns around signals, in-window turns, then the end.
    n = len(blocks)
    want: list[int] = list(range(min(3, n))) + list(range(max(0, n - 4), n))  # how it started and how it ended
    for p in sorted(priority):
        want += [p, p - 1] + list(range(max(0, p - 3), min(n, p + 3)))  # the signal turn and the turn it reacted to
    want += [i for i, t in enumerate(rec["turns"]) if in_window(t, since)][::-1]
    want = [i for i in want if 0 <= i < n]
    keep, used = set(), len(head)
    for i in dict.fromkeys(want):
        if used + len(blocks[i][1]) > max_chars:
            continue
        keep.add(i)
        used += len(blocks[i][1]) + 1
    for i in range(n):  # fill chronologically with whatever still fits
        if i not in keep and used + len(blocks[i][1]) <= max_chars:
            keep.add(i)
            used += len(blocks[i][1]) + 1
    out, gap = [head], 0
    for i, b in blocks:
        if i in keep:
            if gap:
                out.append(f"[… {gap} turns omitted …]")
                gap = 0
            out.append(b)
        else:
            gap += 1
    if gap:
        out.append(f"[… {gap} turns omitted …]")
    return "\n".join(out)


# ---------------------------------------------------------------- rules in scope

_STOP = set(
    """the and for with that this from your you are not but all any can into than then them they their when what which
will would should must never always only also each every just more most other such very use using used make does done have
been being there here where while about after before over under same some like want need it's don't can't don't""".split()
)


def keywords(text: str) -> set[str]:
    out = set()
    for w in words(text):
        w = w.strip("'.-_/")
        if len(w) < 4 or w in _STOP or w.isdigit():
            continue
        for suf in ("ing", "ed", "es", "s"):
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def rules_in_scope(rules: list[dict], rec: dict) -> list[dict]:
    cwd = rec.get("cwd") or ""
    out = []
    for r in rules:
        if rec["agent"] not in r.get("agents", ["claude", "codex"]):
            continue
        scope = r.get("scope", "global")
        if scope != "global" and not (cwd == scope or cwd.startswith(scope.rstrip("/") + "/")):
            continue
        out.append(r)
    return out


def candidate_rules(rules: list[dict], rec: dict, units: list[dict], has_signals: bool, limit: int = 12,
                    global_limit: int = 60) -> list[dict]:  # fmt: skip
    """Rules worth checking for one session: the global rules (GLOBAL.md, global CLAUDE.md / AGENTS.md) when the
    session shows friction, plus the repo rules whose words overlap its corrections. The LLM decides which, if any,
    were broken."""
    if not rules or not (units or has_signals):
        return []
    scoped = rules_in_scope(rules, rec)
    glob = [r for r in scoped if r.get("scope") == "global"][:global_limit]
    repo = [r for r in scoped if r.get("scope") != "global"]
    return glob + _overlap(repo, units, limit)


def _overlap(scoped: list[dict], units: list[dict], limit: int) -> list[dict]:
    if not units or not scoped:
        return []
    df = Counter(k for r in scoped for k in keywords(r["text"]))
    n = max(1, len(scoped))
    text = keywords(" ".join((u.get("before") or "") + " " + (u.get("after") or "") for u in units))
    scored = []
    for r in scoped:
        shared = keywords(r["text"]) & text
        if len(shared) < 2:
            continue
        s = sum(1.0 / (1 + df[k] / n * 20) for k in shared)
        scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:limit]]


# ---------------------------------------------------------------- sampling


def signal_weight(home: Path, run_id: str, account: str) -> dict[str, float]:
    w: dict[str, float] = defaultdict(float)
    p = home / "signals" / run_id / f"{account}.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            s = json.loads(line)
            for sid in s["sessions"]:
                w[sid] += float(s.get("score", 1.0)) / max(1, len(s["sessions"]))
    return w


def sample(recs: list[dict], weights: dict[str, float], k: int, seed: str) -> list[dict]:
    usable = [r for r in recs if any(t["role"] == "user" and not is_injected(t.get("text", "")) for t in r["turns"])]
    with_sig = sorted((r for r in usable if weights.get(r["session_id"])), key=lambda r: -weights[r["session_id"]])
    picked = with_sig[: max(1, int(k * 0.7))] if with_sig else []
    rest = [r for r in usable if r not in picked]
    rng = random.Random(seed)
    strata: dict[tuple, list[dict]] = defaultdict(list)
    for r in rest:
        strata[(r["agent"], r.get("project"), str((r.get("meta") or {}).get("entrypoint")))].append(r)
    for v in strata.values():
        rng.shuffle(v)
    keys = sorted(strata, key=str)
    rng.shuffle(keys)
    while len(picked) < k and any(strata.values()):  # round-robin across agent × project × entrypoint
        for key in keys:
            if strata[key] and len(picked) < k:
                picked.append(strata[key].pop())
    return picked


# ---------------------------------------------------------------- claude -p


def claude_cmd(model: str, sch: dict, budget: float, effort: str | None = None) -> list[str]:
    cmd = ["claude", "-p", "--model", model, "--safe-mode", "--setting-sources", "", "--no-session-persistence",
           "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--output-format", "json",
           "--json-schema", json.dumps(sch), "--system-prompt", SYSTEM, "--max-budget-usd", f"{budget:.2f}"]  # fmt: skip
    return cmd + (["--effort", effort] if effort else [])


def call_claude(
    cmd: list[str], prompt: str, cwd: Path, timeout: int = 600, env: dict | None = None
) -> tuple[dict | None, float, str]:
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout, env=env)
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None, 0.0, f"exit {p.returncode}: {clip(p.stderr or p.stdout, 300)}"
    if isinstance(d, list):
        d = next((x for x in reversed(d) if isinstance(x, dict) and x.get("type") == "result"), {})
    cost = float(d.get("total_cost_usd") or 0.0)
    if d.get("is_error"):
        return None, cost, clip(str(d.get("result") or d.get("subtype")), 300)
    out = d.get("structured_output")
    if out is None:
        try:
            out = json.loads(d.get("result") or "")
        except json.JSONDecodeError:
            return None, cost, "no structured output"
    return out, cost, ""


# ---------------------------------------------------------------- run


def load_rules(home: Path) -> list[dict]:
    invs = sorted((home / "inventory").glob("*.json"))
    if not invs:
        return []
    return json.loads(invs[-1].read_text()).get("rules", [])


def plan(args, cfg: dict, home: Path) -> tuple[str, list[dict]]:
    ingest_run = load_run(home, args.run)
    run_id = ingest_run["run_id"]
    since = parse_ts(ingest_run["window"]["since"])
    rules = load_rules(home)
    task_types = cfg.get("task_types") or DEFAULT_TASK_TYPES
    max_chars = int((MAX_TOKENS - OVERHEAD_TOKENS) * CHARS_PER_TOKEN)
    jobs = []
    for account, recs in sorted(load_records(home, run_id).items()):
        if account == UNKNOWN:
            continue
        weights = signal_weight(home, run_id, account)
        for rec in sample(recs, weights, args.per_account, seed=f"{run_id}:{account}"):
            units = correction_units(rec, since)
            cands = candidate_rules(rules, rec, units, weights.get(rec["session_id"], 0) >= 2.0)
            transcript = render(rec, since, max_chars, {u["turn"] for u in units})
            rule_txt = "\n".join(f"{n}. {clip(r['text'], 400)}  ({Path(r['file']).name})" for n, r in enumerate(cands, 1))
            prompt = (f"ALLOWED task_type: {', '.join(task_types)}, other\n\n"
                      f"RULES (only these can be listed in violated_rules):\n{rule_txt or '(none)'}\n\n"
                      f"TRANSCRIPT\n{transcript}\n")  # fmt: skip
            # keyed on the session itself, so editing a rule file or this prompt never relabels anything
            h = hashlib.sha256(transcript.encode()).hexdigest()
            cache = home / "labels" / account / f"{rec['session_id']}.json"
            cached = None
            if cache.exists():
                c = json.loads(cache.read_text())
                if c.get("hash") == h:
                    cached = c
            tokens_in = int(len(SYSTEM + prompt) / CHARS_PER_TOKEN) + OVERHEAD_TOKENS
            jobs.append({"account": account, "rec": rec, "prompt": prompt, "hash": h, "cache": cache, "cached": cached,
                         "rules": cands, "tokens_in": tokens_in, "task_types": task_types})  # fmt: skip
    return run_id, jobs


def job_estimate(j: dict, pricing: dict, factor: float) -> float:
    """List-price cost of one call, times a calibration factor learned from what past calls really cost
    (harness tokens, prompt-cache writes and thinking all add to the bare transcript)."""
    pin, pout = pricing["input_per_mtok"] / 1e6, pricing["output_per_mtok"] / 1e6
    return (j["tokens_in"] * pin + EST_OUTPUT_TOKENS * pout) * factor


def calibration(home: Path, pricing: dict) -> tuple[float, int]:
    """Ratio of real cost to the bare estimate over past labels (needs ≥ 10), else a safe default."""
    num = den = 0.0
    n = 0
    for p in (home / "labels").glob("*/*.json"):
        try:
            d = json.loads(p.read_text())
        except ValueError:
            continue
        if d.get("cost_usd") and d.get("tokens_in"):
            num += d["cost_usd"]
            den += job_estimate({"tokens_in": d["tokens_in"]}, pricing, 1.0)
            n += 1
    if n >= 10 and den:
        return max(1.0, num / den * 1.1), n  # 10% headroom over what was observed
    return DEFAULT_FACTOR, n


def estimate(jobs: list[dict], pricing: dict, factor: float = 1.0) -> float:
    return sum(job_estimate(j, pricing, factor) for j in jobs if not j["cached"])


def label_one(job: dict, model: str, effort: str | None, cap: float, cwd: Path) -> dict:
    rec = job["rec"]
    sch = schema(job["task_types"])
    total, last_err = 0.0, ""
    for attempt in (1, 2):  # retry once on invalid output; `cap` is the most both attempts together may cost
        left = cap - total
        if left < 0.02:
            break
        cmd = claude_cmd(model, sch, left, effort)
        out, cost, err = call_claude(cmd, job["prompt"], cwd)
        total += cost
        if out is not None:
            errs = validate(out, job["task_types"], len(rec["turns"]), len(job["rules"]))
            if not errs:
                vr = [{**v, "rule_id": job["rules"][v["rule"] - 1]["id"], "rule_text": job["rules"][v["rule"] - 1]["text"]}
                      for v in out["violated_rules"]]  # fmt: skip
                return {"ok": True, "cost": total, "label": {**out, "violated_rules": vr}, "attempts": attempt}
            err = "; ".join(errs)[:300]
        last_err = err
    return {"ok": False, "cost": total, "error": last_err}


def log(msg: str) -> None:
    print(msg, file=sys.stderr)  # stdout stays clean for --json


def _ledger(home: Path, run_id: str) -> Path:
    return home / "runs" / f"{run_id}-label.json"


def spent_on_run(home: Path, run_id: str) -> float:
    """label_budget_usd is per ingest run, across every label.py invocation on it."""
    p = _ledger(home, run_id)
    return float(json.loads(p.read_text()).get("spent_usd", 0)) if p.exists() else 0.0


def record_spend(home: Path, run_id: str, spent: float) -> None:
    p = _ledger(home, run_id)
    d = json.loads(p.read_text()) if p.exists() else {"run_id": run_id, "spent_usd": 0.0, "invocations": []}
    d["spent_usd"] = round(d["spent_usd"] + spent, 4)
    d["invocations"].append({"at": datetime.now(UTC).isoformat(), "spent_usd": round(spent, 4)})
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=1))


def run(args: argparse.Namespace) -> dict:
    cfg = load_config(args.config)
    home = evolve_home()
    args.model = args.model or cfg.get("label_model") or "sonnet"
    args.effort = getattr(args, "effort", None) or cfg.get("label_effort") or "medium"
    run_id, jobs = plan(args, cfg, home)
    pricing = {**DEFAULT_PRICING, **(cfg.get("label_pricing") or {})}
    budget = float(cfg.get("label_budget_usd") or 0)
    factor, n_hist = calibration(home, pricing)
    for j in jobs:
        j["est"] = job_estimate(j, pricing, factor)
    est = estimate(jobs, pricing, factor)
    todo = [j for j in jobs if not j["cached"]]
    per_acc = Counter(j["account"] for j in jobs)
    prior = spent_on_run(home, run_id)
    budget_left = max(0.0, budget - prior)
    log(f"label: run {run_id}, {len(jobs)} sessions sampled {dict(per_acc)}, {len(jobs) - len(todo)} cached, "
        f"{len(todo)} to label with {args.model}")  # fmt: skip
    basis = f"calibrated on {n_hist} past labels" if n_hist >= 10 else "default calibration, no history yet"
    log(f"estimated cost ${est:.2f} (budget ${budget:.2f}, ${prior:.2f} already spent on this run; {basis}, ×{factor:.2f})")
    result = {"run_id": run_id, "estimate_usd": round(est, 4), "budget_usd": budget, "sampled": dict(per_acc),
              "cached": len(jobs) - len(todo), "labeled": 0, "failed": 0, "cost_usd": 0.0, "dry_run": args.dry_run}  # fmt: skip
    partial = getattr(args, "partial", False) and not args.dry_run
    if est > budget_left and partial and budget_left > 0:
        log(f"estimate ${est:.2f} is over the ${budget_left:.2f} left: labelling in priority order until the budget is reached")
    elif est > budget_left:
        log(f"ABORT: estimate ${est:.2f} is over the ${budget_left:.2f} left of label_budget_usd for this run. "
            "Raise the budget or lower --per-account.")  # fmt: skip
        result["aborted"] = "over budget"
        return finish(result, jobs, home)  # still report what the cache already holds
    if args.dry_run or not todo:
        return finish(result, jobs, home)
    if not shutil.which("claude"):
        raise SystemExit("claude CLI not found on PATH")
    if not args.yes:  # never spend without a yes: typed here, or --yes from the scheduled run
        if not sys.stdin.isatty():
            log("Not spending: no terminal to confirm on. Pass --yes, or --dry-run to read the cache only.")
            result["aborted"] = "needs --yes"
            return finish(result, jobs, home)
        if input("Run it? [y/N] ").strip().lower() != "y":
            result["aborted"] = "declined"
            return result
    cwd = home / "tmp" / "label"
    cwd.mkdir(parents=True, exist_ok=True)
    spent = 0.0
    cap = min(1.0, max(0.25, budget / max(1, len(todo)) * 4))
    by_acc: dict[str, list[dict]] = defaultdict(list)
    for j in todo:  # each account's sample is already in priority order
        by_acc[j["account"]].append(j)
    queue = [j for row in zip_longest(*by_acc.values()) for j in row if j]  # round-robin: no account eats the budget
    inflight: dict = {}
    inflight_caps: dict = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while queue or inflight:
            # Submit only while what's spent, plus the most every in-flight job could still cost, plus the most the next
            # one could cost, fits the budget. "Most" is the job's hard --max-budget-usd cap (shared by its retry), so a
            # call that costs more than its estimate can't take the run over budget.
            while queue and len(inflight) < args.workers:
                nxt = queue[0]
                job_cap = min(cap, max(0.05, nxt["est"] * 1.5))
                if spent + sum(inflight_caps.values()) + job_cap > budget_left:
                    break
                queue.pop(0)
                fut = pool.submit(label_one, nxt, args.model, args.effort, job_cap, cwd)
                inflight[fut], inflight_caps[fut] = nxt, job_cap
            if not inflight:
                result["aborted"] = "budget reached mid-run"
                result["skipped"] = len(queue)
                log(f"STOP: spent ${spent:.2f}; the next call could go over budget. {len(queue)} left unlabeled.")
                break
            f = next(as_completed(inflight))
            j = inflight.pop(f)
            inflight_caps.pop(f)
            r = f.result()
            spent += r["cost"]
            if r["ok"]:
                j["cache"].parent.mkdir(parents=True, exist_ok=True)
                doc = {"session_id": j["rec"]["session_id"], "account": j["account"], "hash": j["hash"], "model": args.model,
                       "effort": args.effort, "labeled_at": datetime.now(UTC).isoformat(), "run_id": run_id,
                       "cost_usd": round(r["cost"], 5), "tokens_in": j["tokens_in"], "label": r["label"]}  # fmt: skip
                tmp = j["cache"].with_suffix(".tmp")
                tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1))
                tmp.replace(j["cache"])
                j["cached"] = doc
                result["labeled"] += 1
            else:
                result["failed"] += 1
                print(f"  failed {j['account']}/{j['rec']['session_id'][:8]}: {r['error']}", file=sys.stderr)
    result["cost_usd"] = round(spent, 4)
    record_spend(home, run_id, spent)
    return finish(result, jobs, home)


def finish(result: dict, jobs: list[dict], home: Path) -> dict:
    heat: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    outcomes: dict[str, Counter] = defaultdict(Counter)
    violations: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        c = j["cached"]
        if not c:
            continue
        lab, acc = c["label"], j["account"]
        outcomes[acc][lab["outcome"]] += 1
        heat[acc][lab["task_type"]]["(sessions)"] += 1
        for ft in {f["type"] for f in lab["friction"]}:
            heat[acc][lab["task_type"]][ft] += 1
        for v in lab.get("violated_rules") or []:
            violations[acc].append({"session_id": j["rec"]["session_id"], "resume_cmd": j["rec"].get("resume_cmd"), **v})
    result["heatmap"] = {a: {t: dict(c) for t, c in rows.items()} for a, rows in heat.items()}
    result["outcomes"] = {a: dict(c) for a, c in outcomes.items()}
    result["violations"] = dict(violations)
    if not result.get("dry_run"):
        out = home / "signals" / result["run_id"]
        out.mkdir(parents=True, exist_ok=True)
        for acc, vs in violations.items():
            (out / f"{acc}.violations.jsonl").write_text("".join(json.dumps(v, ensure_ascii=False) + "\n" for v in vs))
    return result


def print_heatmap(result: dict) -> None:
    for acc, rows in result.get("heatmap", {}).items():
        print(f"\n== {acc}: task type × friction (sessions)   outcomes {result['outcomes'].get(acc)}")
        cols = [f for f in FRICTION if any(f in r for r in rows.values())]
        short = {f: f.replace("_", " ")[:12] for f in cols}
        print(f"{'task type':<14}{'sessions':>9}" + "".join(f"{short[c]:>14}" for c in cols))
        for tt, r in sorted(rows.items(), key=lambda kv: -kv[1]["(sessions)"]):
            print(f"{tt:<14}{r['(sessions)']:>9}" + "".join(f"{(r.get(c) or '·')!s:>14}" for c in cols))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run")
    ap.add_argument("--per-account", type=int, default=40)
    ap.add_argument("--model", help="default: label_model in config, else sonnet")
    ap.add_argument("--effort", help="default: label_effort in config, else medium")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true", help="plan and estimate only; no LLM calls, nothing written")
    ap.add_argument("--yes", action="store_true", help="don't ask before spending (for the scheduled run)")
    ap.add_argument("--partial", action="store_true", help="over budget: label in priority order until the budget is reached")
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    result = run(args)
    if args.json:
        json.dump(result, sys.stdout, indent=1, default=str)
    else:
        print(f"labeled {result['labeled']}, failed {result['failed']}, cached {result['cached']}, spent ${result['cost_usd']:.2f}")
        print_heatmap(result)
    return 0 if not result.get("aborted") else 2


if __name__ == "__main__":
    raise SystemExit(main())
