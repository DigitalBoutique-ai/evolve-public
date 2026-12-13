import argparse
import colorsys
import json
import os
import re
import stat
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import decisions as dec
import detect
import inventory
import pytest
import report
import serve
from planted import SECRETS
from recs import PASTED, RUN, record, tc, turn, write_world

SECRET = SECRETS["STRIPE_KEY"]
ACME_ONLY = (
    "Acme context: the roladex lives in the shared drive under clients, billing runs on the first business day, the "
    "invoice template is the blue one, and never email a client before the draft is reviewed by a second person."
)


def S(**kw) -> dict:
    return {**report.DEFAULTS, **kw}


# ---------------------------------------------------------------- measuring and ranking


def test_unit_minutes_measured_and_capped():
    rec = record("a", "ana", [turn("assistant", 0, "done"), turn("user", 4, "no, wrong file"), turn("assistant", 5, "fixed"),
                              turn("user", 9, "ok"), turn("assistant", 60, "x"), turn("user", 200, "y")])  # fmt: skip
    # a correction runs from the wrong turn to the next time the person gets control back
    assert report.unit_minutes("correction", {"assistant_turn": 0, "turn": 1}, rec, 15) == 9
    assert report.unit_minutes("correction", {"assistant_turn": 4, "turn": 4}, rec, 15) == 15  # capped
    assert report.unit_minutes("tool_friction", {"turn": 1}, rec, 15) == 1
    assert report.unit_minutes("revert", {"turn": 1}, rec, 15) is None
    m = report.minutes("revert", [{"session_id": "a", "turn": 1}], {"a": rec}, S())
    assert m == {"value": 5.0, "basis": "default", "n": 0}


def test_confidence_and_agreement():
    labels = {"a": {"friction": [{"type": "misunderstood"}]}, "b": {"friction": []}}
    agree = report.agreement(["a", "b", "c"], labels, {"misunderstood"})
    assert agree == (0.5, "1 of 2 labelled sessions agree")
    assert report.agreement(["c"], labels, {"misunderstood"})[0] == 0.5  # nothing labelled: neutral
    c = report.confidence(10, ["a", "b", "c", "d", "e"], 3, (1.0, "x"), scheduled=False)
    assert c["value"] == 1.0
    c2 = report.confidence(1, ["a"], 1, (0.0, "x"), scheduled=False)
    assert c2["value"] == round(0.3 * 0.2 + 0.2 / 3 + 0.2 * 0.1, 2)
    assert report.confidence(10, ["a"] * 5, 3, (1.0, "x"), scheduled=True)["value"] == 0.5


def test_item_ids_are_stable_and_per_account():
    a = report.item_id("rule", "ana", "correction\x1fapp")
    assert a == report.item_id("rule", "ana", "correction\x1fapp")
    assert a != report.item_id("rule", "acme", "correction\x1fapp")
    assert a != report.item_id("rule_fix", "ana", "correction\x1fapp")


def _it(id_, kind, hours, sessions=("s",), count=1, conf=0.9):
    return {"id": id_, "kind": kind, "hours_per_week": hours, "sessions": list(sessions), "count": count,
            "confidence": {"value": conf}, "signals": [], "facts": {}, "title": id_}  # fmt: skip


def test_select_keeps_every_section():
    items = [_it(f"a{n}", "automation", 10 - n) for n in range(8)] + [_it("r1", "rule", 0.1), _it("k1", "skill_new", 0.05)]
    top, more = report.select(items, per_section=4, total=15)
    assert [i["id"] for i in top] == ["a0", "a1", "a2", "a3", "r1", "k1"]
    assert {i["id"] for i in more} == {"a4", "a5", "a6", "a7"}


def test_merge_sequences_folds_same_sessions():
    a = _it("q1", "automation", 0.2, sessions=("s1", "s2", "s3"))
    b = _it("q2", "automation", 0.1, sessions=("s1", "s2", "s3", "s4"))
    c = _it("q3", "automation", 0.1, sessions=("x1", "x2"))
    for it, seq in ((a, ["sh:gh pr", "sh:inspect"]), (b, ["sh:inspect", "sh:gh pr"]), (c, ["Edit", "sh:pytest"])):
        it["signals"] = [{"type": "tool_sequence", "key": "k" + it["id"]}]
        it["facts"]["sequence"] = seq
    out = {i["id"]: i for i in report.merge_sequences([a, b, c])}
    assert set(out) == {"q1", "q3"} and out["q1"]["facts"]["other_step_orders"] == ["sh:inspect > sh:gh pr"]
    assert out["q1"]["hours_per_week"] == 0.2  # same sessions: hours are not added


