#!/usr/bin/env python3
"""evolve HOT reminder: every morning at 4 am (launchd com.dbai.evolve.hot-reminder), remind about build prompts evolve
filed to the HOT queue that haven't been run yet. An item counts as run once its file has left its project folder
(make-it-HOT moves run items into `HOT to run/_done/`). Run items are dropped from ~/.evolve/hot.json; when none are left
the reminder stays quiet.

  uv run python scripts/hot_reminder.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import notify as nt
from evolve_config import evolve_home, expand, load_config


def check(home: Path) -> tuple[list[dict], list[dict]]:
    p = home / "hot.json"
    items = json.loads(p.read_text()) if p.exists() else []
    pending = [i for i in items if Path(i["path"]).exists()]
    done = [i for i in items if not Path(i["path"]).exists()]
    return pending, done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    home = evolve_home()
    pending, done = check(home)
    if done and not args.dry_run:
        (home / "hot.json").write_text(json.dumps(pending, indent=1))
    if not pending:
        print("HOT queue: nothing from evolve waiting to be run.")
        return 0
    names = "; ".join(f"{Path(i['path']).parent.name}/{Path(i['path']).name}" for i in pending[:5])
    msg = f"{len(pending)} evolve build prompt{'s' if len(pending) > 1 else ''} not yet run: {names}"
    print(msg)
    hot = expand((cfg.get("paths") or {}).get("hot_folder") or "~/Code/HOT to run")
    nt.notify("evolve: HOT queue", msg, hot, cfg, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
