#!/usr/bin/env python3
"""evolve report: rank what to improve, per account, and write the reports.

Reads the latest ingest run's signals (detect.py), labels (label.py) and inventory (inventory.py), builds
proposals of five kinds, ranks them by estimated hours saved per week, asks Claude to draft them (one
`claude -p` call per account, on redacted text only), and writes:

  ~/.evolve/reports/YYYY-MM-DD/<account>.md, <account>.html, <account>.items.json
  ~/.evolve/reports/YYYY-MM-DD/index.md, index.html, index.json   (accounts and counts only)

hours/week = occurrences per week × median active minutes lost per occurrence × confidence

  uv run python scripts/report.py --dry-run     # rank and estimate; no LLM calls, nothing written
  uv run python scripts/report.py --no-draft    # write the reports without drafts (no spending)
  uv run python scripts/report.py --yes         # draft with claude -p within report.budget_usd
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import re
import shutil
import statistics
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

import decisions as dec
from accounts import UNKNOWN
from detect import clip, is_scheduled, load_records, load_run, parse_ts
from evolve_config import evolve_home, expand, load_config
from inventory import _fired_names, front_matter
from label import CHARS_PER_TOKEN, DEFAULT_PRICING, OVERHEAD_TOKENS, calibration, call_claude, keywords
from redact import Redactor

KINDS = ["rule", "skill_new", "skill_fix", "rule_fix", "automation"]
SECTIONS = {
    "rule": "Keeps getting this wrong",
    "skill_new": "Skills worth creating",
    "skill_fix": "Skills to fix",
    "rule_fix": "Rules that aren't working",
    "automation": "Automate this",
}
BUILD_PATHS = ["skill", "slash_command", "hook", "scheduled_task", "small_app", "settings"]
DEFAULTS = {
    "model": "sonnet",
    "effort": "medium",
    "budget_usd": 2.00,  # per ingest run, across every report.py invocation on it
    "max_items": 15,  # per account, drafted by Claude
    "max_per_section": 4,  # so one kind of finding can't fill the whole report
    "weak_confidence": 0.4,
    "cap_minutes": 15,  # one measured occurrence never counts for more than this
    "time_sink_cap_minutes": 60,  # minutes past the 90th percentile that one long session can count for
    "default_minutes": {
        "correction": 5,
        "revert": 5,
        "repeated_context": 2,
        "repeat_prompt": 1,
        "tool_friction": 1,
        "violation": 5,
        "skill_fix": 3,
        "tool_sequence": 1,
        "time_sink": 5,
    },
    "claude_md": "~/.claude/CLAUDE.md",
    "skills_dir": "~/.claude/skills",
    "acronyms": {},
}
CONFIDENCE_WEIGHTS = {"sessions": 0.3, "days": 0.2, "evidence": 0.2, "agreement": 0.3}
SCHEDULED_FACTOR = 0.5  # a headless job's friction costs no one's attention while it happens
# which LLM friction types corroborate each deterministic signal
AGREES = {
    "correction": {"misunderstood", "wrong_approach", "rejected"},
    "revert": {"buggy_code", "wrong_approach"},
    "repeated_context": {"repeated_context"},
    "repeat_prompt": {"repeated_context"},
    "tool_friction:permission": {"rejected", "blocked"},
    "tool_friction:blocked": {"blocked", "tool_failure"},
    "tool_friction:nonzero_exit": {"tool_failure", "buggy_code"},
    "tool_friction:retried": {"tool_failure"},
    "skill_fix": {"misunderstood", "wrong_approach"},
}
ACRONYMS = {
    "PR": "pull request",
    "LLM": "large language model",
    "CLI": "command-line interface",
    "MCP": "Model Context Protocol",
    "API": "application programming interface",
    "SDK": "software development kit",
    "CI": "continuous integration",
    "JSON": "JavaScript Object Notation",
    "HTML": "HyperText Markup Language",
    "URL": "uniform resource locator",
    "SSH": "Secure Shell",
    "SMTP": "Simple Mail Transfer Protocol",
    "DB": "database",
    "UI": "user interface",
    "OG": "Open Graph",
    "ISR": "incremental static regeneration",
    "CU": "compute unit",
    "SQL": "Structured Query Language",
}


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def settings(cfg: dict) -> dict:
    r = {**DEFAULTS, **(cfg.get("report") or {})}
    r["default_minutes"] = {**DEFAULTS["default_minutes"], **((cfg.get("report") or {}).get("default_minutes") or {})}
    return r


def item_id(kind: str, account: str, anchor: str) -> str:
    """Stable across runs: the type plus the normalized proposal's anchor (the signal, rule or skill it acts on).
    The drafted wording changes run to run, so it is not part of the ID."""
    return hashlib.sha1(f"{kind}\x1f{account}\x1f{anchor}".encode()).hexdigest()[:12]


# ---------------------------------------------------------------- measuring


def _ts(rec: dict, i: int | None) -> datetime | None:
    if i is None or not (0 <= i < len(rec["turns"])):
        return None
    return parse_ts(rec["turns"][i].get("ts"))


def _next_turn(rec: dict, i: int, role: str | None = None) -> int | None:
    for j in range(i + 1, len(rec["turns"])):
        if role is None or rec["turns"][j]["role"] == role:
            return j
    return None


def _span(rec: dict, start: int | None, end: int | None, cap: float) -> float | None:
    a, b = _ts(rec, start), _ts(rec, end)
    if not a or not b or b < a:
        return None
    return min(cap, (b - a).total_seconds() / 60)


def unit_minutes(kind: str, e: dict, rec: dict | None, cap: float) -> float | None:
    """Active minutes one occurrence cost, from turn timestamps. None when it can't be measured."""
    if not rec:
        return None
    if kind == "correction":  # the wrong turn, the person noticing and correcting, the redo until control returns
        return _span(rec, e.get("assistant_turn", e.get("turn")), _next_turn(rec, e["turn"], "user"), cap)
    if kind == "tool_friction":  # waiting on a permission prompt, or the turn spent on a failed call
        return _span(rec, e.get("turn"), _next_turn(rec, e["turn"]), cap)
    if kind == "violation":
        turns = sorted(e.get("turns") or [])
        if not turns:
            return None
        end = _next_turn(rec, turns[-1])
        return _span(rec, turns[0], end if end is not None else turns[-1], cap)
    return None


def minutes(kind: str, units: list[dict], by_id: dict, s: dict, override: list[float] | None = None) -> dict:
    vals = override if override is not None else []
    if override is None:
        for e in units:
            v = unit_minutes(kind, e, by_id.get(e.get("session_id")), s["cap_minutes"])
            if v is not None:
                vals.append(v)
    if vals:
        return {"value": round(statistics.median(vals), 2), "basis": "measured", "n": len(vals)}
    return {"value": float(s["default_minutes"].get(kind, 2)), "basis": "default", "n": 0}


def confidence(count: int, sessions: list[str], n_days: int, agree: tuple[float, str], scheduled: bool) -> dict:
    parts = {
        "sessions": min(1.0, len(sessions) / 5),
        "days": min(1.0, n_days / 3),
        "evidence": min(1.0, count / 10),
        "agreement": agree[0],
    }
    v = sum(CONFIDENCE_WEIGHTS[k] * parts[k] for k in parts)
    if scheduled:
        v *= SCHEDULED_FACTOR
    return {
        "value": round(v, 2),
        "parts": {k: round(x, 2) for k, x in parts.items()},
        "agreement_basis": agree[1],
        "scheduled_factor": SCHEDULED_FACTOR if scheduled else 1.0,
    }


def agreement(sessions: list[str], labels: dict[str, dict], wanted: set[str] | None) -> tuple[float, str]:
    """Share of the LLM-labelled sessions behind a finding whose labels name a matching friction."""
    labelled = [labels[s] for s in sessions if s in labels]
    if not labelled or wanted is None:
        return 0.5, "no labelled sessions" if wanted is not None else "not labelled by kind"
    hits = sum(1 for lab in labelled if wanted & {f["type"] for f in lab.get("friction", [])})
    return hits / len(labelled), f"{hits} of {len(labelled)} labelled sessions agree"


def n_days(sessions: list[str], by_id: dict) -> int:
    return len({(by_id.get(s) or {}).get("started_at", "")[:10] for s in sessions} - {""})


# ---------------------------------------------------------------- candidates


def repo_root(cwd: str | None) -> str | None:
    if not cwd:
        return None
    p = Path(cwd)
    for q in [p, *p.parents]:
        if (q / ".git").exists():
            return str(q)
        if q == Path.home() or str(q) in ("/", ""):
            break
    return cwd


def rule_target(sessions: list[str], by_id: dict, cfg: dict, s: dict) -> dict:
    recs = [by_id[x] for x in sessions if x in by_id]
    agents = {r["agent"] for r in recs}
    roots = {repo_root(r.get("cwd")) for r in recs} - {None}
    if len(roots) == 1:
        root = roots.pop()
        name = "CLAUDE.md" if agents <= {"claude"} else "AGENTS.md"
        return {"path": str(Path(root) / name), "scope": "project"}
    if agents <= {"claude"}:
        return {"path": expand(s["claude_md"]), "scope": "Claude only"}
    return {"path": expand((cfg.get("paths") or {}).get("global_md") or "~/GLOBAL.md"), "scope": "every agent"}


