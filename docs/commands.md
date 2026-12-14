# orchd command reference

[繁體中文](commands.zh-TW.md)

Based on argparse in `orchd/cli.py` and dynamic fields in `orchd/goals.py`. All commands, subcommands, positional arguments and flags are covered below. Every level supports `-h` / `--help`.

## Remember these for daily use

| Command | Purpose |
| --- | --- |
| `orchd orch restart` | Replace the Desktop-bound Orch, adopt open tasks and rebind. |
| `orchd list` | Check open tasks and health. |
| `orchd doctor` | Check machine readiness. |
| `orchd upgrade` | Update the uv-installed program and managed home rules. |
| `orchd orch verify-tools --op-id ID --orch-id ORCH --expected-session SESSION --expected-job JOB` | Operator-only verification after an exact controller refresh; no install, restart, adoption or dispatch. |

## Clean up an unbound Orch

Use `orchd orch prune` for a read-only preview, or
`orchd orch prune --orch ID --apply --routing-config PATH` to stop and archive a single eligible
Claude Orch from an Operator terminal. Cron can invoke one batch command with
no target IDs:

```crontab
*/15 * * * * /absolute/path/to/orchd orch prune --apply --routing-config /absolute/path/to/orch-prune.toml
```

Use the profile environment and executables visible to that scheduled job.
The local TOML manifest lists the effective configuration files of all legacy
Slack and LINE listeners using that profile. Use an empty list for a provider
with no legacy listeners. For LINE configurations containing `@bound`,
include the Orch IDs resolved by the running listeners in `line_bound_owners`.
LINE resolves that alias at startup, so keep this list synchronized with
running listener ownership during cutovers.

```toml
slack_configs = ["/absolute/path/to/slack-accounts.toml"]
line_configs = ["/absolute/path/to/line-listener.toml"]
line_bound_owners = ["example-orch"]
```

For per-chat Desktop entries, pruning requires a matching Desktop rollout in
`archived_sessions/` and no active rollout or continuation segment in `sessions/`.
A compressed `.jsonl.zst` archive requires `zstd` on PATH. Missing or ambiguous
evidence keeps the binding. Fixed entries, listener bindings, pending work,
questions and workflows remain protected. Only idle or confirmed exited Claude
and orchd-managed Codex controllers qualify. After verified exit the entry key
is kept for history and its binding is cleared. Reopening a pruned chat
prompts you to start a new chat. It cannot resume the old controller.

Batch cleanup waits until each new Orch is at least ten minutes old, and
overlapping batches skip. Each stop rechecks Desktop, legacy listener and
native channel bindings, plus open tasks and pending work. Archival requires
a verified job exit. An `unconfirmed` result can be reconciled by a later run.

## BREAKING CHANGE: upgrade commands

Orch commands now require an explicit `orch start|stop|restart|list|attach` action. The old entry points were removed; there are no aliases. Update scripts, shell aliases, runbooks and handoff notes using this table. Existing flags and action behavior stay the same.

| Before upgrade (removed) | After upgrade |
| --- | --- |
| `orchd orch [--model ...] [--no-attach]` | `orchd orch start [--model ...] [--no-attach]` |
| `orchd orch-stop ID` | `orchd orch stop ID` |
| `orchd orch-restart [ID]` | `orchd orch restart [ID]` |
| `orchd orchs` | `orchd orch list` |
| `orchd attach ID` | `orchd orch attach ID` |

Removed entry points exit with code 2 and point to the new command. Without a subcommand, the Orch command prints its action help and exits with code 2; it does not start an Orch. `--help` still exits with code 0.

## Installation and maintenance

| Command and complete arguments | Description | Common example |
| --- | --- | --- |
| `orchd init [--from OLD_HOME] [--no-trust] [--entry-per-thread]` | Create home/interface templates and configure trust without overwriting edited templates. | `orchd init` |
| `orchd doctor [--profile example] [--json] [--no-input]` | Check machine readiness; on the first terminal run, offer to save the projects directory. `--json` / `--no-input` never prompt. | `orchd doctor` |
| `orchd upgrade` | Update from the recorded source, then migrate home rules; `--dry-run` previews only, `--migrations-only` retries without reinstalling. | `orchd upgrade` |