def test_rejected_items_stay_hidden_until_evidence_doubles():
    it = _it("x", "rule", 1.0, count=3)
    shown, acc, sup = report.apply_decisions([it], {"x": {"decision": "reject", "evidence": 3}})
    assert sup == [it] and not shown
    it["count"] = 6
    shown, acc, sup = report.apply_decisions([it], {"x": {"decision": "reject", "evidence": 3}})
    assert shown == [it]
    shown, acc, sup = report.apply_decisions([it], {"x": {"decision": "accept", "evidence": 3}})
    assert acc == [it] and not shown


def test_promises_measure_the_targeted_signal(tmp_path):
    target = tmp_path / "CLAUDE.md"
    target.write_text("- Ask first. <!-- evolve:aaa -->\n")
    rows = [
        {"event": "decision", "item_id": "aaa", "account": "ana", "decision": "accept", "at": "t",
         "snapshot": {"kind": "rule", "title": "Ask first", "occ_per_week": 10, "run_id": "old", "target": {"path": str(target)}}},
        {"event": "apply", "item_id": "aaa", "applied_at": "t", "target_path": str(target), "run_id": "old"},
        {"event": "decision", "item_id": "bbb", "account": "ana", "decision": "accept", "at": "t",
         "snapshot": {"kind": "rule", "title": "Not yet", "occ_per_week": 4, "run_id": "old", "target": {"path": str(target)}}},
        {"event": "decision", "item_id": "ccc", "account": "acme", "decision": "accept", "at": "t", "snapshot": {}},
    ]  # fmt: skip
    now = [{**_it("aaa", "rule", 1), "occ_per_week": 3}]
    p = {x["id"]: x for x in report.promises("ana", now, rows, "new")}
    assert p["aaa"]["status"] == "working" and p["bbb"]["status"] == "not landed yet" and "ccc" not in p
    now[0]["occ_per_week"] = 16
    assert report.promises("ana", now, rows, "new")[0]["status"] == "regressed"
    target.write_text("- Ask first.\n")  # marker gone: the change didn't land after all
    assert report.promises("ana", now, rows, "new")[0]["status"] == "not landed yet"


def test_expander_spells_out_once_and_skips_code():
    x = report.Expander({"DSM": "DiskStation Manager"})
    assert x("Open a PR and run `gh PR list`.") == "Open a pull request (PR) and run `gh PR list`."
    assert x("Two PRs, then DSM.") == "Two PRs, then DiskStation Manager (DSM)."
    assert x("PRESS PR") == "PRESS PR"


def test_skill_diff_replaces_the_description(tmp_path):
    f = tmp_path / "SKILL.md"
    f.write_text("---\nname: deploy\ndescription: >\n  Deploy the app\n  to Vercel\n---\n\nBody.\n")
    d = report.skill_diff(str(f), "Use when the user says ship it or deploy", "## Gotchas\n- Check routes.")
    assert '+description: "Use when the user says ship it or deploy"' in d and "-  to Vercel" in d and "+## Gotchas" in d
    assert f.read_text().startswith("---\nname: deploy\ndescription: >")  # the file itself is untouched
    assert report.skill_diff(str(tmp_path / "missing.md"), "x") == ""


def test_validate_draft():
    ok = {"id": "a", "title": "t", "why": "w", "workflow": "w", "faster": "f", "build_path": "hook", "effort_hours": 2}
    assert report.validate_draft(ok, "automation") == []
    assert report.validate_draft({**ok, "build_path": "rocket"}, "automation") == ["bad build_path"]
    assert report.validate_draft({"id": "a", "title": "t", "why": "w", "skill_name": "Not Kebab", "trigger": "x",
                                  "skill_md": "x", "replaces": "x"}, "skill_new") == ["skill_name not kebab-case"]  # fmt: skip


def test_skill_match_prefers_fixing_an_existing_skill():
    skills = [
        {"qualified": "deploy", "name": "deploy", "description": "deploy with the vercel cli from the main branch after typecheck"},
        {"qualified": "other", "name": "other", "description": "draw diagrams of database tables and relations"},
    ]
    match, near = report._skill_match(PASTED, skills, fired=set())
    assert match["qualified"] == "deploy"
    match, near = report._skill_match(PASTED, skills, fired={"deploy"})
    assert match is None  # it did fire: not a "didn't fire" case


