#!/usr/bin/env python3
"""evolve notify: the macOS notification and the summary email.

The email lists the top items across all accounts with titles and hours saved only (no quotes, no evidence), plus
per-account counts, so client text never leaves in email. Titles pass through the redactor again before sending.

  uv run python scripts/notify.py --dry-run        # print the notification and the email, send nothing
  uv run python scripts/notify.py --email          # send the summary email for the newest report
"""

from __future__ import annotations

import argparse
import json
import shutil
import smtplib
import ssl
import subprocess
import sys
from email.message import EmailMessage
from pathlib import Path

import decisions as dec
from evolve_config import evolve_home, load_config
from redact import Redactor
from report import Expander


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------- macOS notification


def _osa_str(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify(title: str, message: str, open_path: str | None = None, cfg: dict | None = None, dry_run: bool = False) -> list:
    """A notification through osascript. osascript notifications can't be clicked, so when a click-through is wanted
    terminal-notifier is used if installed, else a dialog with an Open button (notify.dialog, on by default)."""
    cfg = cfg or {}
    calls: list[list[str]] = []
    tn = shutil.which("terminal-notifier")
    if open_path and tn:
        calls.append([tn, "-title", title, "-message", message, "-open", Path(open_path).resolve().as_uri(), "-group", "evolve"])
    else:
        calls.append(["osascript", "-e", f"display notification {_osa_str(message)} with title {_osa_str(title)}"])
        if open_path and (cfg.get("notify") or {}).get("dialog", True):
            script = (
                f'set r to display dialog {_osa_str(message)} with title {_osa_str(title)} buttons {{"Later", "Open"}} '
                f'default button "Open" giving up after 43200\n'
                f'if button returned of r is "Open" then do shell script "open " & quoted form of {_osa_str(open_path)}'
            )
            calls.append(["osascript", "-e", script])
    if dry_run:
        for c in calls:
            log("[dry-run] " + " ".join(c[:4]) + " …")
        return calls
    for c in calls:
        if c[0] == "osascript" and "display dialog" in c[-1]:
            subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)  # don't block the run
        else:
            subprocess.run(c, capture_output=True, timeout=30, check=False)
    return calls


# ---------------------------------------------------------------- summary email


def summary(home: Path, cfg: dict, report_dir: Path | None = None, top: int = 5) -> dict:
    """Top items across accounts, titles and hours only; per-account counts."""
    report_dir = report_dir or (dec.report_dirs(home) or [None])[0]
    if report_dir is None:
        raise LookupError("no report yet")
    red = Redactor.from_config(cfg)
    items, counts = [], {}
    for f in sorted(report_dir.glob("*.items.json")):
        rep = json.loads(f.read_text())
        acc = rep["account"]
        weak = float(((cfg.get("report") or {}).get("weak_confidence")) or 0.4)
        strong = [i for i in rep["items"] if i["confidence"]["value"] >= weak]
        counts[acc] = {
            "items": len(strong),
            "hours": round(sum(i["hours_per_week"] for i in strong), 2),
            "accepted_waiting": len(rep.get("accepted", [])),
        }
        for i in strong:
            title = (i.get("draft") or {}).get("title") or i["title"]
            items.append(
                {
                    "account": acc,
                    "id": i["id"],
                    "title": red.redact(title),
                    "hours": i["hours_per_week"],
                    "section": i.get("section", ""),
                }
            )
    items.sort(key=lambda i: -i["hours"])
    return {"date": report_dir.name, "dir": str(report_dir), "top": items[:top], "counts": counts}


