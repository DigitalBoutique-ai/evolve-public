import argparse
import json
import plistlib
import subprocess
from datetime import datetime
from pathlib import Path

import hot_reminder
import notify as nt
import pipeline
import pytest
import report
import schedule
from test_report import _rargs, rworld  # noqa: F401  (fixture)

# ---------------------------------------------------------------- slots and state


def test_last_slot_and_due():
    thu_7am = datetime(2026, 12, 3, 7, 0)  # a Thursday
    assert pipeline.last_slot(thu_7am, ["Mon", "Thu"], "06:12") == datetime(2026, 12, 3, 6, 12)
    thu_5am = datetime(2026, 12, 3, 5, 0)
    assert pipeline.last_slot(thu_5am, ["Mon", "Thu"], "06:12") == datetime(2026, 11, 30, 6, 12)  # Monday's
    slot = datetime(2026, 12, 3, 6, 12)
    assert pipeline.is_due({}, slot)
    assert not pipeline.is_due({"last_success_slot": slot.isoformat()}, slot)
    assert pipeline.is_due({"last_success_slot": datetime(2026, 11, 30, 6, 12).isoformat()}, slot)  # missed: catch up


@pytest.fixture
def pworld(rworld, monkeypatch):  # noqa: F811
    evolve, cfg, calls = rworld
    report.build(_rargs(cfg))
    sent, notes = [], []
    monkeypatch.setattr(nt, "send_email", lambda subject, body, c, dry_run=False: sent.append((subject, body)) or "sent")
    monkeypatch.setattr(nt, "notify", lambda title, msg, path=None, c=None, dry_run=False: notes.append((title, msg, path)))
    return evolve, cfg, sent, notes


def _pargs(cfg, **kw):
    base = dict(if_due=True, force=False, no_pull=False, skip_email=False, dry_run=False, config=str(cfg))
    return argparse.Namespace(**{**base, **kw})


def test_pipeline_success_advances_state_and_notifies(pworld):
    evolve, cfg, sent, notes = pworld
    ran = []

    def runner(name, argv, logf, env):
        ran.append((name, argv, env.get("PYTHONUNBUFFERED")))
        return 2 if name == "label" else 0  # label stopped at its budget: the run goes on

    now = datetime(2026, 12, 3, 7, 0)
    res = pipeline.run(_pargs(cfg), runner=runner, now=now)
    assert res["ok"] and [r[0] for r in ran] == ["ingest", "detect", "inventory", "label", "report"]
    assert "--pull" in ran[0][1] and "--partial" in ran[3][1] and "--yes" in ran[4][1]
    assert sent and notes[-1][0] == "evolve report ready" and notes[-1][2].endswith("index.html")
    assert any("budget" in w for w in res["warnings"])
    assert (evolve / "evolve.db").exists()  # the dashboard's database is refreshed by every run
    st = pipeline.load_state(evolve)
    assert st["last_success_slot"] == "2026-12-03T06:12:00" and st["last_status"] == "ok"
    # the same slot again: not due, nothing runs
    ran.clear()
    res = pipeline.run(_pargs(cfg), runner=runner, now=datetime(2026, 12, 3, 9, 0))
    assert res["skipped"] == "not due" and not ran
    # the next run reads from the last success, so ingest's own state never decides the window
    res = pipeline.run(_pargs(cfg, force=True), runner=runner, now=datetime(2026, 12, 4, 9, 0))
    assert ran[0][1][ran[0][1].index("--since") + 1] == "2026-12-03"


def test_pipeline_failure_names_the_stage_and_keeps_state(pworld):
    evolve, cfg, sent, notes = pworld
    pipeline.save_state(evolve, {"last_success_slot": "2026-11-30T06:12:00", "last_success_at": "2026-11-30T06:20:00"})
    res = pipeline.run(_pargs(cfg), runner=lambda name, *a: 1 if name == "detect" else 0, now=datetime(2026, 12, 3, 7, 0))
    assert res["failed"] == "detect" and not res["ok"] and not sent
    assert notes[-1][0] == "evolve: detect failed" and res["log"] in notes[-1][1]
    st = pipeline.load_state(evolve)
    assert st["last_success_slot"] == "2026-11-30T06:12:00" and st["last_failure"]["stage"] == "detect"
    assert pipeline.is_due(st, datetime(2026, 12, 3, 6, 12))  # retried at the next start


def test_pipeline_lock_blocks_a_second_run(pworld, tmp_path):
    evolve, cfg, sent, notes = pworld
    (evolve / "pipeline.lock").write_text(str(subprocess.os.getpid()))  # a live pid: this test process
    with pytest.raises(RuntimeError, match="in progress"):
        pipeline.run(_pargs(cfg, force=True), runner=lambda *a: 0, now=datetime(2026, 12, 3, 7, 0))
    (evolve / "pipeline.lock").write_text("999999")  # stale
    assert pipeline.run(_pargs(cfg, force=True), runner=lambda *a: 0, now=datetime(2026, 12, 3, 7, 0))["ok"]