def test_index_counts_history_and_ranked_page(tmp_path):
    def item(iid, kind, hours, conf, draft=None):
        parts = {"sessions": 1, "days": 1, "evidence": 1, "agreement": 1}
        return {"id": iid, "kind": kind, "title": f"finding {iid}", "section": report.SECTIONS[kind], "hours_per_week": hours,
                "formula": "f", "confidence": {"value": conf, "parts": parts, "agreement_basis": "b"}, "scheduled": False,
                "quotes": [], "facts": {}, "draft": draft, "decision": None}  # fmt: skip

    # an earlier report without index.json is rebuilt from its items; a later one and a broken one are left out
    old = tmp_path / "reports" / "2026-11-20"
    old.mkdir(parents=True)
    saved = {"n_sessions": 7, "window_days": 5.0, "items": [item("a1", "rule", 2.0, 0.8), item("a2", "rule", 9.0, 0.1)]}
    (old / "ana.items.json").write_text(json.dumps(saved))
    (tmp_path / "reports" / "2026-11-30").mkdir()
    (tmp_path / "reports" / "2026-11-25").mkdir()
    (tmp_path / "reports" / "2026-11-25" / "index.json").write_text("{not json")
    hist = report.index_history(tmp_path, "2026-11-27", 0.4)
    assert hist == [{"date": "2026-11-20", "window_days": 5.0, "sessions": 7, "items": 1, "weak": 1, "hours": 2.0}]

    kinds = {k: {"items": 0, "hours": 0.0} for k in report.KINDS} | {"automation": {"items": 3, "hours": 4.5}}
    rows = [{"account": "ana", "sessions": 12, "items": 3, "weak": 2, "accepted": 1, "hours": 4.5, "later": 1, "kinds": kinds,
             "promises": {"working": 1}}]  # fmt: skip
    md, page = report.render_index("2026-11-27", rows, "RUN1", 3.5, hist)
    assert "| [ana](ana.md) | 12 | 3 | 2 | 1 | 4.5 |" in md
    assert "3 items, worth about 4.5 hours a week" in page and "2 are waiting for a decision, 1 marked later" in page
    assert "1 working" in page and "Automate this" in page and 'href="../2026-11-20/index.html"' in page
    assert "finding a" not in page  # counts only

    top, more = item("b1", "rule", 0.2, 0.9, {"title": "Drafted rule", "rule_text": "Do it."}), item("b2", "automation", 3.0, 0.9)
    rep = {"date": "2026-11-27", "run_id": "RUN1", "n_sessions": 12, "window_days": 3.5, "items": [top], "more": [more],
           "weak": [], "promises": [], "accepted": [], "suppressed": []}  # fmt: skip
    acct = report.render_html("ana", rep, report.Expander({}), ["acme", "ana"])
    assert "ana: 2 items, worth about 3.2 hours a week" in acct and 'href="acme.html"' in acct
    assert acct.index("finding b2") < acct.index('href="#i-b1"')  # ranked by hours, whether or not it has a draft
    assert 'id="i-b1"' in acct and 'id="i-b2"' not in acct and "not drafted this run" in acct


def test_no_purple_in_the_page():
    for hexc in re.findall(r"#([0-9a-fA-F]{6})\b", report.CSS):
        r, g, b = (int(hexc[i : i + 2], 16) / 255 for i in (0, 2, 4))
        h, light, sat = colorsys.rgb_to_hls(r, g, b)
        assert sat < 0.15 or not (250 <= h * 360 <= 340), f"#{hexc} is in the purple, violet, indigo or magenta range"


# ---------------------------------------------------------------- pipeline