def quotes(sig: dict) -> list[dict]:
    """Up to two evidence pairs for display, each with a resume command."""
    out = []
    for e in sig.get("evidence", []):
        if len(out) == 2:
            break
        t = sig["type"]
        if t == "correction":
            a, b = ("Agent", e.get("before")), ("You", e.get("after") or "(rejected the tool call)")
        elif t == "tool_friction":
            b = ("Result", e.get("error")) if e.get("error") else ("You", "(asked for permission)")
            a = ("Call", e.get("input"))
        elif t == "revert":
            a, b = ("Command", e.get("command")), ("Files", ", ".join(e.get("files") or []))
        elif t == "repeated_context":
            a, b = ("Pasted", sig.get("block")), None
        elif t == "repeat_prompt":
            a, b = ("Prompt", sig.get("prompt")), None
        elif t == "tool_sequence":
            a, b = ("Steps", " → ".join(sig.get("sequence", []))), None
        else:
            a, b = ("Session", e.get("project")), None
        pair = [{"who": a[0], "text": clip(a[1], 400)}]
        if b:
            pair.append({"who": b[0], "text": clip(b[1], 400)})
        out.append({"pair": pair, "resume_cmd": e.get("resume_cmd")})
        if t in ("repeated_context", "repeat_prompt", "tool_sequence"):
            break  # the same text in every session: one quote is enough
    return out


def _base(
    kind: str, account: str, anchor: str, title: str, count: int, sessions: list[str], days: int, scheduled: bool, units: list[dict]
) -> dict:
    return {
        "id": item_id(kind, account, anchor),
        "kind": kind,
        "account": account,
        "anchor": anchor,
        "title": title,
        "count": count,
        "sessions": sessions,
        "n_sessions": len(sessions),
        "n_days": days,
        "scheduled": scheduled,
        "resume_cmds": list(dict.fromkeys(u.get("resume_cmd") for u in units if u.get("resume_cmd")))[:5],
        "signals": [],
        "facts": {},
        "quotes": [],
        "target": None,
        "draft": None,
    }


def fired_in(sessions: list[str], by_id: dict) -> set[str]:
    """Skill and command names that fired in these sessions."""
    out: set[str] = set()
    for sid in sessions:
        for t in (by_id.get(sid) or {}).get("turns", []):
            out |= set(_fired_names(t))
    return out


def _skill_match(text: str, skills: list[dict], fired: set[str]) -> tuple[dict | None, list[str]]:
    """An existing skill whose description already covers this text (so it should have fired), plus near ones."""
    kw = keywords(text)
    best, near = None, []
    scored = []
    for sk in skills:
        dk = keywords(sk.get("description") or "")
        if len(dk) < 4:
            continue
        c = len(dk & kw) / len(dk)
        scored.append((c, sk))
    scored.sort(key=lambda x: -x[0])
    for c, sk in scored[:3]:
        if c >= 0.5 and best is None and not ({sk["qualified"], sk["name"]} & fired):
            best = sk
        elif c >= 0.25:
            near.append(sk["qualified"])
    return best, near


def candidates(account: str, ctx: dict) -> list[dict]:
    sigs, by_id, labels, cfg, s = ctx["signals"], ctx["by_id"], ctx["labels"], ctx["cfg"], ctx["settings"]
    week = 7 / ctx["window_days"]
    skills = ctx["skills"]
    items: list[dict] = []

    def finish(it: dict, mins: dict, agree: tuple[float, str]) -> dict:
        it["occ_per_week"] = round(it["count"] * week, 2)
        it["minutes"] = mins
        it["confidence"] = confidence(it["count"], it["sessions"], it["n_days"], agree, it["scheduled"])
        it["hours_per_week"] = round(it["occ_per_week"] * mins["value"] * it["confidence"]["value"] / 60, 3)
        items.append(it)
        return it

    sinks = defaultdict(list)
    for sig in sigs:
        t, sub = sig["type"], sig.get("subtype")
        if t == "time_sink":
            # a long session is only lost time if the labeller saw friction in it; group by the labelled task type
            lab = labels.get(sig["sessions"][0])
            if lab and lab.get("friction"):
                sinks[lab.get("task_type") or "other"].append(sig)
            continue
        if t in ("correction", "revert") or (t == "tool_friction" and sub != "permission"):
            kind = "rule"
        elif t == "tool_friction" or t == "tool_sequence" or sig["scheduled"]:
            kind = "automation"
        else:
            kind = "skill_new"  # a person re-pasting context or re-typing the same opening prompt
        anchor = f"{t}\x1f{sig['key']}"
        it = _base(
            kind,
            account,
            anchor,
            sig["title"],
            sig["count"],
            sig["sessions"],
            sig["n_days"],
            sig["scheduled"],
            sig.get("evidence", []),
        )
        it["signals"] = [{"type": t, "key": sig["key"], "id": sig["id"], "count": sig["count"]}]
        it["quotes"] = quotes(sig)
        it["facts"] = {
            k: sig[k]
            for k in ("subtype", "tool", "error_class", "project", "sequence", "variants", "median_s", "words")
            if k in sig
        }
        if kind == "skill_new":
            text = sig.get("block") or sig.get("prompt") or ""
            match, near = _skill_match(text, skills, fired_in(sig["sessions"], by_id))
            if match:  # the skill exists and should have fired: fix its trigger instead of making a twin
                it = _base(
                    "skill_fix",
                    account,
                    f"{match['qualified']}\x1fdidn't fire",
                    f"{match['qualified']} didn't fire",
                    sig["count"],
                    sig["sessions"],
                    sig["n_days"],
                    sig["scheduled"],
                    sig.get("evidence", []),
                )
                it["signals"] = [{"type": t, "key": sig["key"], "id": sig["id"], "count": sig["count"]}]
                it["quotes"] = quotes(sig)
                it["facts"] = {"skill": match["qualified"], "mode": "didn't fire", "description": match.get("description")}
                it["target"] = {"path": match["path"], "scope": "skill"}
            else:
                it["facts"]["related_skills"] = near
                it["facts"]["text"] = clip(text, 1500)
        if kind == "rule":
            it["target"] = rule_target(sig["sessions"], by_id, cfg, s)
        if t == "tool_sequence":
            mins = minutes(t, [], by_id, s, override=[sig["median_s"] / 60] if sig.get("median_s") else None)
            mins["n"] = sig.get("occurrences", sig["count"]) if mins["basis"] == "measured" else 0
        else:
            mins = minutes(t, sig.get("evidence", []), by_id, s)
        wanted = AGREES.get(f"{t}:{sub}") or AGREES.get(t)
        finish(it, mins, agreement(sig["sessions"], labels, wanted))

    for task, ss in sinks.items():
        sessions = sorted({x for sg in ss for x in sg["sessions"]})
        it = _base(
            "automation",
            account,
            f"time_sink\x1f{task}",
            f"{task} sessions with friction ran long",
            len(ss),
            sessions,
            n_days(sessions, by_id),
            all(sg["scheduled"] for sg in ss),
            [e for sg in ss for e in sg.get("evidence", [])],
        )
        it["signals"] = [{"type": "time_sink", "key": sg["key"], "id": sg["id"], "count": 1} for sg in ss]
        it["facts"] = {"task_type": task, "excess_minutes": [round(sg["excess_s"] / 60) for sg in ss][:10]}
        frictions = Counter(f["type"] for x in sessions if x in labels for f in labels[x].get("friction", []))
        it["facts"]["label_friction"] = dict(frictions.most_common(5))
        it["quotes"] = [
            {"pair": [{"who": "Session", "text": sg["title"]}], "resume_cmd": (sg.get("evidence") or [{}])[0].get("resume_cmd")}
            for sg in ss[:2]
        ]
        cap = float(s["time_sink_cap_minutes"])
        mins = minutes("time_sink", [], by_id, s, override=[min(cap, sg["excess_s"] / 60) for sg in ss])
        hits = sum(1 for x in sessions if x in labels and labels[x].get("friction"))
        lab = sum(1 for x in sessions if x in labels)
        finish(it, mins, (hits / lab, f"{hits} of {lab} labelled sessions had friction") if lab else (0.5, "no labelled sessions"))

    by_rule: dict[str, list[dict]] = defaultdict(list)
    for v in ctx["violations"]:
        by_rule[v.get("rule_id") or v.get("rule_text", "")].append(v)
    sig_sessions = {x for sig in sigs for x in sig["sessions"]}
    rules_by_id = ctx["rules_by_id"]
    for rid, vs in by_rule.items():
        sessions = sorted({v["session_id"] for v in vs})
        rule = rules_by_id.get(rid) or {"text": vs[0].get("rule_text"), "file": None}
        it = _base(
            "rule_fix",
            account,
            f"rule\x1f{rid}",
            f"Rule still broken: {clip(rule['text'], 70)}",
            len(vs),
            sessions,
            n_days(sessions, by_id),
            all(is_scheduled(by_id[x]) for x in sessions if x in by_id),
            vs,
        )
        it["facts"] = {"rule_text": rule["text"], "file": rule.get("file"), "why": [v.get("why") for v in vs][:4]}
        it["target"] = {"path": rule.get("file"), "scope": "existing rule"}
        for v in vs[:2]:
            rec = by_id.get(v["session_id"])
            t0 = (v.get("turns") or [None])[0]
            said = clip(rec["turns"][t0].get("text"), 300) if rec and t0 is not None and t0 < len(rec["turns"]) else ""
            pair = [{"who": "Why", "text": clip(v.get("why"), 400)}]
            if said:
                pair.append({"who": "Agent", "text": said})
            it["quotes"].append({"pair": pair, "resume_cmd": v.get("resume_cmd")})
        hits = sum(1 for x in sessions if x in sig_sessions)
        finish(
            it,
            minutes("violation", vs, by_id, s),
            (hits / len(sessions), f"{hits} of {len(sessions)} sessions also have a deterministic signal"),
        )

    have = {i["anchor"] for i in items}
    for sk in skills:
        n = (sk.get("corrected_by_account") or {}).get(account, 0)
        anchor = f"{sk['qualified']}\x1ffired then corrected"
        if not n or anchor in have:
            continue
        fired = (sk.get("fired") or {}).get(account, 0)
        it = _base("skill_fix", account, anchor, f"{sk['qualified']} fired, then got corrected", n, [], 0, False, [])
        it["n_sessions"] = n
        it["facts"] = {
            "skill": sk["qualified"],
            "mode": "fired then corrected",
            "fired": fired,
            "corrected_sessions": n,
            "description": sk.get("description"),
        }
        it["target"] = {"path": sk["path"], "scope": "skill"}
        it["quotes"] = [{"pair": [{"who": "Description", "text": clip(sk.get("description"), 400)}], "resume_cmd": None}]
        conf_sessions = [f"s{i}" for i in range(n)]  # session ids aren't kept per skill: count them
        it_conf = confidence(n, conf_sessions, min(n, 3), (0.5, "not labelled by kind"), False)
        it["occ_per_week"] = round(n * week, 2)
        it["minutes"] = minutes("skill_fix", [], by_id, s)
        it["confidence"] = it_conf
        it["hours_per_week"] = round(it["occ_per_week"] * it["minutes"]["value"] * it_conf["value"] / 60, 3)
        items.append(it)

    items = merge_sequences(items)
    # one proposal per ID: two signals can land on the same skill fix
    merged: dict[str, dict] = {}
    for it in items:
        if it["id"] in merged:
            m = merged[it["id"]]
            m["count"] += it["count"]
            m["signals"] += it["signals"]
            m["hours_per_week"] = round(m["hours_per_week"] + it["hours_per_week"], 3)
            m["occ_per_week"] = round(m["occ_per_week"] + it["occ_per_week"], 2)
        else:
            merged[it["id"]] = it
    for it in merged.values():
        it["section"] = SECTIONS[it["kind"]]
        it["formula"] = (
            f"{it['occ_per_week']}/week × {it['minutes']['value']} min ({it['minutes']['basis']}"
            f"{', median of ' + str(it['minutes']['n']) if it['minutes']['n'] else ''}) × "
            f"{it['confidence']['value']} confidence"
        )
        if it["kind"] == "skill_new":
            it["target"] = None  # set once the draft names the skill
    return sorted(merged.values(), key=lambda i: -i["hours_per_week"])


