import json
from pathlib import Path

import apply
import decisions as dec
import inventory
import pytest
import report
from test_report import _rargs, rworld  # noqa: F401  (fixture)

# ---------------------------------------------------------------- unit


def test_add_rule_creates_and_appends_under_the_section():
    new = apply.add_rule(None, "Ask first.", "aaa", "CLAUDE.md")
    assert new == "# CLAUDE.md\n\n## Rules added by evolve\n\n- Ask first. <!-- evolve:aaa -->\n"
    two = apply.add_rule(new + "\n## Later section\n\n- other\n", "Test first.", "bbb", "x")
    lines = two.splitlines()
    assert lines.index("- Test first. <!-- evolve:bbb -->") == lines.index("- Ask first. <!-- evolve:aaa -->") + 1
    assert lines.index("## Later section") > lines.index("- Test first. <!-- evolve:bbb -->")
    plain = apply.add_rule("# Repo\n\nSome text.\n", "Ask first.", "ccc", "x")
    assert plain.endswith("Some text.\n\n## Rules added by evolve\n\n- Ask first. <!-- evolve:ccc -->\n")


def test_find_rule_span_matches_inventory_ids(tmp_path):
    f = tmp_path / "GLOBAL.md"
    f.write_text(
        "# Rules\n\n- Never use purple in any UI.\n- Always run the typecheck\n  before you deploy anything.\n- Last one here ok.\n"
    )
    rules = inventory.parse_rules(f, "global", ["claude"], set())
    target = next(r for r in rules if "typecheck" in r["text"])
    span = apply.find_rule_span(f, target["id"])
    assert span == (3, 4, "- ")
    out = apply.rewrite_rule(f.read_text(), span, "Run the typecheck before every deploy.", "zzz")
    assert "- Run the typecheck before every deploy. <!-- evolve:zzz -->\n- Last one here ok." in out
    assert "before you deploy anything" not in out
    assert apply.find_rule_span(f, "000000000000") is None


# ---------------------------------------------------------------- end to end


@pytest.fixture
def aworld(rworld):  # noqa: F811
    evolve, cfg, calls = rworld
    report.build(_rargs(cfg))
    rep = json.loads((evolve / "reports" / "2026-11-27" / "ana.items.json").read_text())
    items = {i["kind"]: i for i in rep["items"]}
    return evolve, cfg, calls, items


def _accept(evolve, iid):
    dec.record(evolve, iid, "accept", note="test")


def test_rule_apply_needs_the_shown_diff_then_reverts(aworld, capsys):
    evolve, cfg, calls, items = aworld
    rule = items["rule"]
    target = Path(rule["target"]["path"])
    assert target.name == "CLAUDE.md" and "Code/app" in str(target) and not target.exists()
    assert apply.main(["--config", str(cfg), "--item", rule["id"]]) == 1  # not accepted yet
    _accept(evolve, rule["id"])
    assert apply.main(["--config", str(cfg), "--item", rule["id"]]) == 1  # no terminal and no --confirm: nothing written
    assert "rerun with --confirm" in capsys.readouterr().err and not target.exists()
    assert apply.main(["--config", str(cfg), "--plan", rule["id"]]) == 0
    out = capsys.readouterr().out
    diff_sha = out.split("diff sha: ")[1].split()[0]
    assert "+- Ask before deploying. <!-- evolve:" in out and not target.exists()
    assert apply.main(["--config", str(cfg), "--item", rule["id"], "--confirm", "0" * 16]) == 1 and not target.exists()  # stale sha
    assert apply.main(["--config", str(cfg), "--item", rule["id"], "--confirm", diff_sha]) == 0
    assert f"<!-- evolve:{rule['id']} -->" in target.read_text()
    assert (evolve / "applied" / f"{rule['id']}.patch").exists()
    row = [r for r in dec.load(evolve) if r.get("event") == "apply"][-1]
    assert {"item_id", "account", "decision", "applied_at", "target_path", "diff_sha", "test_result"} <= set(row)
    assert row["diff_sha"] == diff_sha and row["target_path"] == str(target)
    assert apply.main(["--config", str(cfg), "--item", rule["id"], "--confirm", diff_sha]) == 1  # already applied
    # promises: the marker is there, so it has landed
    res = report.build(_rargs(cfg, no_draft=True))
    assert any(p["id"] == rule["id"] and p["status"].startswith("landed") for p in res["_reports"]["ana"]["promises"])
    assert apply.main(["--config", str(cfg), "--revert", rule["id"]]) == 0 and not target.exists()
    assert apply.pending(evolve) == []  # reverted: no longer waiting to be applied
    res = report.build(_rargs(cfg, no_draft=True))
    shown = {i["id"]: i for i in res["_reports"]["ana"]["items"] + res["_reports"]["ana"]["more"] + res["_reports"]["ana"]["weak"]}
    assert shown[rule["id"]]["decision"]["decision"] == "reverted"
    assert "(applied, then reverted)" in (evolve / "reports" / "2026-11-27" / "ana.md").read_text()
    assert apply.main(["--config", str(cfg), "--revert", rule["id"]]) == 1  # nothing left to revert


def test_rule_fix_rewrites_in_place_and_reverts_exactly(aworld, capsys):
    evolve, cfg, calls, items = aworld
    fix = items["rule_fix"]
    glob = Path(fix["target"]["path"])
    before = glob.read_text()
    _accept(evolve, fix["id"])
    apply.main(["--config", str(cfg), "--plan", fix["id"]])
    sha_ = capsys.readouterr().out.split("diff sha: ")[1].split()[0]
    assert apply.main(["--config", str(cfg), "--item", fix["id"], "--confirm", sha_]) == 0
    after = glob.read_text()
    assert f"- Rewritten rule. <!-- evolve:{fix['id']} -->" in after and "Ask one question" not in after
    assert "Never paste the key" in after  # the other rule is untouched
    assert apply.main(["--config", str(cfg), "--revert", fix["id"]]) == 0
    assert glob.read_text() == before and not list(glob.parent.glob("*.orig"))


