#!/usr/bin/env python3
"""evolve pipeline: the scheduled run. --pull → ingest → detect → inventory → label → report → notify + email.

launchd (com.dbai.evolve) starts it at each slot in `schedule` (Monday and Thursday 06:12 by default) and at login,
always with --if-due: a slot missed while the Mac was off is caught up at the next start, and a slot that already
succeeded is not run twice. Any stage failure sends a notification naming the stage and the log, and the state is not
advanced, so the next start retries.

  uv run python scripts/pipeline.py --dry-run          # show whether a run is due and the commands it would run
  uv run python scripts/pipeline.py --if-due           # what launchd runs
  uv run python scripts/pipeline.py --force            # run now
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import evolve_db
import notify as nt
from evolve_config import evolve_home, expand, load_config

SCRIPTS = Path(__file__).resolve().parent
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
DEFAULTS = {"days": ["Mon", "Thu"], "time": "06:12", "label_per_account": 40, "pull": True, "claude_config_dir": None}


def settings(cfg: dict) -> dict:
    s = {**DEFAULTS, **(cfg.get("schedule") or {})}
    if not s.get("claude_config_dir"):
        s["claude_config_dir"] = (cfg.get("apply") or {}).get("claude_config_dir")
    return s


def last_slot(now: datetime, days: list[str], hhmm: str) -> datetime:
    """The most recent scheduled slot at or before now (local time)."""
    h, m = (int(x) for x in hhmm.split(":"))
    wanted = {DAYS[d.lower()[:3]] for d in days}
    for back in range(0, 8):
        day = (now - timedelta(days=back)).replace(hour=h, minute=m, second=0, microsecond=0)
        if day.weekday() in wanted and day <= now:
            return day
    raise ValueError("schedule.days is empty")


def state_path(home: Path) -> Path:
    return home / "schedule-state.json"


def load_state(home: Path) -> dict:
    p = state_path(home)
    return json.loads(p.read_text()) if p.exists() else {}


def save_state(home: Path, st: dict) -> None:
    p = state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(p)


def pull_state(home: Path) -> dict:
    """ingest's per-machine pull record (~/.evolve/pull-state.json)."""
    p = home / "pull-state.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def is_due(st: dict, slot: datetime) -> bool:
    done = st.get("last_success_slot")
    return not done or datetime.fromisoformat(done) < slot


def stages(cfg: dict, st: dict, s: dict, no_pull: bool) -> list[tuple[str, list[str], set[int]]]:
    """(name, argv, return codes that count as success)."""
    py = [sys.executable]
    ing = [*py, str(SCRIPTS / "ingest.py"), "--json"]
    if s["pull"] and not no_pull:
        ing.append("--pull")
    if st.get("last_success_at"):  # an explicit window never advances ingest's own state: this run's state decides
        ing += ["--since", st["last_success_at"][:10]]
    cfg_arg = ["--config", cfg["_path"]] if cfg.get("_path") else []
    return [
        ("ingest", ing + cfg_arg, {0}),
        ("detect", [*py, str(SCRIPTS / "detect.py"), *cfg_arg], {0}),
        ("inventory", [*py, str(SCRIPTS / "inventory.py"), *cfg_arg], {0}),
        # 2 = label stopped at its budget; the report still uses every cached label, so the run goes on
        (
            "label",
            [*py, str(SCRIPTS / "label.py"), "--yes", "--partial", "--per-account", str(s["label_per_account"]), *cfg_arg],
            {0, 2},
        ),
        ("report", [*py, str(SCRIPTS / "report.py"), "--yes", *cfg_arg], {0}),
    ]


def run_stage(name: str, argv: list[str], logf: Path, env: dict) -> int:
    with logf.open("a") as f:
        f.write(f"\n=== {name}: {' '.join(argv)}  ({datetime.now().isoformat(timespec='seconds')})\n")
        f.flush()
        p = subprocess.run(argv, stdout=f, stderr=subprocess.STDOUT, env=env, cwd=SCRIPTS.parent, timeout=3 * 3600, check=False)
        f.write(f"=== {name} exit {p.returncode}\n")
    return p.returncode


class Lock:
    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        if self.path.exists():
            try:
                pid = int(self.path.read_text().strip())
                os.kill(pid, 0)
                raise RuntimeError(f"another evolve run is in progress (pid {pid})")
            except (ValueError, ProcessLookupError):
                pass  # stale lock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(str(os.getpid()))
        return self

    def __exit__(self, *a):
        self.path.unlink(missing_ok=True)