def merge_sequences(items: list[dict], threshold: float = 0.5) -> list[dict]:
    """Tool sequences that run in mostly the same sessions are one workflow seen through different step orders.
    Keep the strongest as the item and fold the others into its facts; hours are not added (same sessions)."""
    seqs = sorted(
        (i for i in items if i["signals"] and i["signals"][0]["type"] == "tool_sequence"), key=lambda i: -i["hours_per_week"]
    )
    rest = [i for i in items if i not in seqs]
    groups: list[list[dict]] = []
    for it in seqs:
        ss = set(it["sessions"])
        for g in groups:
            gs = set(g[0]["sessions"])
            if len(ss & gs) / max(1, len(ss | gs)) >= threshold:
                g.append(it)
                break
        else:
            groups.append([it])
    for g in groups:
        head = g[0]
        if len(g) > 1:
            head["facts"]["other_step_orders"] = [" > ".join(o["facts"].get("sequence", [])) for o in g[1:]][:8]
            head["signals"] = [sig for o in g for sig in o["signals"]]
            head["title"] = f"{head['title']} (and {len(g) - 1} similar step orders in the same sessions)"
        rest.append(head)
    return rest


# ---------------------------------------------------------------- context


def load_context(home: Path, cfg: dict, run_id: str | None) -> dict:
    run = load_run(home, run_id)
    rid = run["run_id"]
    since, until = parse_ts(run["window"]["since"]), parse_ts(run["window"].get("until"))
    days = max(1.0, ((until - since).total_seconds() / 86400) if since and until else 7.0)
    inv_p = home / "inventory" / f"{rid}.json"
    if not inv_p.exists():
        invs = sorted((home / "inventory").glob("*.json"))
        inv_p = invs[-1] if invs else None
    inv = json.loads(inv_p.read_text()) if inv_p else {"skills": [], "rules": []}
    sig_dir = home / "signals" / rid
    if not sig_dir.exists():
        raise SystemExit(f"no signals for run {rid}: run detect.py first")
    return {
        "run": run,
        "run_id": rid,
        "window_days": round(days, 2),
        "inventory": inv,
        "records": load_records(home, rid),
        "sig_dir": sig_dir,
    }


def account_context(account: str, base: dict, home: Path, cfg: dict) -> dict:
    sig_p = base["sig_dir"] / f"{account}.jsonl"
    sigs = [json.loads(line) for line in sig_p.open() if line.strip()] if sig_p.exists() else []
    vio_p = base["sig_dir"] / f"{account}.violations.jsonl"
    vios = [json.loads(line) for line in vio_p.open() if line.strip()] if vio_p.exists() else []
    recs = base["records"].get(account, [])
    by_id = {r["session_id"]: r for r in recs}
    labels = {}
    for r in recs:
        p = home / "labels" / account / f"{r['session_id']}.json"
        if p.exists():
            try:
                labels[r["session_id"]] = json.loads(p.read_text())["label"]
            except (ValueError, KeyError):
                pass
    return {
        "signals": [x for x in sigs if x.get("account") == account],
        "violations": vios,
        "by_id": by_id,
        "labels": labels,
        "cfg": cfg,
        "settings": settings(cfg),
        "window_days": base["window_days"],
        "skills": base["inventory"].get("skills", []),
        "rules_by_id": {r["id"]: r for r in base["inventory"].get("rules", [])},
        "n_sessions": len(recs),
    }


def select(strong: list[dict], per_section: int, total: int) -> tuple[list[dict], list[dict]]:
    """The best few of each section, then the best overall up to the total. Both lists stay ranked by hours."""
    per: Counter = Counter()
    top = []
    for it in strong:
        if per[it["kind"]] < per_section and len(top) < total:
            top.append(it)
            per[it["kind"]] += 1
    ids = {i["id"] for i in top}
    return top, [i for i in strong if i["id"] not in ids]


# ---------------------------------------------------------------- decisions, suppression, promises


def apply_decisions(items: list[dict], latest: dict[str, dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """→ (shown, accepted-and-pending, suppressed). Rejected items come back only if their evidence doubled."""
    shown, accepted, suppressed = [], [], []
    for it in items:
        d = latest.get(it["id"])
        it["decision"] = d
        if not d:
            shown.append(it)
        elif d["decision"] == "accept":
            accepted.append(it)
        elif d["decision"] == "reject" and it["count"] < 2 * max(1, int(d.get("evidence") or 0)):
            suppressed.append(it)
        else:
            shown.append(it)
    return shown, accepted, suppressed


def promises(account: str, items: list[dict], log_rows: list[dict], run_id: str) -> list[dict]:
    """Every accepted item: did the change land, and did the signal it targeted drop by half?"""
    now = {i["id"]: i for i in items}
    latest = dec.latest_from(log_rows)
    applied = {r["item_id"]: r for r in log_rows if r.get("event") == "apply" and r.get("applied_at")}
    out = []
    for iid, d in latest.items():
        if d.get("account") != account or d["decision"] != "accept":
            continue
        snap = d.get("snapshot") or {}
        app = applied.get(iid)
        target = (app or {}).get("target_path") or (snap.get("target") or {}).get("path")
        landed = bool(app)
        if landed and target and Path(target).is_file() and snap.get("kind") in ("rule", "rule_fix"):
            landed = f"evolve:{iid}" in Path(target).read_text(errors="replace")
        before = float(snap.get("occ_per_week") or 0)
        after = float(now[iid]["occ_per_week"]) if iid in now else 0.0
        if not landed:
            status = "not landed yet"
        elif snap.get("run_id") == run_id or (app and app.get("run_id") == run_id):
            status = "landed, too early to measure"
        elif before and after <= before * 0.5:
            status = "working"
        elif before and after >= before * 1.5:
            status = "regressed"
        else:
            status = "no effect"
        out.append(
            {
                "id": iid,
                "title": snap.get("title") or iid,
                "kind": snap.get("kind"),
                "status": status,
                "before_per_week": before,
                "after_per_week": after,
                "target": target,
                "accepted_at": d.get("at"),
            }
        )
    return out


# ---------------------------------------------------------------- drafting


SYSTEM = """You draft improvement proposals for one person's AI coding agents (Claude Code and Codex) from evidence mined
from their own sessions. All text is redacted. Write plainly and specifically. Never invent evidence, never include
secrets, emails or phone numbers, and never mention other people or other accounts.

Return one entry per input item, with its id unchanged, a title (at most 80 characters, says what to do) and why (one or
two sentences on the evidence). Then the fields for its kind:
- rule: rule_text. One or two imperative sentences an agent would actually follow, specific to the evidence.
- skill_new: skill_name (kebab-case), trigger (the description line: when to use it, using the words the person
  actually types, so it fires), skill_md (a complete SKILL.md: YAML front matter with name and description, then a
  short body), replaces (the manual work it replaces).
- skill_fix: new_description (a replacement description line that would make it fire, or stop it firing wrongly, in
  the cases shown), body_addition (a short markdown section to append, or empty).
- rule_fix: rewrite (the rule reworded so it is followed; keep its intent).
- automation: workflow (the repeated workflow, one sentence), faster (the faster workflow), build_path (one of
  skill, slash_command, hook, scheduled_task, small_app, settings), effort_hours (a number)."""

DRAFT_FIELDS = {
    "rule": ["rule_text"],
    "skill_new": ["skill_name", "trigger", "skill_md", "replaces"],
    "skill_fix": ["new_description"],
    "rule_fix": ["rewrite"],
    "automation": ["workflow", "faster", "build_path", "effort_hours"],
}
STRING_FIELDS = [
    "id",
    "title",
    "why",
    "rule_text",
    "skill_name",
    "trigger",
    "skill_md",
    "replaces",
    "new_description",
    "body_addition",
    "rewrite",
    "workflow",
    "faster",
    "build_path",
]


def draft_schema() -> dict:
    props = {k: {"type": "string"} for k in STRING_FIELDS}
    props["build_path"] = {"type": "string", "enum": BUILD_PATHS}
    props["effort_hours"] = {"type": "number"}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["items"],
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": False, "required": ["id", "title", "why"], "properties": props},
            }
        },
    }


