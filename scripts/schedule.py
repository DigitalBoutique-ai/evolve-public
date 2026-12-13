#!/usr/bin/env python3
"""evolve schedule: install, check or remove the launchd jobs on the primary machine.

com.dbai.evolve               pipeline.py --if-due at each slot in schedule.days / schedule.time, and at login
com.dbai.evolve.hot-reminder  hot_reminder.py daily at 04:00

uv run python scripts/schedule.py status
uv run python scripts/schedule.py install --dry-run    # show the rendered plists and the diff; change nothing
uv run python scripts/schedule.py install --yes        # write to ~/Library/LaunchAgents and load them
uv run python scripts/schedule.py uninstall --yes
"""

from __future__ import annotations

import argparse
import difflib
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from evolve_config import expand, load_config, primary_machine, this_machine
from pipeline import DAYS, settings

REPO = Path(__file__).resolve().parent.parent
LABELS = ["com.dbai.evolve", "com.dbai.evolve.hot-reminder"]
LAUNCHD_WEEKDAY = {0: 1, 1: 2, 2: 3, 3: 4, 4: 5, 5: 6, 6: 0}  # Python Monday=0 → launchd Monday=1, Sunday=0


def agents_dir() -> Path:
    return Path(os.environ.get("EVOLVE_LAUNCH_AGENTS", "~/Library/LaunchAgents")).expanduser()


def tool_path() -> str:
    """PATH for launchd jobs: where uv, claude, git, ssh and rsync live on this machine."""
    dirs = []
    for tool in ("uv", "claude", "git", "rsync", "ssh", "patch"):
        w = shutil.which(tool)
        if w:
            dirs.append(str(Path(w).parent))
    dirs += [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return ":".join(dict.fromkeys(dirs))


def render(label: str, cfg: dict) -> bytes:
    s = settings(cfg)
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv not found on PATH")
    text = (REPO / "launchd" / f"{label}.plist").read_text()
    text = (
        text.replace("__UV__", uv)
        .replace("__REPO__", str(REPO))
        .replace("__HOME__", str(Path.home()))
        .replace("__PATH__", tool_path())
        .replace("__CLAUDE_CONFIG_DIR__", expand(s.get("claude_config_dir") or "~/.claude"))
    )
    d = plistlib.loads(text.encode())
    if label == "com.dbai.evolve":
        h, m = (int(x) for x in s["time"].split(":"))
        d["StartCalendarInterval"] = [
            {"Weekday": LAUNCHD_WEEKDAY[DAYS[day.lower()[:3]]], "Hour": h, "Minute": m} for day in s["days"]
        ]
    return plistlib.dumps(d)


def launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def loaded(label: str) -> bool:
    return launchctl("print", f"gui/{os.getuid()}/{label}").returncode == 0


def install(cfg: dict, yes: bool, dry_run: bool) -> list[str]:
    me, prim = this_machine(cfg), primary_machine(cfg)
    if prim and me != prim:
        raise RuntimeError(f"this machine ({me}) is not the primary ({prim}); install the schedule on {prim}")
    out = []
    plans = []
    for label in LABELS:
        new = render(label, cfg)
        dest = agents_dir() / f"{label}.plist"
        old = dest.read_bytes() if dest.exists() else b""
        diff = "".join(
            difflib.unified_diff(
                old.decode().splitlines(True),
                new.decode().splitlines(True),
                fromfile=str(dest) if old else "/dev/null",
                tofile=str(dest),
            )
        )
        plans.append((label, dest, new, diff))
        out.append(diff or f"{dest}: unchanged")
    print("\n".join(out))
    if dry_run:
        return out
    if not yes:
        if not sys.stdin.isatty():
            raise PermissionError("no terminal to confirm on: rerun with --yes after reading the diff")
        if input("Install these launchd jobs? [y/N] ").strip().lower() != "y":
            return out
    for label, dest, new, _diff in plans:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if loaded(label):
            launchctl("bootout", f"gui/{os.getuid()}/{label}")
        dest.write_bytes(new)
        r = launchctl("bootstrap", f"gui/{os.getuid()}", str(dest))
        if r.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap {label} failed: {r.stderr.strip()}")
        print(f"loaded {label}")
    return out


def uninstall(yes: bool, dry_run: bool) -> None:
    for label in LABELS:
        dest = agents_dir() / f"{label}.plist"
        print(f"{'would remove' if dry_run else 'removing'} {dest}" + (" (loaded)" if loaded(label) else ""))
        if dry_run:
            continue
        if not yes and not (sys.stdin.isatty() and input("Remove? [y/N] ").strip().lower() == "y"):
            continue
        if loaded(label):
            launchctl("bootout", f"gui/{os.getuid()}/{label}")
        dest.unlink(missing_ok=True)


def status() -> None:
    for label in LABELS:
        dest = agents_dir() / f"{label}.plist"
        print(f"{label}: {'installed' if dest.exists() else 'not installed'}, {'loaded' if loaded(label) else 'not loaded'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["install", "uninstall", "status"])
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    try:
        if args.action == "status":
            status()
        elif args.action == "install":
            install(load_config(args.config), args.yes, args.dry_run)
        else:
            uninstall(args.yes, args.dry_run)
    except (RuntimeError, PermissionError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