def test_skill_new_is_written_and_tested(aworld, capsys):
    evolve, cfg, calls, items = aworld
    sk = items["skill_new"]
    _accept(evolve, sk["id"])
    apply.main(["--config", str(cfg), "--plan", sk["id"]])
    sha_ = capsys.readouterr().out.split("diff sha: ")[1].split()[0]
    assert apply.main(["--config", str(cfg), "--item", sk["id"], "--confirm", sha_]) == 0
    out = capsys.readouterr().out
    path = Path(sk["target"]["path"])
    assert path.exists() and "name: repo-context" in path.read_text() and "Skill test: pass" in out
    runs = [json.loads(line) for line in calls.read_text().splitlines() if "stream-json" in json.loads(line)["argv"]]
    assert len(runs) == 3
    for r in runs:  # each run is isolated: a throwaway project holding only this skill, project settings only
        assert r["argv"][r["argv"].index("--setting-sources") + 1] == "project"
        assert r["argv"][r["argv"].index("--tools") + 1] == "Skill" and r["cwd"] != str(path.parent)
    row = [r for r in dec.load(evolve) if r.get("event") == "apply"][-1]
    assert row["test_result"] == "pass"
    assert apply.main(["--config", str(cfg), "--revert", sk["id"]]) == 0 and not path.exists() and not path.parent.exists()


def test_failing_skill_test_saves_a_revision_but_writes_nothing_more(aworld, capsys, monkeypatch):
    evolve, cfg, calls, items = aworld
    monkeypatch.setenv("FAKE_FIRE", "all")  # fires on the should-not prompt too
    fix = items["skill_fix"]
    path = Path(fix["target"]["path"])
    _accept(evolve, fix["id"])
    apply.main(["--config", str(cfg), "--plan", fix["id"]])
    sha_ = capsys.readouterr().out.split("diff sha: ")[1].split()[0]
    assert apply.main(["--config", str(cfg), "--item", fix["id"], "--confirm", sha_]) == 0
    out = capsys.readouterr().out
    assert "Skill test: fail" in out and "proposal saved at" in out and "(not written)" in out
    assert 'description: "Use when deploying"' in path.read_text()  # the confirmed diff, not the revision
    proposal = evolve / "applied" / f"{fix['id']}.revised.md"
    assert 'description: "Use when someone says fire"' in proposal.read_text()
    assert apply.main(["--config", str(cfg), "--revert", fix["id"]]) == 0 and "Ship to production" in path.read_text()


def test_automation_goes_to_the_hot_queue(aworld, tmp_path):
    evolve, cfg, calls, items = aworld
    it = {"id": "auto00000001", "kind": "automation", "account": "ana", "title": "Repeated review steps",
          "anchor": "tool_sequence\x1fk", "facts": {"project": "app"}, "quotes": [], "target": None,
          "draft": {"title": "Script the review steps", "workflow": "w", "faster": "f", "build_path": "slash_command",
                    "effort_hours": 2}}  # fmt: skip

    class Stub:
        spent = 0.0

        def ask(self, *a):
            return {"prompt": "Build it.\n\nDone when tested."}

    from redact import Redactor

    pl = apply.plan(evolve, json.loads(Path(cfg).read_text()), it, Stub(), Redactor())
    p = Path(pl["target_path"])
    assert p.parent.name == "app" and p.parent.parent.name == "HOT" and p.name == "script-the-review-steps.md"
    assert "**Status:** HOT - not yet run" in pl["after"] and "Build it." in pl["after"]
    assert "<!-- evolve:auto00000001 -->" in pl["after"]
    apply.write(evolve, pl)
    apply.hot_track(evolve, pl)
    apply.log_event(evolve, {"event": "apply", "item_id": it["id"], "account": "ana"})
    assert json.loads((evolve / "hot.json").read_text())[0]["path"] == str(p)
    reg = json.loads((evolve / "register-queue.jsonl").read_text().splitlines()[0])
    assert reg["status"] == "generated" and reg["promptFile"] == str(p)
    apply.revert(evolve, it["id"])
    assert not p.exists() and json.loads((evolve / "hot.json").read_text()) == []


def test_write_refuses_if_the_file_changed_after_the_diff(aworld, capsys):
    evolve, cfg, calls, items = aworld
    fix = items["rule_fix"]
    _accept(evolve, fix["id"])
    apply.main(["--config", str(cfg), "--plan", fix["id"]])
    sha_ = capsys.readouterr().out.split("diff sha: ")[1].split()[0]
    glob = Path(fix["target"]["path"])
    glob.write_text(glob.read_text() + "- A new rule someone just added by hand, always.\n")
    assert apply.main(["--config", str(cfg), "--item", fix["id"], "--confirm", sha_]) == 1  # the diff is different now: refused
    assert "Rewritten rule." not in glob.read_text()


def test_dry_run_writes_and_spends_nothing(aworld):
    evolve, cfg, calls, items = aworld
    n = len(calls.read_text().splitlines())
    _accept(evolve, items["skill_new"]["id"])
    assert apply.main(["--config", str(cfg), "--item", items["skill_new"]["id"], "--dry-run"]) == 0
    assert not Path(items["skill_new"]["target"]["path"]).exists() and len(calls.read_text().splitlines()) == n
    assert not any(r.get("event") == "apply" for r in dec.load(evolve))
