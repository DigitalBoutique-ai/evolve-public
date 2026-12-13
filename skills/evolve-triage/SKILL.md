---
name: evolve-triage
description: How to read and present evolve findings - the per-account reports from /evolve:improve-system, item IDs, the hours-saved ranking, confidence and weak signals. Use when showing, explaining or deciding on evolve report items.
---

# Reading evolve findings

**Accounts are walls.** Each account has its own report (`~/.evolve/reports/<date>/<account>.md`). Never quote one
account's evidence, rules or skills while discussing another; across accounts, give counts only.

**The ranking.** hours/week = occurrences per week × median active minutes lost per occurrence × confidence. Every item
shows its inputs. "measured" minutes come from turn timestamps (capped per occurrence); "default" minutes come from
`report.default_minutes` in config and deserve less trust. Most items are small; that's normal. Lead with the few
that matter rather than reading the list out.

**Confidence** (0 to 1) blends sessions (5 or more count fully), distinct days (3 or more), evidence count (10 or more)
and agreement between the deterministic signal and the LLM labels. Scheduled or headless jobs are halved: no person
waited. Items below `report.weak_confidence` (0.4) are in the weak-signals appendix: mention them only if asked.

**Sections.** Keeps getting this wrong (a new rule and its target file), Skills worth creating, Skills to fix (a
diff), Rules that aren't working (a rewrite of an existing rule), Automate this (workflow, faster path, build path,
effort). Last run's promises reports whether accepted items landed and whether their signal dropped by half.

**Presenting.**
- Give the item ID with each item so it can be decided: `/evolve:decide <id> accept|reject|later [note]`.
- Say plainly when an item rests on a single session or default minutes.
- A rule drafted from one rejected tool call may be overfit: say so instead of selling it.
- Nothing is applied by deciding. Accepted items are applied one at a time, with a diff shown first, by `/evolve:apply`.
