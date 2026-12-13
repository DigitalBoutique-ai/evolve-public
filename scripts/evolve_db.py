#!/usr/bin/env python3
"""evolve db: a local SQLite index of everything evolve has seen and done.

The files under ~/.evolve stay the source of truth. This database is rebuilt from them (incrementally: a session
file is re-read only when its size or mtime changes), so it can be deleted at any time and `sync` brings it back.
The one table that is not rebuilt is `events` rows with source 'db' (things only the dashboard saw); everything
else in `events` is re-derived from run files, decisions.jsonl, applied/ and the run logs.

Nothing here leaves the machine. The database holds only what is already in ~/.evolve: redacted metadata, never
raw transcript text (session rows keep timing and counts, not turns).

  uv run python scripts/evolve_db.py sync            # build or refresh ~/.evolve/evolve.db
  uv run python scripts/evolve_db.py sync --dry-run  # read everything, write nothing, print the counts
  uv run python scripts/evolve_db.py stats
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from evolve_config import evolve_home, expand, load_config

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, started_at TEXT, machine TEXT, window_since TEXT, window_until TEXT,
  sessions INTEGER, unknown_sessions INTEGER, redactions INTEGER, redactions_json TEXT,
  pull_failures_json TEXT, label_usd REAL, report_usd REAL
);
CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY, account TEXT, agent TEXT, machine TEXT, project TEXT,
  started_at TEXT, ended_at TEXT, day TEXT, duration_s INTEGER, active_s INTEGER,
  user_turns INTEGER, turns INTEGER, tool_calls INTEGER, file TEXT, file_size INTEGER, file_mtime REAL
);
CREATE INDEX IF NOT EXISTS sessions_acc_day ON sessions(account, day);
CREATE TABLE IF NOT EXISTS signals (
  run_id TEXT, account TEXT, id TEXT, type TEXT, title TEXT, count INTEGER, n_sessions INTEGER, sessions_json TEXT,
  PRIMARY KEY (run_id, account, id)
);
CREATE TABLE IF NOT EXISTS reports (
  date TEXT, account TEXT, run_id TEXT, window_days REAL, n_sessions INTEGER, items INTEGER, hours REAL,
  PRIMARY KEY (date, account)
);
CREATE TABLE IF NOT EXISTS items (
  report TEXT, account TEXT, id TEXT, kind TEXT, title TEXT, section TEXT, bucket TEXT,
  hours_per_week REAL, occ_per_week REAL, minutes REAL, confidence REAL, count INTEGER, n_sessions INTEGER,
  n_days INTEGER, target TEXT, json TEXT,
  PRIMARY KEY (report, account, id)
);
CREATE INDEX IF NOT EXISTS items_acc ON items(account, id);
CREATE TABLE IF NOT EXISTS decisions (
  seq INTEGER PRIMARY KEY, at TEXT, event TEXT, item_id TEXT, account TEXT, decision TEXT, note TEXT,
  source TEXT, report TEXT, title TEXT, kind TEXT, hours_per_week REAL, json TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, account TEXT, ref TEXT, summary TEXT,
  detail TEXT, source TEXT
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
"""

# run-log lines worth keeping as events; everything else in the logs is progress chatter
STAGE_LINE = re.compile(r"^=== (?P<stage>[\w-]+):.*\((?P<ts>\d{4}-\d{2}-\d{2}T[\d:]{8})\)\s*$")
LOG_LINE = re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})\S*\s+(?P<level>[A-Z]+)?\s*(?P<msg>.*)$")


def db_path(home: Path, cfg: dict | None = None) -> Path:
    p = ((cfg or {}).get("paths") or {}).get("db")
    return Path(expand(p)) if p else home / "evolve.db"


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    con.commit()  # never hold the write lock: the dashboard and a scheduled sync can open it at once
    return con