def test_pipeline_dry_run_runs_nothing(pworld):
    evolve, cfg, sent, notes = pworld
    res = pipeline.run(_pargs(cfg, dry_run=True), runner=lambda *a: pytest.fail("ran"), now=datetime(2026, 12, 3, 7, 0))
    assert len(res["plan"]) == 5 and not sent and not notes and not pipeline.state_path(evolve).exists()


# ---------------------------------------------------------------- email and notification


def test_email_is_titles_hours_and_counts_only(rworld):  # noqa: F811
    evolve, cfg, calls = rworld
    report.build(_rargs(cfg))
    c = json.loads(Path(cfg).read_text())
    s = nt.summary(evolve, c)
    subject, body = nt.email_text(s, c)
    assert len(s["top"]) <= 5 and set(s["counts"]) == {"ana", "acme"}
    assert "DRAFT" in body and "hours/week" in body
    # no evidence or quotes from either account, only titles
    for leak in ("wrong branch", "roladex", "Deployed to production", "resume"):
        assert leak not in body
    assert subject.startswith("evolve: ")


def test_send_email_transports(monkeypatch):
    cfg = {"email": {"to": ["a@example.com"], "transport": "smtp", "smtp_host": "smtp.example.com", "smtp_user": "u",
                     "keychain_service": "evolve-smtp"}}  # fmt: skip
    monkeypatch.setattr(nt, "keychain_password", lambda svc, acct: None)
    assert nt.send_email("s", "b", cfg).startswith("skipped: no password")
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["host"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def starttls(self, context=None):
            sent["tls"] = context

        def login(self, u, p):
            sent["login"] = (u, p)

        def send_message(self, m):
            sent["msg"] = m

    monkeypatch.setattr(nt, "keychain_password", lambda svc, acct: "pw")
    monkeypatch.setattr(nt.smtplib, "SMTP", FakeSMTP)
    assert nt.send_email("subj", "body", cfg) == "sent"
    assert sent["tls"].verify_mode == nt.ssl.CERT_REQUIRED and sent["tls"].check_hostname  # never log in unverified
    assert sent["login"] == ("u", "pw") and sent["msg"]["To"] == "a@example.com"
    runs = []
    monkeypatch.setattr(nt.subprocess, "run", lambda c, **k: runs.append(c) or subprocess.CompletedProcess(c, 0, "", ""))
    cfg["email"]["transport"] = "mail_app"
    assert nt.send_email("subj", "body", cfg) == "sent"
    assert runs[-1][0] == "osascript" and runs[-1][-1] == "a@example.com" and runs[-1][3:5] == ["subj", "body"]
    assert nt.send_email("s", "b", {"email": {"to": []}}).startswith("skipped")
    assert nt.send_email("s", "b", cfg, dry_run=True).startswith("dry run")


def test_notification_escapes_and_offers_a_click_through(monkeypatch):
    monkeypatch.setattr(nt.shutil, "which", lambda t: None)
    calls = nt.notify('Say "hi"', "a\\b", "/tmp/x/index.html", {}, dry_run=True)
    assert calls[0][0] == "osascript" and 'display notification "a\\\\b" with title "Say \\"hi\\""' in calls[0][2]
    assert "Open" in calls[1][2] and "/tmp/x/index.html" in calls[1][2]
    assert len(nt.notify("t", "m", "/p", {"notify": {"dialog": False}}, dry_run=True)) == 1
    monkeypatch.setattr(nt.shutil, "which", lambda t: "/opt/homebrew/bin/terminal-notifier")
    calls = nt.notify("t", "m", "/tmp/x/index.html", {}, dry_run=True)
    assert calls == [["/opt/homebrew/bin/terminal-notifier", "-title", "t", "-message", "m", "-open",
                      Path("/tmp/x/index.html").resolve().as_uri(), "-group", "evolve"]]  # fmt: skip


# ---------------------------------------------------------------- HOT reminder and launchd


def test_hot_reminder_lists_unrun_prompts_and_drops_run_ones(tmp_path, monkeypatch):
    evolve = tmp_path / "evolve"
    evolve.mkdir()
    monkeypatch.setenv("EVOLVE_HOME", str(evolve))
    hot = tmp_path / "HOT"
    (hot / "app").mkdir(parents=True)
    (hot / "app" / "a.md").write_text("x")
    (evolve / "hot.json").write_text(json.dumps([{"item_id": "1", "path": str(hot / "app" / "a.md"), "title": "A"},
                                                 {"item_id": "2", "path": str(hot / "app" / "b.md"), "title": "B"}]))  # fmt: skip
    cfg = tmp_path / "c.yaml"
    cfg.write_text(json.dumps({"machines": {}, "paths": {"hot_folder": str(hot)}}))
    notes = []
    monkeypatch.setattr(nt, "notify", lambda *a, **k: notes.append(a))
    assert hot_reminder.main(["--config", str(cfg)]) == 0
    assert "1 evolve build prompt not yet run: app/a.md" in notes[0][1] and notes[0][2] == str(hot)
    assert [i["item_id"] for i in json.loads((evolve / "hot.json").read_text())] == ["1"]
    (hot / "app" / "a.md").unlink()  # moved to _done
    notes.clear()
    assert hot_reminder.main(["--config", str(cfg)]) == 0 and not notes


def test_schedule_renders_and_installs(tmp_path, monkeypatch):
    cfg = {"machines": {}, "schedule": {"days": ["Mon", "Thu"], "time": "06:12", "claude_config_dir": "~/.claude-work"}}
    d = plistlib.loads(schedule.render("com.dbai.evolve", cfg))
    assert d["StartCalendarInterval"] == [{"Weekday": 1, "Hour": 6, "Minute": 12}, {"Weekday": 4, "Hour": 6, "Minute": 12}]
    assert d["RunAtLoad"] is True and d["ProgramArguments"][-2:] == [str(schedule.REPO / "scripts" / "pipeline.py"), "--if-due"]
    assert d["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"].endswith("/.claude-work")
    assert "__" not in json.dumps(d)
    sun = plistlib.loads(schedule.render("com.dbai.evolve", {"machines": {}, "schedule": {"days": ["Sun"], "time": "07:05"}}))
    assert sun["StartCalendarInterval"] == [{"Weekday": 0, "Hour": 7, "Minute": 5}]
    r = plistlib.loads(schedule.render("com.dbai.evolve.hot-reminder", cfg))
    assert r["StartCalendarInterval"] == {"Hour": 4, "Minute": 0}
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("EVOLVE_LAUNCH_AGENTS", str(agents))
    calls = []
    monkeypatch.setattr(
        schedule, "launchctl", lambda *a: calls.append(a) or subprocess.CompletedProcess(a, 1 if a[0] == "print" else 0)
    )
    schedule.install(cfg, yes=False, dry_run=True)
    assert not agents.exists() and not calls
    monkeypatch.setattr(schedule.sys.stdin, "isatty", lambda: False)
    with pytest.raises(PermissionError):
        schedule.install(cfg, yes=False, dry_run=False)
    schedule.install(cfg, yes=True, dry_run=False)
    assert (agents / "com.dbai.evolve.plist").exists() and ("bootstrap", f"gui/{subprocess.os.getuid()}",
                                                               str(agents / "com.dbai.evolve.plist")) in calls  # fmt: skip
    cfg["machines"] = {"other": {"primary": True, "hostname": "nope"}}
    with pytest.raises(RuntimeError, match="not the primary"):
        schedule.install(cfg, yes=True, dry_run=False)


def test_pull_sends_rsync_an_absolute_remote_path(tmp_path, monkeypatch):
    """Homebrew rsync 3.x (first on launchd's PATH) quotes remote args, so "~" would reach the other Mac literally."""
    import ingest

    monkeypatch.setattr(
        ingest, "_ssh", lambda host, cmd, timeout=60: subprocess.CompletedProcess(cmd, 0, "projects/a/s.jsonl\n__REAL__ /x\n", "")
    )
    seen = []
    monkeypatch.setattr(
        ingest.subprocess, "run", lambda argv, **k: seen.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
    )
    m = {"ssh_host": "kate-lan", "home": "/Users/kate", "sources": [{"agent": "claude", "path": "~/.claude"}]}
    ingest.pull_machine("kate", m, datetime(2026, 11, 20).astimezone(), tmp_path)
    assert seen[0][-2] == "kate-lan:/Users/kate/.claude/"


def test_pipeline_names_an_unreachable_machine_in_the_notification(pworld):
    evolve, cfg, sent, notes = pworld

    def runner(name, argv, logf, env):
        if name == "ingest":
            (evolve / "pull-state.json").write_text(json.dumps({"laptop": {"ok": False}, "studio": {"ok": True}}))
        return 0

    res = pipeline.run(_pargs(cfg, force=True), runner=runner, now=datetime(2026, 12, 7, 7, 0))
    assert res["ok"] and res["warnings"] == ["couldn't reach laptop; caught up next run"]
    assert "couldn't reach laptop" in notes[-1][1]
