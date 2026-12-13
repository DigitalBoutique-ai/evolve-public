---
description: Undo an applied evolve item from its saved patch - /evolve:revert <item-id>
argument-hint: "<item-id>"
allowed-tools: Bash
---

The evolve plugin root is `${CLAUDE_PLUGIN_ROOT}` (if that's empty, use `~/Code/evolve`).

1. Run `uv run --project <root> python <root>/scripts/apply.py --revert $ARGUMENTS --dry-run` and show what it would do.
2. Then run it without `--dry-run`.
3. If the file was edited after evolve changed it and the patch no longer reverses cleanly, say so. Show the saved
   patch at `~/.evolve/applied/<id>.patch`, and do not force it.
