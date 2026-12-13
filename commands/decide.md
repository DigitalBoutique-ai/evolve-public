---
description: Accept, reject or defer an evolve report item - /evolve:decide <item-id> accept|reject|later [note]
argument-hint: "<item-id> accept|reject|later [note]"
allowed-tools: Bash
---

Record a decision on an evolve report item. The evolve plugin root is `${CLAUDE_PLUGIN_ROOT}` (if that's empty, use
`~/Code/evolve`).

Run: `uv run --project <root> python <root>/scripts/decisions.py $ARGUMENTS`

Report the line it prints. If it fails because the item ID isn't found, list the IDs in the newest report with
`decisions.py --status` and ask which one was meant. A rejected item stays hidden until its evidence doubles. An
accepted item waits for `/evolve:apply` (Phase 4); nothing is changed outside `~/.evolve/` by deciding.
