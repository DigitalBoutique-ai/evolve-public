#!/usr/bin/env python3
"""evolve inventory: what skills, commands and rules already exist, and how they're doing.

    inventory.py [--run RUN_ID] [--dry-run] [--config PATH]

Skills and commands come from every Claude config dir in `inventory.claude_dirs` (their skills/, commands/ and
installed plugins) and every CODEX_HOME in `inventory.codex_dirs`. Rules come from the global CLAUDE.md files
and their @imports, GLOBAL.md (paths.global_md), ~/.codex/AGENTS.md, and the CLAUDE.md / AGENTS.md of each
repo under `inventory.code_root`. The HOT folder (paths.hot_folder) is listed.

Per skill: times fired in the window, per account (counts only), sessions where a correction followed
within 5 turns, last modified date, and the most similar other skill description. Writes
~/.evolve/inventory/<run>.json. Nothing outside ~/.evolve/ is written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

import yaml
from accounts import UNKNOWN
from detect import correction_units, in_window, load_records, load_run, parse_ts
from evolve_config import evolve_home, expand, load_config
from redact import Redactor
from textsim import jaccard, shingles

# ---------------------------------------------------------------- discovery


def front_matter(text: str) -> dict:
    m = re.match(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.S)
    if not m:
        return {}
    try:
        d = yaml.safe_load(m.group(1))
        return d if isinstance(d, dict) else {}
    except yaml.YAMLError:
        out = {}
        for line in m.group(1).splitlines():
            k, _, v = line.partition(":")
            if v and k.strip() in ("name", "description"):
                out[k.strip()] = v.strip().strip("\"'")
        return out


def _mtime(p: Path) -> str:
    try:
        return datetime.fromtimestamp(p.stat().st_mtime, UTC).date().isoformat()
    except OSError:
        return ""


def _entry(path: Path, kind: str, source: str, plugin: str | None, name: str | None = None) -> dict | None:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    fm = front_matter(text)
    if kind == "skill":
        nm = str(fm.get("name") or path.parent.name)
    else:
        nm = name or path.stem
    desc = fm.get("description") or ""
    if isinstance(desc, list):
        desc = " ".join(map(str, desc))
    return {"name": nm, "qualified": f"{plugin}:{nm}" if plugin else nm, "kind": kind, "source": source,
            "plugin": plugin, "path": str(path), "modified": _mtime(path), "description": str(desc).strip()[:1200]}  # fmt: skip


def _scan_tree(root: Path, source: str, plugin: str | None, seen: set[str], out: list[dict]) -> None:
    for sk in sorted(root.glob("skills/*/SKILL.md")) + sorted(root.glob("skills/*/*/SKILL.md")):
        key = str(sk.resolve())
        if key in seen:
            continue
        seen.add(key)
        if (e := _entry(sk, "skill", source, plugin)) is not None:
            out.append(e)
    cmd_root = root / "commands"
    if cmd_root.is_dir():
        for c in sorted(cmd_root.rglob("*.md")):
            key = str(c.resolve())
            if key in seen:
                continue
            seen.add(key)
            rel = c.relative_to(cmd_root).with_suffix("")
            if (e := _entry(c, "command", source, plugin, name=":".join(rel.parts))) is not None:
                out.append(e)


def find_skills(cfg: dict) -> list[dict]:
    inv = cfg.get("inventory") or {}
    claude_dirs = [expand(d) for d in inv.get("claude_dirs") or ["~/.claude"]]
    codex_dirs = [expand(d) for d in inv.get("codex_dirs") or ["~/.codex"]]
    seen: set[str] = set()
    out: list[dict] = []
    for d in claude_dirs:
        root = Path(d)
        if not root.is_dir():
            continue
        _scan_tree(root, f"claude:{root.name}", None, seen, out)
        reg = root / "plugins" / "installed_plugins.json"
        if reg.exists():
            try:
                plugins = json.loads(reg.read_text()).get("plugins", {})
            except ValueError:
                plugins = {}
            for full, installs in plugins.items():
                pname = full.split("@")[0]
                # newest install of each plugin wins; older project-scoped copies are usually stale
                installs = sorted(installs, key=lambda i: i.get("lastUpdated") or "", reverse=True)[:1]
                for i in installs:
                    ip = Path(i.get("installPath") or "")
                    if ip.is_dir():
                        _scan_tree(ip, f"plugin:{full}", pname, seen, out)
    for d in codex_dirs:
        root = Path(d)
        if root.is_dir():
            _scan_tree(root, f"codex:{root.name}", None, seen, out)
            for p in sorted((root / "prompts").glob("*.md")) if (root / "prompts").is_dir() else []:
                if str(p.resolve()) not in seen and (e := _entry(p, "command", f"codex:{root.name}", None)) is not None:
                    seen.add(str(p.resolve()))
                    out.append(e)
    # one entry per name: the same skill copied into several config dirs keeps its newest copy
    uniq: dict[tuple, dict] = {}
    for e in out:
        k = (e["qualified"], e["kind"])
        if k not in uniq:
            uniq[k] = {**e, "copies": 1, "other_paths": []}
            continue
        u = uniq[k]
        u["copies"] += 1
        if e["modified"] > u["modified"]:
            u["other_paths"].append(u["path"])
            u.update({kk: e[kk] for kk in ("path", "modified", "description", "source")})
        else:
            u["other_paths"].append(e["path"])
    return list(uniq.values())


# ---------------------------------------------------------------- rules

_BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
_IMPORT_RE = re.compile(r"^@(\S+)\s*$")
# A bullet is a rule if it tells the agent what to do; lists of examples or facts are skipped.
_RULE_LIKE = re.compile(
    r"\b(never|always|must|don'?t|do not|should|avoid|prefer|only|no|use|run|keep|ask|stop|check|confirm|"
    r"make sure|required?|instead|before|after|every)\b",
    re.I,
)


def parse_rules(path: Path, scope: str, agents: list[str], seen: set[str], depth: int = 0) -> list[dict]:
    """Bullets and numbered items are rules; continuation lines join the item. @imports are followed."""
    key = str(path.resolve()) if path.exists() else str(path)
    if key in seen or depth > 3 or not path.is_file():
        return []
    seen.add(key)
    out: list[dict] = []
    heading = ""
    in_code = False
    cur: dict | None = None
    lines = path.read_text(errors="replace").splitlines()

    def flush():
        nonlocal cur
        if cur:
            text = re.sub(r"\s+", " ", cur["text"]).strip()
            if len(text.split()) >= 4 and _RULE_LIKE.search(text):
                rid = hashlib.sha1(f"{key}\x1f{text}".encode()).hexdigest()[:12]
                out.append({"id": rid, "file": str(path), "scope": scope, "agents": agents, "heading": heading,
                            "line": cur["line"], "text": text})  # fmt: skip
        cur = None

    for n, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            in_code = not in_code
            flush()
            continue
        if in_code:
            continue
        m = _IMPORT_RE.match(line.strip())
        if m:
            flush()
            target = Path(expand(m.group(1)) if m.group(1).startswith("~") else path.parent / m.group(1))
            out += parse_rules(target, scope, agents, seen, depth + 1)
            continue
        if line.startswith("#"):
            flush()
            heading = line.lstrip("#").strip()
            continue
        b = _BULLET_RE.match(line)
        if b:
            flush()
            cur = {"text": b.group(2), "line": n, "indent": len(b.group(1))}
        elif cur and line.strip() and (line.startswith((" ", "\t"))):
            cur["text"] += " " + line.strip()
        else:
            flush()
    flush()
    return out


def find_rules(cfg: dict) -> tuple[list[dict], list[dict]]:
    inv = cfg.get("inventory") or {}
    paths = cfg.get("paths") or {}
    seen: set[str] = set()
    rules: list[dict] = []
    files: list[dict] = []

    def add(path: Path, scope: str, agents: list[str], kind: str):
        before = len(rules)
        rules.extend(parse_rules(path, scope, agents, seen))
        if len(rules) > before:
            files.append({"path": str(path), "kind": kind, "scope": scope, "agents": agents, "rules": len(rules) - before})

    if paths.get("global_md"):
        add(Path(expand(paths["global_md"])), "global", ["claude", "codex"], "GLOBAL.md")
    for d in inv.get("claude_dirs") or ["~/.claude"]:
        add(Path(expand(d)) / "CLAUDE.md", "global", ["claude"], "global CLAUDE.md")
    for d in inv.get("codex_dirs") or ["~/.codex"]:
        add(Path(expand(d)) / "AGENTS.md", "global", ["codex"], "global AGENTS.md")
    code_root = Path(expand(inv.get("code_root") or "~/Code"))
    if code_root.is_dir():
        for repo in sorted(p for p in code_root.iterdir() if p.is_dir()):
            for name, agents in (("CLAUDE.md", ["claude"]), (".claude/CLAUDE.md", ["claude"]), ("AGENTS.md", ["codex"])):
                add(repo / name, str(repo), agents, f"repo {name}")
    return rules, files


# ---------------------------------------------------------------- usage


def _fired_names(turn: dict) -> set[str]:
    names = set()
    text = turn.get("text") or ""
    if turn["role"] == "user":
        for m in re.finditer(r"<command-name>/?([^<\s]+)</command-name>", text):
            names.add(m.group(1))
        for m in re.finditer(r"Base directory for this skill: \S*/skills/([^/\s]+)", text):
            names.add(m.group(1))
    for tc in turn.get("tool_calls") or []:
        inp = tc.get("input") or ""
        if tc["name"] == "Skill":
            m = re.search(r"skill=([^\s,]+)", inp)
            if m:
                names.add(m.group(1))
        for m in re.finditer(r"/skills/([^/\s]+)/SKILL\.md", inp):
            names.add(m.group(1))
    return names


def usage(by_account: dict[str, list[dict]], since: datetime | None) -> dict[str, dict]:
    """{name: {fired: {account: n}, sessions: n, corrected_after: n}}. A name may be bare or plugin:name."""
    u: dict[str, dict] = defaultdict(lambda: {"fired": Counter(), "sessions": set(), "corrected_after": set()})
    for account, recs in by_account.items():
        if account == UNKNOWN:
            continue
        for rec in recs:
            corr_turns = sorted(c["turn"] for c in correction_units(rec, since) if c["kind"] == "user_correction")
            for i, t in enumerate(rec["turns"]):
                if not in_window(t, since):
                    continue
                for nm in _fired_names(t):
                    u[nm]["fired"][account] += 1
                    u[nm]["sessions"].add(rec["session_id"])
                    if any(i < c <= i + 5 for c in corr_turns):
                        u[nm]["corrected_after"].add((account, rec["session_id"]))
    return u


def attach_usage(skills: list[dict], u: dict[str, dict]) -> None:
    for s in skills:
        keys = {s["qualified"], s["name"]}
        if s["kind"] == "command" and s["plugin"]:
            keys.add(f"{s['plugin']}:{s['name']}")
        fired: Counter = Counter()
        sessions, corrected = set(), set()
        for k in keys:
            if k in u:
                fired.update(u[k]["fired"])
                sessions |= u[k]["sessions"]
                corrected |= u[k]["corrected_after"]
        s["fired"] = dict(fired)
        s["fired_total"] = sum(fired.values())
        s["fired_sessions"] = len(sessions)
        s["corrected_after"] = len(corrected)
        s["corrected_by_account"] = dict(Counter(a for a, _ in corrected))


def attach_overlap(skills: list[dict], threshold: float = 0.25) -> None:
    sh = [shingles(s["description"], 3) for s in skills]
    for i, s in enumerate(skills):
        best, who = 0.0, None
        for j, t in enumerate(skills):
            if i == j or not sh[i] or not sh[j] or s["qualified"] == t["qualified"]:
                continue
            v = jaccard(sh[i], sh[j])
            if v > best:
                best, who = v, t["qualified"]
        s["overlap"] = {"with": who, "jaccard": round(best, 2)} if best >= threshold else None


# ---------------------------------------------------------------- run


def run(args: argparse.Namespace) -> dict:
    cfg = load_config(args.config)
    home = evolve_home()
    ingest_run = load_run(home, args.run)
    run_id = ingest_run["run_id"]
    since = parse_ts(ingest_run["window"]["since"])
    by_account = load_records(home, run_id)
    skills = find_skills(cfg)
    attach_usage(skills, usage(by_account, since))
    attach_overlap(skills)
    rules, files = find_rules(cfg)
    # rule and skill files are the user's own, but they can still hold a pasted key: redact before anything is written
    red = Redactor.from_config(cfg)
    for r in rules:
        r["text"], r["heading"] = red.redact(r["text"]), red.redact(r.get("heading"))
    for sk in skills:
        sk["description"] = red.redact(sk.get("description"))
    hot = Path(expand((cfg.get("paths") or {}).get("hot_folder") or "")) if (cfg.get("paths") or {}).get("hot_folder") else None
    hot_info: dict = {"path": str(hot) if hot else None, "exists": bool(hot and hot.is_dir())}
    if hot and hot.is_dir():
        items = [p for p in hot.rglob("*.md") if p.is_file()]
        hot_info.update({"items": len(items), "folders": sorted({p.parent.name for p in items})})
    result = {"run_id": run_id, "generated_at": datetime.now(UTC).isoformat(), "skills": skills, "rules": rules,
              "rule_files": files, "hot": hot_info, "dry_run": args.dry_run}  # fmt: skip
    if not args.dry_run:
        out = home / "inventory"
        out.mkdir(parents=True, exist_ok=True)
        tmp = out / f".{run_id}.json.tmp"
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1))
        tmp.replace(out / f"{run_id}.json")
    return result


def print_demo(result: dict, limit: int = 25) -> None:
    skills = result["skills"]
    kinds = Counter(s["kind"] for s in skills)
    print(f"\nevolve inventory  run={result['run_id']}  {kinds['skill']} skills, {kinds['command']} commands, "
          f"{len(result['rules'])} rules in {len(result['rule_files'])} files")  # fmt: skip
    hot = result["hot"]
    print(f"HOT folder: {hot['path']} " + (f"({hot.get('items', 0)} prompts)" if hot["exists"] else "(missing)"))
    fired = sorted((s for s in skills if s["fired_total"]), key=lambda s: -s["fired_total"])
    print(f"\nSkills and commands that fired in the window ({len(fired)} of {len(skills)}):")
    print(f"{'name':<38}{'kind':<9}{'fired':>6}{'sess':>6}{'corr≤5':>8}  {'modified':<11} by account")
    for s in fired[:limit]:
        print(f"{s['qualified'][:37]:<38}{s['kind']:<9}{s['fired_total']:>6}{s['fired_sessions']:>6}{s['corrected_after']:>8}"
              f"  {s['modified']:<11} {s['fired']}")  # fmt: skip
    ov = sorted((s for s in skills if s.get("overlap")), key=lambda s: -s["overlap"]["jaccard"])
    pairs, shown = set(), 0
    print("\nMost overlapping descriptions (shingle Jaccard):")
    for s in ov:
        p = tuple(sorted((s["qualified"], s["overlap"]["with"])))
        if p in pairs:
            continue
        pairs.add(p)
        print(f"  {s['overlap']['jaccard']:.2f}  {p[0]}  ↔  {p[1]}")
        shown += 1
        if shown >= 10:
            break
    print("\nRule files:")
    for f in sorted(result["rule_files"], key=lambda f: -f["rules"])[:15]:
        print(f"  {f['rules']:>4}  {f['kind']:<18} {f['path']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    result = run(args)
    if args.json:
        json.dump(result, sys.stdout, indent=1, default=str)
    else:
        print_demo(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
