"""The local database and the dashboard over it."""

import json
import re
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import dashboard as dash
import evolve_db as edb
import pytest

SECRET_TITLE = "Beta-only rule about invoices"


def _session(home: Path, account: str, sid: str, start: str, end: str, active_s: int) -> None:
    p = home / "sessions" / account / "claude" / f"{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "session_id": sid,
        "agent": "claude",
        "account": account,
        "machine": "box",
        "project": "app",
        "started_at": start,
        "ended_at": end,
        "duration_s": 999,
        "active_duration_s": active_s,
        "turns": [{"role": "user", "text": "raw text that must not reach the db", "tool_calls": [{"name": "Bash"}]}],
    }
    p.write_text(json.dumps(rec) + "\n")


def _item(iid: str, account: str, title: str, hours: float) -> dict:
    return {
        "id": iid,
        "kind": "rule",
        "account": account,
        "title": title,
        "count": 3,
        "n_sessions": 2,
        "n_days": 2,
        "section": "Keeps getting this wrong",
        "hours_per_week": hours,
        "occ_per_week": 2.0,
        "minutes": {"value": 10.0, "basis": "measured"},
        "confidence": {"value": 0.8},
        "draft": {"title": title, "why": "because"},
        "quotes": [{"pair": [{"who": "You", "text": "no, staging"}]}],
        "resume_cmds": ["cd /x && claude --resume s1"],
        "signals": [{"type": "correction", "key": "k", "count": 3}],
    }