@pytest.fixture
def rworld(tmp_path, monkeypatch):
    evolve = tmp_path / "evolve"
    monkeypatch.setenv("EVOLVE_HOME", str(evolve))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    calls = tmp_path / "calls.log"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!{sys.executable}\n" + (Path(__file__).parent / "fakeclaude.py").read_text())
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(calls))
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    cdir = tmp_path / ".claude"
    (cdir / "skills" / "deploy").mkdir(parents=True)
    (cdir / "skills" / "deploy" / "SKILL.md").write_text(f"---\nname: deploy\ndescription: Ship to production\n---\nkey {SECRET}\n")
    glob = tmp_path / "GLOBAL.md"
    glob.write_text(f"- Never paste the key {SECRET} into chat.\n- Ask one question at a time, never more.\n")
    cfg = tmp_path / "config.yaml"
    inv = {"claude_dirs": [str(cdir)], "codex_dirs": [], "code_root": str(tmp_path / "Code")}
    rep = {"budget_usd": 1.0, "skills_dir": str(cdir / "skills"), "claude_md": str(cdir / "CLAUDE.md")}
    paths = {"global_md": str(glob), "hot_folder": str(tmp_path / "HOT")}
    cfg.write_text(json.dumps({"machines": {}, "paths": paths, "report": rep, "inventory": inv, "apply": {"budget_usd": 1.0}}))
    (tmp_path / "Code" / "app" / ".git").mkdir(parents=True)  # the sessions' repo, so project rules land in tmp
    recs = []
    for n in range(3):  # three days of the same correction, a skill that fired then got corrected, and pasted context
        recs.append(record(f"t{n}", "ana", [
            turn("user", n * 1440 + 0, PASTED),
            turn("assistant", n * 1440 + 1, "", [tc("Skill", "skill=deploy")]),
            turn("assistant", n * 1440 + 2, "Deployed to production."),
            turn("user", n * 1440 + 6, "no, you deployed the wrong branch"),
            turn("assistant", n * 1440 + 8, "Redeployed main."),
            turn("user", n * 1440 + 11, "ok"),
        ], project="app", start=n * 1440))  # fmt: skip
        recs.append(record(f"c{n}", "acme", [turn("user", n * 1440, ACME_ONLY), turn("assistant", n * 1440 + 1, "Noted.")],
                           project="books", start=n * 1440))  # fmt: skip
    for r in recs:
        r["cwd"] = str(tmp_path / "Code" / r["project"])
    write_world(evolve, recs)
    ns = dict(run=None, since=None, dry_run=False, top=10, config=str(cfg), json=False)
    detect.run(argparse.Namespace(**ns))
    inv = inventory.run(argparse.Namespace(run=None, dry_run=False, config=str(cfg), json=False))
    rule = next(r for r in inv["rules"] if "one question" in r["text"])
    for n in range(3):
        lab = {"session_id": f"t{n}", "account": "ana", "label": {"task_type": "deploy", "friction": [{"type": "misunderstood",
               "turns": [3], "note": "x"}], "outcome": "done", "violated_rules": []}}  # fmt: skip
        (evolve / "labels" / "ana").mkdir(parents=True, exist_ok=True)
        (evolve / "labels" / "ana" / f"t{n}.json").write_text(json.dumps(lab))
    vio = {"session_id": "t0", "resume_cmd": "cd x && claude --resume t0", "rule": 1, "turns": [2, 3],
           "why": "asked four questions", "rule_id": rule["id"], "rule_text": rule["text"]}  # fmt: skip
    (evolve / "signals" / RUN / "ana.violations.jsonl").write_text(json.dumps(vio) + "\n")
    return evolve, cfg, calls


def _rargs(cfg, **kw):
    base = dict(run=None, date="2026-11-27", dry_run=False, no_draft=False, yes=True, config=str(cfg), json=False)
    return argparse.Namespace(**{**base, **kw})


def test_report_end_to_end(rworld):
    evolve, cfg, calls = rworld
    res = report.build(_rargs(cfg))
    out = evolve / "reports" / "2026-11-27"
    assert {p.name for p in out.iterdir()} >= {"ana.md", "ana.html", "ana.items.json", "acme.md", "acme.html", "index.html"}
    ana = (out / "ana.md").read_text()
    kinds = {i["kind"] for i in res["_reports"]["ana"]["items"]}
    assert {"rule", "skill_fix", "rule_fix"} <= kinds
    assert "DRAFT rule" in ana and "Ask before deploying." in ana and "hours/week" in ana and "/evolve:decide" in ana
    assert "Rewritten rule." in ana and "+description:" in ana  # rule_fix rewrite and a locally built skill diff
    # accounts are walls: no acme text in ana's report, none of ana's in acme's, and the index is counts only
    assert "roladex" not in ana and "roladex" in (out / "acme.md").read_text()
    assert "wrong branch" not in (out / "acme.md").read_text() + (out / "acme.html").read_text()
    idx = (out / "index.html").read_text() + (out / "index.md").read_text()
    assert "DRAFT" not in idx and "wrong branch" not in idx and "roladex" not in idx
    # one call per account, each holding only that account's items; no secret reached a prompt or the reports
    prompts = [json.loads(line)["prompt"] for line in calls.read_text().splitlines()]
    assert len(prompts) == 2 and sum("roladex" in p for p in prompts) == 1
    assert not any("roladex" in p and "wrong branch" in p for p in prompts)
    assert not any(SECRET in p for p in prompts)
    assert [str(p.relative_to(evolve)) for p in evolve.rglob("*") if p.is_file() and SECRET in p.read_text()] == []
    assert res["cost_usd"] == 0.04 and report.spent_on_run(evolve, RUN) == 0.04
    # acronyms are spelled out on first use
    assert "large language model (LLM)" in ana
    # a rerun reuses the cached drafts: no new calls, no spend
    res2 = report.build(_rargs(cfg))
    assert len(calls.read_text().splitlines()) == 2 and res2["cost_usd"] == 0 and res2["cached"] == 2


