---
description: Open the evolve dashboard - estimated value, daily/weekly/monthly trends, every item with its evidence, run history and the full log
allowed-tools: Bash, Read
---

The evolve plugin root is `${CLAUDE_PLUGIN_ROOT}` (if that's empty, use `~/Code/evolve`). Run scripts as
`uv run --project <root> python <root>/scripts/<script>.py`.

1. Start `dashboard.py --open` in the background. It syncs `~/.evolve/evolve.db` from the files first, then serves on
   127.0.0.1 only and prints a URL with a per-run token. Give the user that URL.
2. If the user only wants to look around without recording anything, add `--dry-run` (decisions are checked, not
   written; the database is synced into a throwaway copy).
3. Dollar figures need `value.hourly_rate_usd` in `~/.evolve/config.yaml`. Without it the dashboard shows hours only;
   say so once.

Accounts stay walls: the overview, runs and full log show counts only; titles, quotes and commands appear only on an
account's own pages.
