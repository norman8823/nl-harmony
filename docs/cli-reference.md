# Harmony CLI Command Reference

A quick reference for the `nlh` command. Run `nlh --help` to see top-level commands and `nlh <command> --help` for accepted flags.

> **Before you begin:** Run commands from your target project's directory, or use `nlh --project /path/to/project ...`. Harmony uses the nearest `harmony.json` (or `--config /path/to/harmony.json`) and keeps task state in that project's `.workflow/` directory. Project selection options go **before** the command.

## Command overview

| Command | Purpose |
|---|---|
| `harmony` | Shortcut to launch Companion; accepts `--project`, `--config`, `--port`, and `--no-browser`. |
| `nlh doctor --json` | Read-only local setup readiness report for Codex, Claude Code, the Harmony connection, and the setup skill. |
| `nlh doctor --json --check-auth` | Also query CLI login status, distinguishing authentication visible to this process from unverified multi-agent execution. |
| `nlh skill install` | Install the bundled `$harmony-setup` skill into the selected Codex home. |
| `nlh companion` | Launch the local Observability and Tasks interface. |
| `nlh inspect <id>` | Print task checkpoints, workflow graph, recorded runs, and evidence summary. |
| `nlh follow [--task-id <id>] [--backlog N] [--once]` | Follow running and queued work live in one terminal (alias `nlh watch`). Start it once: it follows whatever the Companion, desktop chat or CLI starts or approves, through queued tasks, reviews, corrections, validation and idle periods. Read only: it never starts, dispatches or stops anything and takes no lock, so Ctrl-C stops only the view and a restart reattaches to the same execution. |
| `nlh record --task-id <id> --role <role> -- COMMAND...` | Run a Claude or Codex invocation with telemetry associated with an existing task. |
| `nlh task resolve [--task-id <id>]` | Resolve a known task ID, or show the open tasks when an ID is missing. |
| `nlh task list --all --json` | Inspect existing tasks before creating or continuing work. |
| `nlh task start --title "Problem" --json` | Create or reuse a canonical task for a work request. |
| `nlh task start --title "Problem" --details "Summary" [--in-scope X] [--out-of-scope Y] --criterion "C" [--criterion "D"] --json` | Create a genuinely new task with the scope and acceptance criteria the user stated (repeat `--criterion`). Never invent criteria: without them the card is created incomplete and needs preparation. The definition is recorded as agent-stated, not human-reviewed, and grants no execution. |
| `nlh task readiness --task-id <id> [--json]` | Read-only check of what a paid run needs, each problem with a remedy (exit 3 when not ready). Never starts work or calls a model. |
| `nlh task prepare propose --task-id <id> --expected-revision N [--details S] [--criterion C ...] [--rationale R] --json` | Record a definition for an incomplete or existing (legacy) task as a separate, unreviewed proposal for the user to review. Changes nothing else. |
| `nlh task prepare brief --task-id <id> --expected-revision N --json` | The same step as Start's preparation and MCP `prepare_task_definition`: report the saved definition or current proposal, or copy the brief's labelled Acceptance criteria list verbatim into an unreviewed proposal. Never saves or starts. |
| `nlh task prepare save\|reject --task-id <id> --expected-revision N --proposal P ...` | Human only: save a proposal (as proposed or edited) or decline it. Saving changes only the definition; it never presses Start, grants `task_execute` or touches approvals. |
| `nlh task start --task-id <id> --json` | Continue the same task across prompts, turns, and runs. The JSON includes the compact checkpoint `context`; the CLI keeps no state, so retain `context_version` and pass `--known-context-version V` on repeat calls to receive only an unchanged envelope (omit it in a fresh session). |
| `nlh task checkpoint get --task-id <id> [--known-context-version V] [--force] --json` | Read the task's compact continuation context (handoff, live ticket/board authority, graph position, evidence pointers, `context_version`). Read-only. |
| `nlh task checkpoint update --task-id <id> --expected-revision N [--from FILE\|-] [--phase P] [--next-action A] [--reset] --json` | Revision-checked handoff update; refused when stale. Cannot change status, gates or authorization. |
| `nlh task results [--json]` | Read-only account of the current execution-queue session: completed and unfinished tasks, validation and review outcomes, recovery attempts, result links and the decisions needed. Same data as the queue panel. |
| `nlh task branch status --task-id <id> [--json]` | With `execution.branches` set: the task's recorded branch and whether the checkout could move for it. Read-only. |
| `nlh task branch checkpoint --task-id <id> --path P [--path Q] --message M [--wip --by NAME] [--json]` | Bind exact paths and content and request the `commit` approval; commits nothing. `--wip` is a human's explicit authorization of an unfinished commit, labelled `WIP:` with its real review state. |
| `nlh task branch apply --task-id <id> [--by NAME] [--json]` | Make the one authorized scoped commit and record it. Refused if the content, parent or approval changed. |
| `nlh task branch publish --task-id <id> [--by NAME] [--json]` | Request `publish` approval for the branch's exact current tip. Pushes nothing; later commits need a new request. |
| `nlh task branch authorize-checkpoints --by NAME [--task-id <id>]... [--revoke] [--json]` | A human's standing authorization for reviewed scoped checkpoints of queued work, so tasks hand over without a commit approval each. Covers workflows the queue dispatches from now on, or the named tasks. Never pushes, merges or deploys. |
| `nlh task branch wrap [--push --authorized-by NAME \| --push --publish-approved-only] [--json]` | End-of-day plan from the recorded branches, commits and prepared draft PRs. Read-only unless `--push`, which only fast-forwards permitted task branches and verifies them on the remote. Never merges or creates a PR. |
| `nlh codex install` | Install the user-level prompt hook and local Companion tools. |
| `nlh codex status` | Show connection configuration and active local boards. |
| `nlh task relate <id> --follow-up-of <other-id>` | Link an existing task to an earlier task without deleting either record. |
| `nlh task relate <id> --depends-on <other-id>` | Declare an explicit execution prerequisite; cycles and changes to claimed workflows are refused. |
| `nlh task remove-dependency <id> --depends-on <other-id> --expected-revision REV [--note REASON] [--by NAME]` | Audit removal of a prerequisite at the current revision. Exact retries are safe; existing execution consent does not cover the broader operation. Starts nothing. |
| `nlh task archive <id>` | Hide a completed task from the active board, preserving its history. |
| `nlh task restore <id>` | Return an archived task to the board. |
| `nlh task cancel <id> --expected-revision N [--reason TEXT] [--json]` | Cancel a task that will not be done. No further phase, dispatch or approval happens; it becomes Cancelled and archived only once the recorder's evidence, read at that moment, shows nothing of it running; missing, unreadable or malformed evidence keeps it pending with the reason. Force-stop is not supported: a running phase ends on its own. Cancelled tasks are hidden from `task list` unless `--all`. |
| `nlh approval request <id> ...` | Create a revision-bound request for human approval of a particular action. |
| `nlh approval show <id>` | View a task's approval requests, bindings, and decisions. |
| `nlh approval decide <id> ...` | Record an approve, request-changes, or defer decision. |
| `nlh approval execute <id> ...` | Record the result **after** an approved action has been executed and verified. |
| `nlh --version` | Print the installed Harmony version. |
| `nlh --help` | Show general CLI help. |