def test_report_never_spends_without_yes_or_over_budget(rworld):
    evolve, cfg, calls = rworld
    res = report.build(_rargs(cfg, yes=False))
    assert res["aborted"] == "needs --yes" and not calls.exists()
    assert "(draft pending)" in (evolve / "reports" / "2026-11-27" / "ana.md").read_text()
    report.record_spend(evolve, RUN, 1.0)
    res = report.build(_rargs(cfg))
    assert res["aborted"] == "over budget" and not calls.exists()


def test_report_dry_run_writes_nothing(rworld):
    evolve, cfg, calls = rworld
    res = report.build(_rargs(cfg, dry_run=True))
    assert res["_reports"]["ana"]["items"] and not (evolve / "reports").exists() and not calls.exists()


# ---------------------------------------------------------------- decisions and the server


def test_decisions_cli_and_suppression(rworld, capsys):
    evolve, cfg, calls = rworld
    report.build(_rargs(cfg, no_draft=True))
    items = json.loads((evolve / "reports" / "2026-11-27" / "ana.items.json").read_text())["items"]
    rule = next(i for i in items if i["kind"] == "rule")
    assert dec.main([rule["id"], "reject", "not", "useful"]) == 0
    row = dec.load(evolve)[-1]
    assert row["decision"] == "reject" and row["note"] == "not useful" and row["evidence"] == rule["count"]
    assert dec.main(["nope", "accept"]) == 1
    res = report.build(_rargs(cfg, no_draft=True))
    assert rule["id"] not in {i["id"] for i in res["_reports"]["ana"]["items"]}
    assert len(res["_reports"]["ana"]["suppressed"]) == 1
    with pytest.raises(PermissionError):
        dec.record(evolve, rule["id"], "accept", account="acme")
    dec.main(["--status"])
    assert "ana:" in capsys.readouterr().out


def _req(url, data=None, headers=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_serve_localhost_token_and_walls(rworld):
    evolve, cfg, calls = rworld
    report.build(_rargs(cfg, no_draft=True))
    rid = json.loads((evolve / "reports" / "2026-11-27" / "ana.items.json").read_text())["items"][0]["id"]
    srv, url = serve.make_server(evolve / "reports" / "2026-11-27", evolve)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert srv.server_address[0] == "127.0.0.1"
        base = url.rsplit("/", 2)[0]
        assert _req(url)[0] == 200 and b"evolve reports" in _req(url)[1]
        assert _req(url + "ana.html")[0] == 200
        assert _req(base + "/ana.html")[0] == 404  # no token
        assert _req(url + "ana.items.json")[0] == 404  # only the report pages are served
        assert _req(url + "ana.html", headers={"Host": "evil.example"})[0] == 404
        assert _req(url + "decide", {"item_id": rid, "account": "acme", "decision": "accept"})[0] == 403
        assert _req(url + "decide", {"item_id": rid, "account": "ana", "decision": "maybe"})[0] == 400
        assert _req(url + "decide", {"item_id": rid, "account": "ana", "decision": "accept"},
                    {"Origin": "http://evil.example"})[0] == 403  # fmt: skip
        assert not dec.log_path(evolve).exists()
        code, body = _req(url + "decide", {"item_id": rid, "account": "ana", "decision": "later", "note": "next week"})
        assert code == 200 and json.loads(body)["ok"]
        assert dec.latest_from(dec.load(evolve))[rid]["source"] == "serve"
    finally:
        srv.shutdown()
        srv.server_close()
