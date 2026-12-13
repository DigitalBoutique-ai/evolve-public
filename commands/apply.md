---
description: Apply accepted evolve items one at a time - shows each diff and waits for your confirm before writing
argument-hint: "[item-id]"
allowed-tools: Bash, Read
---

Apply accepted evolve report items. The evolve plugin root is `${CLAUDE_PLUGIN_ROOT}` (if that's empty, use
`~/Code/evolve`). Run scripts as `uv run --project <root> python <root>/scripts/apply.py ...`.

1. `apply.py --list` shows accepted items not yet applied. If `$ARGUMENTS` names an item, do only that one.
2. For each item, **one at a time**:
   - Run `apply.py --plan <id>`. Show the diff exactly as printed, the target path, and the diff sha.
   - Ask the user to confirm this item. This per-item confirm is required, whatever else the session said.
   - On yes, run `apply.py --item <id> --confirm <sha>`. On no, skip it. Then move to the next item.
3. Report what was written. For skills, report the 3-prompt test: which prompts fired the skill and which didn't. If it
   failed and a revised description was saved, say where it is, and that it was not written. Applying it means
   accepting it as a new change.
4. Undo any item with `/evolve:revert <id>`.