**Creating tasks:** Use **Companion → Tasks → Add task**, `nlh task start`, or
describe new work in a connected local Codex terminal. There is no `nlh task create`
subcommand. Before creating a card, check existing task scopes; follow-up prompts
for the same problem continue the existing task ID. For a genuinely new task,
pass the scope and acceptance criteria the user stated (`--details`,
`--in-scope`, `--out-of-scope`, `--criterion`; MCP `start_task` takes `scope`
and `acceptance_criteria`). Never invent criteria. Route an incomplete or
existing card's definition through `nlh task prepare propose` (MCP
`propose_task_definition`) for the user to review; intake and preparation never
authorize execution.

For automatic tracking from any repository, follow the README's
[local Codex setup and first-launch hook review](../README.md#work-from-any-repository).
Codex uses the local tools to update In Progress, Blocked, and Done; completed
work is labeled **Completed by Codex** with its summary. Ordinary questions and
the end of a turn do not by themselves create or complete a task.

## Start and inspect

```bash
harmony                              # reuse the running Companion, or launch one if none is running
harmony --project /path/to/board-project  # launch from any directory
nlh companion
nlh companion --no-browser --port 0   # pick a free port and print its URL
nlh inspect 3                          # inspect task #3
nlh task resolve --task-id 3
nlh task archive 3                     # task must be Done
nlh task restore 3
nlh task cancel 4 --expected-revision 2 --reason "duplicate of #3"
nlh task relate 5 --follow-up-of 3
```

The Companion defaults to your configured port, otherwise port `8765`. A task's board position never grants permission to commit, merge, or publish.

## Follow execution live

```bash
nlh follow                 # every task and the execution queue; leave it open
nlh follow --task-id 7     # one task only
nlh follow --once          # the current state, then exit
```

Start or queue tasks in the Companion (or desktop chat) and watch them here. Each
status line names one state: `[RUNNING]` a phase or check is in flight,
`[WAITING]` an approval, the release gate or a queue turn, `[BLOCKED]` a human
decision is needed (stopped, failed, recovery required, uncertain, parked, or a
paused queue), `[FINISHED]` completed, cancelled or superseded, `[IDLE]` nothing
to follow yet. Between them it shows each phase's start and end, the provider's
messages, the commands it runs and their output, Harmony's own validation suites
test by test as they run, and their recorded results.

A Claude phase's shell commands (its builds and test runs) show their output
line by line while they run, marked `┆`: Harmony gives the phase a shell prefix
(`CLAUDE_CODE_SHELL_PREFIX`, `harmony/command_tee.py`) that runs each command
unchanged and copies what it prints to `.workflow/executions/<task>/<run>.commands.log`.
If you already set your own `CLAUDE_CODE_SHELL_PREFIX`, Harmony keeps yours and
that phase's output appears when each command returns. A Codex phase (the
review and its test runs) is followed the same way: Codex runs each command as
`zsh -lc`, so Harmony gives it a `ZDOTDIR` whose `.zshenv` restores your own
`ZDOTDIR` and runs the command through the same copy, with your startup files
read as before. Its sandbox writes only temporary directories, so that log is a
link to a private temporary file. With a login shell other than zsh, a Codex
command's output appears when it returns. A phase with no new output for a
minute gets a "still running" line naming the command it is waiting on.

