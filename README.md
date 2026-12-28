# evolve

A Claude Code plugin that reads your recent agent sessions (Claude Code, Codex, claude.ai exports) on your own Mac
and tells you what your agents keep getting wrong, which skills to create or fix, and which manual work should become
automations. Every finding comes with the evidence and an estimate of the hours a week it costs. Nothing changes
until you accept it, see the diff and confirm it.

**Status: v1 (0.1.0).** Ingest and redaction, detection, per-account reports with Accept / Reject / Later, apply and
revert, a scheduled run with notification and email, and a local dashboard all work. macOS only.

## Requirements

- macOS (scheduling uses launchd, notifications use `osascript`).
- Python 3.12 and [uv](https://docs.astral.sh/uv/).
- [Claude Code](https://claude.com/claude-code), with the `claude` CLI on `PATH`. Labelling and drafting run
  `claude -p` on redacted text and are billed to your Claude account, within the budgets you set.
- Optional: Codex CLI sessions, claude.ai exports, other Macs reachable over `ssh`.

## Guarantees

- **Local only.** Nothing leaves the machine except `claude -p` calls on redacted text (labelling, drafting,
  skill tests), the summary email if you turn it on (titles and hours only), and `ssh`/`rsync` to your own machines over the LAN. The report server binds to 127.0.0.1 only.
- **Redact first.** Every session is redacted as it's read, before it's stored, ranked or sent to a model. Raw files
  from your other Macs are held in `~/.evolve/raw/<machine>/` only until they're read, then deleted, even on failure.
  Everything evolve keeps is redacted.
- **Accounts are walls.** Every record carries one `account`. Sessions that can't be attributed are stored as
  metadata only (`account: unknown`, no turns) and are never mined.
- `--dry-run` on every script.

## Install

1. Download the latest release
   ([evolve.zip](https://github.com/DigitalBoutique-ai/evolve-public/releases/latest/download/evolve.zip)) and unzip it
   to `~/Code/evolve`, or clone it with
   `git clone https://github.com/DigitalBoutique-ai/evolve-public.git ~/Code/evolve`. Then:

   ```bash
   cd ~/Code/evolve
   uv sync
   mkdir -p ~/.evolve
   cp config.example.yaml ~/.evolve/config.yaml
   ```

2. Set your Mac's name, home folder, session folders and accounts:

   ```bash
   open -e ~/.evolve/config.yaml
   ```

   For one Mac and one Claude login, replace everything in the file with this. Set `hostname` to what
   `scutil --get ComputerName` prints and `home` to your home folder. `me` is only a label. Keep the budgets: without
   `label_budget_usd` the labelling budget is 0 and that stage is skipped.

   ```yaml
   machines:
     my-mac:
       primary: true
       hostname: "Your Mac's name"
       home: /Users/you
       sources:
         - { agent: claude, path: ~/.claude, account: me }

   accounts:
     me: {}

   label_budget_usd: 5.00
   report:
     budget_usd: 2.00
   ```

3. Preview. This shows what evolve would read and how it redacts it, and writes nothing:

   ```bash
   uv run python scripts/ingest.py --dry-run --sample 3
   ```

4. Build your first report. This uses your Claude account without asking first, within the budgets in your config ($5
   for labelling and $2 for drafting):

   ```bash
   uv run python scripts/pipeline.py --force --no-pull --skip-email
   ```

5. In Claude Code, run these one at a time. The last one opens the report with working Accept / Reject / Later buttons:

   ```
   /plugin marketplace add ~/Code/evolve
   /plugin install evolve@evolve
   /evolve:improve-system
   ```

Optional: run it twice a week. The first command shows what would be installed, the second turns it on. Email stays off
until you set `email.transport`.

```bash
uv run python scripts/schedule.py install --dry-run
uv run python scripts/schedule.py install --yes
```

## Run

```bash
uv run python scripts/ingest.py --discover-ids        # which account IDs live in each config dir
uv run python scripts/ingest.py --dry-run --sample 3  # parse + redact, write nothing
uv run python scripts/ingest.py --pull --sample 3     # pull other Macs, ingest, show the demo
uv run python scripts/ingest.py --since 2026-11-01    # override the window (max 30 days)
```

Output: one redacted JSON record per session at `~/.evolve/sessions/<account>/<agent>/<session_id>.jsonl`,
plus a run summary in `~/.evolve/runs/`. The window defaults to "since the last successful run" (first run:
4 days). `--since` and `--dry-run` never advance the state.

`scripts/redact.py` also works on its own: `redact.py < file.txt`.

### Find friction

```bash
uv run python scripts/detect.py --top 10                         # signals per account, written to ~/.evolve/signals/<run>/
uv run python scripts/inventory.py                               # skills, commands and rule files, with fire counts per account
uv run python scripts/label.py --per-account 32 --dry-run        # read cached labels: heatmap + violated rules, no spending
uv run python scripts/label.py --per-account 32 --yes            # label with claude -p (spends money, capped by label_budget_usd)
```

`detect.py` is deterministic and local. `label.py` sends redacted transcripts (≤ 30k tokens each) to
`claude -p --model sonnet` in an isolated invocation (no settings, tools, MCP or session persistence). Labels are
cached per session transcript, so rerunning costs nothing unless a session changed. The budget is per run and
counts every earlier invocation (`~/.evolve/runs/<run>-label.json`); the script never spends without `--yes` or a
typed yes. Rule violations land in `~/.evolve/signals/<run>/<account>.violations.jsonl`.

### Reports and decisions

In a Claude Code session: `/evolve:improve-system`, then `/evolve:decide <item-id> accept|reject|later [note]` and
`/evolve:status`. The same from a shell:

```bash
uv run python scripts/report.py --dry-run        # rank and estimate the drafting cost; nothing written
uv run python scripts/report.py --no-draft       # write the reports without drafts (no spending)
uv run python scripts/report.py --yes            # draft with claude -p, within report.budget_usd per run
uv run python scripts/serve.py --open            # the reports on 127.0.0.1 with working Accept / Reject / Later
uv run python scripts/decisions.py <id> accept   # or reject / later, with an optional note
uv run python scripts/decisions.py --status
```

Output: `~/.evolve/reports/YYYY-MM-DD/<account>.md` and `.html` (one per account), `<account>.items.json`, and an
index page with counts only: totals per account, per section, and per earlier report (`index.json` keeps each
report's totals for the next one). Each account page starts with every item ranked by hours a week. Opened as a file,
its buttons copy the `/evolve:decide` command; served, they record the decision. Decisions go to
`~/.evolve/decisions.jsonl`.

Items are ranked by **hours saved per week = occurrences per week × median active minutes lost per occurrence ×
confidence**, and every item shows those inputs:

- **Occurrences per week**: the signal's count scaled to a week of the run's window.
- **Minutes lost**: measured from turn timestamps where possible, and capped per occurrence (`report.cap_minutes`).
  - A correction counts from the wrong turn until the person gets control back.
  - A tool failure or permission prompt counts the time until the next turn.
  - Where there are no timestamps to measure from, `report.default_minutes` is used and marked "default".
- **Confidence** (0 to 1) is 0.3 × sessions (5 or more counts fully) + 0.2 × distinct days (3 or more) + 0.2 ×
  evidence count (10 or more) + 0.3 × agreement between the deterministic signal and the LLM labels. It is halved
  for scheduled or headless jobs.
- **Weak signals:** items below `report.weak_confidence` (0.4) go to the weak-signals appendix.
- **Drafting:** at most `report.max_per_section` items per section are drafted, and at most `report.max_items` per
  account.

Drafting makes one `claude -p` call per account, with the same isolation as `label.py`:
- Everything sent is redacted, including rule and skill text.
- Drafts are cached, so a rerun costs nothing.
- Spending requires `--yes` (or a typed yes) and stays within `report.budget_usd` for each run.

Skill fixes are shown as a diff that is built locally against the real file.

Each item has a stable ID: a hash of its kind, account and the thing it acts on (signal, rule or skill), so it is
recognised across runs. Rejected items stay hidden until their evidence doubles. "Last run's promises" checks each
accepted item:
- whether it landed (the `evolve:<id>` marker is in the target file);
- whether the signal it targeted dropped by at least half (working), rose by half (regressed), or neither (no effect).

### Apply and revert

In a session: `/evolve:apply` and `/evolve:revert <item-id>`. From a shell:

```bash
uv run python scripts/apply.py --list                         # accepted items not applied yet
uv run python scripts/apply.py --plan <id>                    # show the diff and its sha; writes nothing
uv run python scripts/apply.py --item <id> --confirm <sha>    # write exactly that diff (or --item <id> in a terminal: it asks)
uv run python scripts/apply.py --revert <id> [--dry-run]      # undo it from the saved patch
```

Only `accept` decisions that haven't been applied yet are processed, one at a time. A write happens only after its
diff has been shown, and only if the file still matches that diff (sha check).

What each kind of item does:
- **Rule:** appended under `## Rules added by evolve` in its target file, with an `<!-- evolve:<id> -->` marker.
- **Rule rewrite:** the existing bullet is replaced in place. The bullet is found by recomputing the inventory's rule
  ID from the live file.
- **New skill / skill fix:** written to `report.skills_dir`, then tested with 3 isolated `claude -p` runs: 2 prompts
  that should fire the skill and 1 that shouldn't. Each run is a throwaway project holding only that skill, with
  `--setting-sources project` and `--tools Skill`.
  - If the test fails, one revised description is retested.
  - The revision is saved to `~/.evolve/applied/<id>.revised.md`. It is never written on its own.
- **Automation:**
  - A full build prompt is written by `claude -p`.
  - It is filed to the build-prompt queue folder (`paths.hot_folder/<project>/<name>.md`).
  - It is tracked in `~/.evolve/hot.json` for the 4 am reminder.

Every step is logged to `decisions.jsonl`: item_id, account, decision, applied_at, target_path, diff_sha and
test_result. Every change is kept as `~/.evolve/applied/<id>.patch`. Revert deletes a file evolve created (only if
it is unchanged since), or reverses the patch with `patch -R` (only if it still applies cleanly).

### Schedule and notify

```bash
uv run python scripts/schedule.py install --dry-run   # show the rendered launchd plists and the diff
uv run python scripts/schedule.py install --yes       # write them to ~/Library/LaunchAgents and load them
uv run python scripts/schedule.py status | uninstall --yes
uv run python scripts/pipeline.py --dry-run           # is a run due, and what would it run
uv run python scripts/pipeline.py --force             # run now
uv run python scripts/notify.py --dry-run             # preview the notification and the summary email
```

The jobs run on the primary machine only.

**`com.dbai.evolve`** runs `pipeline.py --if-due` at each slot in `schedule.days` / `schedule.time` (Monday and
Thursday 06:12 by default) and at login. Each run:
- does, in order: `--pull` → ingest → detect → inventory → label (`--yes --partial`, within `label_budget_usd`) →
  report (`--yes`, within `report.budget_usd`) → notification + email;
- logs to `~/.evolve/logs/run-<time>.log`.

Missed runs:
- launchd runs a slot missed during sleep on wake;
- a slot missed while the Mac was off is caught at the next login, through `RunAtLoad` and the missed-run check in
  `~/.evolve/schedule-state.json`.

Failures:
- Any stage failure sends a notification naming the stage and the log.
- It doesn't advance the state, so the next start retries.
- Ingest gets an explicit `--since` (the last successful run), so a failed run never loses sessions.
- A Mac that can't be reached (asleep, off the LAN) doesn't fail the run. Its pull is skipped, the notification names
  it, and the next pull from it starts at its own last good pull (`~/.evolve/pull-state.json`), no further back than
  `window.max_days`.

**`com.dbai.evolve.hot-reminder`** runs daily at 04:00. It reminds you about evolve build prompts in the queue folder
that haven't been run yet, and stays quiet when there are none.

**Notification:** sent through `osascript`.
- osascript notifications can't be clicked, so a dialog with an Open button opens the report index (`notify.dialog`).
- With `terminal-notifier` installed, the notification itself opens the report index instead.

**Email:** the top 5 items across all accounts, plus per-account counts. It holds titles and hours saved only, with
no quotes or evidence. `email.transport` chooses how it is sent:
- `smtp`: `smtp_host` / `smtp_user`, with the password in the macOS Keychain item `email.keychain_service`, never in
  the file. Store it with `security add-generic-password -s evolve-smtp -a <smtp_user> -w`.
- `mail_app`: macOS Mail sends it with the account already signed in there.
- `none`.

### Dashboard and local database

```bash
uv run python scripts/dashboard.py --open             # sync the database, then serve the dashboard on 127.0.0.1
uv run python scripts/dashboard.py --dry-run --open   # look around; decisions are checked, never written
uv run python scripts/evolve_db.py sync | stats       # build or refresh ~/.evolve/evolve.db by hand
```

Or `/evolve:dashboard` in Claude Code.

**The database** (`~/.evolve/evolve.db`, SQLite, standard library only) is an index over the files in `~/.evolve`,
which stay the source of truth. It holds runs, sessions (timing and counts only, never transcript text), detector
signals, every report's items, decisions, applies and reverts, and an event log. It is rebuilt from the files, and
incrementally: a session file is re-read only when it changes. Delete it at any time; the next sync brings it back.
Only events the dashboard alone saw (it was opened, for example) live nowhere else. Every scheduled run syncs it
after the report; a failed sync is a warning in the notification, never a failed run.

**The dashboard** is served like the report: 127.0.0.1 only, a random token in every URL, nothing fetched from the
internet. Pages:
- **Overview:** estimated value, a trend chart with daily, weekly and monthly views of active hours, sessions,
  friction signals and model spend (click a column to open that period in the log), the accounts, recent runs and
  activity.
- **Account:** the same value and trend for one account, then every item in a report, filterable by kind, status and
  section and sortable by hours, confidence, times seen or title, with the report history. Each row opens the item.
- **Item:** the proposal, the formula behind the hours, how it was measured, the quoted evidence, copyable commands
  to resume each session, its signals, how it ranked in every earlier report, its decisions, and Accept / Reject /
  Later buttons (recorded in `decisions.jsonl`, like `/evolve:decide`).
- **Runs:** every run's sessions, redactions by type, spend on labelling and drafting, unreachable Macs and signals.
- **Log:** every run stage, warning, error, report, decision, apply and revert, filterable and searchable.

**Estimated value.** Set `value.hourly_rate_usd` to see dollars; without it, hours only.
- *Waiting for your decision:* hours a week of undecided and "later" items in the latest report.
- *Accepted, not yet applied* and *applied and working* (applied, not reverted): hours a week.
- *Saved so far:* each applied fix's hours a week times the weeks since it was applied. This is the report's
  estimate carried forward, not a measurement; the report's "promises" column is where a fix is checked against
  what happened after.
- Monthly dollars are hours a week × 52 / 12 × the rate.

**Charts.** A session's active time is spread evenly over the days it spans, so one session left open for weeks
doesn't put all its hours on its first day. Sessions and signals count on the day a session started.

**Accounts stay walls.** The overview, runs and the all-accounts log show counts and hours only. Titles, quotes and
commands appear only on an account's own pages, and an item can only be opened, and decided, under its own account.

## Config

Everything machine- or account-specific lives in `~/.evolve/config.yaml`. `config.example.yaml` is the fully
commented reference. The key parts:

- **machines** — each with `hostname` (to recognise the local machine), `home`, `ssh_host` (`null` = local, or
  skipped if remote), and `sources`: a list of `{agent, path, account?}` where `path` is a
  `CLAUDE_CONFIG_DIR` or `CODEX_HOME`. Exactly one machine is `primary: true`.
- **accounts** — per account, the IDs the agents write into transcripts: `claude_account_uuids`,
  `codex_account_ids`. Find them with `--discover-ids`.
- **project_globs** — fallback `{machine, path, account}` rules on the session's working directory.
- **skip** — sessions that aren't your agents' work (e.g. claude-mem's observer agent, Codex Desktop mirrors of
  Claude sessions). Keys: `agent`, `entrypoint`, `cwd_glob`, `text_marker`, `zero_tokens`; all must match.
- **allowlist** — `emails`, `email_domains`, `phones` that survive redaction.
- **paths** — `global_md`, `hot_folder`, `inbox` (used by later phases; `inbox` is for claude.ai exports).
- **window**, **idle_gap_minutes**, and later-phase settings (`label_budget_usd`, `task_types`, `email`).

### How a session gets its account

1. **Explicit**: the account ID inside the transcript (Claude `accountUuid`, Codex `creator_account_id`) mapped
   in `accounts`; otherwise the source's `account`. When several Claude config dirs share one symlinked
   `projects/` folder, the folder only counts if exactly one of those dirs lists the session in its
   `history.jsonl`.
2. **Machine + path glob** from `project_globs`.
3. Otherwise **`unknown`**: reported as a count so you can fix the mapping.

If you leave a Claude source's `account` unset, only the transcript's account ID decides. That's the safe
choice when a config dir's login has changed over time.

### claude.ai exports

Drop `conversations.json` or the export ZIP into `inbox/<account>/`. The folder name is the account.
Re-imports are idempotent (matched on conversation ID). `inbox/` is git-ignored because exports are raw text.

## Add a machine

1. Make sure `ssh <host>` works non-interactively from the primary (key auth, host key accepted), over the LAN.
2. Add it under `machines:` with `ssh_host`, `home` and its `sources`.
3. `uv run python scripts/ingest.py --pull --dry-run -v` to check it's reachable.

Windows machines are out of scope for v1 (`os: windows` makes ingest skip them; see `WindowsAdapter`).

## Redaction

Typed placeholders (`[REDACTED:anthropic_key]`, `[EMAIL]`, `[PHONE]`) with per-type counts per run:
Anthropic, OpenAI, GitHub, AWS, Stripe, Slack, Google, Vercel and Neon key formats; JSON Web Tokens (JWTs); PEM
blocks; `Bearer` headers; credentials in connection strings; secret-looking `KEY=value` lines; inline prose like
"the password is …"; card numbers (13–19 digits, card prefix + Luhn check); high-entropy strings (Shannon
entropy > 4.0, length > 24, with allowlists for git SHAs, UUIDs and common ID shapes); emails and phone numbers
not on the allowlist.

## Tests

```bash
uv run pytest && uv run ruff check scripts tests
```

Fixtures are synthetic. Planted secrets are assembled at test time, and a regression test greps the whole
evolve home after a fixture run and fails if any of them survived.

## Wipe all evolve data

```bash
rm -rf ~/.evolve
```

## License

MIT. See `LICENSE`.

## Source & origin

- **Repo:** https://github.com/DigitalBoutique-ai/evolve-public (this public copy). Development happens in a private
  working repo; each release is exported from it with its notes and personal examples removed.
- **Origin machine:** not published.
- **Local path:** not published.
- **Deploy:** none. A Claude Code plugin you install and run on your own Mac.
- **Local-only setup:** `~/.evolve/config.yaml` and everything under `~/.evolve/`; launchd jobs in
  `~/Library/LaunchAgents/` when you run `schedule.py install`; an optional Keychain item `evolve-smtp` for SMTP email.
- **Updated:** 2026-12-13, Claude Code (Opus 5.5).
