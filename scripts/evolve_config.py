"""Config, paths and run state for evolve. Nothing machine-specific is hardcoded here."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

SCHEMA_VERSION = 2  # 2: tool_calls[].edits (hashed file-edit fingerprints)


def evolve_home() -> Path:
    """~/.evolve, overridable with EVOLVE_HOME (tests use a temp dir)."""
    return Path(os.environ.get("EVOLVE_HOME", "~/.evolve")).expanduser()


def expand(p: str | os.PathLike | None, home: str | None = None) -> str | None:
    if p is None:
        return None
    s = str(p)
    if home and s.startswith("~"):
        return home.rstrip("/") + s[1:]
    return os.path.expanduser(s)


def default_config_path() -> Path:
    return evolve_home() / "config.yaml"


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path) if path else default_config_path()
    if not p.exists():
        raise FileNotFoundError(f"No config at {p}. Copy config.example.yaml there and fill it in (machines, accounts, sources).")
    with open(p) as fh:
        cfg = yaml.safe_load(fh) or {}
    cfg.setdefault("machines", {})
    cfg.setdefault("accounts", {})
    cfg.setdefault("project_globs", [])
    cfg.setdefault("allowlist", {})
    cfg.setdefault("window", {})
    cfg["window"].setdefault("first_run_days", 4)
    cfg["window"].setdefault("max_days", 30)
    cfg.setdefault("idle_gap_minutes", 10)
    cfg.setdefault("paths", {})
    return cfg


def _hostnames() -> set[str]:
    names = {socket.gethostname().split(".")[0].lower()}
    try:
        out = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            names.add(out.stdout.strip().lower())
    except (OSError, subprocess.SubprocessError):
        pass
    return names


def this_machine(cfg: dict) -> str:
    """Name of the machine we're running on: config `this_machine`, else hostname match."""
    if os.environ.get("EVOLVE_MACHINE"):
        return os.environ["EVOLVE_MACHINE"]
    if cfg.get("this_machine"):
        return cfg["this_machine"]
    hosts = _hostnames()
    for name, m in cfg["machines"].items():
        if str(m.get("hostname", "")).lower() in hosts:
            return name
    return socket.gethostname().split(".")[0]


def primary_machine(cfg: dict) -> str | None:
    for name, m in cfg["machines"].items():
        if m.get("primary"):
            return name
    return None


@dataclass
class Window:
    since: datetime
    until: datetime
    reason: str


def load_state() -> dict:
    p = evolve_home() / "state.json"
    if p.exists():
        return json.loads(p.read_text())
    return {}


def save_state(state: dict) -> None:
    p = evolve_home() / "state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(p)


def resolve_window(cfg: dict, since_arg: str | None, now: datetime | None = None) -> Window:
    now = now or datetime.now(UTC)
    max_days = int(cfg["window"]["max_days"])
    floor = now - timedelta(days=max_days)
    if since_arg:
        since = datetime.fromisoformat(since_arg)
        if since.tzinfo is None:
            since = since.astimezone()  # local midnight
        reason = f"--since {since_arg}"
    else:
        last = load_state().get("last_success")
        if last:
            since = datetime.fromisoformat(last)
            reason = "since last successful run"
        else:
            since = now - timedelta(days=int(cfg["window"]["first_run_days"]))
            reason = f"first run, {cfg['window']['first_run_days']}-day lookback"
    if since < floor:
        since = floor
        reason += f" (clamped to the {max_days}-day maximum)"
    return Window(since=since.astimezone(UTC), until=now, reason=reason)