The follower only reads the files Harmony already writes (`.workflow/executions`,
the execution queue and the run records), so stopping it never affects the
execution, and starting it again attaches to the same work with the last few
lines of the running phase; nothing is started or repeated.

## Record a model run

Use an existing, authorized task ID. The final `--` separates Harmony options from the CLI command being recorded.

```bash
nlh record --task-id 3 --role planner -- \
  codex exec --json --sandbox read-only -m YOUR_CODEX_MODEL - < plan.md
```

For a Claude implementation run, use a real approved task and load the packaged PR guard settings:

```bash
D="$(python3 -c 'from pathlib import Path; import harmony; print(Path(harmony.__file__).parent / "direct-workflow")')"
export HARMONY_PR_GUARD="$D/direct-workflow-pr-guard.py"

nlh record --task-id 3 --role writer -- \
  claude -p "Implement the approved task" --model opus \
  --output-format stream-json --verbose \
  --settings "$D/release-settings.json"
```

Supported roles are validated by the recorder; `writer` means implementation, and `correction` means addressing review findings. **Investigators** require an explicit `--base-commit SHA` and read-only isolation; see the [workflow guide](../harmony/direct-workflow/README.md) for the checked command and restrictions. `nlh record` records an invocation, but does not autonomously plan or dispatch an entire workflow.

For additional run options:

```bash
nlh record --help
```

## Human approvals

Approvals are specific to a **task, gate, action, and revision**. They do not execute Git operations.

**Request approval** once the required task review and verification steps have passed:

```bash
nlh approval request 3 \
  --action commit \
  --summary "Reviewed local changes ready to commit" \
  --evidence evidence/verification.md
```

**Inspect the pending request:**

```bash
nlh approval show 3
nlh approval show 3 --json
```

**Record a decision.** Use the exact `--request`, `--gate`, and `--binding` from the current approval offer. Choose **one** of `--approve`, `--request-changes`, or `--defer`. Requesting changes also requires `--note`.

```bash
nlh approval decide 3 \
  --request REQUEST_ID --action commit \
  --gate GATE_ID --binding BINDING_TOKEN \
  --request-changes --note "Please address the failing test"
```

**After** a commit, merge, or publication has been explicitly approved, actually performed, and verified, record the result:

```bash
nlh approval execute 3 \
  --request REQUEST_ID --action commit \
  --binding BINDING_TOKEN \
  --succeeded --result-ref COMMIT_SHA \
  --evidence evidence/commit-verification.md
```

This last command only **records evidence**. It never performs the Git operation. Commit, merge, and publication require separate authorization.

## Global options and additional help

```bash
nlh --project /path/to/project companion
nlh --config /path/to/project/harmony.json inspect 3
nlh approval request --help
nlh approval decide --help
nlh task archive --help
```

For detailed workflow scripts, checkpoints, graphs, and approval semantics, see the [workflow guide](../harmony/direct-workflow/README.md) and [Companion guide](../harmony/task-board/README.md). Those are in the same GitHub repository.

[← Back to Harmony](../README.md)


### Verified setup completion

`nlh doctor` is read-only and never completes onboarding. Before a newly approved
paired workflow, run `nlh setup begin --task-id ID` on the selected board. After
its recorded Codex plan, Claude implementation, and independent passing Codex
review, run:

```sh
nlh setup verify --run-id PLAN --run-id IMPLEMENTATION --run-id REVIEW -- python3 -m unittest discover -s tests
```

The trailing command is executed locally; choose the actual project checks.
No agents are launched by these setup commands. Completion requires fresh runs
from that task, successful recorded event streams, no permission denials, a
passing independent review, and a successful local check. Historical runs are
excluded. The task, evidence hashes, command/result and connection binding persist
in `.workflow/onboarding.json`; task/run records are unchanged. Changed connection
configuration or missing/changed evidence requires fresh verification. Companion
refreshes Setup, shows “Harmony setup complete!”, and keeps diagnostics accessible.
