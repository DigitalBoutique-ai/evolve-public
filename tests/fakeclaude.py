"""A stand-in for `claude -p` used by the report and apply tests. Never calls anything.

Modes, chosen from the arguments the real scripts pass:
- --json-schema with `items`: drafts every report item it is given;
- --json-schema with `prompt`, `should` or `description`: apply.py's build prompt, skill tests and revision;
- --output-format stream-json: a skill run; it "fires" the skill in ./.claude/skills when the prompt says "fire"
  (or always, when FAKE_FIRE=all).
Every call is logged as one JSON line to $FAKE_CLAUDE_LOG.
"""

import json
import os
import sys
from pathlib import Path

argv = sys.argv[1:]
stream = "stream-json" in argv
prompt = argv[-1] if stream else sys.stdin.read()
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "prompt": prompt, "cwd": os.getcwd()}) + "\n")

if stream:
    skills = [p.name for p in (Path.cwd() / ".claude" / "skills").iterdir()] if (Path.cwd() / ".claude").exists() else []
    fire = skills and (os.environ.get("FAKE_FIRE") == "all" or "fire" in prompt.lower())
    if fire:
        msg = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": skills[0]}}]}}
        print(json.dumps(msg))
    print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.01, "result": "ok"}))
    sys.exit(0)

schema = json.loads(argv[argv.index("--json-schema") + 1])
props = schema.get("properties", {})
if "items" in props:
    items = json.loads(prompt.split("ITEMS (JSON)\n", 1)[1])
    out = []
    for it in items:
        d = {"id": it["id"], "title": "DRAFT " + it["kind"], "why": "because"}
        d.update(
            {
                "rule": {"rule_text": "Ask before deploying."},
                "rule_fix": {"rewrite": "Rewritten rule."},
                "skill_new": {
                    "skill_name": "repo-context",
                    "trigger": "Use when starting work",
                    "skill_md": "---\nname: x\ndescription: Use when starting work in this repo\n---\nRead the context.\n",
                    "replaces": "pasting context",
                },
                "skill_fix": {"new_description": "Use when deploying", "body_addition": ""},
                "automation": {"workflow": "w", "faster": "f", "build_path": "hook", "effort_hours": 1},
            }[it["kind"]]
        )
        out.append(d)
    result = {"items": out}
elif "prompt" in props:
    result = {"prompt": "Build the faster workflow.\n\nDone when tests pass."}
elif "should" in props:
    result = {"should": ["please fire it now", "fire it for the repo"], "should_not": ["what is two plus two"]}
elif "description" in props:
    result = {"description": "Use when someone says fire"}
else:
    result = {}
print(json.dumps([{"type": "result", "is_error": False, "total_cost_usd": 0.02, "structured_output": result}]))
