#!/usr/bin/env python3
"""evolve decisions: accept, reject or defer report items. Appends to ~/.evolve/decisions.jsonl.

  uv run python scripts/decisions.py <item-id> accept|reject|later [note...]
  uv run python scripts/decisions.py --status

The same log is written by the report page's buttons (serve.py) and read by report.py (suppression, promises)
and, from Phase 4, by apply.py. The latest decision for an item wins.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from evolve_config import evolve_home

CHOICES = ("accept", "reject", "later")
MAX_NOTE = 1000


def log_path(home: Path) -> Path:
    return home / "decisions.jsonl"


def load(home: Path) -> list[dict]:
    p = log_path(home)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text().splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def latest_from(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        if r.get("event", "decision") == "decision" and r.get("decision") in CHOICES:
            out[r["item_id"]] = r
        elif r.get("event") == "revert" and r.get("item_id") in out:
            # undone: back in the report (tagged), no longer waiting to be applied; accept it again to redo it
            out[r["item_id"]] = {**out[r["item_id"]], "decision": "reverted", "at": r.get("at")}
    return out


def report_dirs(home: Path) -> list[Path]:
    return sorted((p for p in (home / "reports").glob("????-??-??") if p.is_dir()), reverse=True)


def find_item(home: Path, item_id: str, date: str | None = None) -> tuple[dict, dict] | None:
    """(item, report meta) from the newest report that has it."""
    dirs = [home / "reports" / date] if date else report_dirs(home)
    for d in dirs:
        for f in sorted(d.glob("*.items.json")):
            rep = json.loads(f.read_text())
            for it in rep.get("items", []) + rep.get("accepted", []) + rep.get("suppressed", []):
                if it["id"] == item_id:
                    return it, {k: rep.get(k) for k in ("account", "date", "run_id")}
    return None


def record(
    home: Path,
    item_id: str,
    decision: str,
    note: str = "",
    source: str = "cli",
    account: str | None = None,
    dry_run: bool = False,
    date: str | None = None,
) -> dict:
    if decision not in CHOICES:
        raise ValueError(f"decision must be one of {', '.join(CHOICES)}")
    found = find_item(home, item_id, date)
    if not found:
        raise LookupError(f"no item {item_id} in any report")
    it, meta = found
    if account is not None and account != meta["account"]:
        raise PermissionError("item belongs to a different account")  # accounts are walls, even for a click
    row = {
        "event": "decision",
        "item_id": item_id,
        "account": meta["account"],
        "decision": decision,
        "note": (note or "")[:MAX_NOTE],
        "at": datetime.now(UTC).isoformat(),
        "source": source,
        "evidence": it.get("count"),
        "report": meta["date"],
        "snapshot": {
            "kind": it.get("kind"),
            "title": (it.get("draft") or {}).get("title") or it.get("title"),
            "occ_per_week": it.get("occ_per_week"),
            "hours_per_week": it.get("hours_per_week"),
            "target": it.get("target"),
            "run_id": meta["run_id"],
            "signals": it.get("signals"),
        },
    }
    if not dry_run:
        p = log_path(home)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def status(home: Path) -> str:
    dirs = report_dirs(home)
    if not dirs:
        return "No reports yet. Run report.py."
    d = dirs[0]
    latest = latest_from(load(home))
    lines = [f"Latest report: {d}/index.html"]
    for f in sorted(d.glob("*.items.json")):
        rep = json.loads(f.read_text())
        ids = [i["id"] for i in rep.get("items", [])]
        decided = [latest[i]["decision"] for i in ids if i in latest]
        pending = [i["id"] for i in rep.get("accepted", [])]
        lines.append(
            f"  {rep['account']}: {len(ids)} items, {len(decided)} decided ({', '.join(decided) or 'none'}), "
            f"{len(pending)} accepted waiting for /evolve:apply"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("item_id", nargs="?")
    ap.add_argument("decision", nargs="?", choices=CHOICES)
    ap.add_argument("note", nargs="*")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    home = evolve_home()
    if args.status or not args.item_id:
        print(status(home))
        return 0
    if not args.decision:
        ap.error("give a decision: accept, reject or later")
    try:
        row = record(home, args.item_id, args.decision, " ".join(args.note), source="cli", dry_run=args.dry_run)
    except (ValueError, LookupError, PermissionError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    verb = "Would record" if args.dry_run else "Recorded"
    print(f"{verb} {row['decision']} for {row['item_id']} ({row['account']}): {row['snapshot']['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