def email_text(s: dict, cfg: dict) -> tuple[str, str]:
    x = Expander((cfg.get("report") or {}).get("acronyms"))
    total = sum(c["hours"] for c in s["counts"].values())
    subject = f"evolve: {sum(c['items'] for c in s['counts'].values())} findings, about {total:.1f} hours/week ({s['date']})"
    lines = [
        x(
            f"evolve found these for the week ending {s['date']}. Titles and hours only: open the report on the "
            "primary Mac for evidence and to accept or reject."
        ),
        "",
        "Top items:",
    ]
    for n, i in enumerate(s["top"], 1):
        lines.append(f"{n}. {x(i['title'])} ({i['account']}, about {i['hours']:.2f} hours/week, {i['section']}, id {i['id']})")
    if not s["top"]:
        lines.append("None above the confidence bar this run.")
    lines += ["", "By account (counts only):"]
    for acc, c in s["counts"].items():
        lines.append(
            f"- {acc}: {c['items']} item{'' if c['items'] == 1 else 's'}, about {c['hours']:.1f} hours/week, "
            f"{c['accepted_waiting']} accepted and waiting to apply"
        )
    lines += ["", f"Report: {s['dir']}/index.html", "Serve it with buttons: uv run python ~/Code/evolve/scripts/serve.py --open"]
    return subject, "\n".join(lines) + "\n"


def keychain_password(service: str, account: str | None) -> str | None:
    cmd = ["security", "find-generic-password", "-s", service, "-w"] + (["-a", account] if account else [])
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def send_email(subject: str, body: str, cfg: dict, dry_run: bool = False) -> str:
    """→ 'sent', 'skipped: <why>' or raises. transport: smtp (password in Keychain) | mail_app (macOS Mail, using the
    account already signed in there) | none."""
    e = cfg.get("email") or {}
    to = [a for a in (e.get("to") or []) if a]
    transport = e.get("transport") or ("smtp" if e.get("smtp_host") else "none")
    if not to or transport == "none":
        return "skipped: email not configured (email.to / email.transport)"
    if dry_run:
        return f"dry run: would send via {transport} to {len(to)} recipients"
    if transport == "smtp":
        if not (e.get("smtp_host") and e.get("smtp_user")):
            return "skipped: smtp_host / smtp_user not set"
        pw = keychain_password(e.get("keychain_service") or "evolve-smtp", e.get("smtp_user"))
        if not pw:
            return f"skipped: no password in Keychain item {e.get('keychain_service') or 'evolve-smtp'}"
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, e.get("from") or e["smtp_user"], ", ".join(to)
        msg.set_content(body)
        with smtplib.SMTP(e["smtp_host"], int(e.get("smtp_port") or 587), timeout=30) as s:
            s.starttls(context=ssl.create_default_context())  # verify the certificate and hostname before login
            s.login(e["smtp_user"], pw)
            s.send_message(msg)
        return "sent"
    if transport == "mail_app":
        script = """on run argv
    set subj to item 1 of argv
    set bod to item 2 of argv
    set sndr to item 3 of argv
    tell application "Mail"
        set m to make new outgoing message with properties {subject:subj, content:bod, visible:false}
        if sndr is not "" then set sender of m to sndr
        tell m
            repeat with i from 4 to count of argv
                make new to recipient at end of to recipients with properties {address:(item i of argv)}
            end repeat
        end tell
        send m
    end tell
end run"""
        r = subprocess.run(
            ["osascript", "-e", script, subject, body, e.get("from") or "", *to],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if r.returncode != 0:
            raise RuntimeError(f"Mail.app send failed: {r.stderr.strip()[:300]}")
        return "sent"
    raise ValueError(f"unknown email.transport {transport}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--email", action="store_true", help="send the summary email")
    ap.add_argument("--notify", action="store_true", help="show the notification")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    home = evolve_home()
    s = summary(home, cfg)
    subject, body = email_text(s, cfg)
    if args.dry_run or not (args.email or args.notify):
        print(f"Subject: {subject}\n\n{body}")
    if args.notify or args.dry_run:
        notify("evolve report ready", subject.removeprefix("evolve: "), str(Path(s["dir"]) / "index.html"), cfg, args.dry_run)
    if args.email or args.dry_run:
        print(send_email(subject, body, cfg, args.dry_run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