def _read_json(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _num(v):
    """minutes and confidence are {"value": ...} objects in items.json; plain numbers elsewhere."""
    if isinstance(v, dict):
        v = v.get("value")
    return float(v) if isinstance(v, int | float) else None


def _run_started(run_id: str) -> str:
    try:
        return datetime.strptime(run_id.split("-", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat()
    except ValueError:
        return ""


# ---------------------------------------------------------------- readers (files -> rows)


def read_runs(home: Path) -> list[dict]:
    runs: dict[str, dict] = {}
    for f in sorted((home / "runs").glob("*.json")):
        m = re.match(r"(.+)-(ingest|label|report)\.json$", f.name)
        d = _read_json(f)
        if not m or d is None:
            continue
        rid, part = m.groups()
        r = runs.setdefault(rid, {"run_id": rid, "started_at": _run_started(rid), "label_usd": 0.0, "report_usd": 0.0})
        if part == "ingest":
            red = d.get("redactions") or {}
            win = d.get("window") or {}
            r.update(
                machine=d.get("machine"),
                window_since=win.get("since"),
                window_until=win.get("until"),
                sessions=d.get("sessions"),
                unknown_sessions=d.get("unknown_sessions"),
                redactions=sum(red.values()),
                redactions_json=json.dumps(red),
                pull_failures_json=json.dumps(d.get("pull_failures") or {}),
            )
        else:
            r[f"{part}_usd"] = float(d.get("spent_usd") or 0)
            r[f"{part}_invocations"] = d.get("invocations") or []
    return list(runs.values())


def read_session_meta(p: Path) -> dict | None:
    """Timing and counts from a redacted session file. Turn text is read to count, never stored."""
    try:
        with p.open() as fh:
            line = fh.readline()
        s = json.loads(line)
    except (OSError, json.JSONDecodeError):
        return None
    turns = s.get("turns") or []
    started = s.get("started_at") or ""
    return {
        "session_id": s.get("session_id") or p.stem,
        "account": s.get("account"),
        "agent": s.get("agent"),
        "machine": s.get("machine"),
        "project": s.get("project"),
        "started_at": started,
        "ended_at": s.get("ended_at"),
        "day": started[:10],
        "duration_s": int(s.get("duration_s") or 0),
        "active_s": int(s.get("active_duration_s") or 0),
        "user_turns": sum(1 for t in turns if t.get("role") == "user"),
        "turns": len(turns),
        "tool_calls": sum(len(t.get("tool_calls") or []) for t in turns),
    }


def read_signals(home: Path) -> Iterable[dict]:
    for d in sorted((home / "signals").glob("*")):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.jsonl")):
            if f.name.count(".") > 1:  # owner.violations.jsonl and the like: not detector signals
                continue
            for line in f.read_text().splitlines():
                try:
                    s = json.loads(line)
                except json.JSONDecodeError:
                    continue
                yield {
                    "run_id": d.name,
                    "account": s.get("account") or f.stem,
                    "id": s.get("id"),
                    "type": s.get("type"),
                    "title": s.get("title"),
                    "count": int(s.get("count") or 0),
                    "n_sessions": int(s.get("n_sessions") or 0),
                    "sessions_json": json.dumps(s.get("sessions") or []),
                }


def read_reports(home: Path) -> Iterable[tuple[dict, list[dict]]]:
    for d in sorted((home / "reports").glob("[0-9]*")):
        for f in sorted(d.glob("*.items.json")):
            rep = _read_json(f)
            if not rep:
                continue
            rows = []
            for bucket in ("items", "accepted", "suppressed"):
                for it in rep.get(bucket) or []:
                    rows.append({**it, "_bucket": bucket})
            yield rep, rows


def read_decisions(home: Path) -> list[dict]:
    p = home / "decisions.jsonl"
    out = []
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def read_log_events(home: Path) -> Iterable[dict]:
    """Warnings, errors and stage lines from the scheduled-run logs."""
    for f in sorted((home / "logs").glob("run-*.log")):
        last_ts = None
        for line in f.read_text(errors="replace").splitlines():
            st = STAGE_LINE.match(line)
            if st:  # "=== ingest: <command>  (2026-12-10T06:12:05)"
                last_ts = st["ts"]
                yield {"at": st["ts"], "kind": "log.stage", "ref": f.name, "summary": f"Started {st['stage']}", "detail": None}
                continue
            ex = re.match(r"^=== (?P<stage>[\w-]+) exit (?P<code>\d+)", line)
            if ex and last_ts:
                kind = "log.stage" if ex["code"] == "0" else "log.error"
                yield {"at": last_ts, "kind": kind, "ref": f.name, "summary": f"{ex['stage']} exited {ex['code']}", "detail": None}
                continue
            m = LOG_LINE.match(line)
            if not m:
                continue
            msg = m["msg"].strip()
            level = (m["level"] or "").upper()
            low = msg.lower()
            if level in ("WARNING", "ERROR", "CRITICAL") or any(
                w in low for w in ("failed", "skipped", "budget", "finished", "starting", "wrote", "sent")
            ):
                yield {
                    "at": m["ts"].replace(" ", "T"),
                    "kind": "log." + (level.lower() or "info"),
                    "ref": f.name,
                    "summary": msg[:300],
                    "detail": None,
                }


# ---------------------------------------------------------------- sync


def sync(home: Path | None = None, cfg: dict | None = None, dry_run: bool = False, path: Path | None = None) -> dict:
    home = home or evolve_home()
    cfg = cfg if cfg is not None else (load_config() if (home / "config.yaml").exists() else {})
    path = path or db_path(home, cfg)
    con = sqlite3.connect(":memory:") if dry_run else connect(path)
    if dry_run:
        con.row_factory = sqlite3.Row
        con.executescript(SCHEMA)
    counts: dict[str, int] = {}
    with con:
        # runs
        runs = read_runs(home)
        con.execute("DELETE FROM runs")
        for r in runs:
            con.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["run_id"],
                    r["started_at"],
                    r.get("machine"),
                    r.get("window_since"),
                    r.get("window_until"),
                    r.get("sessions"),
                    r.get("unknown_sessions"),
                    r.get("redactions"),
                    r.get("redactions_json"),
                    r.get("pull_failures_json"),
                    r.get("label_usd", 0.0),
                    r.get("report_usd", 0.0),
                ),
            )
        counts["runs"] = len(runs)

        # sessions, incremental by size + mtime
        known = {
            row["file"]: (row["file_size"], row["file_mtime"])
            for row in con.execute("SELECT file, file_size, file_mtime FROM sessions")
        }
        # one row per session id. A session placed in an account and later re-seen as an "unknown" stub exists
        # twice on disk: the account copy wins, then the newest file, so counts don't flip between syncs.
        best: dict[str, tuple] = {}
        for f in (home / "sessions").glob("*/*/*.jsonl"):
            st = f.stat()
            rank = (f.parts[-3] != "unknown", st.st_mtime, str(f))
            if f.stem not in best or rank > best[f.stem][0]:
                best[f.stem] = (rank, f, st)
        seen, read = set(), 0
        for _, f, st in best.values():
            seen.add(str(f))
            if known.get(str(f)) == (st.st_size, st.st_mtime):
                continue
            m = read_session_meta(f)
            if not m:
                continue
            read += 1
            m["account"] = m["account"] or f.parts[-3]
            con.execute("DELETE FROM sessions WHERE session_id = ? OR file = ?", (m["session_id"], str(f)))
            con.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*m.values(), str(f), st.st_size, st.st_mtime),
            )
        for g in set(known) - seen:
            con.execute("DELETE FROM sessions WHERE file = ?", (g,))
        counts["sessions"] = con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        counts["sessions_read"] = read

        # signals
        con.execute("DELETE FROM signals")
        n = 0
        for s in read_signals(home):
            con.execute("INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?)", tuple(s.values()))
            n += 1
        counts["signals"] = n

        # reports and items
        con.execute("DELETE FROM reports")
        con.execute("DELETE FROM items")
        n = 0
        for rep, rows in read_reports(home):
            live = [r for r in rows if r["_bucket"] == "items"]
            con.execute(
                "INSERT OR REPLACE INTO reports VALUES (?,?,?,?,?,?,?)",
                (
                    rep.get("date"),
                    rep.get("account"),
                    rep.get("run_id"),
                    rep.get("window_days"),
                    rep.get("n_sessions"),
                    len(live),
                    round(sum(float(r.get("hours_per_week") or 0) for r in live), 3),
                ),
            )
            for it in rows:
                title = (it.get("draft") or {}).get("title") or it.get("title")
                con.execute(
                    "INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rep.get("date"),
                        rep.get("account"),
                        it.get("id"),
                        it.get("kind"),
                        title,
                        it.get("section"),
                        it["_bucket"],
                        it.get("hours_per_week"),
                        it.get("occ_per_week"),
                        _num(it.get("minutes")),
                        _num(it.get("confidence")),
                        it.get("count"),
                        it.get("n_sessions"),
                        it.get("n_days"),
                        (it.get("target") or {}).get("path") if isinstance(it.get("target"), dict) else None,
                        json.dumps({k: v for k, v in it.items() if k != "_bucket"}, ensure_ascii=False),
                    ),
                )
                n += 1
        counts["items"] = n

        # decisions / applies / reverts
        decs = read_decisions(home)
        con.execute("DELETE FROM decisions")
        for i, d in enumerate(decs):
            snap = d.get("snapshot") or {}
            con.execute(
                "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    i,
                    d.get("at"),
                    d.get("event"),
                    d.get("item_id"),
                    d.get("account"),
                    d.get("decision"),
                    d.get("note"),
                    d.get("source"),
                    d.get("report"),
                    snap.get("title"),
                    snap.get("kind") or d.get("kind"),
                    snap.get("hours_per_week"),
                    json.dumps(d, ensure_ascii=False),
                ),
            )
        counts["decisions"] = len(decs)

        # events: rebuild everything derived from files, keep what only the dashboard saw
        con.execute("DELETE FROM events WHERE source != 'db'")
        ev = []
        for r in runs:
            if r.get("sessions") is not None:
                fails = json.loads(r.get("pull_failures_json") or "{}")
                ev.append(
                    (
                        r["started_at"],
                        "run.ingest",
                        None,
                        r["run_id"],
                        f"Ingested {r['sessions']} sessions, {r.get('redactions') or 0} redactions"
                        + (f", couldn't reach {', '.join(fails)}" if fails else ""),
                        None,
                    )
                )
            for part in ("label", "report"):
                for inv in r.get(f"{part}_invocations") or []:
                    what = "Labelled sessions" if part == "label" else "Drafted report items"
                    ev.append((inv.get("at"), f"run.{part}", None, r["run_id"], f"{what}, ${inv.get('spent_usd', 0):.2f}", None))
        for d in decs:
            e = d.get("event") or "decision"
            if e == "decision":
                s = f"{d.get('decision', '').capitalize()}: {(d.get('snapshot') or {}).get('title') or d.get('item_id')}"
            elif e == "apply":
                s = f"Applied {d.get('item_id')} to {d.get('target_path') or ''}".strip()
            elif e == "revert":
                s = f"Reverted {d.get('item_id')} on {d.get('target_path') or ''}".strip()
            else:
                s = f"{e} {d.get('item_id') or ''}".strip()
            ev.append((d.get("at"), f"item.{e}", d.get("account"), d.get("item_id"), s, json.dumps(d, ensure_ascii=False)))
        for rep_dir in sorted((home / "reports").glob("[0-9]*")):
            idx = _read_json(rep_dir / "index.json") or {}
            total = sum(int(a.get("items") or 0) for a in idx.get("accounts") or [])
            hours = sum(float(a.get("hours") or 0) for a in idx.get("accounts") or [])
            when = _run_started(idx.get("run_id") or "") or f"{rep_dir.name}T00:00:00+00:00"
            ev.append((when, "report.written", None, rep_dir.name, f"Report {rep_dir.name}: {total} items, {hours:.1f} h/wk", None))
        for le in read_log_events(home):
            ev.append((le["at"], le["kind"], None, le["ref"], le["summary"], le["detail"]))
        con.executemany("INSERT INTO events (at, kind, account, ref, summary, detail, source) VALUES (?,?,?,?,?,?,'files')", ev)
        counts["events"] = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        con.execute("INSERT OR REPLACE INTO meta VALUES ('synced_at', ?)", (datetime.now(UTC).isoformat(),))
    con.close()
    return counts