`init --from` copies content from an old Orch home. It replaces destination files that still match an unmodified init template; other existing files are kept and listed. It skips `.git`, `.gitignore`, `.DS_Store`, `.claude`, `.codex`, and `AGENTS.md`; `--no-trust` skips Codex trust writes and Claude trust checks. Doctor exit codes: 0 passed, 1 required check failed, 2 required check unknown. `--profile example` is an optional fictional layout.

## Orch management

| Command and complete arguments | Description | Common example |
| --- | --- | --- |
| `orchd orch start [--model MODEL] [--no-attach]` | Start a Claude Orch and attach by default. | `orchd orch start --model sonnet` |
| `orchd orch stop ORCH_ID` | Stop the named Claude Orch. | `orchd orch stop ORCH_ID` |
| `orchd orch restart [OLD_ID] [--model MODEL] [--dry-run]` | Replace an Orch, adopt its open tasks and rebind its Desktop entry. | `orchd orch restart` |
| `orchd orch list [--all] [--json] [--restore ORCH_ID]` | List live/resumable Orchs; restore clears archival and resets death observation. | `orchd orch list` |
| `orchd orch attach ORCH_ID [--viewer]` | Attach to an existing Orch; resume its conversation if idle. | `orchd orch attach ORCH_ID` |
| `orchd adopt NEW_ORCH (TASK_ID ... [--from OLD_ORCH] \| --from OLD_ORCH) [--force]` | Operator: transfer open tasks to another Orch. | `orchd adopt NEW_ORCH --from OLD_ORCH` |

`orch start` uses `[orch].model`, with `opus` as the factory default; `--no-attach` only starts it. `orch list` hides dead, unknown and archived Orchs by default; `--all` includes them and `--json` emits the complete inventory. `orch attach --viewer` opens Ghostty. After `NEW_ORCH`, provide at least one `TASK_ID` or `--from OLD_ORCH`; both may be used together. `adopt --from` transfers all open tasks or limits named task IDs; `--force` also permits transfer from an alive/unknown owner and notifies it.

### Orch model setting

Set `[orch].model` in the active profile's `config.toml`. Use `opus`, `sonnet`, or a full Claude
model ID. `orchd config set orch-model sonnet` edits the setting, and `orchd config show` reports its
source and resolved model ID. Precedence is `--model`, `ORCHD_ORCH_MODEL`, the config file, then the factory default.
This applies to new Orchs, including those created by per-chat Desktop entries. A resumed session or a
restart without `--model` uses the existing Orch's recorded model.

## Desktop entry

| Command and complete arguments | Description | Common example |
| --- | --- | --- |
| `orchd binding [--entry NAME] [--new \| --to ORCH_ID \| --status]` | Bind the Desktop interface to a live Claude Orch, or inspect the binding. | `orchd binding` |
| `orchd entry thread (--issue-refs REFS \| --issue-ref REF \| --question-id ID \| --task-id TASK) [--entry NAME] [--limit N] [--per-question-limit N] [--cursor C] [--json]` | Read-only entry threads from a private DB copy: issue-ref summaries, or full question/task threads with pagination. | `orchd entry thread --question-id 101 --limit 3 --json` |

Run `orchd init` first to create the interface configuration. `binding` defaults to entry desktop. It starts an Orch when there is no binding yet; otherwise it reuses the binding. A stopped or confirmed-dead bound Orch causes an error: use `--new` explicitly to start and rebind, leaving the old Orch's open questions with it. A session retired by Claude for idling can resume in place; a failed resume also requires `--new`. Mutually exclusive modes: `--new` starts a new Orch, `--to` selects a live Orch, `--status` reads binding/health/questions/delivery only. `--status` reports whether the saved thread can be verified against a rollout; an unverified result can also indicate inaccessible rollout files. If a legacy thread binding is wrong, run `orchd binding --clear-thread`; the next verified Desktop status or relay binds the caller thread again.