def validate_draft(d: dict, kind: str) -> list[str]:
    errs = [f"missing {f}" for f in ["title", "why", *DRAFT_FIELDS[kind]] if d.get(f) in (None, "")]
    if kind == "skill_new" and d.get("skill_name") and not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", d["skill_name"]):
        errs.append("skill_name not kebab-case")
    if kind == "automation" and d.get("build_path") not in BUILD_PATHS:
        errs.append("bad build_path")
    if kind == "automation" and not isinstance(d.get("effort_hours"), int | float):
        errs.append("effort_hours not a number")
    return errs


def prompt_for(items: list[dict], red: Redactor, skill_text: dict[str, str]) -> str:
    """Everything sent to claude -p goes through the redactor here, even text that was already redacted at ingest
    (rule files and skill files never were)."""

    def r(x):
        return red.redact_obj(x) if x is not None else None

    rows = []
    for it in items:
        row = {
            "id": it["id"],
            "kind": it["kind"],
            "finding": r(it["title"]),
            "occurrences": it["count"],
            "sessions": it["n_sessions"],
            "facts": r(it["facts"]),
            "evidence": [[{"who": q["who"], "text": r(q["text"])} for q in e["pair"]] for e in it["quotes"]],
        }
        if it["kind"] == "rule" and it.get("target"):
            row["target_scope"] = it["target"]["scope"]
        if it["kind"] == "skill_fix":
            row["current_skill_md"] = r(clip(skill_text.get(it["id"], ""), 4000))
        rows.append(row)
    return "ITEMS (JSON)\n" + json.dumps(rows, ensure_ascii=False, indent=1) + "\n"


def claude_cmd(model: str, budget: float, effort: str | None) -> list[str]:
    cmd = [
        "claude",
        "-p",
        "--model",
        model,
        "--safe-mode",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--tools",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(draft_schema()),
        "--system-prompt",
        SYSTEM,
        "--max-budget-usd",
        f"{budget:.2f}",
    ]
    return cmd + (["--effort", effort] if effort else [])


def draft_estimate(prompt: str, n_items: int, pricing: dict, factor: float) -> tuple[int, float]:
    tin = int(len(SYSTEM + prompt) / CHARS_PER_TOKEN) + OVERHEAD_TOKENS
    tout = 700 * n_items
    return tin, (tin * pricing["input_per_mtok"] + tout * pricing["output_per_mtok"]) / 1e6 * factor


def run_draft(job: dict, s: dict, cap: float, cwd: Path) -> dict:
    kinds = {it["id"]: it["kind"] for it in job["items"]}
    good: dict[str, dict] = {}
    total, err = 0.0, ""
    for _attempt in (1, 2):  # retry once for whatever came back missing or invalid
        out, cost, err = call_claude(claude_cmd(s["model"], cap, s["effort"]), job["prompt"], cwd)
        total += cost
        if out is None:
            continue
        for d in out.get("items", []) if isinstance(out, dict) else []:
            iid = d.get("id")
            if iid in kinds and iid not in good and not validate_draft(d, kinds[iid]):
                good[iid] = d
        if len(good) == len(kinds):
            break
        err = f"{len(kinds) - len(good)} items missing or invalid"
    return {"drafts": good, "cost": total, "error": "" if len(good) == len(kinds) else err}


def _ledger(home: Path, run_id: str) -> Path:
    return home / "runs" / f"{run_id}-report.json"


def spent_on_run(home: Path, run_id: str) -> float:
    p = _ledger(home, run_id)
    return float(json.loads(p.read_text()).get("spent_usd", 0)) if p.exists() else 0.0


def record_spend(home: Path, run_id: str, spent: float) -> None:
    p = _ledger(home, run_id)
    d = json.loads(p.read_text()) if p.exists() else {"run_id": run_id, "spent_usd": 0.0, "invocations": []}
    d["spent_usd"] = round(d["spent_usd"] + spent, 4)
    d["invocations"].append({"at": datetime.now(UTC).isoformat(), "spent_usd": round(spent, 4)})
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=1))


def skill_fixed_text(old: str, new_description: str, body_addition: str = "") -> str:
    """The skill file with its description replaced (and an optional section appended)."""
    new = old
    desc = (new_description or "").strip().replace("\n", " ")
    m = re.match(r"(?s)^(---\n)(.*?)(\n---\n?)", old)
    if m and desc:
        lines = m.group(2).split("\n")
        out, skip = [], False
        for ln in lines:
            if re.match(r"^description\s*:", ln):
                out.append(f"description: {json.dumps(desc, ensure_ascii=False)}")
                skip = True
                continue
            if skip and (ln.startswith((" ", "\t")) or ln.strip() == ""):
                continue  # a folded or multi-line description
            skip = False
            out.append(ln)
        if not any(re.match(r"^description\s*:", ln) for ln in lines):
            out.append(f"description: {json.dumps(desc, ensure_ascii=False)}")
        new = m.group(1) + "\n".join(out) + m.group(3) + old[m.end() :]
    elif desc and not front_matter(old):
        new = f"---\ndescription: {json.dumps(desc, ensure_ascii=False)}\n---\n" + old
    if body_addition and body_addition.strip():
        new = new.rstrip("\n") + "\n\n" + body_addition.strip() + "\n"
    return new


def unified(path: str, old: str | None, new: str | None) -> str:
    a = (old or "").splitlines(True)
    b = (new or "").splitlines(True)
    return "".join(
        difflib.unified_diff(a, b, fromfile="/dev/null" if old is None else path, tofile="/dev/null" if new is None else path)
    )


def skill_diff(path: str | None, new_description: str, body_addition: str = "") -> str:
    """The proposed fix as a unified diff against the real file, built locally (the file itself is never sent)."""
    if not path or not Path(path).is_file():
        return ""
    old = Path(path).read_text(errors="replace")
    return unified(path, old, skill_fixed_text(old, new_description, body_addition))


# ---------------------------------------------------------------- rendering


class Expander:
    """Spell out acronyms on first use in a document (prose only: code is left alone)."""

    def __init__(self, extra: dict | None = None):
        self.map = {**ACRONYMS, **(extra or {})}
        self.seen: set[str] = set()
        self.rx = re.compile(r"\b(" + "|".join(sorted(map(re.escape, self.map), key=len, reverse=True)) + r")(s?)\b")

    def __call__(self, text: str | None) -> str:
        if not text:
            return ""
        parts = re.split(r"(`[^`]*`)", text)
        for i in range(0, len(parts), 2):
            parts[i] = self.rx.sub(self._sub, parts[i])
        return "".join(parts)

    def _sub(self, m: re.Match) -> str:
        acr, plural = m.group(1), m.group(2)
        if acr in self.seen:
            return m.group(0)
        self.seen.add(acr)
        return f"{self.map[acr]}{plural} ({acr}{plural})"


def flat(text: str | None) -> str:
    """A quote on one line, verbatim: no markdown structure leaks out of it and no acronyms are expanded in it."""
    return re.sub(r"\s+", " ", text or "").strip().replace("`", "'")


