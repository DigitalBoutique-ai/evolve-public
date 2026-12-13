import argparse
import json
import os
import stat
import sys

import detect
import ingest
import inventory
import label
import pytest
from parsers import _edits_of
from planted import fill, must_not_survive
from recs import PASTED, RUN, record, tc, turn, write_world
from redact import Redactor

# ---------------------------------------------------------------- edit fingerprints (schema v2)


def test_edits_of_claude_and_codex():
    assert _edits_of("Edit", {"file_path": "/a.py", "old_string": "x = 1", "new_string": "x = 2"}) == [("/a.py", "x = 1", "x = 2")]
    me = _edits_of("MultiEdit", {"file_path": "/a.py", "edits": [{"old_string": "a", "new_string": "b"}]})
    assert me == [("/a.py", "a", "b")]
    assert _edits_of("Write", {"file_path": "/n.md", "content": "hello"}) == [("/n.md", None, "hello")]
    patch = "*** Begin Patch\n*** Update File: src/app.ts\n@@\n-const a = 1;\n+const a = 2;\n*** End Patch"
    assert _edits_of("apply_patch", patch) == [("src/app.ts", "const a = 1;", "const a = 2;")]
    assert _edits_of("exec", {"cmd": f"apply_patch <<'EOF'\n{patch}\nEOF"}) == [("src/app.ts", "const a = 1;", "const a = 2;")]
    assert _edits_of("Bash", {"command": "ls"}) == []


def test_edit_fingerprint_keeps_no_text():
    red = Redactor()
    secret_old = fill("token = {{SECRET}}")
    fp = ingest.edit_fingerprint(("/a.env", secret_old, "token = [REDACTED:x]"), red.redact)
    assert set(fp) == {"path", "old", "new"} and len(fp["old"]) == 16
    assert not any(v in json.dumps(fp) for v in must_not_survive())
    # the hash is of the redacted text, so the same secret in two edits still matches up
    assert fp["old"] == ingest.edit_fingerprint(("/a.env", secret_old, "x"), red.redact)["old"]


# ---------------------------------------------------------------- label

GOOD = {"task_type": "fix_bug", "summary": "Fix the toggle.", "friction": [{"type": "misunderstood", "turns": [0], "note": "x"}],
        "outcome": "done", "violated_rules": []}  # fmt: skip


def test_validate():
    tt = label.DEFAULT_TASK_TYPES
    assert label.validate(GOOD, tt, 5, 0) == []
    assert label.validate({**GOOD, "task_type": "dance"}, tt, 5, 0)
    assert label.validate({**GOOD, "friction": [{"type": "misunderstood", "turns": [9], "note": "x"}]}, tt, 5, 0)
    assert label.validate({**GOOD, "violated_rules": [{"rule": 3, "turns": [1], "why": "x"}]}, tt, 5, 2)
    assert label.validate({**GOOD, "extra": 1}, tt, 5, 0)
    assert label.validate("nope", tt, 5, 0) == ["not an object"]


def test_render_caps_length_and_keeps_signal_turns():
    turns = [turn("user" if i % 2 == 0 else "assistant", i, f"turn {i} " + "word " * 400) for i in range(200)]
    rec = record("big", "ana", turns)
    out = label.render(rec, None, 20_000, priority={120})
    assert len(out) <= 20_500
    assert "[#120 user]" in out and "[#0 user]" in out and "[#199 assistant]" in out and "turns omitted" in out


def test_sample_prefers_sessions_with_signals():
    recs = [record(f"s{n}", "ana", [turn("user", n, "do a thing")], project=f"p{n % 5}") for n in range(60)]
    weights = {"s7": 9.0, "s42": 5.0}
    picked = label.sample(recs, weights, 40, seed="x")
    ids = [r["session_id"] for r in picked]
    assert len(picked) == 40 and ids[:2] == ["s7", "s42"] and len(set(ids)) == 40
    assert label.sample(recs, weights, 40, seed="x") == picked  # deterministic per run