def run(args: argparse.Namespace, runner=run_stage, now: datetime | None = None) -> dict:
    cfg = load_config(args.config)
    cfg["_path"] = args.config
    home = evolve_home()
    s = settings(cfg)
    now = now or datetime.now().astimezone().replace(tzinfo=None)
    slot = last_slot(now, s["days"], s["time"])
    st = load_state(home)
    due = is_due(st, slot)
    res = {"slot": slot.isoformat(), "due": due, "ran": [], "ok": False}
    if args.if_due and not due and not args.force:
        res["skipped"] = "not due"
        return res
    plan = stages(cfg, st, s, args.no_pull)
    if args.dry_run:
        res["plan"] = [" ".join(a) for _, a, _ in plan]
        return res
    logs = home / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logf = logs / f"run-{now.strftime('%Y%m%dT%H%M%S')}.log"
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    if s.get("claude_config_dir"):
        env["CLAUDE_CONFIG_DIR"] = expand(s["claude_config_dir"])
    res["log"] = str(logf)
    with Lock(home / "pipeline.lock"):
        st["last_run_at"] = now.isoformat()
        for name, argv, ok_codes in plan:
            try:
                code = runner(name, argv, logf, env)
            except (OSError, subprocess.SubprocessError) as e:
                code = -1
                with logf.open("a") as f:
                    f.write(f"=== {name} could not run: {e}\n")
            res["ran"].append({"stage": name, "exit": code})
            if code not in ok_codes:
                return fail(home, cfg, st, res, name, logf, args.dry_run)
            if name == "ingest":
                failed = sorted(n for n, e in pull_state(home).items() if not e.get("ok", True))
                if failed:
                    res.setdefault("warnings", []).append(f"couldn't reach {', '.join(failed)}; caught up next run")
            if name == "label" and code == 2:
                res.setdefault("warnings", []).append("labelling stopped at its budget; the report used cached labels")
        # the dashboard's database follows the files; a failure here never fails the run
        try:
            evolve_db.sync(home, cfg)
        except Exception as e:  # noqa: BLE001
            with logf.open("a") as f:
                f.write(f"=== db sync failed: {e!r}\n")
            res.setdefault("warnings", []).append("the dashboard database didn't update; run `evolve_db.py sync`")
        # notify + email
        try:
            summ = nt.summary(home, cfg)
            subject, body = nt.email_text(summ, cfg)
            res["email"] = nt.send_email(subject, body, cfg) if not args.skip_email else "skipped: --skip-email"
            msg = subject.removeprefix("evolve: ") + (f". Email {res['email']}" if res["email"].startswith("skipped") else "")
            if res.get("warnings"):
                msg += ". Note: " + "; ".join(res["warnings"])
            nt.notify("evolve report ready", msg, str(Path(summ["dir"]) / "index.html"), cfg)
        except Exception as e:  # noqa: BLE001 - any failure here is reported as the notify stage
            with logf.open("a") as f:
                f.write(f"=== notify failed: {e!r}\n")
            return fail(home, cfg, st, res, "notify", logf, False)
        st.update(
            {"last_success_slot": slot.isoformat(), "last_success_at": now.isoformat(), "last_status": "ok", "last_log": str(logf)}
        )
        st.pop("last_failure", None)
        save_state(home, st)
    res["ok"] = True
    return res


def fail(home: Path, cfg: dict, st: dict, res: dict, stage: str, logf: Path, dry_run: bool) -> dict:
    st.update({"last_status": "failed", "last_failure": {"stage": stage, "log": str(logf), "at": datetime.now().isoformat()}})
    save_state(home, st)  # last_success_slot is untouched, so the next start retries
    res["failed"] = stage
    try:
        nt.notify(f"evolve: {stage} failed", f"The {stage} stage failed. Log: {logf}", str(logf), cfg, dry_run)
    except Exception:  # noqa: BLE001 - never let a broken notifier hide the failure in the log
        pass
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--if-due", action="store_true", help="run only if a scheduled slot hasn't succeeded yet")
    ap.add_argument("--force", action="store_true", help="run even if not due")
    ap.add_argument("--no-pull", action="store_true", help="don't rsync from other machines")
    ap.add_argument("--skip-email", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    try:
        res = run(args)
    except RuntimeError as e:
        print(f"evolve pipeline: {e}", file=sys.stderr)
        return 0  # another run holds the lock: not a failure
    print(json.dumps(res, indent=1))
    return 0 if res.get("ok") or res.get("skipped") or args.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(main())