@pytest.fixture
def ehome(tmp_path, monkeypatch):
    home = tmp_path / "evolve"
    monkeypatch.setenv("EVOLVE_HOME", str(home))
    run = "20261210T141205Z-abc123"
    (home / "runs").mkdir(parents=True)
    (home / "runs" / f"{run}-ingest.json").write_text(
        json.dumps(
            {"run_id": run, "machine": "box", "sessions": 3, "redactions": {"email": 4, "phone": 1}, "pull_failures": {"m2": "x"}}
        )
    )
    (home / "runs" / f"{run}-label.json").write_text(
        json.dumps({"spent_usd": 1.5, "invocations": [{"at": "2026-12-10T14:20:00+00:00", "spent_usd": 1.5}]})
    )
    _session(home, "owner", "s1", "2026-12-01T10:00:00+00:00", "2026-12-03T10:00:00+00:00", 3 * 3600)  # spans 3 days
    _session(home, "owner", "s2", "2026-12-08T10:00:00+00:00", "2026-12-08T11:00:00+00:00", 1800)
    _session(home, "beta", "s3", "2026-12-09T10:00:00+00:00", "2026-12-09T11:00:00+00:00", 600)
    (home / "signals" / run).mkdir(parents=True)
    (home / "signals" / run / "owner.jsonl").write_text(
        json.dumps({"id": "g1", "type": "correction", "account": "owner", "count": 2, "sessions": ["s1", "s2"]}) + "\n"
    )
    rep = home / "reports" / "2026-12-10"
    rep.mkdir(parents=True)
    for acc, items in {
        "owner": [_item("aaa111", "owner", "Deploy to staging first", 2.0)],
        "beta": [_item("bbb222", "beta", SECRET_TITLE, 1.0)],
    }.items():
        (rep / f"{acc}.items.json").write_text(
            json.dumps(
                {
                    "account": acc,
                    "date": "2026-12-10",
                    "run_id": run,
                    "window_days": 3,
                    "n_sessions": 2,
                    "items": items,
                    "accepted": [],
                    "suppressed": [],
                }
            )
        )
    (rep / "index.json").write_text(
        json.dumps({"date": "2026-12-10", "run_id": run, "accounts": [{"account": "owner", "items": 1, "hours": 2.0}]})
    )
    applied_at = (datetime.now(UTC) - timedelta(weeks=2)).isoformat()
    rows = [
        {
            "event": "decision",
            "item_id": "aaa111",
            "account": "owner",
            "decision": "accept",
            "at": "2026-12-10T15:00:00+00:00",
            "snapshot": {"title": "Deploy to staging first", "hours_per_week": 2.0},
        },
        {
            "event": "decision",
            "item_id": "bbb222",
            "account": "beta",
            "decision": "later",
            "at": "2026-12-10T15:05:00+00:00",
            "snapshot": {"title": SECRET_TITLE},
        },
        {"event": "apply", "item_id": "aaa111", "account": "owner", "at": applied_at, "target_path": "/x/CLAUDE.md"},
    ]
    (home / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (home / "logs").mkdir()
    (home / "logs" / "run-20261210T061205.log").write_text(
        "=== ingest: python ingest.py  (2026-12-10T06:12:05)\n"
        "2026-12-10 06:12:07,100 WARNING pull from m2 failed, skipped this run\n"
        "=== ingest exit 0\n"
    )
    return home


def test_sync_builds_every_table_and_keeps_no_transcript_text(ehome):
    c = edb.sync(ehome, {})
    assert c["runs"] == 1 and c["sessions"] == 3 and c["signals"] == 1 and c["items"] == 2 and c["decisions"] == 3
    con = edb.connect(ehome / "evolve.db")
    r = con.execute("SELECT * FROM runs").fetchone()
    assert r["redactions"] == 5 and r["label_usd"] == 1.5 and "m2" in r["pull_failures_json"]
    it = con.execute("SELECT * FROM items WHERE id='aaa111'").fetchone()
    assert it["minutes"] == 10.0 and it["confidence"] == 0.8  # unwrapped from {"value": ...}
    kinds = {e["kind"] for e in con.execute("SELECT kind FROM events")}
    assert {"run.ingest", "run.label", "item.decision", "item.apply", "report.written", "log.stage", "log.warning"} <= kinds
    dump = b"".join(Path(p).read_bytes() for p in ehome.glob("evolve.db*"))
    assert b"must not reach the db" not in dump


def test_sync_is_incremental_and_keeps_dashboard_events(ehome):
    edb.sync(ehome, {})
    con = edb.connect(ehome / "evolve.db")
    edb.log_event(con, "dashboard.opened", "opened")
    c = edb.sync(ehome, {})
    assert c["sessions_read"] == 0  # nothing changed on disk
    assert con.execute("SELECT COUNT(*) FROM events WHERE kind='dashboard.opened'").fetchone()[0] == 1
    (ehome / "sessions" / "owner" / "claude" / "s2.jsonl").unlink()
    assert edb.sync(ehome, {})["sessions"] == 2


def test_a_session_seen_twice_keeps_its_account_copy(ehome):
    _session(ehome, "unknown", "s1", "2026-12-01T10:00:00+00:00", "2026-12-01T10:05:00+00:00", 60)  # newer stub
    edb.sync(ehome, {})
    con = edb.connect(ehome / "evolve.db")
    rows = con.execute("SELECT account, active_s FROM sessions WHERE session_id='s1'").fetchall()
    assert [tuple(r) for r in rows] == [("owner", 3 * 3600)]
    assert edb.sync(ehome, {})["sessions_read"] == 0


def test_sync_dry_run_writes_nothing(ehome):
    edb.sync(ehome, {}, dry_run=True)
    assert not (ehome / "evolve.db").exists()


def test_series_spreads_long_sessions_and_fills_gaps(ehome):
    edb.sync(ehome, {})
    con = edb.connect(ehome / "evolve.db")
    days = {r["period"]: r for r in edb.series(con, "day", "owner")}
    assert days["2026-12-01"]["active_h"] == pytest.approx(1.0) and days["2026-12-03"]["active_h"] == pytest.approx(1.0)
    assert days["2026-12-01"]["sessions"] == 1 and days["2026-12-02"]["sessions"] == 0
    assert days["2026-12-05"]["active_h"] == 0  # an empty day is still on the axis
    weeks = edb.series(con, "week")
    assert all(edb.bucket_key(w["period"], "week") == w["period"] for w in weeks)
    assert sum(w["spend"] for w in weeks) == pytest.approx(1.5)
    assert edb.series(con, "month")[0]["period"] == "2026-12"


def test_value_counts_live_fixes_and_waiting_items(ehome):
    edb.sync(ehome, {})
    con = edb.connect(ehome / "evolve.db")
    v = edb.value(con, 100)
    assert v["live_h_wk"] == 2.0 and v["potential_h_wk"] == 1.0  # owner's is applied; beta's is waiting
    assert v["realised_h"] == pytest.approx(4.0, abs=0.05)  # 2 h/wk for 2 weeks
    assert v["realised_usd"] == pytest.approx(400, abs=5)
    assert edb.value(con, None)["realised_usd"] is None
    assert edb.value(con, 100, "beta")["live_h_wk"] == 0


@pytest.fixture
def server(ehome):
    edb.sync(ehome, {})
    srv, url = dash.make_server(ehome, {"value": {"hourly_rate_usd": 100}}, ehome / "evolve.db", dry_run=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield url
    srv.shutdown()


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


def _post(url: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_dashboard_pages_and_walls(server, ehome):
    for p in [
        "",
        "?grain=day&metric=spend",
        "runs",
        "runs/20261210T141205Z-abc123",
        "log",
        "log?period=2026-12-08&grain=week",
        "a/owner",
        "a/owner/item/aaa111",
    ]:
        assert _get(server + p)[0] == 200, p
    assert _get(server.rsplit("/", 2)[0] + "/wrongtoken/")[0] == 404
    assert _get(server + "a/owner/item/bbb222")[0] == 404  # beta's item can't be opened from owner's pages
    assert _get(server + "a/nobody")[0] == 404
    _, over = _get(server)
    _, log = _get(server + "log")
    assert SECRET_TITLE not in over and SECRET_TITLE not in log  # all-account pages: counts only
    _, exo = _get(server + "a/beta")
    assert SECRET_TITLE in exo
    _, own = _get(server + "a/owner")
    assert SECRET_TITLE not in own
    _, item = _get(server + "a/owner/item/aaa111")
    assert "no, staging" in item and "claude --resume s1" in item and "$867" in item  # 2 h/wk × $100 × 52/12


def test_dashboard_decide_respects_walls_and_dry_run(server, ehome):
    before = (ehome / "decisions.jsonl").read_text()
    code, j = _post(server + "decide", {"item_id": "bbb222", "account": "beta", "decision": "later"})
    assert code == 200 and j["dry_run"] is True
    assert _post(server + "decide", {"item_id": "bbb222", "account": "owner", "decision": "accept"})[0] == 403
    assert _post(server + "decide", {"item_id": "bbb222", "account": "beta", "decision": "maybe"})[0] == 400
    assert (ehome / "decisions.jsonl").read_text() == before


def test_no_purple_in_the_dashboard():
    for hexc in re.findall(r"#([0-9a-fA-F]{6})\b", dash.CSS):
        r, g, b = (int(hexc[i : i + 2], 16) for i in (0, 2, 4))
        assert not (b > g + 30 and r > g + 30), f"#{hexc} reads as purple/magenta"