Use `orchd init --entry-per-thread` in a new Interface folder to start one Orch per verified Desktop chat. See [Desktop per-chat setup](entry.md#每個-desktop-聊天各自綁定-orch).

## Tasks and goals

| Command and complete arguments | Description | Common example |
| --- | --- | --- |
| `orchd list` | Show open tasks, worker/Orch health and unread delivery failures. | `orchd list` |
| `orchd watch [--since HH:MM]` | Watch the live Orch/worker message timeline. | `orchd watch` |
| `orchd summary [--since HH:MM]` | Summarize workers, models, questions, parallelism and tokens per Orch. | `orchd summary` |
| `orchd board --html PATH` | Write a private static HTML snapshot without consuming inbox. | `orchd board --html /tmp/orchd-board.html` |
| `orchd snapshot --json [--schema-version 1|2] [--answered-limit N]` | Read dashboard JSON from a private DB/WAL copy without migrations or inbox consumption. | `orchd snapshot --json --answered-limit 100` |
| `orchd dashboard [--json]` | Show the configured Dashboard Page and last reported sync status. | [Dashboard setup](dashboard-status.md) |
| `orchd task-question answer --task ID --question-id ID --text-file PATH --idempotency-key KEY [--actor dashboard\|operator]` | Answer the latest pending worker question with durable idempotency; prints a JSON receipt. | `orchd task-question answer --task abc --question-id 42 --text-file /tmp/answer.txt --idempotency-key dashboard-42` |
| `orchd task-question dismiss --task ID --question-id ID --reason TEXT --idempotency-key KEY [--actor dashboard\|operator]` | Dismiss an expired decision with a durable audit and Orch inbox event; sends nothing to the worker. | `orchd task-question dismiss --task abc --question-id 42 --reason expired --idempotency-key dismiss-42` |
| `orchd task link --task ID --ref REF [--actor orch\|operator] [--idempotency-key K]` | Set the parent ref with an event superseding the previous link; prints JSON, no tracker writes. | `orchd task link --task example-task --ref jira:DEMO-7` |
| `orchd task unlink --task ID [--actor orch\|operator] [--idempotency-key K]` | Clear the current ref while preserving history; no task or tracker status change. | `orchd task unlink --task example-task` |
| `orchd goal add\|set\|show\|list\|export` | Manage central goals through the five subcommands below. | `orchd goal list` |
| `orchd goal add REPO [GOAL_OPTIONS]` | Create a goal for a repository and record its audit actor. | `orchd goal add example --type goal --intent "Ship a reviewed change"` |
| `orchd goal set GOAL_ID [GOAL_OPTIONS]` | Update a goal and its audit history. | `orchd goal set GOAL_ID --status waiting --ball Operator` |
| `orchd goal show GOAL_ID` | Read a goal, linked tasks and complete history. | `orchd goal show GOAL_ID` |
| `orchd goal list [--repo REPO] [--status active\|waiting\|paused\|done]` | Read goals filtered by repository or status. | `orchd goal list --repo example` |
| `orchd goal export --md [--repo REPO]` | Print a Markdown snapshot of central goals. | `orchd goal export --md` |

Both `--since` flags use local HH:MM today. `watch` starts after the last message ID whose timestamp is before the cutoff, then follows new messages; it defaults to the last 30 minutes. `summary` selects tasks created at or after the cutoff and summarizes all messages belonging to those tasks; it defaults to all tasks. Board writes a file; rerun to refresh it.

`snapshot` requires `--json`. It includes goals/history, open tasks, entry questions/reply metadata and separate worker question/answer evidence. `--answered-limit` is non-negative and defaults to 100; it limits only recent answered entry questions, while current/queued questions (including held) remain unlimited. Historical bindings and closed task links stay visible. Worker questions await Orch triage; worker confirmation/execution remains unknown. The output includes `generated_at`, `source_db`, output contract `schema_version` and actual database `schema_fingerprint`. Missing, corrupt or incomplete databases produce an error and a non-zero exit code.

### Ordered goal scope

`goal add/set --issues '["github:example/project#1","jira:DEMO-2"]'` replaces the
ordered issue scope; omit to preserve, `[]` to clear. Existing goals require
`--expected-revision N` from `issue_scope.revision` returned by goal_list/show.
MCP uses `goal_set({goal_id, expected_revision, fields: {issues: [...]}})`.
Dashboard reads use `snapshot --json --schema-version 2`; the additive capability
distinguishes unsupported, unset and explicitly empty scope without migration.
See [goal scope and upgrade contract](goals-board.md#ordered-issue-scope-refs-48).

### Parent references: CLI, MCP and snapshot v2

These behaviors match main `9bfb35a`. REF is `github:owner/repo#N` or
`jira:KEY-N`, with positive N. Validation checks format only, without checking
tracker existence or access. Both CLI actions default actor to orch; actor is
audit attribution. Keys are task-scoped and generated/returned when omitted.
Replaying the same key and payload returns the original receipt without restoring
a superseded ref; reusing a key with a different ref or actor fails. JSON receipts
include task_id, issue_ref, changed, actor, created_at, message_id, supersedes,
idempotency_key and status. Failures print JSON and exit 1.

Links use last-writer-wins supersession, preserving history rather than rejecting
replacement. There is no expected-ref flag or conditional update on the old value.
Orch maintains refs and must confirm the current ref before changing it.

MCP tools (there is no shell dispatch command):

- `dispatch` accepts optional `issue_ref`; omission leaves the task unlinked.
- `dispatch` without `model` uses the configured worker default (factory `sonnet`, Claude Sonnet 5.5). Worker aliases form a tier ladder defined by the built-in catalog plus optional `[models.*]` in `~/.config/orchd/config.toml` (`orchd config show` prints the effective table): tier 1 `terra` (GPT-6.1 Terra, `gpt-6.1-terra`, Codex) and `sonnet`, which `auto` chooses between by remaining quota; tier 2 `sol` (GPT-6.1 Sol); tier 3 `fable` (Claude Fable 5.1) and `astra` (GPT-6 Astra, `gpt-6-astra`). `retry` with `model="escalate"` moves one tier up (other vendor first); review pairs the other vendor at the same tier (terra↔sonnet, sol→sonnet, fable↔astra), and that pairing applies whatever the reviewer's tier; only `auto` is limited to tier 1. Example override: `[models.terra]` + `id = "gpt-6.2-terra"`; fields are `id`, `vendor` (codex|claude), `quota` (codex|claude: the quota bucket the alias draws on; defaults to its vendor), `tier`. A new process reads the file; no code change or reinstall. `[interface]` `model`/`effort` set what `orchd init` writes into the Desktop interface's `.codex/config.toml` (factory `gpt-6.1-terra`, `low`). Quota providers keep their stored keys: `sol` is the Codex bucket (`limit_id` codex), `sonnet` the Claude bucket. Terra, Astra and Fable have no price in `stats` (unpriced, not guessed).
  See [Worker model setting](#worker-model-setting). `retry` still requires `model`. `backend=app-server` needs a Codex model,
  so explicitly requesting app-server while the effective model is `sonnet` is rejected; pass `model=sol`.
  Omitted backend is resolved after model: new `sol` uses app-server, `sonnet` keeps Claude. Explicit `backend=exec` preserves the Codex exec path; existing attempts are unchanged.
  Other required arguments retain their existing rules.
- `task_link` requires `task_id` and `ref`, with optional `idempotency_key`.
- `task_unlink` requires `task_id`, with optional `idempotency_key`.

Both link tools require a caller thread id and use actor orch. They do not check
whether that Orch owns the task, like close and followup; Orch must verify the task.
Dispatch spawns the worker before writing the link. A link failure after spawn
returns an error, but the task/worker may already run without a link. Use list_open
or snapshot to identify the created task and current ref, then repair with
task_link or CLI link instead of blindly dispatching another worker.

`orchd snapshot --json --schema-version 2` includes `issue_ref` on top-level and
embedded tasks (null when unlinked), plus
`issue_links: {version: 1, available: true, history: [...]}`. History retains link,
unlink and superseded audit events. v1 omits these additions. Snapshot stays
read-only, without migrations or tracker calls. Missing fields in older versions
do not prove that tasks have no parent.

For older MCP dispatch schemas without issue_ref, record the formal parent in
instructions and report the unavailable dependency. After upgrading, confirm
and add the formal link. See [issue-linked workflow](issue-linked-workflow.md).

### GOAL_OPTIONS: every add/set flag

`--actor ACTOR`, `--fields JSON`, and the following field flags (both subcommands support all of them):

```text
--type --intent --pg --sprint-goal
--done-when --evidence --authority --status
--ball --blocker --source --plan
--sprint-start --sprint-end --follow-up-date --last-confirmed-date
--deadline --last-progress-date --waiting-nat-since --companies
--v --j --linked-tasks
```

Every field flag takes a value. General fields are text; dates use YYYY-MM-DD. `--companies` takes a JSON string array; `--linked-tasks` takes a JSON array of objects with `task_id` and boolean `goal_critical`. `--v` is a number from 0–10 recording Operator-approved value; `--j` is 1, 2, 3, 5 or 8. `--type` is goal/continuous; `--status` is active/waiting/paused/done. `--fields` is a JSON object with underscore field names; flags override it. To clear optional dates or v, pass JSON null through `--fields`, for example `orchd goal set GOAL_ID --fields '{"deadline": null, "v": null}'`. `--deadline null` and `--v null` do not work; do not override the null with a flag for the same field. Repo is immutable after creation. `--actor` defaults to `operator:<OS user>` and is audit attribution, not authentication. See [goals and board](goals-board.md).

## Worker model setting

Personal settings live in `~/.config/orchd/config.toml` (`ORCHD_CONFIG_DIR` moves the directory), next to `init.toml`:

```toml
[worker]
model = "sol"   # sol | sonnet; omit for the factory default, sonnet
```

Precedence for the dispatch default: explicit `model` on the dispatch (flag) > env `ORCHD_WORKER_MODEL` > config file > `sonnet`.
Every layer is validated, even when a higher layer would win: an invalid flag, env value or file setting is an error, and nothing
falls through. Only an omitted flag (`null`) and an empty `ORCHD_WORKER_MODEL` count as unset; an explicit empty string, `0` or
`false` is an error. A missing file is fine; a directory at that path, invalid TOML, or a wrong shape (for example `worker = "sol"`
instead of a `[worker]` table) is an error that names the file. The value is read on every dispatch, so a running MCP server needs no restart.
`orchd config set/unset` edit only the `model` line (all other bytes, CRLF line endings included, stay as they were; a new line follows the file's own ending style) and refuse, writing nothing, unless the file re-parses to the same data apart
from `worker.model` (dotted or inline `worker` forms are refused: edit those by hand). The file keeps its permissions; a new one
is created `0600` in a `0700` directory.
`ORCHD_CONFIG_FILE` names an exact file and outranks `ORCHD_CONFIG_DIR`; it is a test/advanced hook, and `orchd config show` prints
which one chose the file (`file-source`).
`config show` also reports `worker-backend` with source `model-default`: `app-server` for effective `sol`, `exec` for `sonnet` (its existing Claude runtime). This derived field is read-only, not a config key; override it per dispatch with `backend=exec`. Retry retains a stored Codex attempt backend unless explicitly overridden. Existing exec workers are not migrated and can open a viewer only between turns. New app-server workers and Claude workers support native attach while busy or idle; app-server FIFO answers/followups wait until all viewer windows close.

`answer` and `followup` on a Claude exec worker use three socket delivery outcomes (MCP entry points; there is no separate CLI command):

- Failure before writing any frame data (for example, a missing socket or refused connection): nothing was delivered, and text is kept as a queued answer. Orchd checks the Claude daemon's job list. Only a missing or listed-dead job confirms the worker ended; the error then directs you to `retry`, which starts a new worker with the context and queued text. An alive or unknown result, including a failed or stale job query, says `cannot reach the Claude worker right now`: use `answer(flush=true)` later; if you have independently confirmed the worker ended, use `retry` and the queued text goes to the new worker. A followup event records `failed` while its instruction stays queued.
- Failure during `sendall`: delivery is uncertain. The result is `status=failed` with `uncertain=true`; no new text is queued and a followup event records `uncertain`. The worker may have received the message: check worker status or read its log before deciding whether to resend. Earlier queued answers remain pending and may also have reached it; confirm before flushing them again.
- Error after the complete frame was written, including a shutdown error after the peer read and closed: counts as delivered. Answer and followup report normal success, write their receipts and do not queue or automatically resend the text.

A Claude `interrupt` follows the same stages, but never queues its correction for a replacement worker. A connect failure says `interrupt was not delivered`; a write failure returns `failed` with `uncertain=true` and asks you to check status or logs before resending. A completed frame counts as delivered. Orchd never retries or respawns by itself, and Codex workers are unchanged.

Review always uses the other vendor than the author and has no setting.

```bash
orchd config show                   # every setting, its value and source (env | file | default), plus the file path
orchd config get worker-model       # prints the effective value, e.g. sonnet
orchd config set worker-model sol   # validates, then writes the file
orchd config unset worker-model     # remove the override from the config file; ORCHD_WORKER_MODEL, if set, still wins, else sonnet
orchd config get projects-dir       # effective project root (ORCHD_PROJECTS > file > checkout parent > ~/projects)
orchd config set projects-dir ~/projects   # absolute or ~/ path; same writer the first-run `orchd doctor` prompt uses
```

`worker-model`, `orch-model`, and `projects-dir` are written by the same in-place editor: only that one line changes, CRLF and the
file's mode are kept (a new file is 0600 in a 0700 directory), and it refuses to write when the result would not re-parse
to the old data plus the one change.

## Worker reporting

| Command and complete arguments | Description | Common example |
| --- | --- | --- |
| `orchd ack TASK_ID` | Acknowledge the assigned task before working. | `orchd ack TASK_ID` |
| `orchd progress TASK_ID "TEXT"` | Send an interim update; keep the task running. | `orchd progress TASK_ID "Tests passed; preparing review"` |
| `orchd ask TASK_ID "QUESTION"` | Submit a question or full action preview, then end the turn and await an answer. | `orchd ask TASK_ID "Approve this complete action preview: ..."` |
| `orchd report TASK_ID --status done\|blocked --summary TEXT [--evidence TEXT]` | Submit the final result and evidence; done still awaits verification. | `orchd report TASK_ID --status done --summary "Docs updated" --evidence "Commit and test results"` |
| `orchd verify TASK_ID [--timeout SECONDS]` | Verifier worker: rerun the locked verification command at the locked SHA. | `orchd verify TASK_ID` |

Quote text containing spaces. Report evidence defaults to an empty string; supply commits, tests and unverified items. Verify is for configured verification tasks; timeout is in seconds. Preview outward actions with ask and await an explicit answer. Report done does not imply deployment or acceptance.

## Internal and advanced

| Command and complete arguments | Description | Common example |
| --- | --- | --- |
| `orchd mcp [--role orch\|entry] [--entry NAME \| --entry-per-thread]` | Run the stdio MCP server for Orch or Entry tools. | `orchd mcp --role entry --entry desktop` |
| `orchd flush TASK_ID [--after-pid PID]` | Turn-shell integration: deliver queued answers after Codex exits. | `orchd flush TASK_ID --after-pid PID` |
| `orchd stats [--since TIME] [--json]` | Read source-backed task/token counts and cost estimates by Orch/task type. | `orchd stats --json` |
| `orchd close TASK_ID` | Stop a task worker and clean its worktree only when safe. | `orchd close TASK_ID` |
| `orchd stuck-close` | Read-only: tasks stuck at `close pending`, with the last error and next step. See `docs/runbooks/stuck-close.md`. | `orchd stuck-close` |

`mcp` defaults to role orch and entry desktop; entry names apply to entry role. Flush is shell integration, not a normal manual reporting step. `stats --since` accepts local HH:MM today or ISO-8601 with Z/offset; default is all time and cost is estimated. Close stops a worker and may delete its worktree; follow task authorization.

## Common workflows

### Restart the Desktop-bound Orch

```sh
orchd orch restart --dry-run
orchd orch restart
```

Restart already stops the old Orch, confirms death using fresh runtime/socket probes, starts the replacement, adopts open tasks and rebinds Desktop when it was bound to the old Orch. After starting, it waits at most 30 seconds in total (probe time included; each probe is limited to the remaining budget) for the new Orch's job to publish a pid/status (`wait-alive` step, ADR-0004); a job that stays retired fails there with the manual recovery hint. It leaves the daemon and task workers running. The model defaults to the old Orch's model; use `orchd orch restart OLD_ID --model sonnet` to select explicitly. Without OLD_ID, a missing/stale Desktop binding prints candidates and stops for selection.

Restart is not idempotent: after a `wait-alive` timeout the replacement may still be running. Use the OLD_ID and NEW_ID from the failed result and recover in this order from a trusted local Operator shell:

1. Run `orchd orch list --all`. Continue only once NEW_ID is alive and OLD_ID is stopped. If uncertain, stop here; only if NEW_ID is confirmed not running, `orchd orch stop NEW_ID` and restart.
2. Record `orchd binding --status` and whether Desktop was bound to OLD_ID before restart. Inspect `orchd interface list`, including disabled registrations and pending counts. Skip interface rebind if there are no registrations. Otherwise **all registered interfaces must belong to OLD_ID**; mixed owners require manual investigation, not a forced migration.
3. Inspect `orchd list` and `orchd intake backlog --owner OLD_ID`. Run `orchd adopt NEW_ID --from OLD_ID` only if OLD_ID has open tasks or received receipts; skip it if both are empty. Check `committed` and notification errors. If adoption committed but notification failed, read ownership back before retrying.
4. If step 2 permits interface migration, preview it before committing:

   ```sh
   orchd interface rebind --from OLD_ID --to NEW_ID --dry-run
   orchd interface rebind --from OLD_ID --to NEW_ID
   ```

   Proceed only if dry-run succeeds and its owners/counts match the inspection. The commit rechecks the all-interfaces source-owner condition. It moves registrations and pending requests, preserves tokens, reply routes and acknowledgement state, and wakes NEW_ID. Check `committed: true`, null values in `interface_wakes`, and no `wake_error`. A wake failure does not roll back ownership: read it back, fix notification delivery and let the daemon's durable retries deliver the wake; do not reverse the migration.
5. Recheck `orchd binding --status`. Run `orchd binding --to NEW_ID` only if Desktop originally pointed to OLD_ID and has not been changed concurrently. Coordinate with other Operators to prevent binding edits during recovery: the CLI has no compare-and-swap, so a read alone cannot prevent a concurrent write. Leave an unrelated or changed binding alone.
6. Read back `orchd list`, `orchd intake backlog --owner NEW_ID`, `orchd interface list` and `orchd binding --status`. Confirm tasks, received receipts, interfaces and the expected Desktop binding belong to NEW_ID. In NEW_ID's Orch, use `interface_requests` to verify the pending request IDs (paginate as needed) and confirm the interface wake arrived. `binding` alone does not move interfaces or pending requests.

After adoption and rebinding, restart sends the replacement a continuation prompt to read the handoff notes, the previous Orch’s own notes if present, and its live inbox and open tasks. A sent prompt is a transport result. If delivery is unconfirmed, attach to the replacement and use the printed fallback prompt `盤點上次` (take stock of previous work). If any step fails or is uncertain, follow the printed recovery commands and inspect task ownership before retrying: adopt can be committed even if notifications fail. An explicitly selected Orch that was not Desktop-bound leaves Desktop binding alone; use `orchd orch attach NEW_ID` to talk to it.

### Set up a new computer

1. Install the [requirements](../README.md#requirements), sign in to Claude Code/Codex, and configure your own Git/SSH access locally.
2. Install the public program and initialize the local templates:

   ```sh
   uv tool install git+https://github.com/NatChung/orchd.git
   uv tool update-shell
   orchd init
   orchd doctor
   ```

3. If you have a locally copied old Orch home, use `orchd init --from OLD_HOME` to copy its notes. Unmodified init templates are replaced; other existing files are kept. This copies home content; it does not transfer the database, running sessions or workers. Set personal paths/account mappings locally; see [configuration](../README.md#configuration). Do not commit credentials or machine settings.
4. Accept Claude trust manually in `~/orch/home`. Run `orchd binding`, open `~/orch/interface` in Codex Desktop, select the interface permissions created by init, request status first, then describe your work. `binding --status` checks the entry.

### Upgrade

```sh
orchd upgrade
orchd doctor
```

Upgrade installs the newest default-branch commit from uv's recorded source, dropping branch pins while keeping database/personal settings. Check the reported commit; the package version can remain unchanged. Existing sessions, daemon and MCP processes are not restarted and may keep old code. Finish active work and start new sessions/MCP processes with the new program; use the restart workflow when replacing an Orch.

For an archive/legacy install, reinstall from the public HTTPS source first; see [migration](../README.md#migrating-from-the-private-repository). Checkout installs must be updated in their own checkout.

See [dashboard answers and snapshot v2](dashboard-answers.md) for `entry-question answer`,
`entry-question un-snooze`, lifecycle fields and exact reply-to-worker receipts.

`snapshot --json` defaults to the legacy v1 contract. Select the new lifecycle and
reply receipt contract explicitly with `--schema-version 2`. `entry-question answer`
always prints JSON; it has no `--json` flag.

### Worker ask summary

Every worker `orchd ask ID "QUESTION"` must start with the following block.
Use plain language, about 5 lines and at most 300 characters; keep SHAs, paths,
logs, all required evidence and exact send previews after the standalone divider.
If there are no options, write `選項：無`. The impact line is optional.

```text
【給 Operator 的摘要】
要你決定：是否送出這份變更供審查？
選項：A 送出／B 暫緩
建議：選 A，測試已通過，可以交給 reviewer 檢查。
不回覆的影響：變更會保留在分支，等你決定。
---詳細---
完整送出預覽、測試輸出與證據放在這裡。
```

CLI `ask` warns on stderr without rejecting legacy bodies. MCP `ask_nat`
uses the same contract and returns an additive `warnings` list when the opening
block is missing. When quoting a worker question, put the Operator summary in
`text` and the full verbatim preview after `---詳細---`; quoting preserves the body.
For quote-only calls, the quoted worker body is checked instead of the quote prefix.
MCP warnings appear only in the result, after validation succeeds; they are not
also printed to stderr. Warnings do not mean the question was rejected or approved.

### Privileged help and machine capabilities

Before asking Operator to run a privileged command, check and try suitable self-serve options within the task's authorization. For example, try a user-scope Node.js install or a portable archive with the user PATH before a machine-wide install. Check whether an existing WSL distro permits passwordless `wsl -u root` and whether a container in WSL can provide a service such as SQL Server; do not request another distro if the existing solution suffices. On macOS and Linux apply the same principle before asking for sudo. Existing scope and approval rules still apply.

Discover capabilities from the current environment and any available local machine notes kept outside the repository (for example, a user-maintained home-directory note). Recorded facts are hints, not proof: verify availability and permissions now, without assuming access or committing machine-specific configuration. If Windows UAC is unavoidable, prepare and review a single `Start-Process -Verb RunAs` command so Operator only needs to approve the prompt. The question must include the command and explain which suitable options were tried and why they failed.

Home rules are updated automatically after program upgrade, using versioned steps, backups and managed blocks. See [migration behavior](upgrade-migrations.md) for `orchd upgrade --dry-run`, `--migrations-only`, custom paths and legacy first-run instructions.


## Output size limits

MCP `list_open` returns a bare list of tasks while its final reply fits 60,000 bytes on the wire. If it would not
fit, or you pass `limit` or `with_counts`, it returns `{total, showing, truncated, tasks, hint, next_cursor}`
(`shown` is an alias of `showing` on every page); pass `next_cursor` as `cursor`, with the same other arguments,
to read the rest.
Each walk uses a stable `(created_at, id)` position and the first page’s high-water: new tasks wait for the next
walk, and tasks closed during the walk are skipped. A single task too large for a page has its long text fields
shortened with a `…[truncated N chars]` marker.
`model_reason` in `list_open` and `inbox` is text-capped (500 characters, with a marker). `intake_pending` pages are
cut so the final reply stays within 60,000 bytes as well as by `limit`; follow `next_cursor`. CLI `list` output is not
limited. `inbox` returns priority pages within the same wire budget, with field previews and remaining counters.
Use `inbox(message_id=..., field=..., offset=...)` to read full text in slices. Only messages in a successfully
written and flushed MCP page are marked read; messages outside the page remain unread. See [inbox](inbox.md).