@pytest.fixture
def label_world(tmp_path, monkeypatch):
    evolve = tmp_path / "evolve"
    monkeypatch.setenv("EVOLVE_HOME", str(evolve))
    calls = tmp_path / "calls.log"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    # A stand-in for `claude -p`: logs its stdin, answers with a valid structured output and a cost.
    fake.write_text(f"""#!{sys.executable}
import json, sys
prompt = sys.stdin.read()
open({str(calls)!r}, "a").write(json.dumps({{"argv": sys.argv[1:], "prompt": prompt}}) + "\\n")
out = {json.dumps(GOOD)!r}
print(json.dumps([{{"type": "system"}}, {{"type": "result", "is_error": False, "total_cost_usd": 0.01,
                    "structured_output": json.loads(out)}}]))
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("label_budget_usd: 5.0\nmachines: {}\n")
    recs = [record(f"t{n}", "ana", [turn("user", 1, "fix the toggle"), turn("assistant", 2, "done"),
                                     turn("user", 3, "no, the other toggle")]) for n in range(3)]  # fmt: skip
    recs.append(record("c1", "acme", [turn("user", 1, PASTED)]))
    recs.append(record("u1", "unknown", [turn("user", 1, "secret unknown stuff")]))
    write_world(evolve, recs)
    return evolve, cfg, calls


def _largs(cfg, **kw):
    base = dict(run=None, per_account=40, model="sonnet", effort="low", workers=2, dry_run=False, yes=True, config=str(cfg),
                json=False)  # fmt: skip
    base.update(kw)
    return argparse.Namespace(**base)


def test_label_run_caches_and_isolates(label_world):
    evolve, cfg, calls = label_world
    detect.run(argparse.Namespace(run=None, since=None, dry_run=False, top=10, config=str(cfg), json=False))
    res = label.run(_largs(cfg))
    assert res["labeled"] == 4 and res["failed"] == 0 and res["cost_usd"] == pytest.approx(0.04)
    log = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(log) == 4
    for c in log:
        a = c["argv"]
        assert "--safe-mode" in a and "--no-session-persistence" in a and a[a.index("--tools") + 1] == ""
        assert "--json-schema" in a and a[a.index("--model") + 1] == "sonnet" and a[a.index("--effort") + 1] == "low"
        assert "secret unknown stuff" not in c["prompt"]  # unknown sessions are never sent
        # one session per call: a ana prompt never carries acme's text and vice versa
        assert not ("fix the toggle" in c["prompt"] and PASTED[:40] in c["prompt"])
    assert (evolve / "labels" / "ana" / "t0.json").exists() and (evolve / "labels" / "acme" / "c1.json").exists()
    assert res["heatmap"]["ana"]["fix_bug"]["misunderstood"] == 3
    again = label.run(_largs(cfg))
    assert again["cached"] == 4 and again["labeled"] == 0
    assert len(calls.read_text().splitlines()) == 4  # never relabeled


def test_label_budget_abort(label_world):
    evolve, cfg, calls = label_world
    cfg.write_text("label_budget_usd: 0.0001\nmachines: {}\n")
    res = label.run(_largs(cfg))
    assert res["aborted"] == "over budget" and not calls.exists()


def test_label_dry_run_calls_nothing(label_world):
    evolve, cfg, calls = label_world
    res = label.run(_largs(cfg, dry_run=True))
    assert res["estimate_usd"] > 0 and not calls.exists() and not (evolve / "labels").exists()


# ---------------------------------------------------------------- inventory


@pytest.fixture
def inv_world(tmp_path, monkeypatch):
    evolve = tmp_path / "evolve"
    monkeypatch.setenv("EVOLVE_HOME", str(evolve))
    cdir = tmp_path / ".claude"
    (cdir / "skills" / "deploy").mkdir(parents=True)
    (cdir / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Deploy the app to Vercel and verify every route returns 200 after deploy\n---\nbody"
    )
    (cdir / "skills" / "ship").mkdir()
    (cdir / "skills" / "ship" / "SKILL.md").write_text(
        "---\nname: ship\ndescription: Deploy the app to Vercel and verify every route returns 200 after shipping\n---\n"
    )
    (cdir / "commands").mkdir()
    (cdir / "commands" / "eod.md").write_text("---\ndescription: End of day close-out\n---\n")
    plug = tmp_path / "plugcache" / "mem" / "1.0"
    (plug / "skills" / "recall").mkdir(parents=True)
    (plug / "skills" / "recall" / "SKILL.md").write_text("---\nname: recall\ndescription: Search past sessions\n---\n")
    (cdir / "plugins").mkdir()
    (cdir / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {"version": 2, "plugins": {"mem@market": [{"scope": "user", "installPath": str(plug), "lastUpdated": "2026-11-01"}]}}
        )
    )
    glob = tmp_path / "GLOBAL.md"
    glob.write_text("# Rules\n\n- Never use purple in any UI.\n- Always run the typecheck\n  before you deploy anything.\n"
                    "- Examples found in the fleet last year.\n\n```\n- never parsed inside code\n```\n")  # fmt: skip
    (cdir / "CLAUDE.md").write_text(f"# Global\n\n- Ask one question at a time, never more.\n@{glob}\n")
    code = tmp_path / "Code" / "app"
    code.mkdir(parents=True)
    (code / "CLAUDE.md").write_text("- Use pnpm, never npm, in this repo.\n")
    cfg = tmp_path / "config.yaml"
    inv = {"claude_dirs": [str(cdir)], "codex_dirs": [], "code_root": str(tmp_path / "Code")}
    paths = {"global_md": str(glob), "hot_folder": str(tmp_path / "HOT")}
    cfg.write_text(json.dumps({"machines": {}, "paths": paths, "inventory": inv}))
    recs = [record("s1", "ana", [turn("user", 1, "<command-name>/eod</command-name>"),
                                 turn("assistant", 2, "", [tc("Skill", "skill=deploy")]),
                                 turn("assistant", 3, "deployed"),
                                 turn("user", 4, "no, you deployed the wrong branch")]),
            record("s2", "acme", [turn("assistant", 1, "", [tc("Skill", "skill=mem:recall")])]),
            record("s3", "unknown", [turn("assistant", 1, "", [tc("Skill", "skill=ship")])])]  # fmt: skip
    write_world(evolve, recs)
    return evolve, cfg


def test_inventory(inv_world):
    evolve, cfg = inv_world
    res = inventory.run(argparse.Namespace(run=None, dry_run=False, config=str(cfg), json=False))
    sk = {s["qualified"]: s for s in res["skills"]}
    assert {"deploy", "ship", "eod", "mem:recall"} <= set(sk)
    assert sk["deploy"]["fired"] == {"ana": 1} and sk["deploy"]["corrected_after"] == 1
    assert sk["eod"]["kind"] == "command" and sk["eod"]["fired"] == {"ana": 1}
    assert sk["mem:recall"]["fired"] == {"acme": 1}
    assert sk["ship"]["fired_total"] == 0  # unknown-account sessions don't count
    assert sk["deploy"]["overlap"]["with"] == "ship"
    texts = [r["text"] for r in res["rules"]]
    assert "Always run the typecheck before you deploy anything." in texts
    assert "Ask one question at a time, never more." in texts
    assert not any("Examples found" in t or "inside code" in t for t in texts)
    assert len([t for t in texts if t.startswith("Never use purple")]) == 1  # GLOBAL.md imported twice, parsed once
    repo = next(r for r in res["rules"] if "pnpm" in r["text"])
    assert repo["scope"].endswith("/Code/app") and repo["agents"] == ["claude"]
    assert res["hot"]["exists"] is False
    assert (evolve / "inventory" / f"{RUN}.json").exists()
    # rules in scope for a session in that repo include the repo rule; elsewhere they don't
    rec = record("x", "ana", [], project="app")
    rec["cwd"] = repo["scope"]
    assert repo in label.rules_in_scope(res["rules"], rec)
    rec["cwd"] = "/elsewhere"
    assert repo not in label.rules_in_scope(res["rules"], rec)


def test_pipeline_leaks_no_planted_secret(world, tmp_path, monkeypatch):
    """ingest → detect → inventory → label on the Phase 1 fixtures: no planted secret anywhere under ~/.evolve,
    and none in what would be sent to the LLM."""
    calls = tmp_path / "calls.log"
    fake = tmp_path / "bin2" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"""#!{sys.executable}
import json, sys
open({str(calls)!r}, "a").write(sys.stdin.read())
print(json.dumps({{"type": "result", "is_error": False, "total_cost_usd": 0.0,
                  "structured_output": {{"task_type": "other", "summary": "s", "friction": [], "outcome": "done",
                                         "violated_rules": []}}}}))
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    import yaml

    c = yaml.safe_load(world["config"].read_text())
    world["config"].write_text(yaml.safe_dump({**c, "label_budget_usd": 5.0}))
    cfg = str(world["config"])
    ingest.run(argparse.Namespace(since=None, pull=False, dry_run=False, sample=0, seed=None, config=cfg, json=False,
                                  verbose=False))  # fmt: skip
    detect.run(argparse.Namespace(run=None, since=None, dry_run=False, top=10, config=cfg, json=False))
    inventory.run(argparse.Namespace(run=None, dry_run=False, config=cfg, json=False))
    res = label.run(_largs(world["config"]))
    assert res["labeled"] >= 1
    sent = calls.read_text()
    blob = sent + "".join(p.read_text(errors="replace") for p in world["evolve"].rglob("*") if p.is_file())
    leaked = [v for v in must_not_survive() if v in blob]
    assert leaked == []


def test_label_needs_yes_without_a_terminal(label_world, monkeypatch):
    evolve, cfg, calls = label_world
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    res = label.run(_largs(cfg, yes=False))
    assert res["aborted"] == "needs --yes" and not calls.exists()


def test_label_budget_is_per_run_across_invocations(label_world):
    evolve, cfg, calls = label_world
    label.record_spend(evolve, RUN, 4.9999)
    res = label.run(_largs(cfg))
    assert res["aborted"] == "over budget" and not calls.exists()


def test_over_budget_still_reports_the_cache(label_world):
    evolve, cfg, calls = label_world
    first = label.run(_largs(cfg, per_account=1))  # label a little, within budget
    assert first["labeled"] >= 1
    label.record_spend(evolve, RUN, 5.0)  # budget now used up
    res = label.run(_largs(cfg, dry_run=True))  # wider sample: some sessions uncached, so over budget
    assert res["aborted"] == "over budget"
    assert res["heatmap"] == first["heatmap"] and res["heatmap"]


def test_label_partial_labels_within_budget_round_robin(label_world):
    evolve, cfg, calls = label_world
    cfg.write_text("label_budget_usd: 0.1\nmachines: {}\n")
    res = label.run(_largs(cfg))
    assert res["aborted"] == "over budget" and not calls.exists()  # without --partial: nothing
    res = label.run(_largs(cfg, partial=True))
    assert res["labeled"] >= 1 and res["cost_usd"] <= 0.1 and label.spent_on_run(evolve, RUN) <= 0.1
    first_two = [json.loads(line)["prompt"] for line in calls.read_text().splitlines()[:2]]
    assert sum("Context for this repo" in p for p in first_two) == 1  # acme's session is not starved by ana's


def test_label_never_overspends_even_if_every_call_costs_its_full_cap(label_world, monkeypatch):
    evolve, cfg, calls = label_world
    cfg.write_text("label_budget_usd: 0.2\nmachines: {}\n")
    caps = []

    def worst_case(job, model, effort, cap, cwd):  # every call spends the most it is allowed to
        caps.append(cap)
        return {"ok": True, "cost": cap, "label": {**GOOD, "violated_rules": []}, "attempts": 1}

    monkeypatch.setattr(label, "label_one", worst_case)
    res = label.run(_largs(cfg, partial=True, workers=4))
    assert caps and res["cost_usd"] <= 0.2 + 1e-9 and label.spent_on_run(evolve, RUN) <= 0.2 + 1e-9