def _inline_html(text: str) -> str:
    out = []
    for i, part in enumerate(re.split(r"(`[^`]*`)", text or "")):
        if i % 2:
            out.append(f"<code>{html.escape(part[1:-1])}</code>")
        else:
            e = html.escape(part)
            out.append(re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", e))
    return "".join(out)


def view(it: dict) -> dict:
    """What a reader sees for an item, with or without a draft."""
    d = it.get("draft") or {}
    v = {"title": d.get("title") or it["title"], "why": d.get("why") or "", "fields": [], "code": []}
    k = it["kind"]
    if k == "rule":
        v["fields"].append(("Rule", d.get("rule_text") or "(draft pending)"))
    elif k == "skill_new":
        v["fields"] += [
            ("Name", f"`{d['skill_name']}`" if d.get("skill_name") else "(draft pending)"),
            ("Trigger", d.get("trigger") or ""),
            ("Replaces", d.get("replaces") or ""),
        ]
        if d.get("skill_md"):
            v["code"].append(("Draft SKILL.md", d["skill_md"], "markdown"))
    elif k == "skill_fix":
        v["fields"] += [("Skill", f"`{it['facts'].get('skill')}`"), ("Failure mode", it["facts"].get("mode", ""))]
        if it.get("diff"):
            v["code"].append(("Proposed diff", it["diff"], "diff"))
        elif d.get("new_description"):
            v["fields"].append(("New description", d["new_description"]))
    elif k == "rule_fix":
        v["fields"] += [("Current rule", it["facts"].get("rule_text") or ""), ("Rewrite", d.get("rewrite") or "(draft pending)")]
    elif k == "automation":
        v["fields"] += [
            ("Workflow", d.get("workflow") or ""),
            ("Faster", d.get("faster") or ""),
            ("Build path", (d.get("build_path") or "").replace("_", " ")),
            ("Effort", f"about {d['effort_hours']:g} hours" if d.get("effort_hours") is not None else ""),
        ]
    if it.get("target") and it["target"].get("path"):
        v["fields"].append(("Target", f"`{it['target']['path']}` ({it['target']['scope']})"))
    v["fields"] = [(a, b) for a, b in v["fields"] if b]
    return v


def render_md(acc: str, rep: dict, x: Expander) -> str:
    L = [f"# evolve report: {acc}, {rep['date']}", ""]
    L.append(
        x(
            f"Run `{rep['run_id']}`, {rep['n_sessions']} sessions over {rep['window_days']:g} days. Items are ranked by "
            "estimated hours saved per week = occurrences per week × median active minutes lost per occurrence × "
            "confidence. Drafts are written by a LLM from redacted evidence; nothing changes until you accept an item "
            "and apply it."
        )
    )
    L.append("")
    L.append("## Last run's promises\n")
    if rep["promises"]:
        for p in rep["promises"]:
            L.append(
                x(
                    f"- **{p['status']}**: {p['title']} (`{p['id']}`), {p['before_per_week']:g}/week before, "
                    f"{p['after_per_week']:g}/week now"
                )
            )
    else:
        L.append("No accepted items from earlier runs yet.")
    L.append("")
    for n, kind in enumerate(KINDS, 1):
        sec = [i for i in rep["items"] if i["kind"] == kind]
        L.append(f"## {n}. {SECTIONS[kind]}\n")
        if not sec:
            L.append("Nothing above the confidence bar this run.\n")
        for it in sec:
            v = view(it)
            tag = {"later": " _(marked later)_", "reverted": " _(applied, then reverted)_"}.get(
                (it.get("decision") or {}).get("decision"), ""
            )
            L.append(f"### {x(v['title'])}{tag}\n")
            L.append(f"`{it['id']}` · **about {it['hours_per_week']:.2f} hours/week** = {it['formula']}\n")
            if v["why"]:
                L.append(x(v["why"]) + "\n")
            for a, b in v["fields"]:
                L.append(f"- **{a}:** {x(b)}")
            L.append("")
            for title, code, lang in v["code"]:
                L.append(f"{title}:\n\n```{lang}\n{code.rstrip()}\n```\n")
            if it["quotes"]:
                L.append("Evidence:\n")
                for q in it["quotes"]:
                    L.append("- " + " → ".join(f"{p['who']}: “{flat(p['text'])}”" for p in q["pair"]))
                    if q.get("resume_cmd"):
                        L.append(f"  - `{q['resume_cmd']}`")
                L.append("")
            c = it["confidence"]
            L.append(
                f"<sub>Confidence {c['value']}: sessions {c['parts']['sessions']}, days {c['parts']['days']}, evidence "
                f"{c['parts']['evidence']}, agreement {c['parts']['agreement']} ({c['agreement_basis']})"
                f"{', scheduled job ×0.5' if it['scheduled'] else ''}. Decide: `/evolve:decide {it['id']} "
                "accept|reject|later`</sub>\n"
            )
    if rep["more"]:
        L.append("## More findings, not drafted this run\n")
        L.append("| ID | Section | Finding | Hours/week | Confidence |\n|---|---|---|---|---|")
        for it in rep["more"]:
            L.append(
                f"| `{it['id']}` | {it['section']} | {x(it['title'])} | {it['hours_per_week']:.2f} | {it['confidence']['value']} |"
            )
        L.append("")
    L.append("## Weak signals (confidence below the bar)\n")
    if rep["weak"]:
        L.append("| ID | Section | Finding | Hours/week | Confidence |\n|---|---|---|---|---|")
        for it in rep["weak"][:40]:
            L.append(
                f"| `{it['id']}` | {it['section']} | {x(it['title'])} | {it['hours_per_week']:.2f} | {it['confidence']['value']} |"
            )
        if len(rep["weak"]) > 40:
            L.append(f"\n…and {len(rep['weak']) - 40} more in `{acc}.items.json`.")
    else:
        L.append("None.")
    L.append("")
    if rep["accepted"]:
        L.append("## Accepted, waiting for `/evolve:apply`\n")
        for it in rep["accepted"]:
            L.append(f"- `{it['id']}` {x(it['title'])}")
        L.append("")
    if rep["suppressed"]:
        L.append(f"_{len(rep['suppressed'])} rejected items stay hidden until their evidence doubles._\n")
    return "\n".join(L)


CSS = """
:root{color-scheme:light;--bg:#f6f8f7;--card:#ffffff;--ink:#16201d;--muted:#56625d;--line:#dce2df;--accent:#0f766e;
--accent-ink:#ffffff;--track:#e3e9e6;--warn:#a34a06;--good:#15803d;--bad:#b91c1c;--code:#ecf0ee;--sel:#bfe6df}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;--bg:#0e1412;--card:#161e1b;--ink:#e6ece9;
--muted:#9aa7a2;--line:#27322e;--accent:#2dd4bf;--accent-ink:#06201c;--track:#232e2a;--warn:#f59e0b;--good:#4ade80;
--bad:#f87171;--code:#1d2824;--sel:#17524b}}
:root[data-theme="dark"]{color-scheme:dark;--bg:#0e1412;--card:#161e1b;--ink:#e6ece9;--muted:#9aa7a2;--line:#27322e;
--accent:#2dd4bf;--accent-ink:#06201c;--track:#232e2a;--warn:#f59e0b;--good:#4ade80;--bad:#f87171;--code:#1d2824;--sel:#17524b}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
::selection{background:var(--sel);color:var(--ink)}
main{max-width:960px;margin:0 auto;padding:0 20px 72px}
a{color:var(--accent);text-decoration-thickness:1px;text-underline-offset:3px}a:hover{text-decoration-thickness:2px}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:4px}
.top{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;padding:16px 0 14px;margin-bottom:28px;
border-bottom:1px solid var(--line)}
.brand{font-size:16px;font-weight:700;letter-spacing:-.01em;color:var(--ink);text-decoration:none}
.accts{display:flex;flex-wrap:wrap;gap:2px;font-size:14px}
.accts a{padding:3px 10px;border-radius:999px;color:var(--muted);text-decoration:none}
.accts a:hover{color:var(--ink);background:var(--code)}
.accts a[aria-current]{color:var(--ink);background:var(--code);font-weight:600}
.run{margin-left:auto;font-size:13px;color:var(--muted)}
h1{font-size:26px;line-height:1.2;letter-spacing:-.015em;margin:0 0 8px;text-wrap:balance}
h2{font-size:17px;line-height:1.3;margin:44px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}
h2 .n{margin-left:8px;font-size:14px;font-weight:400;color:var(--muted)}
h3{font-size:16px;line-height:1.35;margin:0}
p{margin:10px 0;max-width:76ch}.lede,.muted{color:var(--muted)}
.banner{max-width:none;background:var(--code);border-radius:10px;padding:11px 14px;font-size:14px;margin:18px 0 0}
code{background:var(--code);padding:1px 4px;border-radius:4px;font:12.5px ui-monospace,SFMono-Regular,Menlo,monospace;
overflow-wrap:anywhere}.banner code,.ev code{background:none;padding:0}
pre{background:var(--code);padding:12px;border-radius:8px;overflow:auto;font:12.5px/1.45 ui-monospace,SFMono-Regular,Menlo,
monospace}
.tbl{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{padding-top:6px;padding-bottom:6px;font-size:12.5px;font-weight:600;color:var(--muted);white-space:nowrap}
tbody tr:hover{background:var(--card)}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.zero{color:var(--muted)}
.sub{display:block;font-size:12.5px;color:var(--muted)}
.id,.when{white-space:nowrap}.id code{overflow-wrap:normal}.ttl{overflow-wrap:anywhere}
.sm{display:none}
.tag{margin-left:6px;padding:1px 8px;border:1px solid var(--line);border-radius:999px;font-size:12px;color:var(--muted);
white-space:nowrap}.tag.later{color:var(--warn)}
td.hrs{width:32%;min-width:170px}.hrs div{display:grid;grid-template-columns:6ch 1fr;gap:12px;align-items:center}
.hrs b{text-align:right;font-weight:600;font-variant-numeric:tabular-nums}
.meter{display:block;height:8px;border-radius:4px;background:var(--track);overflow:hidden}
.meter i{display:block;height:100%;border-radius:4px;background:var(--accent)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin:14px 0;
scroll-margin-top:14px}.card:target{outline:2px solid var(--accent);outline-offset:-1px}
.chead{display:flex;align-items:baseline;justify-content:space-between;gap:6px 20px}
.hours{color:var(--accent);font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.meta{font-size:13px;color:var(--muted);margin:4px 0 10px}
dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 14px;margin:12px 0}dt{font-weight:600}
dd{margin:0;max-width:72ch;overflow-wrap:anywhere}
.evh{margin:14px 0 6px;font-size:12.5px;font-weight:600;color:var(--muted)}
.ev{font-size:13.5px;background:var(--code);border-radius:8px;padding:9px 12px;margin:6px 0;overflow-wrap:anywhere}
.who{font-weight:600}details{margin-top:10px}details summary{cursor:pointer;color:var(--muted);font-size:13px}
.btns{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:14px}
button{font:inherit;font-size:14px;padding:6px 14px;border-radius:8px;border:1px solid var(--line);background:var(--card);
color:var(--ink);cursor:pointer;transition:border-color .15s,filter .15s,transform .15s}
button:hover{border-color:var(--muted)}button:active{transform:translateY(1px)}
button.accept{background:var(--accent);color:var(--accent-ink);border-color:var(--accent);font-weight:600}
button.accept:hover{border-color:var(--accent);filter:brightness(1.08)}
button:disabled{opacity:.5;cursor:default;transform:none}
input.note{flex:1;min-width:160px;font:inherit;font-size:14px;padding:6px 10px;border:1px solid var(--line);border-radius:8px;
background:var(--bg);color:var(--ink);caret-color:var(--accent)}input.note::placeholder{color:var(--muted)}
input.note:focus{outline:none;border-color:var(--accent)}
.state{flex-basis:100%;font-size:13px;color:var(--muted);overflow-wrap:anywhere}.state:empty{display:none}
.state.accept{color:var(--good)}.state.reject{color:var(--bad)}.state.later{color:var(--warn)}
@media (max-width:600px){main{padding:0 14px 56px}h1{font-size:22px}.run{margin-left:0;flex-basis:100%}
.chead{flex-direction:column}td.hrs{width:auto;min-width:0}.hrs div{display:block}.meter{display:none}
dl{grid-template-columns:1fr;gap:2px}dd{margin-bottom:8px}.opt,.when .tag{display:none}.sm{display:inline}}
@media (prefers-reduced-motion:reduce){button{transition:none}}
"""

JS = """
const served = location.protocol.startsWith('http');
const banner = document.getElementById('banner');
if (banner && !served) banner.hidden = false;
// Other reports' folders are not served, so their links only work when this page is opened as a file.
if (served) document.querySelectorAll('a[data-file]').forEach(a => a.replaceWith(a.textContent));
async function copy(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (e) {}
  const t = document.createElement('textarea');
  t.value = text; t.style.position = 'fixed'; t.style.opacity = '0';
  document.body.appendChild(t); t.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) {}
  t.remove();
  return ok;
}
document.querySelectorAll('.card[data-id]').forEach(card => {
  const id = card.dataset.id, acc = card.dataset.account, st = card.querySelector('.state'), note = card.querySelector('.note');
  card.querySelectorAll('button[data-d]').forEach(b => {
    const d = b.dataset.d;
    if (!served) b.textContent = 'Copy ' + d;
    b.addEventListener('click', async () => {
      if (!served) {
        const cmd = ('/evolve:decide ' + id + ' ' + d + ' ' + note.value.trim()).trim();
        st.className = 'state';
        st.textContent = 'Copy this into a Claude Code session: ' + cmd;  // shown first, in case the clipboard never answers
        if (await copy(cmd)) st.textContent = 'Copied. Paste it in a Claude Code session: ' + cmd;
        return;
      }
      st.className = 'state'; st.textContent = 'Saving…';
      try {
        const r = await fetch('decide', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({item_id: id, account: acc, decision: d, note: note.value})});
        const j = await r.json();
        if (!r.ok) throw new Error(j.error || r.status);
        st.className = 'state ' + d; st.textContent = 'Recorded: ' + d;
      } catch (e) { st.className = 'state reject'; st.textContent = 'Not saved: ' + e.message; }
    });
  });
});
"""

PROMISE_STATUSES = ["working", "no effect", "regressed", "landed, too early to measure", "not landed yet"]


def _page(title: str, body: str) -> str:
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
        f'initial-scale=1"><link rel="icon" href="data:,"><title>{html.escape(title)}</title>'
        f"<style>{CSS}</style></head><body><main>{body}</main><script>{JS}</script>"
        "</body></html>"
    )


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _num(n: int, cls: str = "") -> str:
    return f'<td class="num{"" if n else " zero"}{cls}">{n}</td>'


