#!/usr/bin/env python3
"""evolve apply: carry out accepted report items, one at a time, with the diff shown before every write.

  uv run python scripts/apply.py --list                     # accepted items not applied yet
  uv run python scripts/apply.py --plan <item-id>           # show the diff and its sha; writes nothing
  uv run python scripts/apply.py --item <item-id>           # show the diff, ask, then write (terminal)
  uv run python scripts/apply.py --item <id> --confirm <sha>  # write exactly the diff that --plan showed
  uv run python scripts/apply.py --revert <item-id>         # undo an applied item from its saved patch

Rules get an `<!-- evolve:<item-id> -->` marker. New and fixed skills are tested with 3 isolated `claude -p` runs
(2 prompts that should fire the skill, 1 that shouldn't); a failed test gets one revised description, retested and
saved as a proposal, never written on its own. Automations become a build prompt filed to the HOT queue.
Every step is logged to ~/.evolve/decisions.jsonl and every change is kept as ~/.evolve/applied/<item-id>.patch.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import decisions as dec
from detect import clip
from evolve_config import evolve_home, expand, load_config
from inventory import _BULLET_RE
from label import call_claude
from redact import Redactor
from report import skill_fixed_text, unified

SECTION = "## Rules added by evolve"
DEFAULTS = {"model": "sonnet", "test_model": "sonnet", "budget_usd": 2.00, "claude_config_dir": None}


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("apply") or {})}


def sha(text: str | None) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()[:16]


def marker(item_id: str) -> str:
    return f"<!-- evolve:{item_id} -->"


# ---------------------------------------------------------------- state


def applied_dir(home: Path) -> Path:
    return home / "applied"


def is_applied(rows: list[dict], item_id: str) -> bool:
    state = False
    for r in rows:
        if r.get("item_id") == item_id and r.get("event") in ("apply", "revert"):
            state = r["event"] == "apply"
    return state


def pending(home: Path) -> list[tuple[dict, dict]]:
    rows = dec.load(home)
    out = []
    for iid, d in dec.latest_from(rows).items():
        if d["decision"] == "accept" and not is_applied(rows, iid):
            found = dec.find_item(home, iid)
            if found:
                out.append(found)
    return out


def log_event(home: Path, row: dict) -> None:
    p = dec.log_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps({"at": datetime.now(UTC).isoformat(), **row}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- building a change


def add_rule(text: str | None, rule: str, item_id: str, title: str) -> str:
    """Append the rule under the evolve section, creating the section (or the file) if needed."""
    bullet = f"- {rule.strip()} {marker(item_id)}"
    if not text:
        return f"# {title}\n\n{SECTION}\n\n{bullet}\n"
    lines = text.rstrip("\n").split("\n")
    if SECTION in lines:
        i = lines.index(SECTION) + 1
        while i < len(lines) and not lines[i].startswith("## "):
            i += 1
        while i > 0 and not lines[i - 1].strip():
            i -= 1
        lines.insert(i, bullet)
        return "\n".join(lines) + "\n"
    return "\n".join(lines) + f"\n\n{SECTION}\n\n{bullet}\n"


def find_rule_span(path: Path, rule_id: str) -> tuple[int, int, str] | None:
    """(first line index, last line index, bullet prefix) of the rule whose inventory ID matches, recomputed from the
    live file the same way inventory.py computes it. None if the rule has changed or gone."""
    key = str(path.resolve())
    lines = path.read_text(errors="replace").splitlines()
    in_code = False
    cur = None

    def check(c):
        if not c:
            return None
        text = re.sub(r"\s+", " ", c["text"]).strip()
        if hashlib.sha1(f"{key}\x1f{text}".encode()).hexdigest()[:12] == rule_id:
            return c["start"], c["end"], c["prefix"]
        return None

    for n, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_code = not in_code
            if (hit := check(cur)) is not None:
                return hit
            cur = None
            continue
        if in_code:
            continue
        b = _BULLET_RE.match(line)
        if b:
            if (hit := check(cur)) is not None:
                return hit
            cur = {"text": b.group(2), "start": n, "end": n, "prefix": line[: len(line) - len(b.group(2))]}
        elif cur and line.strip() and line.startswith((" ", "\t")) and not line.lstrip().startswith("#"):
            cur["text"] += " " + line.strip()
            cur["end"] = n
        else:
            if (hit := check(cur)) is not None:
                return hit
            cur = None
    return check(cur)


def rewrite_rule(text: str, span: tuple[int, int, str], rewrite: str, item_id: str) -> str:
    start, end, prefix = span
    lines = text.split("\n")
    lines[start : end + 1] = [f"{prefix}{rewrite.strip()} {marker(item_id)}"]
    return "\n".join(lines)


def latest_rules(home: Path) -> dict[str, dict]:
    invs = sorted((home / "inventory").glob("*.json"))
    return {r["id"]: r for r in json.loads(invs[-1].read_text()).get("rules", [])} if invs else {}


def slug(text: str, n: int = 50) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:n].rstrip("-") or "item"


def hot_file(cfg: dict, it: dict) -> Path:
    hot = Path(expand((cfg.get("paths") or {}).get("hot_folder") or "~/Code/HOT to run"))
    project = it["facts"].get("project") or it["facts"].get("task_type") or "evolve"
    folder = hot / ("Evolve" if project in ("evolve", "Evolve") else project)
    name = slug((it.get("draft") or {}).get("title") or it["title"])
    p = folder / f"{name}.md"
    n = 2
    while p.exists():
        p = folder / f"{name}-v{n}.md"
        n += 1
    return p


def hot_markdown(it: dict, prompt: str, filed: str) -> str:
    d = it.get("draft") or {}
    project = it["facts"].get("project") or "evolve"
    return (
        f"# {d.get('title') or it['title']} - Claude Code build prompt\n\n"
        f"**Project:** {project} · **Saved:** {filed} · **Filed by:** evolve (item `{it['id']}`) · "
        f"**Status:** HOT - not yet run\n\n"
        f"Paste into Claude Code from the root of the {project} repo. Build path: "
        f"{(d.get('build_path') or 'skill').replace('_', ' ')}, about {d.get('effort_hours', '?')} hours.\n\n"
        f"````markdown\n{prompt.strip()}\n````\n\n"
        f"**Notes:** Drafted by evolve from redacted session evidence. Review before running. "
        f"{marker(it['id'])}\n"
    )


BUILD_SYSTEM = """You write build prompts for Claude Code. Given a repeated manual workflow found in someone's agent
sessions (redacted), write a complete, self-contained build prompt that a fresh Claude Code session can execute to build
the faster workflow. Include: goal, context, exact deliverable (files, commands), constraints (never auto-deploy, never
commit secrets, test before declaring done), and a definition of done. Plain markdown, no preamble. Never include
secrets, emails or phone numbers, and never mention other people or accounts."""

TESTS_SYSTEM = """You write test prompts for a Claude Code skill. Return exactly two prompts a user would really type that
SHOULD make the skill fire, and one realistic prompt on a nearby topic that should NOT. Short, natural, no mention of the
skill by name."""

REVISE_SYSTEM = """You fix a Claude Code skill's description line so the skill fires when it should and not otherwise.
Return only the new description: one sentence or two, starting with "Use when", naming the words users actually type."""


class Spender:
    def __init__(self, budget: float, cfg_dir: str | None):
        self.budget, self.spent, self.cfg_dir = budget, 0.0, cfg_dir

    def env(self) -> dict:
        e = dict(os.environ)
        if self.cfg_dir:
            e["CLAUDE_CONFIG_DIR"] = expand(self.cfg_dir)
        return e

    def ask(self, system: str, prompt: str, schema: dict, model: str) -> dict | None:
        left = self.budget - self.spent
        if left < 0.05:
            raise RuntimeError(f"apply.budget_usd (${self.budget:.2f}) used up")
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
            json.dumps(schema),
            "--system-prompt",
            system,
            "--max-budget-usd",
            f"{min(left, 0.5):.2f}",
        ]
        with tempfile.TemporaryDirectory() as td:
            out, cost, err = call_claude(cmd, prompt, Path(td), env=self.env())
        self.spent += cost
        if out is None:
            log(f"  claude -p failed: {err}")
        return out

    def skill_fires(self, skill_md: str, name: str, prompt: str, model: str) -> tuple[bool, float]:
        """Run one prompt in a throwaway project holding only this skill; did the model call it?"""
        left = self.budget - self.spent
        if left < 0.05:
            raise RuntimeError(f"apply.budget_usd (${self.budget:.2f}) used up")
        with tempfile.TemporaryDirectory() as td:
            sk = Path(td) / ".claude" / "skills" / name
            sk.mkdir(parents=True)
            (sk / "SKILL.md").write_text(skill_md)
            cmd = [
                "claude",
                "-p",
                "--model",
                model,
                "--setting-sources",
                "project",
                "--no-session-persistence",
                "--tools",
                "Skill",
                "--strict-mcp-config",
                "--output-format",
                "stream-json",
                "--verbose",
                "--max-budget-usd",
                f"{min(left, 0.5):.2f}",
                prompt,
            ]
            p = subprocess.run(cmd, cwd=td, env=self.env(), capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        fired, cost = False, 0.0
        for line in p.stdout.splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "assistant":
                for c in d.get("message", {}).get("content", []):
                    if c.get("type") == "tool_use" and c.get("name") == "Skill" and (c.get("input") or {}).get("skill") == name:
                        fired = True
            if d.get("type") == "result":
                cost = float(d.get("total_cost_usd") or 0)
        self.spent += cost
        return fired, cost


def skill_name_of(md: str, fallback: str) -> str:
    m = re.search(r"(?m)^name:\s*([A-Za-z0-9_-]+)\s*$", md)
    return m.group(1) if m else fallback


def test_skill(sp: Spender, s: dict, md: str, name: str, it: dict, red: Redactor) -> dict:
    """2 should-fire prompts and 1 should-not, each in its own isolated run."""
    desc = re.search(r"(?m)^description:\s*(.+)$", md)
    ctx = {
        "skill": name,
        "description": desc.group(1) if desc else "",
        "evidence": red.redact_obj([q["pair"][0]["text"] for q in it.get("quotes", [])][:2]),
    }
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["should", "should_not"],
        "properties": {
            "should": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2},
            "should_not": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 1},
        },
    }
    prompts = sp.ask(TESTS_SYSTEM, json.dumps(ctx, ensure_ascii=False), schema, s["model"])
    if not prompts:
        return {"result": "error", "why": "could not write test prompts"}
    runs = []
    for p in prompts["should"]:
        runs.append({"prompt": p, "expect": True, "fired": sp.skill_fires(md, name, p, s["test_model"])[0]})
    for p in prompts["should_not"]:
        runs.append({"prompt": p, "expect": False, "fired": sp.skill_fires(md, name, p, s["test_model"])[0]})
    ok = all(r["fired"] == r["expect"] for r in runs)
    return {"result": "pass" if ok else "fail", "runs": runs}


# ---------------------------------------------------------------- plan, write, revert


def plan(home: Path, cfg: dict, it: dict, sp: Spender | None, red: Redactor) -> dict:
    """The exact change for one item: target, before, after and the diff. sp=None means no LLM calls (dry run)."""
    d = it.get("draft") or {}
    kind = it["kind"]
    target = (it.get("target") or {}).get("path")
    before, after, extra = None, None, {}
    if kind == "rule":
        if not d.get("rule_text"):
            raise ValueError("no drafted rule text: rerun report.py with drafting")
        p = Path(target)
        before = p.read_text() if p.exists() else None
        after = add_rule(before, d["rule_text"], it["id"], p.name)
    elif kind == "rule_fix":
        if not d.get("rewrite"):
            raise ValueError("no drafted rewrite: rerun report.py with drafting")
        rid = it["anchor"].split("\x1f", 1)[1]
        rule = latest_rules(home).get(rid) or {}
        p = Path(rule.get("file") or target)
        if not p.is_file():
            raise ValueError(f"rule file {p} not found")
        before = p.read_text()
        span = find_rule_span(p, rid)
        if not span:
            raise ValueError("the rule's text has changed since the report; rerun inventory.py and report.py")
        after = rewrite_rule(before, span, d["rewrite"], it["id"])
        target = str(p)
    elif kind == "skill_new":
        if not d.get("skill_md") or not d.get("skill_name"):
            raise ValueError("no drafted skill: rerun report.py with drafting")
        p = Path(target)
        if p.exists():
            raise ValueError(f"{p} already exists; not overwriting it")
        md = d["skill_md"].strip() + "\n"
        if skill_name_of(md, "") != d["skill_name"]:
            md = re.sub(r"(?m)^name:.*$", f"name: {d['skill_name']}", md, count=1)
        after = md.rstrip("\n") + f"\n\n{marker(it['id'])}\n"
        extra["skill_name"] = d["skill_name"]
    elif kind == "skill_fix":
        if not d.get("new_description"):
            raise ValueError("no drafted description: rerun report.py with drafting")
        p = Path(target)
        before = p.read_text()
        after = skill_fixed_text(before, d["new_description"], d.get("body_addition", ""))
        extra["skill_name"] = skill_name_of(before, p.parent.name)
    elif kind == "automation":
        p = hot_file(cfg, it)
        target = str(p)
        facts = {
            "workflow": d.get("workflow"),
            "faster": d.get("faster"),
            "build_path": d.get("build_path"),
            "finding": it["title"],
            "facts": it["facts"],
            "evidence": [q["pair"] for q in it.get("quotes", [])],
        }
        if sp is None:
            prompt = "(the build prompt is written by claude -p when this item is applied)"
        else:
            out = sp.ask(
                BUILD_SYSTEM,
                json.dumps(red.redact_obj(facts), ensure_ascii=False, indent=1),
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["prompt"],
                    "properties": {"prompt": {"type": "string"}},
                },
                sp_model(cfg),
            )
            if not out:
                raise RuntimeError("could not write the build prompt")
            prompt = red.redact(out["prompt"])
        after = hot_markdown(it, prompt, datetime.now().astimezone().strftime("%Y-%m-%d"))
        extra["register"] = {
            "project": it["facts"].get("project") or "evolve",
            "title": (d.get("title") or it["title"]),
            "repo": None,
            "promptFile": target,
            "status": "generated",
            "generatedAt": int(datetime.now(UTC).timestamp() * 1000),
            "item_id": it["id"],
        }
    else:
        raise ValueError(f"unknown kind {kind}")
    diff = unified(target, before, after)
    return {
        "item_id": it["id"],
        "account": it["account"],
        "kind": kind,
        "target_path": target,
        "before": before,
        "after": after,
        "diff": diff,
        "diff_sha": sha(diff),
        "extra": extra,
        "title": d.get("title") or it["title"],
    }


def sp_model(cfg: dict) -> str:
    return settings(cfg)["model"]


def write(home: Path, pl: dict) -> None:
    p = Path(pl["target_path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    cur = p.read_text() if p.exists() else None
    if cur != pl["before"]:
        raise RuntimeError(f"{p} changed since the diff was shown; plan it again")
    tmp = p.with_name(f".{p.name}.evolve-tmp")
    tmp.write_text(pl["after"])
    tmp.replace(p)
    a = applied_dir(home)
    a.mkdir(parents=True, exist_ok=True)
    (a / f"{pl['item_id']}.patch").write_text(pl["diff"])
    (a / f"{pl['item_id']}.json").write_text(
        json.dumps(
            {k: pl[k] for k in ("item_id", "account", "kind", "target_path", "diff_sha", "extra")}
            | {"created": pl["before"] is None, "after_sha": sha(pl["after"]), "at": datetime.now(UTC).isoformat()},
            indent=1,
        )
    )


def revert(home: Path, item_id: str, dry_run: bool = False) -> dict:
    meta_p = applied_dir(home) / f"{item_id}.json"
    patch_p = applied_dir(home) / f"{item_id}.patch"
    if not meta_p.exists() or not is_applied(dec.load(home), item_id):
        raise LookupError(f"{item_id} is not applied")
    meta = json.loads(meta_p.read_text())
    p = Path(meta["target_path"])
    cur = p.read_text() if p.exists() else None
    if meta["created"]:
        if cur is not None and sha(cur) != meta["after_sha"]:
            raise RuntimeError(f"{p} was edited after evolve created it; remove it by hand if you're sure")
        action = f"delete {p}"
        if not dry_run and cur is not None:
            p.unlink()
            try:
                p.parent.rmdir()  # only if now empty (a new skill's folder)
            except OSError:
                pass
    else:
        if cur is None:
            raise RuntimeError(f"{p} no longer exists")
        chk = subprocess.run(["patch", "-R", "--dry-run", "-s", "-f", str(p), str(patch_p)], capture_output=True, text=True)
        if chk.returncode != 0:
            raise RuntimeError(f"the saved patch no longer reverses cleanly on {p}: {clip(chk.stdout + chk.stderr, 200)}")
        action = f"reverse {patch_p.name} on {p}"
        if not dry_run:
            r = subprocess.run(
                ["patch", "-R", "-s", "-f", "--no-backup-if-mismatch", str(p), str(patch_p)], capture_output=True, text=True
            )
            if r.returncode != 0:
                raise RuntimeError(clip(r.stdout + r.stderr, 300))
            for leftover in (p.with_name(p.name + ".orig"), p.with_name(p.name + ".rej")):
                leftover.unlink(missing_ok=True)
    if meta["kind"] == "automation" and not dry_run:
        hot_untrack(home, item_id)
    if not dry_run:
        log_event(home, {"event": "revert", "item_id": item_id, "account": meta["account"], "target_path": str(p)})
    return {"item_id": item_id, "action": action, "dry_run": dry_run}


# ---------------------------------------------------------------- HOT queue tracking


def hot_track(home: Path, pl: dict) -> None:
    p = home / "hot.json"
    items = json.loads(p.read_text()) if p.exists() else []
    items.append(
        {"item_id": pl["item_id"], "path": pl["target_path"], "title": pl["title"], "filed_at": datetime.now(UTC).isoformat()}
    )
    p.write_text(json.dumps(items, indent=1))
    q = home / "register-queue.jsonl"  # posted to the prompt register by /evolve:apply in a session
    with q.open("a") as f:
        f.write(json.dumps(pl["extra"]["register"], ensure_ascii=False) + "\n")


def hot_untrack(home: Path, item_id: str) -> None:
    p = home / "hot.json"
    if p.exists():
        p.write_text(json.dumps([i for i in json.loads(p.read_text()) if i["item_id"] != item_id], indent=1))


# ---------------------------------------------------------------- run


def show(pl: dict) -> None:
    print(f"\n== {pl['item_id']} ({pl['kind']}, {pl['account']}): {pl['title']}")
    print(f"target: {pl['target_path']}{'  (new file)' if pl['before'] is None else ''}")
    print(pl["diff"] or "(no change)")
    print(f"diff sha: {pl['diff_sha']}")


def apply_item(home: Path, cfg: dict, item_id: str, confirm: str | None, dry_run: bool, plan_only: bool) -> dict:
    s = settings(cfg)
    red = Redactor.from_config(cfg)
    found = dec.find_item(home, item_id)
    if not found:
        raise LookupError(f"no item {item_id} in any report")
    it, _meta = found
    latest = dec.latest_from(dec.load(home)).get(item_id)
    if not latest or latest["decision"] != "accept":
        raise PermissionError(f"{item_id} isn't accepted; accept it first with /evolve:decide {item_id} accept")
    if is_applied(dec.load(home), item_id):
        raise RuntimeError(f"{item_id} is already applied; /evolve:revert it first to redo it")
    sp = None if dry_run else Spender(float(s["budget_usd"]), s["claude_config_dir"])
    cache = applied_dir(home) / f"{item_id}.plan.json"
    pl = None
    if cache.exists() and it["kind"] == "automation":  # the build prompt costs a call: reuse the one already shown
        c = json.loads(cache.read_text())
        cur = Path(c["target_path"]).read_text() if Path(c["target_path"]).exists() else None
        if cur == c["before"]:
            pl = c
    if pl is None:
        pl = plan(home, cfg, it, sp, red)
        if sp is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(pl))
    show(pl)
    res = {"item_id": item_id, "kind": pl["kind"], "target_path": pl["target_path"], "diff_sha": pl["diff_sha"], "applied": False}
    if plan_only or dry_run:
        return res
    if confirm is None:
        if not sys.stdin.isatty():
            raise PermissionError(f"no terminal to confirm on: rerun with --confirm {pl['diff_sha']} after reading the diff")
        if input("Write this change? [y/N] ").strip().lower() != "y":
            res["declined"] = True
            return res
    elif confirm != pl["diff_sha"]:
        raise PermissionError("the diff changed since it was shown (sha mismatch); read the new diff and confirm that one")
    write(home, pl)
    cache.unlink(missing_ok=True)
    test = None
    if pl["kind"] in ("skill_new", "skill_fix"):
        sp = sp or Spender(float(s["budget_usd"]), s["claude_config_dir"])
        name = pl["extra"]["skill_name"]
        try:
            test = test_skill(sp, s, pl["after"], name, it, red)
        except (RuntimeError, subprocess.SubprocessError) as e:  # the change is written: log it either way
            test = {"result": "error", "why": str(e)}
        if test["result"] == "fail":
            newdesc = sp.ask(
                REVISE_SYSTEM,
                json.dumps(red.redact_obj({"skill_md": pl["after"], "runs": test["runs"]}), ensure_ascii=False),
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["description"],
                    "properties": {"description": {"type": "string"}},
                },
                s["model"],
            )
            if newdesc:
                revised = skill_fixed_text(pl["after"], newdesc["description"])
                retest = test_skill(sp, s, revised, name, it, red)
                prop = applied_dir(home) / f"{item_id}.revised.md"
                prop.write_text(revised)
                test["revision"] = {"result": retest["result"], "proposal": str(prop), "runs": retest.get("runs")}
        res["test"] = test
        res["spent_usd"] = round(sp.spent, 4)
    if pl["kind"] == "automation":
        hot_track(home, pl)
    log_event(
        home,
        {
            "event": "apply",
            "item_id": item_id,
            "account": pl["account"],
            "decision": "accept",
            "applied_at": datetime.now(UTC).isoformat(),
            "target_path": pl["target_path"],
            "diff_sha": pl["diff_sha"],
            "test_result": (test or {}).get("result"),
            "run_id": it.get("run_id") or _meta.get("run_id"),
        },
    )
    res["applied"] = True
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true")
    g.add_argument("--plan", metavar="ITEM")
    g.add_argument("--item", metavar="ITEM")
    g.add_argument("--revert", metavar="ITEM")
    ap.add_argument("--confirm", metavar="DIFF_SHA", help="write only if the diff still has this sha (from --plan)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    home = evolve_home()
    try:
        if args.revert:
            res = revert(home, args.revert, args.dry_run)
            print(f"{'Would ' if args.dry_run else ''}{res['action']}")
        elif args.plan or args.item:
            res = apply_item(home, cfg, args.plan or args.item, args.confirm, args.dry_run, plan_only=bool(args.plan))
            if res.get("applied"):
                print(
                    f"Applied {res['item_id']} to {res['target_path']} (patch: {applied_dir(home) / (res['item_id'] + '.patch')})"
                )
                t = res.get("test")
                if t:
                    print(
                        f"Skill test: {t['result']}"
                        + "".join(
                            f"\n  {'fired' if r['fired'] else 'did not fire'} "
                            f"(expected {'fire' if r['expect'] else 'no fire'}): {r['prompt']}"
                            for r in t.get("runs", [])
                        )
                    )
                    if t.get("revision"):
                        print(
                            f"Revised description retest: {t['revision']['result']}; proposal saved at "
                            f"{t['revision']['proposal']} (not written)."
                        )
        else:
            res = {
                "pending": [
                    {
                        "id": it["id"],
                        "kind": it["kind"],
                        "account": it["account"],
                        "title": (it.get("draft") or {}).get("title") or it["title"],
                    }
                    for it, _ in pending(home)
                ]
            }
            for p in res["pending"]:
                print(f"{p['id']}  {p['kind']:<10} {p['account']:<8} {p['title']}")
            if not res["pending"]:
                print("Nothing accepted and waiting to be applied.")
    except (LookupError, PermissionError, RuntimeError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        json.dump(res, sys.stdout, indent=1, default=str)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
