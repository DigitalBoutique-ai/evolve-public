---
description: Show the latest evolve report, decisions waiting to apply, spend, and the schedule's state
allowed-tools: Bash, Read
---

The evolve plugin root is `${CLAUDE_PLUGIN_ROOT}` (if that's empty, use `~/Code/evolve`). Run scripts as
`uv run --project <root> python <root>/scripts/<script>.py`.

1. `decisions.py --status`: the latest report and the decisions on it.
2. `apply.py --list`: accepted items waiting for `/evolve:apply`.
3. `schedule.py status`, and `~/.evolve/schedule-state.json`: last success, last failure (stage and log).
4. Spend for the latest run, from `~/.evolve/runs/<run>-label.json` and `<run>-report.json`.

Keep accounts apart: counts and titles per account, no quotes.