def _meter(value: float, top: float, digits: int = 1) -> str:
    """A table cell: the number, and a bar scaled to the largest value in its column."""
    pct = max(2.0, min(100.0, value / top * 100)) if top > 0 and value > 0 else 0.0
    return (
        f'<td class="hrs"><div><b>{value:.{digits}f}</b><span class="meter" aria-hidden="true">'
        f'<i style="width:{pct:.1f}%"></i></span></div></td>'
    )


def _top(date: str, run_id: str, accounts: list[str], current: str | None = None) -> str:
    """The bar every page starts with: back to the index, the accounts, and which run this is."""
    links = []
    for a in accounts:
        cur = ' aria-current="page"' if a == current else ""
        links.append(f'<a href="{html.escape(a)}.html"{cur}>{html.escape(a)}</a>')
    return (
        '<header class="top"><a class="brand" href="index.html">evolve</a>'
        f'<nav class="accts" aria-label="Accounts">{"".join(links)}</nav>'
        f'<span class="run">{html.escape(date)} · run <code>{html.escape(run_id)}</code></span></header>'
    )


def render_html(acc: str, rep: dict, x: Expander, accounts: list[str] | None = None) -> str:
    h = _inline_html
    shown = sorted(rep["items"] + rep["more"], key=lambda i: -i["hours_per_week"])
    drafted = {i["id"] for i in rep["items"]}
    B = [_top(rep["date"], rep["run_id"], accounts or [acc], acc)]
    if shown:
        total = sum(i["hours_per_week"] for i in shown)
        B.append(f"<h1>{html.escape(acc)}: {_count(len(shown), 'item')}, worth about {total:.1f} hours a week</h1>")
    else:
        B.append(f"<h1>{html.escape(acc)}: nothing above the confidence bar this run</h1>")
    lede = f"{_count(rep['n_sessions'], 'session')} over {rep['window_days']:g} days."
    if rep["more"]:
        lede += f" {len(drafted)} of the {len(shown)} items have a draft below; the rest are listed by ID."
    B.append(f'<p class="lede">{h(x(lede))}</p>')
    how = x(
        "Ranked by estimated hours saved per week = occurrences per week × median active minutes lost per occurrence × "
        "confidence. Drafts are written by a LLM from redacted evidence; nothing changes until you accept an item and "
        "apply it."
    )
    B.append(f"<p>{h(how)}</p>")
    B.append(
        '<p class="banner" id="banner" hidden>Opened as a file, so nothing can be saved from this page. Each item\'s '
        "buttons copy its <code>/evolve:decide</code> command to paste in a session. To decide here instead, run "
        "<code>uv run python scripts/serve.py --open</code>.</p>"
    )
    if shown:
        top_hours = shown[0]["hours_per_week"]
        B.append(
            '<h2>Ranked by hours a week</h2><div class="tbl"><table><thead><tr><th class="num">#</th><th>Item</th>'
            '<th class="opt">ID</th><th class="num opt">Confidence</th><th>Hours/week</th></tr></thead><tbody>'
        )
        for n, it in enumerate(shown, 1):
            title = h(x(view(it)["title"]))
            sub = html.escape(SECTIONS[it["kind"]])
            if it["id"] in drafted:
                title = f'<a href="#i-{it["id"]}">{title}</a>'
            else:
                sub += " · not drafted this run"
            dcur = html.escape((it.get("decision") or {}).get("decision") or "")
            tag = f'<span class="tag {dcur}">{dcur}</span>' if dcur else ""
            sub += f'<span class="sm"> · <code>{it["id"]}</code></span>'
            B.append(
                f'<tr><td class="num zero">{n}</td><td class="ttl">{title}{tag}<span class="sub">{sub}</span></td>'
                f'<td class="id opt"><code>{it["id"]}</code></td><td class="num opt">{it["confidence"]["value"]}</td>'
                f"{_meter(it['hours_per_week'], top_hours, 2)}</tr>"
            )
        B.append("</tbody></table></div>")
    B.append("<h2>Last run's promises</h2>")
    if rep["promises"]:
        B.append(
            '<div class="tbl"><table><thead><tr><th>Status</th><th>Item</th><th class="num">Before</th>'
            '<th class="num">Now</th></tr></thead><tbody>'
        )
        for p in rep["promises"]:
            B.append(
                f"<tr><td>{html.escape(p['status'])}</td><td>{h(x(p['title']))} <code>{p['id']}</code></td>"
                f'<td class="num">{p["before_per_week"]:g}/week</td><td class="num">{p["after_per_week"]:g}/week</td></tr>'
            )
        B.append("</tbody></table></div>")
    else:
        B.append('<p class="muted">No accepted items from earlier runs yet.</p>')
    for n, kind in enumerate(KINDS, 1):
        sec = [i for i in rep["items"] if i["kind"] == kind]
        count = f'<span class="n">{len(sec)}</span>' if sec else ""
        B.append(f"<h2>{n}. {html.escape(SECTIONS[kind])}{count}</h2>")
        if not sec:
            B.append('<p class="muted">Nothing above the confidence bar this run.</p>')
        for it in sec:
            v = view(it)
            dcur = (it.get("decision") or {}).get("decision")
            B.append(f'<div class="card" id="i-{it["id"]}" data-id="{it["id"]}" data-account="{html.escape(acc)}">')
            B.append(
                f'<div class="chead"><h3>{h(x(v["title"]))}</h3><span class="hours">about {it["hours_per_week"]:.2f} '
                "hours/week</span></div>"
            )
            B.append(f'<div class="meta"><code>{it["id"]}</code> · {html.escape(it["formula"])}</div>')
            if v["why"]:
                B.append(f"<p>{h(x(v['why']))}</p>")
            if v["fields"]:
                B.append("<dl>" + "".join(f"<dt>{html.escape(a)}</dt><dd>{h(x(b))}</dd>" for a, b in v["fields"]) + "</dl>")
            for title, code, _lang in v["code"]:
                B.append(f"<details open><summary>{html.escape(title)}</summary><pre>{html.escape(code)}</pre></details>")
            if it["quotes"]:
                B.append('<div class="evh">Evidence</div>')
            for q in it["quotes"]:
                B.append(
                    '<div class="ev">'
                    + "<br>".join(
                        f'<span class="who">{html.escape(p["who"])}:</span> {html.escape(flat(p["text"]))}' for p in q["pair"]
                    )
                )
                if q.get("resume_cmd"):
                    B.append(f"<br><code>{html.escape(q['resume_cmd'])}</code>")
                B.append("</div>")
            c = it["confidence"]
            B.append(
                f'<details><summary>Confidence {c["value"]}</summary><p class="muted">sessions {c["parts"]["sessions"]}, '
                f"days {c['parts']['days']}, evidence {c['parts']['evidence']}, agreement {c['parts']['agreement']} "
                f"({html.escape(c['agreement_basis'])}){', scheduled job ×0.5' if it['scheduled'] else ''}</p></details>"
            )
            state = f"Current: {dcur}" if dcur else ""
            B.append(
                '<div class="btns"><button class="accept" data-d="accept">Accept</button><button data-d="reject">'
                'Reject</button><button data-d="later">Later</button><input class="note" aria-label="Note" placeholder="Note '
                f'(optional)" maxlength="500"><span class="state {dcur or ""}" role="status">{state}</span></div></div>'
            )
    B.append("<h2>Weak signals (confidence below the bar)</h2>")
    if rep["weak"]:
        B.append(
            '<div class="tbl"><table><thead><tr><th>ID</th><th class="opt">Section</th><th>Finding</th>'
            '<th class="num">Hours/week</th><th class="num opt">Confidence</th></tr></thead><tbody>'
        )
        for it in rep["weak"][:40]:
            B.append(
                f'<tr><td class="id"><code>{it["id"]}</code></td><td class="opt">{html.escape(it["section"])}</td>'
                f'<td class="ttl">{h(x(it["title"]))}</td><td class="num">{it["hours_per_week"]:.2f}</td>'
                f'<td class="num opt">{it["confidence"]["value"]}</td></tr>'
            )
        B.append("</tbody></table></div>")
        if len(rep["weak"]) > 40:
            more = f"…and {len(rep['weak']) - 40} more in `{acc}.items.json`."
            B.append(f'<p class="muted">{h(more)}</p>')
    else:
        B.append('<p class="muted">None.</p>')
    if rep["accepted"]:
        B.append("<h2>Accepted, waiting for <code>/evolve:apply</code></h2><ul>")
        B += [f"<li><code>{it['id']}</code> {h(x(it['title']))}</li>" for it in rep["accepted"]]
        B.append("</ul>")
    if rep["suppressed"]:
        B.append(f'<p class="muted">{len(rep["suppressed"])} rejected items stay hidden until their evidence doubles.</p>')
    return _page(f"evolve: {acc}", "".join(B))


