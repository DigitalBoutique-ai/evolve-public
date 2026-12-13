import argparse
import json

import detect
import pytest
from recs import PASTED, RUN, SINCE, record, tc, turn, write_world
from textsim import cluster


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVE_HOME", str(tmp_path / "evolve"))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("machines: {}\n")
    return tmp_path / "evolve", cfg


def _args(cfg, **kw):
    base = dict(run=None, since=None, dry_run=False, top=10, config=str(cfg), json=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _signals(home, account):
    p = home / "signals" / RUN / f"{account}.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()]


# ---------------------------------------------------------------- unit


@pytest.mark.parametrize("text", ["no, use the other file", "Nope.", "Actually let's keep it", "that's wrong",
                                  "That’s wrong again", "I told you to skip tests", "why did you push?", "revert that",
                                  "[Image #6] no its on the bottom third", "still broken"])  # fmt: skip
def test_correction_openers(text):
    assert detect.is_correction(text)


@pytest.mark.parametrize("text", ["nothing to add", "now deploy it", "notes are in the doc", "<command-name>/clear</command-name>",
                                  "Base directory for this skill: /x/skills/eod\nno", "<heartbeat>no</heartbeat>", ""])  # fmt: skip
def test_not_corrections(text):
    assert not detect.is_correction(text)


def test_scheduled_detection():
    assert detect.is_scheduled(record("a", "ana", [turn("user", 1, "hi")], entrypoint="sdk-cli"))
    assert detect.is_scheduled(record("b", "ana", [turn("user", 1, "Automation: nightly check\n...")], entrypoint=None))
    r = record("c", "ana", [turn("user", 1, "hi")], agent="codex", entrypoint=None)
    r["meta"]["originator"] = "codex_exec"
    assert detect.is_scheduled(r)
    assert not detect.is_scheduled(record("d", "ana", [turn("user", 1, "fix the bug")]))


def test_command_head_and_tokens():
    assert detect.command_head("cd /x && FOO=1 git push origin main") == "git push"
    assert detect.command_head("command=npm run build") == "npm run"
    assert detect.tool_token(tc("Bash", "command=grep -n foo x.py")) == "sh:inspect"
    assert detect.tool_token(tc("Read", "file_path=/a/b.tsx")) == "Read:.tsx"
    js = 'text(await tools.exec_command({cmd:"git status --short",workdir:"/x"}))'
    assert detect.tool_token(tc("exec", js)) == "sh:inspect"
    assert detect.tool_token(tc("exec", 'text(await tools.write_stdin({session_id:1,chars:""}))')) == "codex:write_stdin"


def test_cluster_near_duplicates():
    a = PASTED
    b = PASTED.replace("main branch", "main branch only").replace("reviewer", "second reviewer")
    c = "Completely different text about pastry recipes, flour, butter and oven temperatures for a croissant bake day."
    groups = cluster({"a": a, "b": b, "c": c}, threshold=0.6)
    assert groups == [["a", "b"]] or sorted(groups[0]) == ["a", "b"]


# ---------------------------------------------------------------- end to end


def _world():
    corr = [turn("user", 1, "add a dark mode toggle"),
            turn("assistant", 2, "I'll rewrite the whole settings page.", [tc("Edit", "file_path=/r/a.tsx")]),
            turn("user", 3, "no, only add the toggle"),
            turn("assistant", 4, "", [tc("Bash", "command=git push --force", rejected=True)]),
            turn("user", 5, "don't force push")]  # fmt: skip
    edits1 = [{"path": "/r/a.tsx", "old": "h_old", "new": "h_new"}]
    edits2 = [{"path": "/r/a.tsx", "old": "h_new", "new": "h_old"}]
    rev = [turn("user", 1, "tweak the header"),
           turn("assistant", 2, "", [tc("Edit", "file_path=/r/a.tsx", edits=edits1)]),
           turn("assistant", 3, "", [tc("Edit", "file_path=/r/a.tsx", edits=edits2)]),
           turn("assistant", 4, "", [tc("Edit", "file_path=/r/b.tsx", edits=[{"path": "/r/b.tsx", "old": "x", "new": "y"}]),
                                     tc("Bash", "command=git checkout -- /r/b.tsx")])]  # fmt: skip
    recs = [record("s-corr", "ana", corr), record("s-rev", "ana", rev)]
    seq = [tc("Bash", "command=git fetch"), tc("Bash", "command=gh pr view 4"), tc("Read", "file_path=/r/x.py"),
           tc("Bash", "command=npm test", exit_code=1, error="Exit code 1\nFAIL src/a.test.ts"),
           tc("Bash", "command=npm test", exit_code=1, error="Exit code 1\nFAIL src/a.test.ts"),
           tc("AskUserQuestion", "q", permission="accept:user_temporary"),
           tc("Bash", "command=cat /etc/hosts", permission="accept:user_temporary")]  # fmt: skip
    for n in range(3):
        recs.append(record(f"s-paste{n}", "ana", [turn("user", 10 + n, "Here is the context again:\n\n" + PASTED),
                                                  turn("assistant", 11 + n, "ok", seq)], start=10 + n * 60))  # fmt: skip
    for n in range(3):  # a scheduled job re-sending its own template
        recs.append(record(f"s-job{n}", "ana", [turn("user", 20 + n, PASTED + " nightly"), turn("assistant", 21, "done")],
                           entrypoint="sdk-cli"))  # fmt: skip
    # another account with the same pasted block: must not merge with ana's
    recs.append(record("s-other", "acme", [turn("user", 5, PASTED)]))
    recs.append(record("s-unk", "unknown", [turn("user", 5, "no, wrong")]))
    old = record("s-old", "ana", [turn("user", -60 * 24, "no, that was before the window")])
    recs.append(old)
    return recs


def test_detect_end_to_end(home):
    evolve, cfg = home
    write_world(evolve, _world())
    res = detect.run(_args(cfg))
    assert res["unknown_sessions"] == 1 and "unknown" not in res["accounts"]
    sigs = _signals(evolve, "ana")
    by_type = {}
    for s in sigs:
        by_type.setdefault(s["type"], []).append(s)
        assert s["account"] == "ana" and "acme" not in json.dumps(s)

    corr = by_type["correction"][0]
    kinds = sorted(u["kind"] for u in corr["evidence"])
    assert kinds == ["rejected_tool", "user_correction"]
    uc = next(u for u in corr["evidence"] if u["kind"] == "user_correction")
    assert "rewrite the whole settings page" in uc["before"] and uc["after"].startswith("no, only")
    assert uc["resume_cmd"].endswith("claude --resume s-corr")
    assert not any(u["session_id"] == "s-old" for s in by_type["correction"] for u in s["evidence"])  # outside window

    rev = by_type["revert"][0]
    assert sorted(u["kind"] for u in rev["evidence"]) == ["edit_reverted", "git_restore"]

    rc = [s for s in by_type["repeated_context"] if not s["scheduled"]]
    assert rc and rc[0]["n_sessions"] == 3 and set(rc[0]["sessions"]) == {"s-paste0", "s-paste1", "s-paste2"}
    job = [s for s in by_type["repeated_context"] if s["scheduled"]]
    assert job and job[0]["score"] < rc[0]["score"]

    fr = {(s["subtype"], s["tool"]) for s in by_type["tool_friction"]}
    assert ("nonzero_exit", "sh:npm test") in fr and ("retried", "sh:npm test") in fr
    assert ("permission", "sh:inspect") in fr
    assert not any(t == "AskUserQuestion" for _, t in fr)

    ts = by_type["tool_sequence"][0]
    assert ts["n_sessions"] == 3 and "sh:npm test" in ts["sequence"]

    acme = _signals(evolve, "acme")
    assert all(s["account"] == "acme" for s in acme)
    assert not (evolve / "signals" / RUN / "unknown.jsonl").exists()


def test_detect_dry_run_writes_nothing(home):
    evolve, cfg = home
    write_world(evolve, _world())
    detect.run(_args(cfg, dry_run=True))
    assert not (evolve / "signals").exists()


def test_time_sink_uses_window_time(home):
    evolve, cfg = home
    recs = [record(f"s{n}", "ana", [turn("user", n, f"task {n}")], active_s=300 + n) for n in range(9)]
    recs.append(record("long", "ana", [turn("user", 1, "big task")], active_s=7200))
    w = record("old-thread", "ana", [turn("user", 1, "x")], active_s=0)
    w["active_duration_s"] = 10_000_000  # weeks of history before the window must not count
    recs.append(w)
    write_world(evolve, recs)
    detect.run(_args(cfg))
    sinks = [s for s in _signals(evolve, "ana") if s["type"] == "time_sink"]
    assert [s["key"] for s in sinks] == ["long"]
    assert SINCE  # window anchor used by the fixtures