def log_event(
    con: sqlite3.Connection, kind: str, summary: str, account: str | None = None, ref: str | None = None, detail: dict | None = None
) -> None:
    """An event only the dashboard saw (opened, filtered, decided). Kept across syncs."""
    with con:
        con.execute(
            "INSERT INTO events (at, kind, account, ref, summary, detail, source) VALUES (?,?,?,?,?,?,'db')",
            (datetime.now(UTC).isoformat(), kind, account, ref, summary[:300], json.dumps(detail) if detail else None),
        )


# ---------------------------------------------------------------- queries used by the dashboard


def bucket_key(day: str, grain: str) -> str:
    d = date.fromisoformat(day)
    if grain == "week":
        return (d - timedelta(days=d.weekday())).isoformat()  # the Monday
    if grain == "month":
        return d.strftime("%Y-%m")
    return day


PERIODS = {"day": 30, "week": 26, "month": 12}


def _next_period(key: str, grain: str) -> str:
    if grain == "month":
        y, m = map(int, key.split("-"))
        return f"{y + (m == 12)}-{1 if m == 12 else m + 1:02d}"
    return (date.fromisoformat(key) + timedelta(days=7 if grain == "week" else 1)).isoformat()


def series(con: sqlite3.Connection, grain: str, account: str | None = None, periods: int | None = None) -> list[dict]:
    """Per period: sessions started, active hours, friction signals touching sessions, model spend.

    A session's active time is spread evenly over the days it spans, so one session left open for weeks doesn't
    land all its hours on the day it started. Periods with nothing in them are kept as zeros, so the time axis is
    even."""
    periods = periods or PERIODS.get(grain, 30)
    q = "SELECT session_id, day, started_at, ended_at, active_s FROM sessions WHERE day != ''"
    args: list = []
    if account:
        q += " AND account = ?"
        args.append(account)
    rows = con.execute(q, args).fetchall()
    sess_day = {r["session_id"]: r["day"] for r in rows}
    out: dict[str, dict] = {}

    def b(day: str) -> dict:
        return out.setdefault(bucket_key(day, grain), {"sessions": 0, "active_h": 0.0, "signals": 0, "spend": 0.0})

    for r in rows:
        b(r["day"])["sessions"] += 1
        first = date.fromisoformat(r["day"])
        last = date.fromisoformat((r["ended_at"] or r["started_at"])[:10]) if (r["ended_at"] or r["started_at"]) else first
        span = max(1, (last - first).days + 1)
        per_day = (r["active_s"] or 0) / 3600 / span
        for i in range(span):
            b((first + timedelta(days=i)).isoformat())["active_h"] += per_day
    sq = "SELECT sessions_json FROM signals" + (" WHERE account = ?" if account else "")
    for s in con.execute(sq, [account] if account else []):
        for sid in json.loads(s["sessions_json"] or "[]"):
            if sid in sess_day:
                b(sess_day[sid])["signals"] += 1
    if not account:  # spend isn't split by account in the run files
        for r in con.execute("SELECT started_at, label_usd, report_usd FROM runs"):
            if r["started_at"]:
                b(r["started_at"][:10])["spend"] += (r["label_usd"] or 0) + (r["report_usd"] or 0)
    if not out:
        return []
    today = bucket_key(datetime.now(UTC).date().isoformat(), grain)
    keys, k = [], min(out)
    while k <= max(max(out), today):
        keys.append(k)
        k = _next_period(k, grain)
    keys = keys[-periods:]
    zero = {"sessions": 0, "active_h": 0.0, "signals": 0, "spend": 0.0}
    return [{"period": k, **{kk: round(v, 2) if isinstance(v, float) else v for kk, v in out.get(k, zero).items()}} for k in keys]