def report_totals(folder: Path, weak_confidence: float) -> dict | None:
    """One earlier report as a row of totals: from its index.json, or rebuilt from the items it saved."""
    try:
        if (folder / "index.json").is_file():
            saved = json.loads((folder / "index.json").read_text())
            rows, window = saved["accounts"], saved.get("window_days")
        else:
            rows, window = [], None
            for f in sorted(folder.glob("*.items.json")):
                rep = json.loads(f.read_text())
                strong = [i for i in rep["items"] if i["confidence"]["value"] >= weak_confidence]
                window = rep.get("window_days", window)
                rows.append(
                    {
                        "sessions": rep["n_sessions"],
                        "items": len(strong),
                        "weak": len(rep["items"]) - len(strong),
                        "hours": sum(i["hours_per_week"] for i in strong),
                    }
                )
        if not rows:
            return None
        tot = {k: sum(r[k] for r in rows) for k in ("sessions", "items", "weak", "hours")}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {"date": folder.name, "window_days": window, **tot}


def index_history(home: Path, date: str, weak_confidence: float, limit: int = 8) -> list[dict]:
    """Totals of the reports before this one, newest first. Counts only, like the index itself."""
    out = []
    for folder in dec.report_dirs(home):
        if folder.name >= date:
            continue
        tot = report_totals(folder, weak_confidence)
        if tot:
            out.append(tot)
        if len(out) >= limit:
            break
    return out


def render_index(
    date: str, rows: list[dict], run_id: str, window_days: float | None = None, history: list[dict] | None = None
) -> tuple[str, str]:
    md = [
        f"# evolve reports, {date}",
        "",
        f"Run `{run_id}`. Counts only; each account's findings stay in its own report.",
        "",
        "| Account | Sessions | Items | Weak | Accepted, not applied | Hours/week (shown items) |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        md.append(
            f"| [{r['account']}]({r['account']}.md) | {r['sessions']} | {r['items']} | {r['weak']} | {r['accepted']} | "
            f"{r['hours']:.1f} |"
        )
    tot = {k: sum(r[k] for r in rows) for k in ("sessions", "items", "weak", "accepted", "hours")}
    later = sum(r.get("later", 0) for r in rows)
    B = [_top(date, run_id, [r["account"] for r in rows])]
    if tot["items"]:
        B.append(f"<h1>{_count(tot['items'], 'item')}, worth about {tot['hours']:.1f} hours a week</h1>")
    else:
        B.append("<h1>Nothing above the confidence bar this run</h1>")
    lede = f"{_count(tot['sessions'], 'session')}"
    if window_days is not None:
        lede += f" over {window_days:g} days"
    lede += f" in {_count(len(rows), 'account')}."
    waiting = tot["items"] - later
    if waiting:
        lede += f" {waiting} {'is' if waiting == 1 else 'are'} waiting for a decision"
        lede += f", {later} marked later." if later else "."
    if tot["accepted"]:
        lede += f" {tot['accepted']} accepted and waiting for `/evolve:apply`."
    lede += " Counts only; each account's findings stay in its own report."
    B.append(f'<p class="lede">{_inline_html(lede)}</p>')
    B.append(
        '<p class="banner">Open an account to read its items and decide them, or decide in a session with '
        "<code>/evolve:decide &lt;id&gt; accept|reject|later</code>. Nothing changes until an accepted item is applied "
        "with <code>/evolve:apply</code>.</p>"
    )
    top_hours = max((r["hours"] for r in rows), default=0)
    B.append(
        '<h2>Accounts</h2><div class="tbl"><table><thead><tr><th>Account</th><th class="num">Sessions</th>'
        '<th class="num">Items</th><th class="num opt">Weak</th><th class="num opt">Accepted, not applied</th>'
        '<th class="opt">Last run\'s promises</th><th>Hours/week (shown items)</th></tr></thead><tbody>'
    )
    for r in rows:
        acc = html.escape(r["account"])
        kept = r.get("promises") or {}
        order = [s for s in PROMISE_STATUSES if s in kept] + sorted(s for s in kept if s not in PROMISE_STATUSES)
        promised = html.escape(", ".join(f"{kept[s]} {s}" for s in order)) or '<span class="zero">none</span>'
        items = _num(r["items"])
        if r.get("later"):
            items = f'<td class="num">{r["items"]}<span class="sub">{r["later"]} later</span></td>'
        B.append(
            f'<tr><td><a href="{acc}.html">{acc}</a></td>{_num(r["sessions"])}{items}{_num(r["weak"], " opt")}'
            f'{_num(r["accepted"], " opt")}<td class="opt">{promised}</td>{_meter(r["hours"], top_hours)}</tr>'
        )
    B.append("</tbody></table></div>")
    kinds = {k: [sum(r.get("kinds", {}).get(k, {}).get(f, 0) for r in rows) for f in ("items", "hours")] for k in KINDS}
    if any(n for n, _ in kinds.values()):
        top_kind = max(hours for _, hours in kinds.values())
        B.append(
            '<h2>By section</h2><div class="tbl"><table><thead><tr><th>Section</th><th class="num">Items</th>'
            "<th>Hours/week</th></tr></thead><tbody>"
        )
        for k in KINDS:
            n, hours = kinds[k]
            B.append(f"<tr><td>{html.escape(SECTIONS[k])}</td>{_num(n)}{_meter(hours, top_kind)}</tr>")
        B.append("</tbody></table></div>")
    if history:
        runs = [{"date": date, "window_days": window_days, **{k: tot[k] for k in ("sessions", "items", "weak", "hours")}}]
        runs += history
        top_run = max(r["hours"] for r in runs)
        B.append(
            '<h2>Report by report</h2><div class="tbl"><table><thead><tr><th>Report</th><th class="num opt">Days covered</th>'
            '<th class="num">Sessions</th><th class="num">Items</th><th class="num opt">Weak</th><th>Hours/week</th></tr>'
            "</thead><tbody>"
        )
        for n, r in enumerate(runs):
            when = html.escape(r["date"])
            name = (
                f'<strong>{when}</strong><span class="tag">this report</span>'
                if n == 0
                else (f'<a data-file href="../{when}/index.html">{when}</a>')
            )
            days = '<td class="num zero opt">–</td>'
            if r.get("window_days") is not None:
                days = f'<td class="num opt">{r["window_days"]:g}</td>'
            B.append(
                f'<tr><td class="when">{name}</td>{days}{_num(r["sessions"])}{_num(r["items"])}{_num(r["weak"], " opt")}'
                f"{_meter(r['hours'], top_run)}</tr>"
            )
        B.append("</tbody></table></div>")
    return "\n".join(md) + "\n", _page("evolve reports", "".join(B))


# ---------------------------------------------------------------- run


