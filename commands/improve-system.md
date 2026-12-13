---
description: Build this run's evolve reports (one per account) and serve them with Accept / Reject / Later buttons
argument-hint: "[--dry-run | --no-draft]"
allowed-tools: Bash, Read
---

Build the evolve reports from the latest ingest run, then serve them on this machine.

The evolve plugin root is `${CLAUDE_PLUGIN_ROOT}` (if that's empty, use `~/Code/evolve`). Run every script from there with
`uv run --project <root> python <root>/scripts/<script>.py`.

1. Check the latest run has signals: `ls ~/.evolve/signals/`. If it has none, say so in one line and stop. Ingest,
   detect and label run on their own schedule (`ingest.py --pull`, `detect.py`, `label.py --yes`).
2. Run `report.py --dry-run` and read the estimate line on stderr.
3. If `$ARGUMENTS` contains `--dry-run`, stop and show the ranking. If it contains `--no-draft`, run `report.py --no-draft`.
   Otherwise run `report.py --yes`. It drafts with `claude -p` on redacted text only, within `report.budget_usd` per
   run, and reuses cached drafts at no cost. Say the estimate and the spend in your reply.
4. Start the server in the background: `serve.py --open`. Give the URL it prints.
5. Summarise per account, keeping accounts apart: the count of items per section, the top three titles with their
   hours/week, and anything under "Last run's promises". Never quote one account's evidence while talking about another.
   Use the evolve-triage skill for how to read and present the findings.