def latest_decisions(con: sqlite3.Connection) -> dict[str, dict]:
    """item_id -> its latest decision row and whether it's currently applied."""
    out: dict[str, dict] = {}
    for d in con.execute("SELECT * FROM decisions ORDER BY seq"):
        cur = out.setdefault(d["item_id"], {"decision": None, "applied_at": None, "reverted_at": None, "at": None})
        if d["event"] == "decision":
            cur.update(decision=d["decision"], at=d["at"], note=d["note"])
        elif d["event"] == "apply":
            cur.update(applied_at=d["at"], reverted_at=None)
        elif d["event"] == "revert":
            cur["reverted_at"] = d["at"]
    return out


def value(con: sqlite3.Connection, rate: float | None, account: str | None = None, now: datetime | None = None) -> dict:
    """Estimated value. Potential: undecided items in the latest report. Realised: applied, not reverted, counted
    from the day each was applied at the hours a week it was estimated at."""
    now = now or datetime.now(UTC)
    latest = con.execute("SELECT MAX(date) FROM reports").fetchone()[0]
    dec = latest_decisions(con)
    q = "SELECT account, id, hours_per_week FROM items WHERE report = ? AND bucket = 'items'"
    args: list = [latest]
    if account:
        q += " AND account = ?"
        args.append(account)
    pot = acc_h = 0.0
    for it in con.execute(q, args):
        d = (dec.get(it["id"]) or {}).get("decision")
        h = float(it["hours_per_week"] or 0)
        if d in (None, "later"):
            pot += h
        elif d == "accept":
            acc_h += h
    realised_h = live_h = 0.0
    applied = []
    for item_id, d in dec.items():
        if not d["applied_at"] or d["reverted_at"]:
            continue
        row = con.execute(
            "SELECT account, title, hours_per_week FROM items WHERE id = ? ORDER BY report DESC LIMIT 1", (item_id,)
        ).fetchone()
        snap = con.execute(
            "SELECT account, title, hours_per_week FROM decisions"
            " WHERE item_id = ? AND event = 'decision' ORDER BY seq DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        src = row or snap
        if not src or (account and src["account"] != account):
            continue
        h = float(src["hours_per_week"] or 0)
        weeks = max(0.0, (now - datetime.fromisoformat(d["applied_at"])).total_seconds() / (7 * 86400))
        live_h += h
        realised_h += h * weeks
        applied.append({"id": item_id, "account": src["account"], "title": src["title"], "hours_per_week": h, "weeks": weeks})
    money = (lambda h: round(h * rate, 2)) if rate else (lambda h: None)
    return {
        "rate": rate,
        "report": latest,
        "potential_h_wk": round(pot, 2),
        "accepted_h_wk": round(acc_h, 2),
        "live_h_wk": round(live_h, 2),
        "realised_h": round(realised_h, 2),
        "potential_usd_month": money(pot * 52 / 12),
        "accepted_usd_month": money(acc_h * 52 / 12),
        "live_usd_month": money(live_h * 52 / 12),
        "realised_usd": money(realised_h),
        "applied": applied,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["sync", "stats"])
    ap.add_argument("--dry-run", action="store_true", help="read everything, write nothing")
    a = ap.parse_args(argv)
    home = evolve_home()
    if a.cmd == "sync":
        c = sync(home, dry_run=a.dry_run)
        print(("would hold: " if a.dry_run else f"{db_path(home)}: ") + ", ".join(f"{k} {v}" for k, v in c.items()))
        return 0
    p = db_path(home)
    if not p.exists():
        print(f"no database at {p}; run `evolve_db.py sync`", file=sys.stderr)
        return 1
    con = connect(p)
    for t in ("runs", "sessions", "signals", "reports", "items", "decisions", "events"):
        print(f"{t:10} {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}")
    print("synced_at ", (con.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone() or ["never"])[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