def build(args: argparse.Namespace) -> dict:
    cfg = load_config(args.config)
    home = evolve_home()
    s = settings(cfg)
    base = load_context(home, cfg, args.run)
    run_id = base["run_id"]
    date = args.date or datetime.now().astimezone().strftime("%Y-%m-%d")
    log_rows = dec.load(home)
    latest = dec.latest_from(log_rows)
    red = Redactor.from_config(cfg)
    accounts = sorted(a for a in base["records"] if a != UNKNOWN)
    reports, jobs = {}, []
    for acc in accounts:
        ctx = account_context(acc, base, home, cfg)
        allc = candidates(acc, ctx)
        shown, accepted, suppressed = apply_decisions(allc, latest)
        strong = [i for i in shown if i["confidence"]["value"] >= s["weak_confidence"]]
        weak = [i for i in shown if i["confidence"]["value"] < s["weak_confidence"]]
        top, more = select(strong, int(s["max_per_section"]), int(s["max_items"]))
        skill_text = {}
        for it in top:
            if it["kind"] == "skill_fix" and it.get("target") and Path(it["target"]["path"] or "").is_file():
                skill_text[it["id"]] = Path(it["target"]["path"]).read_text(errors="replace")
        rep = {
            "account": acc,
            "date": date,
            "run_id": run_id,
            "window_days": base["window_days"],
            "n_sessions": ctx["n_sessions"],
            "items": top,
            "more": more,
            "weak": weak,
            "accepted": accepted,
            "suppressed": suppressed,
            "promises": promises(acc, allc, log_rows, run_id),
            "all": allc,
        }
        reports[acc] = rep
        if top:
            prompt = prompt_for(top, red, skill_text)
            h = hashlib.sha256((SYSTEM + prompt + s["model"]).encode()).hexdigest()
            cache = home / "reports" / "drafts" / acc / f"{h[:32]}.json"
            cached = json.loads(cache.read_text()) if cache.exists() else None
            jobs.append({"account": acc, "items": top, "prompt": prompt, "hash": h, "cache": cache, "cached": cached})
    pricing = {**DEFAULT_PRICING, **(cfg.get("label_pricing") or {})}
    factor, _ = calibration(home, pricing)
    for j in jobs:
        j["tokens_in"], j["est"] = draft_estimate(j["prompt"], len(j["items"]), pricing, factor)
    todo = [j for j in jobs if not j["cached"]]
    est = sum(j["est"] for j in todo)
    prior = spent_on_run(home, run_id)
    budget_left = max(0.0, float(s["budget_usd"]) - prior)
    res = {
        "run_id": run_id,
        "date": date,
        "estimate_usd": round(est, 4),
        "budget_usd": s["budget_usd"],
        "spent_before": prior,
        "drafted": 0,
        "cached": len(jobs) - len(todo),
        "failed": 0,
        "cost_usd": 0.0,
        "dry_run": args.dry_run,
        "accounts": {},
    }
    log(
        f"report: run {run_id}, {len(accounts)} accounts, {len(jobs)} draft calls ({len(todo)} not cached), estimated "
        f"${est:.2f} (budget ${s['budget_usd']:.2f}, ${prior:.2f} already spent on this run)"
    )
    draft = not args.no_draft and not args.dry_run and todo
    if draft and est > budget_left:
        log(f"Not drafting: estimate ${est:.2f} is over the ${budget_left:.2f} left of report.budget_usd for this run.")
        res["aborted"] = "over budget"
        draft = False
    if draft and not shutil.which("claude"):
        log("Not drafting: claude CLI not found on PATH.")
        res["aborted"] = "no claude"
        draft = False
    if draft and not args.yes:
        if not sys.stdin.isatty():
            log("Not drafting: no terminal to confirm on. Pass --yes to spend, or --no-draft.")
            res["aborted"] = "needs --yes"
            draft = False
        elif input(f"Draft with claude -p for about ${est:.2f}? [y/N] ").strip().lower() != "y":
            res["aborted"] = "declined"
            draft = False
    if draft:
        cwd = home / "tmp" / "report"
        cwd.mkdir(parents=True, exist_ok=True)
        spent = 0.0
        for j in todo:  # one call per account: an account's evidence never shares a prompt with another's
            if spent + j["est"] > budget_left:
                log(f"STOP: the {j['account']} draft could go over budget; its report goes out without drafts.")
                res["aborted"] = "budget reached mid-run"
                break
            r = run_draft(j, s, min(budget_left - spent, max(0.25, j["est"] * 3)), cwd)
            spent += r["cost"]
            if r["drafts"]:
                j["cache"].parent.mkdir(parents=True, exist_ok=True)
                j["cache"].write_text(
                    json.dumps(
                        {
                            "hash": j["hash"],
                            "model": s["model"],
                            "cost_usd": round(r["cost"], 5),
                            "at": datetime.now(UTC).isoformat(),
                            "drafts": r["drafts"],
                        },
                        indent=1,
                    )
                )
                j["cached"] = json.loads(j["cache"].read_text())
                res["drafted"] += 1
            if r["error"]:
                res["failed"] += 1
                log(f"  {j['account']}: {r['error']}")
        res["cost_usd"] = round(spent, 4)
        record_spend(home, run_id, spent)
    for j in jobs:
        drafts = (j["cached"] or {}).get("drafts", {})
        for it in j["items"]:
            it["draft"] = drafts.get(it["id"])
            d = it["draft"] or {}
            if it["kind"] == "skill_fix" and d.get("new_description"):
                diff = skill_diff((it.get("target") or {}).get("path"), d["new_description"], d.get("body_addition", ""))
                it["diff"] = red.redact(diff)  # shown only; /evolve:apply rebuilds the real diff against the file
            if it["kind"] == "skill_new" and d.get("skill_name"):
                it["target"] = {"path": str(Path(expand(s["skills_dir"])) / d["skill_name"] / "SKILL.md"), "scope": "new skill"}
    out_dir = home / "reports" / date
    index_rows = []
    for acc, rep in reports.items():
        res["accounts"][acc] = {
            "items": len(rep["items"]),
            "more": len(rep["more"]),
            "weak": len(rep["weak"]),
            "accepted": len(rep["accepted"]),
            "suppressed": len(rep["suppressed"]),
            "drafted": sum(1 for i in rep["items"] if i.get("draft")),
            "hours_per_week": round(sum(i["hours_per_week"] for i in rep["items"]), 2),
        }
        index_rows.append(
            {
                "account": acc,
                "sessions": rep["n_sessions"],
                "items": len(rep["items"]) + len(rep["more"]),
                "weak": len(rep["weak"]),
                "accepted": len(rep["accepted"]),
                "hours": round(sum(i["hours_per_week"] for i in rep["items"] + rep["more"]), 3),
                "later": sum(1 for i in rep["items"] + rep["more"] if (i.get("decision") or {}).get("decision") == "later"),
                "kinds": {
                    k: {
                        "items": sum(1 for i in rep["items"] + rep["more"] if i["kind"] == k),
                        "hours": round(sum(i["hours_per_week"] for i in rep["items"] + rep["more"] if i["kind"] == k), 3),
                    }
                    for k in KINDS
                },
                "promises": dict(Counter(p["status"] for p in rep["promises"])),
            }
        )
        if args.dry_run:
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        extra = s.get("acronyms") or {}
        (out_dir / f"{acc}.md").write_text(render_md(acc, rep, Expander(extra)))
        (out_dir / f"{acc}.html").write_text(render_html(acc, rep, Expander(extra), list(reports)))
        keep = {k: rep[k] for k in ("account", "date", "run_id", "window_days", "n_sessions", "promises")}
        keep["items"] = rep["items"] + rep["more"] + rep["weak"]
        keep["accepted"] = rep["accepted"]
        keep["suppressed"] = rep["suppressed"]  # so a rejection can still be reversed by ID
        (out_dir / f"{acc}.items.json").write_text(json.dumps(keep, ensure_ascii=False, indent=1, default=str))
    if not args.dry_run:
        history = index_history(home, date, float(s["weak_confidence"]))
        md, page = render_index(date, index_rows, run_id, base["window_days"], history)
        (out_dir / "index.md").write_text(md)
        (out_dir / "index.html").write_text(page)
        saved = {"date": date, "run_id": run_id, "window_days": base["window_days"], "accounts": index_rows}
        (out_dir / "index.json").write_text(json.dumps(saved, ensure_ascii=False, indent=1))  # the next index's history
        res["dir"] = str(out_dir)
    res["_reports"] = reports
    return res


def print_summary(res: dict) -> None:
    print(f"evolve report  run={res['run_id']}  date={res['date']}  dry_run={res['dry_run']}")
    print(
        f"drafts: {res['drafted']} new, {res['cached']} cached, {res['failed']} failed, spent ${res['cost_usd']:.2f}"
        f"{'  (' + res['aborted'] + ')' if res.get('aborted') else ''}"
    )
    for acc, rep in res["_reports"].items():
        a = res["accounts"][acc]
        print(
            f"\n== {acc}: {a['items']} items ({a['drafted']} drafted), {a['more']} more, {a['weak']} weak, about "
            f"{a['hours_per_week']:.1f} hours/week"
        )
        for it in rep["items"]:
            print(f"  {it['hours_per_week']:6.2f} h/wk  {it['kind']:<10} {it['id']}  {clip(view(it)['title'], 70)}")
            print(f"{'':>15}{it['formula']}")
    if res.get("dir"):
        print(f"\nwrote {res['dir']}/index.html")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run")
    ap.add_argument("--date", help="report folder name (default: today)")
    ap.add_argument("--dry-run", action="store_true", help="rank and estimate only; no LLM calls, nothing written")
    ap.add_argument("--no-draft", action="store_true", help="write the reports without asking Claude to draft")
    ap.add_argument("--yes", action="store_true", help="spend within report.budget_usd without asking")
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = build(args)
    if args.json:
        json.dump({k: v for k, v in res.items() if k != "_reports"}, sys.stdout, indent=1, default=str)
    else:
        print_summary(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
