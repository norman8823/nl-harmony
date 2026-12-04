# Optional Claude and Codex workflow

This guide is optional. Use it for the full Claude and Codex workflow, with
recorded runs, independent review, and approval gates. Basic Codex task tracking
only needs the [README setup](../README.md#install-and-start).

Harmony supplies durable records and checked commands; your agents or scripts invoke them. A typical task moves through **plan → implement → independent review → targeted correction (if needed) → human decision → verified action**.

**1. Establish the task and its context.** Define acceptance criteria and obtain execution authorization in the canonical ticket. The checkpoint keeps a compact handoff; the graph tracks allowed phases and bounded parallel investigation.

```bash
D="$(python3 -c 'from pathlib import Path; import harmony; print(Path(harmony.__file__).parent / "direct-workflow")')"

nlh task checkpoint get --task-id 1 --json   # every task starts with a minimal revision-1 checkpoint
nlh task checkpoint update --task-id 1 --expected-revision 1 \
  --phase planning --next-action "Define acceptance criteria"
python3 "$D/task_graph.py" init --task-id 1 \
  --investigators 0 --correction-ceiling 1
python3 "$D/task_graph.py" status --task-id 1
```

**Keep the handoff current.** The active agent updates the checkpoint at an approved plan, an implementation or review handoff, a blocker, completion, and any deliberate session handoff. Record concise decisions, relevant files, unresolved findings, evidence pointers and the next action; keep transcripts, logs and diffs in evidence files the checkpoint points to. Pass the revision you read; when an update is refused as stale, re-read the newer handoff and reassess instead of overwriting it. A fresh session, or one that lost the content after compaction, retrieves the handoff with only the task ID (`nlh task checkpoint get --task-id 1 --force --json` or MCP `get_task_checkpoint` with `force`). The CLI keeps no state between calls: retain the returned `context_version` and pass `--known-context-version` on repeats; MCP deduplicates only within one connection. The ticket, board and graph stay authoritative: a checkpoint never changes status, gates, approvals or authorization, and writing or reading one calls no model.

**2. Record work by role.** Once a task is authorized, `nlh record` captures machine-readable execution and attributes the result to its existing task ID. The commands below illustrate the explicit handoffs; prepare the referenced prompt files and use your supported model identifiers.

```bash
nlh record --task-id 1 --role planner -- \
  codex exec --json --sandbox read-only -m YOUR_CODEX_MODEL - < plan.md

export HARMONY_PR_GUARD="$D/direct-workflow-pr-guard.py"
nlh record --task-id 1 --role writer -- \
  claude -p "Implement the approved task" --model opus \
  --output-format stream-json --verbose \
  --settings "$D/release-settings.json"

nlh record --task-id 1 --role reviewer -- \
  codex exec --json --sandbox read-only -m YOUR_CODEX_MODEL - < review.md
```

Corrections return only the named review findings to the writer; the reviewer checks the resulting delta. Optional investigators use a pinned `--base-commit` and read-only isolation. Their findings must be recorded before review can start. The graph constrains execution; **it does not automatically spawn agents or choose models**.

**3. Request a decision, then prove the outcome.** When the required graph steps and review pass, the executing agent can request approval for a *specific* final action:

```bash
nlh approval request 1 --action commit \
  --summary "Verified local changes ready to commit" \
  --evidence evidence/verification.md
nlh approval show 1 --json
```

The human approves, requests changes with feedback, or defers. If approved, the agent must perform the action, verify it, and record evidence using `nlh approval execute`. Commit, merge, and publish are separate permissions; the Companion backend performs none of them itself.

**Start a task from the Companion (optional).** A To Do card shows **Start**. Pressing it is the only board action that can launch work. It runs one bounded selected-task workflow for that task: implement, independent review, then corrections within the ceiling. Each step is recorded with `nlh record`'s recorder under its own run id, and the workflow stops at the graph's release gate.

Record and approve the Codex plan before Start when the task requires planning. The version-1 `execution` entry configures the subsequent Claude writer, independent Codex reviewer, and Claude correction roles; it has no planner role. Start runs only the approved task workflow.

An exhausted failed-review workflow can receive a **separate bounded continuation offer** through
`POST /api/tasks/<id>/continuation`. Supply `request_id`, `expected_revision`, `remaining_scope`,
project-relative `evidence` files, and `validation` (`test_suites`, each with a relative `directory`
and exact `test_*.py` `pattern`, plus an existing absolute `jsdom_path`). This requests only; it
keeps the task Blocked and starts nothing. Inspect shows the remaining scope, original criteria,
effective models, exact test permissions and the configured automatic-correction allowance. Approve / Request Changes /
Defer use the existing execution approval controls.

Only explicit approval may activate that continuation. Activation rechecks the old workflow,
graph, evidence hashes, settings and independent process evidence. It preserves the old graph
byte for byte at `.workflow/executions/<id>/<old-workflow>.graph.json`, retains ledger history,
approvals and failed reviews, then creates a distinct workflow and graph with the allowance in that offer. It
clears only that old workflow's exhausted-review blocker. No original correction ceiling is
raised, and no task is automatically completed. A partial activation fails closed with no
dispatch; retain its graph archive and inspect the reported interruption before requesting any
further work. Never delete claims or evidence to recover it. Older continuation offers that did not explicitly
include a correction allowance retain their original zero-correction terms. A new offer includes the configured
allowance and any required budget; approving it covers those corrections and re-reviews without approval per pass.
New offers activate the ordinary selected-task contract, so existing workers can honor the approved allowance; the
ticket then carries no offer (its provenance is the approved request and the kickoff history), yet every prompt of
that cycle, writer, reviewer and correction alike, still states the approved remaining scope and evidence, so the
writer implements that delta rather than the original full task.
For a completed implementation, the continuation endpoint also accepts `reuse_implementation: true`: its offer
names the successful recorded writer and binds the current checkout. Approval starts at independent review;
changed checkout content or writer records refuse that start. Prior graphs and reviews remain intact.

**Recovering a stopped run from the Companion.** A task resting on a stopped workflow shows its
account in the Execution queue and in Inspect: what happened, why progression stopped, the failed
round's recorded findings, each required check as passed, failed, not run or skipped, what remains
and the recommended next action. Findings are only ever a reviewer's recorded text; when evidence
cannot be read the account says so, and no finding or pass takes its place. Recorded evidence opens
in the page by the id the account lists, with no filesystem or CLI access.

*Prepare continuation offer* (`POST /api/tasks/<id>/continuation/prepare`) makes the request above
with its scope taken from the recorded findings and its validation from the task's effective
settings. It grants nothing. The offer states the remaining scope, model roles, runs, limits and
required checks and any approved time or spend budget. Budget limits govern admission of the next phase,
not hard runtime termination: an admitted phase may finish over budget, but no successor phase starts
under exhausted limits. Runs use your configured provider accounts. *Authorize
continuation*, *Request changes* and *Defer* are the existing execution decision on that exact
request and binding. A decided or stale offer starts nothing, and the task stays blocked.

A continuation authorized while the checkout is busy keeps its approval and starts nothing. Once
the cause clears, *Start authorized continuation* (`POST /api/tasks/<id>/continuation/start`)
re-checks every guard and starts it once. It authorizes nothing itself.

A failed run's uncommitted work holds the checkout against queued tasks while branches are enabled.
The queue panel explains this. The work is never committed, discarded or moved and no branch is
switched by this; decide that task's recovery, or commit or move the work yourself.

**Queue outcomes in Codex.** The Harmony prompt hook tells a connected Codex session about the
queue's terminal outcomes and required decisions on the next prompt, once each, with a Companion
link. One prompt shows at most five; the others stay undelivered, are counted in that follow-up and
appear on later prompts. Delivered marks are stored in `.workflow/execution-queue/notices.json` and
survive restarts.
Running and waiting work produces nothing. The `get_queue_notices` MCP tool reads the same notices.
This is a follow-up on your next prompt and not a desktop push: nothing appears until you prompt
Codex, and a notice grants nothing.

A workflow whose independent review **passed** but whose result you have not accepted can be
**returned for corrections** through `POST /api/tasks/<id>/return-for-corrections`, with the same
fields. Requesting records one more decision next to the final review and changes nothing else: the
claim, the graph and the PASS stand, and accepting the result instead makes the offer stale. Only
Approve supersedes the claim, archives its exact graph the same way, supersedes its pending
completion offers and claims a new correction, validation and independent-review
workflow with the correction allowance explicitly included in its offer. Defer or Request Changes leave everything
as it was. It requires no live or uncertain run
of the task, a free checkout under the queue's rules, and a blocker-free open task. The new workflow
keeps counting the old claim's unattended retries, no grant is reset, an old commit approval does not
cover the new work cycle. Its result completes automatically unless human acceptance was explicitly requested. Repeating the same request is safe,
and after an interrupted or refused-for-now approval it is how the activation finishes.

The continuation's invocation-only validation profile allows the Claude writer to run the named
unittest commands, with the existing release guard retained. The Codex reviewer keeps source
read-only, can write test temporary files, and uses a network proxy restricted to loopback.
`HARMONY_JSDOM_PATH` is passed only to those recorded invocations. Global provider settings are
unchanged; an ordinary Start uses the same kind of profile from `execution.validation` (below).
Capability checks must pass before a paid continuation is activated.

These never start anything: agent and MCP updates, polls, reloads, activity sync, Cancel and Reopen. Reopen returns a Done or Cancelled task to To Do, visible again even if it was archived; its history is kept. Cards offer only their stage's actions: To Do shows Start, Inspect and Cancel; In Progress and Blocked show Inspect and Cancel, plus any genuine approval or continuation control; Done shows Inspect, Reopen and Archive. A task becomes Done only through gated completion; there is no manual Mark Done.

**Cancel a task.** Cancel (on the card, or `nlh task cancel <id> --expected-revision N`) records a cancellation at once: from then on no further phase, dispatch or approval happens for the task. It becomes **Cancelled** and moves to Archived only once Harmony can prove nothing of it is still running (the workflow worker is gone, the recorder shows no live or uncertain run). Until then the card says *Cancellation pending* and why. Per-task Cancel is cooperative: a phase already launched keeps its real result. For direct Claude hook observations, cancelling the card detaches tracking from the independent CLI session; it does not assert a process exit or manufacture model/CLI outcomes. Managed worker attempts still require their own settled recorder proof. Later hooks cannot revive the cancelled card. The separate Stop orchestration control can interrupt verified managed workers; it does not terminate independent agent sessions. History, evidence and approvals are retained, and a cancelled task never counts as Done.

**Define the task at intake, or prepare it later.** An agent that creates a card can state its definition explicitly: `nlh task start --title T --details "Scope summary" --in-scope ITEM --out-of-scope ITEM --criterion "Acceptance criterion"` (repeat the list flags), or MCP `start_task` with `scope` (`summary`, optional `in_scope`/`out_of_scope`) and `acceptance_criteria`. The same validation applies everywhere: 1–30 distinct criteria of 3–1000 characters, and `details` must equal `scope.summary` when both are given. The definition is stored with its provenance (*stated at agent intake, not reviewed*); intake never invents criteria, never grants execution and never changes the definition of a card it reuses (a different definition is refused with the remedy). Without explicit criteria, the details' one labelled *Acceptance criteria* list is copied verbatim into the structured field and marked unreviewed, through the existing adapters; other prose is never read as criteria. Intake without criteria still creates the card, and the result says what is missing.

A task that lacks a definition, including an older one, is prepared through a separate, revision-bound path:

- **Propose** (`nlh task prepare propose --task-id ID --expected-revision N --criterion …`, MCP `propose_task_definition`): records an *unreviewed proposal* bound to the current definition. Nothing else changes.
- **Save** (Inspect → *Preparation & readiness*, or `nlh task prepare save --task-id ID --expected-revision N --proposal ID` or with the definition flags/`--from FILE`): a human saves a proposal as proposed, an edited version, or a definition typed directly. The original brief, history, approvals and review records are kept. A stopped claim can be settled for this save only while its worker lock is free and its recorder records and attempts positively establish that it is finished. Live, uncertain or unreadable ownership refuses the save. The old workflow is archived, and its budgets, retry consumption and unresolved decisions carry into the successor. Done, cancellation, stale revisions and stale proposals still refuse a save.
- **Reject** (`nlh task prepare reject …` or Inspect): declines a proposal.

Ordinary preparation never presses Start, records a launch intent or grants `task_execute`. A saved definition is part of what an execution approval covers, so an earlier request for the old definition can no longer be approved. Ordinary board edits still cannot write the definition (`PATCH` refuses it).

**One review for a prepared managed task.** The intake skill automatically persists definition drafts, including batches, without moving them out of To Do. Clicking **Start** on a draft opens its combined definition and managed-run offer in the execution approval area. **Approve & start** saves the displayed definition and authorizes that exact run in one human decision; a separate definition Save is optional. Missing prerequisites block the offer, and changed terms require fresh review. **Back to To Do** or reloading abandons an unapproved preview without changing the stored draft or granting execution.

For an **explicitly approved clarification**, a human may add `--approve-clarification --note "what was approved"` to the save (API: `approve_clarification: true` and `note`). This records an exact new execution binding through the existing approval handler, linked to the previous approval; it does not infer semantic equivalence. Execution settings, permissions, retry allowances and budget must still match the prior consent. Any unresolved scope/permission decision is named in that offer. Without this explicit option an ordinary definition edit remains unauthorized by the old approval. A save interrupted between claim settlement, ticket write and approval can be retried with the same original revision and content: it finishes that operation once, without launching anything. A pending old Start intent is retired rather than allowed to launch changed content.

Start and its approval callback journal the exact request, claim and intended ticket write in the existing ledger before changing the ticket. An interrupted write is completed by retrying that same Start, without losing consent or creating another claim. Dispatch waits until the write is settled. A newer conflicting task edit is preserved; the error names the retained operation and supported Cancel path instead of offering an approval that cannot resolve a write conflict. Workflow-placement bookkeeping does not invalidate otherwise unchanged consent.

Historical `#task` references and `follow_up_of` relations do not create execution prerequisites. Declare one explicitly with `nlh task relate ID --depends-on OTHER_ID`. Its identity enters the execution digest, so adding a dependency cannot silently alter an existing approval. Explicit dependencies must be complete; branch-enabled workflows also establish that the dependency's accepted work is carried. The global accepted-work and runtime-integrity checks still apply.

Explicit dependencies must form an acyclic graph. Direct and indirect cycles are refused under the board lock, with the cycle named and no ticket changes. Remove an incorrect prerequisite with `nlh task remove-dependency ID --depends-on OTHER_ID --expected-revision REV --note "reason"`. This shares the canonical store handler, audits the removed relation, actor and time, and requires the current card revision. Replaying the immediately preceding exact removal is harmless; older or conflicting revisions are refused. Removing a prerequisite invalidates execution consent (including a legacy unbound grant); review a fresh execution offer before starting the broader operation. Historical references and `follow_up_of` remain unchanged.

Dependency changes cannot rewrite an active or unsettled workflow claim, or a live worker's definition. Finish its supported recovery first; when abandoning a stopped operation, use `nlh task cancel ID --expected-revision REV`, wait for safe cancellation to settle, then reopen the task through Inspect before removing the dependency and reviewing fresh consent. Never edit ticket JSON to clear a claim.

Queue pause acknowledgment and launch admission are ordered by the queue lock. The admission boundary is the durable `launching` token with a held worker lock in `begin_dispatch`, not queue selection or subprocess startup. If pause wins, the selected claim, request and applicable consent remain pending across restart; explicit resumption admits that same operation once. If admission wins, the admitted worker may start and finish after pause is acknowledged. No queue lock is held across subprocess startup. Normal advancement, recovery and worker-exit successors share this boundary. Explicit manual Start remains distinct from operator queue pause and still obeys checkout ownership and authorization guards.

Use **Queue** on the To Do cards to prepare a run when the Companion queue is idle. Review each execution request in the queue, then choose **Start queue** once all waiting entries are approved. Each task runs in order after its predecessor reaches verified completion and releases its checkout. Approvals made while a worker is active leave queued tasks waiting. If a required check ultimately fails within the task's approved limits, the queue pauses with the reason. Review the task in Inspect before choosing **Continue** to proceed past it. A required completion decision holds the current task until that decision is resolved. Existing execution, checkpoint and delivery permissions still apply.

The Execution queue shows its waiting entries and the task running from it, if any. **Remove** returns a waiting card to To Do with its definition and approvals intact. **Queue** can reuse a current Start offer. **Start queue** can use each task's separately approved, current task-only pause exception while the repository-wide pause stays in effect. A subsequent Stop or repository Pause revokes those exceptions.

The queue keeps a durable operator dispatch hold separately from uncertain-worker holds. `POST /api/queue/pause` accepts `{paused: true, expected_revision: N, reason: "review"}`; `paused: false` releases only that operator hold and launches nothing. Queue advances, worker-exit callbacks and restarts honor it. It does not kill a phase already admitted. Queue views report this hold and disable Run next. After review, an explicit advance rechecks already queued recoverable holds using fresh worker/recorder proof and applicable consent. An outside failure does not authorize automatic recovery. Exhausted limits, human placement decisions and uncertain workers remain held. A proven pre-provider dispatch failure needs no worker exit callback: the queue settles it immediately and retries within the existing worker recovery allowance; equivalent consent is reused, while exhausted allowances require specifically authorized additional work.

Provider budgets govern phase admission, not hard runtime termination. An admitted phase may finish over the limit; its full recorded usage is accounted for at settlement even when it is the final review. No later provider phase is admitted under exhausted or unmeasurable limits. A passing admitted review proceeds to verified local completion. An explicitly required human acceptance gate still waits for its human decision; exhausted provider budgets never skip evidence, safety or acceptance requirements.

**Check readiness.** `nlh task readiness --task-id ID` (exit 3 when not ready), MCP `get_task_readiness`, `GET /api/tasks/<id>/readiness` and Inspect all show the same read-only report. Each problem comes with a remedy. The report covers the definition, blockers and cancellation, running work, the effective configuration and models, the permissions the actual invocations carry (read from their argv) and cheap local probes: provider executables and `python3` on PATH, the validation suites, jsdom and a writable temporary directory. It also says whether the connected coding-agent adapter offers this Companion's intake schema; a mismatch is reported with its remedy and does not block a run. Authentication is always reported as *unknown*: no login, network or model call is made; run `nlh doctor --check-auth` before approving paid work. A sandbox or permission profile is never treated as proof of authentication.

Start launches only if the task meets all of the following; otherwise it says what is missing and starts nothing:

- It has a scope and acceptance criteria.
- It has no blocker.
- Kickoff is configured, including a validation profile.
- The readiness checks show no problem.

How Start proceeds depends on the task's authorization:

- **Authorized** (`authorization.granted`): it starts without a further prompt.
- **Not authorized:** Inspect shows an execution approval (`task_execute`) with the scope, criteria and each role's provider, model and effort. Approve there to start exactly that offer.
  - A changed task or changed settings needs a new approval.
  - One approval starts one workflow.
  - Release, commit, merge and publication approvals never authorize execution; each keeps its own gate.

One Companion can run tasks in several repositories. Start resolves the task's Project assignment or its
unambiguous recorded origin and shows the execution repository in the approval offer. It reads that repository's
`harmony.json` for models, validation, branches and local delivery. Missing configuration or an unavailable target
blocks Start with the repository named. Existing single-project tasks retain their original target.
The shared board retains task IDs, checkpoints, execution records, provider switches and the serial queue.
A task with managed execution history keeps its repository. Create a new task to work in another repository.

**Settings** stores a mode for each repository. **Off** stops new automatic tracking, **Track only** follows CLI
tasks and usage, and **Managed** also permits approved workflow execution. Claude reports repositories at startup
and Codex reports them on its first prompt. New discoveries start Off and appear in Settings with a new indicator.
Choosing a mode takes effect in existing sessions on their next prompt and survives Companion restarts.
Repositories already tracked before this feature keep Track only, while the Companion repository keeps Managed.
Each Managed repository has its own Pause / Resume control. A pause lets the admitted phase finish, preserves the
operation and evidence, and holds further phases. Other repositories remain eligible in the serial queue.
Resuming rechecks the existing consent and continues the same workflow without spending a recovery retry.
Repository modes and Pause / Resume are the execution controls. An older global stop is migrated into pauses on
the Managed repositories, preserving the hold while removing the global layer.

**Start from chat.** A connected coding agent can do the same without a board click, through two MCP tools on the same services:

- `offer_task_execution` (asked to "start task 80"): retrieves the card and returns its execution offer: scope, criteria, each role's model, the validation checks, the correction and retry limits and any local activation terms. Nothing launches. An unauthorized To Do task gets the same bound `task_execute` request a board Start records; a task that is already authorized is only shown. New work is first created with `start_task` (scope and acceptance criteria). A card that is only added to the backlog never gets an offer, and an undefined one gets preparation instead.
- `decide_task_execution`: the user's explicit answer to exactly that offer. *Approve* is recorded `via: chat` and continues that same Start, which moves the card to In Progress. While another workflow, a recorder run, a local delivery or the branch check holds the checkout, it queues the task instead and reports the hold. *Defer* or *Request changes* starts nothing.
- A repeated message or decision never starts work twice. An approval recorded before an interruption is continued, and a claim that was never dispatched is dispatched once. If the binding, definition or settings changed, nothing starts and a fresh offer is returned for a new decision. The board's own controls still decide the same request. Final acceptance, commit, merge and deployment stay separate gates.

Before every provider start, including the first, the workflow re-reads the ticket and `harmony.json`. It stops without starting anything if any of these hold:

- the scope, criteria or effective role settings changed;
- the validation profile or the invocations' permissions changed, or a readiness check now fails;
- its authorization was withdrawn;
- a blocker was added;
- its task graph changed elsewhere;
- the recorder shows another run of the task.

A workflow claimed before readiness checks existed (its claim records no `contract`) keeps the settings, invocations and approval digest it was started with, and every check above except the readiness checks; adding a validation profile for new work does not stop it. Claims made now record their contract and get the full checks; an unrecognised contract is refused. Readiness (Inspect, `nlh task readiness`) also applies the same task-graph check Start and dispatch use, and never changes the graph.

Only the recorder's own final record of exactly that attempt advances the workflow, and a review counts only with the verdict line in its own captured output.

Repeated or retried Starts never launch twice. An active workflow, or any live recorder run of the task (even one started outside Start), blocks a new one. **Running** appears only when the recorder proves a live run. A card's stage or status never shows whether a process stopped.

The guard stays until evidence settles it: no stage, status, Done or acknowledgement removes it. If the workflow process ends early, the board applies that attempt's final record once on its next read and launches nothing. A workflow that stopped before its next phase continues when you put the card back in To Do and press **Start**:

- If the work is unchanged, the same workflow resumes under its consent.
- If the work changed, it needs its own authorization.
- An existing compatible task graph is continued, never re-laid out.
- A missing or inconsistent record leaves the workflow in recovery until its evidence settles.

Enable kickoff in `harmony.json`:

```json
"execution": {
  "version": 1,
  "correction_ceiling": 3,
  "roles": {
    "writer":     {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"},
    "reviewer":   {"provider": "codex",  "model": "gpt-6.1-sol",     "effort": "low"},
    "correction": {"provider": "claude", "model": "claude-opus-5-5", "effort": "medium"}
  },
  "validation": {
    "test_suites": [{"directory": "tests", "pattern": "test_example.py"}],
    "jsdom_path": "/absolute/path/to/node_modules"
  }
}
```

**Validation profile (required).** Without one the writer could not run tests (its `acceptEdits` mode allows no shell commands) and the reviewer would stay in a read-only sandbox, so Start refuses with that remedy instead of reporting false readiness. `test_suites` lists 1–8 fixed `python3 -B -m unittest discover -s DIRECTORY -p PATTERN` commands (a relative directory and one `test_*.py` file; no shell syntax). `jsdom_path` is optional and is passed as `HARMONY_JSDOM_PATH` to the recorded invocations only. The profile adds invocation-scoped permissions only:

- the Claude writer and correction roles may run exactly those commands (`--allowedTools`), with the release guard kept;
- the Codex reviewer gets a permission profile that keeps the project read-only, makes temporary directories writable and allows loopback networking only.

Global provider settings are never changed. A task may override the profile through `execution_settings.validation`. The profile, and the normalized invocations it produces, are part of what an execution approval covers, so changing either needs a new approval.

A stopped environment hold with independent review ready can request a task-only validation amendment through `POST /api/tasks/<id>/continuation` with `request_id`, `expected_revision` and `validation_evidence`. The evidence file is relative to the board workflow directory. It names the task, stopped workflow, baseline commit, affected generated pytest checks, adjacent baseline logs, and matching failing test nodes and diagnostics. Review and decide the resulting execution offer in Inspect. Approval keeps the same workflow, graph, retry and budget history, and resumes with the approved exact exclusions. The shared profile and other tasks keep their existing checks. Ordinary review, corrections, and recovery with unchanged terms reuse their current consent.

**Role settings:**

The **Use this provider** checkboxes in **Settings** select providers for new managed workflows. One selected provider handles implementation, review and corrections in separate fresh sessions. With both selected, the configured Claude/Codex role assignments apply (Claude implements and corrects; Codex reviews by default). With neither selected, new managed work cannot start. CLI tracking remains active independently of these checkboxes. Each execution offer shows the effective roles, models and permissions before approval. Existing runs keep their approved assignments: disabling a required provider makes its next phase wait until that provider is enabled again; it does not silently reassign the phase. Repository modes and pause/resume still apply.

Run `nlh claude install` once to connect Claude Code to Harmony for your user account. With only Claude Code checked in Companion Setup, open `claude` from your project folder and look for **Harmony connected**. Harmony prefers a running board for that folder. If you have only one board open, it can also track work from other folders and records the project of origin. When several boards are open, open a matching board for the project. A resumed Claude session keeps using its original board.

To select an existing card, start a prompt with `Harmony task #123:` and add your instructions. To create a card, start the first line with `Harmony new task: Short title` and put the work instructions on the next line. A plain prompt never creates a session-named card. The receiving agent uses task intake to link the actual problem to an existing card or create a meaningful titled card; until linked, the hook supplies intake guidance and records no task usage. After Claude finishes responding, you can switch tasks in the same session. Follow-ups go to the selected card until you switch, and Observability shows the measured usage for each task. Projects with a custom allocator create tasks through their existing intake before selecting them by ID. Ending the session leaves task completion for you to decide.

- Supported providers: the writer and correction roles run `claude`; the reviewer runs `codex` or `claude`.
- Each field is resolved in this order:
  1. The ticket's own `execution_settings` (a manual override).
  2. `execution.roles`.
  3. The top-level `roles` (`command`, `model`, `effort`).
  4. The defaults shown above, unless `"defaults": false`.
- Routing recommendations are never read.
- An unset or unsupported value refuses Start with the reason.

**Correction budget.** A new offer trials three code-correction rounds within an approved time or spend budget: `"budget": {"max_minutes": 240, "max_usd": 40}` in `execution` or on the task (at least one limit). With no budget, an unset `correction_ceiling` stays at two rounds and the offer says why, and a ceiling of three is refused for new work unless a stored graph or a standing approval already has it. A value set in `harmony.json` otherwise still wins. A task that genuinely needs more sets `"complex": true` in `execution_settings`, which gives four rounds and also needs a budget. A ceiling above three without both is refused for new work, and five is only ever a stored graph's own. A set budget is checked before every provider start and covers every run on the task's graph, so a new workflow continuing that graph does not start it afresh: minutes are the provider runs' recorded wall time and dollars are recorded estimates. An unknown is never read as nothing used. A spend-only budget is refused for an offer with a Codex role, because Codex reports no cost: add `max_minutes`. At each start, at least one approved limit must have measured every run so far; otherwise the task escalates instead of starting. With both limits, runs that report no cost (Codex) leave minutes as the bound and make spend a stated lower bound. A launch that failed before the provider started uses nothing. The ceiling and budget are part of what an approval covers. Nothing grows under an existing approval, claim or graph: an approval made under the old default of two stands while there is no budget and goes stale when one is added, a running or stopped workflow keeps the ceiling it started with, and an exhausted graph stays exhausted until an explicit continuation.

**Existing checkpoints and evidence in phase prompts (the default).** Every automated writer, reviewer and correction prompt carries the task's existing context, built deterministically from the canonical stores by `harmony/phase_context.py` and placed before the role's instruction; a legacy claim (one without a `contract`) keeps the prompt it was approved with byte for byte, and the opt-in experiment below adds to this context, never replaces it. The context is a read-only projection of the task checkpoint's compact view (`task_checkpoint.compact_context`, through the board), the ticket, the task graph's recorded reviews and their own evidence files; it is not another store, writes nothing, grants nothing and advances no gate. The prompt reaches the provider on the recorder subprocess's stdin, which the `claude` and `codex` processes inherit; this is the one guaranteed delivery. The Codex prompt bridge and the local MCP tools only instruct an agent to retrieve the checkpoint, so they are not relied on. The writer gets the handoff's next action, decisions, invariants, relevant files, plan and open questions. The independent reviewer gets the writer's recorded changes, relevant files, open questions and decisions, labelled as the author's own unverified claims: it must inspect the change itself, no claim settles a criterion or establishes a pass, and its validation evidence stays Harmony's own records. The correction gets the approved remaining scope of its cycle (or that none is recorded and an ordinary Start authorized the ticket scope, so it answers the findings listed, not the whole task again), each actionable code finding with its recorded closure condition (the review evidence's own `closure` or `resolution`, which the reviewer may state per finding and `typed_findings` keeps through the evidence file; else the checkpoint handoff's review finding that is the same finding, identified by its summary text, a shared criterion alone being no identity; else that none is recorded and the next independent review judges it against its criterion), a failed validation's recorded failed checks as its closure, the findings whose resolution the checkpoint handoff records, each with the earlier review of the graph that recorded that same finding and its evidence file where there is one, else named as recorded only in the checkpoint, so a fresh or continued graph with no or one earlier review still delivers them (an earlier finding the latest review merely no longer lists, with no recorded resolution, is named as such and not treated as resolved, since a reworded finding may still be open; a finding the latest review still lists stays open whatever the handoff says, and that is said), and the handoff's decisions, invariants and relevant files. Refuted claims, missing evidence Harmony collects itself and decisions for a human are kept apart from what to correct, as before. Required content is never dropped: the checkpoint's own status (none recorded, unreadable and left as is, or changed since its handoff so the ticket, board and graph win), the handoff's unresolved review findings, the ticket's evidence references with their statuses, missing handoff evidence, the remaining scope, closure conditions and resolved-finding evidence. Only the handoff's supplementary fields and its usable evidence references are bounded, together, to a fixed number of UTF-8 bytes per role (writer and correction 6000, reviewer 3000), most relevant first and each item or reference whole; what does not fit is replaced by an explicit overflow count and the command for the complete checkpoint (`nlh --project . task checkpoint get --task-id ID --force --json`). Absent records are named as absent, never reconstructed, and no transcript, log or diff is included. Validation commands the evidence note already lists are said once: the validation block refers to that list and the permissions stay exactly as listed; the evidence-reuse rules and the reviewer's finding-specific exception (run a suite only to confirm a specific finding) are kept. Identical inputs give byte-identical context and the same `version` (a digest of the rendered sections together with the authoritative ticket fields the prompt carries, scope, acceptance criteria and approved remaining scope, the review the phase answers with its typed findings, and the current validation results in the evidence note); any meaningful change to the subprocess context changes it. Each phase attempt records, beside the estimates below, `prompt_bytes` and `phase_context` (`version`, `bytes`, section sizes, overflow), all UTF-8 bytes of prompt text and never tokens; `execution_measurement` sums them per task. `python3 -m harmony.phase_context report` gives the before/after prompt sizes on the fixed cases with no process or model call; its *before* prompt is the one the worker built before this context (commit 1c25e59, reproduced by `build_prompt(before=True)`: validation commands repeated, no phase context, the earlier reviewer verdict contract), not the current prompt with one feature switched off (evidence: `.workflow/evidence/task-112/prompt-size-report.json`, verified byte for byte against that commit in `baseline-verification.json` beside it). `output_summary.py` was audited and is not applicable: it summarises recorded provider output after a run and is called on no launch path, so no second summarizer was built.

**Token-budgeted stage handoffs (a disabled-by-default experiment).** Prompts are the unbudgeted ones unless a project opts in with `"context": {"budgeted": true}` in `execution`; nothing enables it automatically, and `HARMONY_CONTEXT_BUDGET=off` in the Companion's environment forces the baseline even then. The original target, 25% less reviewer and correction input with verification coverage preserved, was not met. In the paired provider measurement of the typical and oversized-log fixed cases on 2026-11-04 (codex gpt-6.1-sol reviewer, claude-opus-5-5 correction; evidence `.workflow/evidence/task-109-paired-measurement.json`), budgeted reviewer input was 482,568 tokens against a 291,685-token baseline (65.4% more) and budgeted correction input was 353,730 tokens against 329,844 (7.2% more). Re-scored with the corrected scorer (`rescore`, no model call), every reviewer run in both modes found the seeded defect, so reviewer coverage was kept in 2 of 2 pairs. The correction re-reviews failed in both modes on other defects the reviewer found, so correction coverage is unestablished. With opted-in budgeting, each writer, reviewer and correction prompt carries its required context whole: the ticket's scope and every acceptance criterion, the rules, the validation it may run, every typed review finding with its live check id, each check a failed validation failed with what failed in it (its reason's first clause and first failing tests, recorded in the evidence's `failures`) and its log, and the reviewer's verdict contract. Context the prompt already carries is said once: the validation commands the evidence note lists again, the shared command prefix and log folder of the checks, and a changed directory. Every stage, the independent reviewer included, also gets the ticket's own evidence references with their statuses: a reference that is not a file path (a PR, a commit) is one to use as such, and only a missing file is said to be unavailable. Optional context is selected per stage within a token budget (`harmony/context_budget.py`). The task checkpoint's handoff and the evidence references only the handoff adds reach every stage through the default phase context above, in both modes; the budgeted handoff adds no checkpoint of its own. The reviewer and correction get the changed files, those the stage's requirements (the reviewer) or findings (the correction) name first, and for a large change (more files than are listed, or a long diff) the diff hunks those name. A long hunk keeps every line that names them, wherever it is in the hunk, with the context that fits; a hunk whose naming lines cannot all fit is reported as trimmed. Review prose beside typed findings, and a failed validation's prose, are bounded by the correction budget and clipped or omitted with a pointer to the evidence file and every log. A failed validation's evidence keeps its summary as it always was and its log paths in `logs` beside it, so no summary limit can cut them. An older record with neither `logs` nor `failures` keeps its prose whole; the workflow log pattern locates the logs without attributing an ambiguous filename to a particular check. Missing or unreadable review evidence, a correction with no review to answer, a checkpoint that is unreadable, absent or changed since its handoff, an evidence reference that is missing, unknown changed files, a checkout that changed since the review, and a review whose checkout or the current one is unrecorded are always stated, whatever the budget. A resumed correction finds the checkout its review judged in the task's earlier workflows. The complete checkpoint (`nlh task checkpoint get --force`), the complete change (`git diff --cached` and `git diff` each on its own, since `git diff HEAD` hides a staged edit the working tree reverses, plus the untracked files, or `python3 harmony/context_budget.py diff --project .`, which heads the staged and unstaged parts apart) and every named log stay available on demand. The handoff only reads the checkpoint, never writes it, and no model call is made to compact context. Each phase attempt records `context`: budgeted or baseline, character-based size estimates, what was trimmed, the checkout it started from (`checkout`), a digest of its validation profile (`validation_profile`), and for a review the checkout it judged. The measure is the provider's own input. `python3 -m harmony.context_budget report --project .` pairs the baseline and budgeted runs of the same task, stage, model and round that started from the same checkout under the same validation profile; a run that recorded neither is counted as unpaired, never paired. It compares complete input only (a partial Claude or Codex count is unknown) and their verification outcomes (verdict and every finding whole, summary included, or the re-review after a correction). `measure --runs-dir DIR [--reviewer PROVIDER:MODEL:EFFORT] [--correction claude:MODEL:EFFORT]` runs the fixed cases in both modes and pairs them the same way. Each run uses its own role's invocation and permissions (a re-review runs as a reviewer), a combination the worker never runs (a Codex correction) is refused before anything starts, and each result is labelled with the model its run record says ran. Each case runs in its own scratch checkout that holds what its prompt names: a committed base, an uncommitted change with a seeded defect and its suites, and the review evidence and logs. Harmony runs the case's suites on that checkout before a review and again after a correction, and every prompt is built from that checkout: its changed files, its diff and those suite results. A case whose suites contradict its evidence is refused. A correction whose checkout then fails a suite is not re-reviewed. Coverage is judged against the seeded expectations. A review must fail with a code finding on the defect's criterion that names the defect itself: the helper (or its file), its log paths and their loss, in one clause (`ignores logs … can be absent` counts). Naming only the helper (an unrelated off-by-one in it) never counts, nor does a clause that states the log paths are kept (`truncates the text and its log paths are preserved`), and neither does the summary prose. A correction must pass a hidden check and every suite on the corrected checkout. The case's seeded suites must also pass as seeded, restored in a copy of the corrected checkout and running every seeded test with none skipped, so a correction that rewrites a suite into a trivial pass earns nothing. Its re-review must pass. Coverage is kept when both modes meet the expectations and lost when only the baseline does. When the baseline itself misses, nothing is established. The records directory is resolved to an absolute path, every run id is new to that measurement, and a run that exits non-zero or leaves no successful record of its own is listed under `failures` (the command exits 1). Its input is never counted. It is an explicit measurement that makes model calls, never part of a workflow. `report` and `measure` both state the 25% target as met, not met, or unestablished. It is not met as soon as every run of a stage is paired with complete input and that input falls short of the reduction, whatever the coverage. Otherwise it stays unestablished until every run is paired (an unpaired reviewer or correction run is never left out) and every reviewer and correction pair is complete and compared. The target is judged on the unrounded reduction: 24.96% is shown as 25.0% and is not met. `rescore RESULT.json` judges a saved `measure` result again by the current scorer from its recorded verdicts and findings, keeping its measured input, with no provider or model call. A result with unpaired or failed runs is refused. `cases` lists the fixed cases' size estimates by stage and model; estimates never establish the target. Without the opt-in, or with `"context": {"budgeted": false}`, prompts are exactly the unbudgeted ones, which is the baseline for a comparison. `"budgets": {"writer": 700, "reviewer": 450, "correction": 800}` sets each stage's optional-context tokens. This setting is read at every phase start and is not part of an approval.

**Unattended queues (opt-in).** Add `"unattended": {"validation_retries": 2, "recovery_retries": 2}` to `execution` (each 0–5, default 2) to approve a queue and leave it running. The limits are part of what an execution approval covers, so adding or changing them needs a new approval for work not yet started. A workflow already running is stopped by the change, so make it when the queue is idle. Work covered by the approval needs no further approval for its validation, corrections, re-reviews or recovery.

**Shared validation readiness.** Existing and future cards inherit the repository's `execution.validation` unless they explicitly override it. Database harnesses need an exact read-only `disposable_fixture` probe; opaque native runners also need an `environment` probe. Declare these in `validation.readiness` (`argv`, repository-relative `cwd`, `kind`) and any explicit dependencies in `validation.requires`. Setup reports missing declarations before calling a project ready. Probes inspect availability and identity; provisioning and migrations are separate authorized setup operations. Pin the disposable database in the actual test commands as well as its probe, for example with a fixed `env DATABASE_URL=... python -m pytest` argument list; never inherit the application database or substitute production when a fixture is unavailable. Environment prefixes remain intact during collection, focused checks and interpreter repair.

An authorized shared-profile repair can use the Companion's existing `POST /api/projects` settings route with the current `path`, `mode`, `paused`, and settings `expected_revision`, plus `setup_answer: {"config_sha": "<SHA256 of current harmony.json bytes>", "validation": <complete validation profile>}`. It validates dependencies, generates exact adapters and preserves other execution settings. It runs no probes or models and grants no task execution. Keep `paused: true` during repair. A changed profile invalidates prior execution terms; review the new offer. Existing interpreter repairs retain readiness declarations. A future task introducing additional dependencies or migrations must update the shared fixture/profile accordingly; existing probes do not establish every possible future requirement.

- **Evidence before review.** Before implementation the worker derives the required checks: every suite in the validation profile. A criterion that names browser behaviour (`browser`, `Chrome`, `UI`, `DOM`, `jsdom`, `screenshot`) also needs a `jsdom_path` and a suite with an identifiable browser test: a test or class under a `skip`, `skipIf` or `skipUnless` decorator that names jsdom, Chrome, a browser or node. One of those tests must pass in that suite's run, and the ledger records which did (`browser_evidence`). A skip for `HARMONY_LIVE_COMPANION` is optional only beside such a pass. One that names `desktop`, `narrow` or `mobile` needs, for each of those widths, a suite that sets a viewport and has a test named for that width (`viewport` or `responsive` alone means both). That test must pass in the run: if it skips or never ran, the evidence stays incomplete. A served UI change does not need this: its desktop and narrow proof is the real rendering of its served result (`verify_served`). Evidence from the actual runtime is the live checks below, run by the coordinator against the approved delivery, never by a source-suite run. Without them the task parks before any model runs. Before every independent review Harmony runs each check itself, with no model call. A check that already passed on the identical checkout content, command, runtime (interpreter, jsdom, Chrome path) and `harmony.json` is reused. A change to any of them invalidates it, and a runtime change during validation invalidates that collection's passes.
- **Failures are classified before anything is spent.** Every decision is kept with its evidence in the workflow's `recovery` record.
  - *Missing evidence* (no runner result, no tests, a timeout, required browser or viewport tests skipped, a checkout that changed during the run) is collected again, within `validation_retries`.
  - *Runtime or environment problems* take the same path. A suite counts only when every failure is an error whose final exception names the environment (a refused connection, a port in use, a full disk, a missing `node` or third-party module). A single assertion failure, or an error it does not recognise, keeps the suite a code defect.
  - *Code defects* (other suite failures or errors) go straight to a correction, with no reviewer spent on them, within `correction_ceiling`. They appear in the graph as a failed review round whose evidence says `source: validation`. A pass only ever comes from a reviewer's own verdict.
  - *Transient provider failures* (a provider run that ended with an error, no verdict or a failed launch) are retried within `recovery_retries`, without touching the correction budget. A login, billing or quota failure is escalated at once, since running again cannot fix it.
  - *Independent review failures* are classified by the reviewer's typed `findings` (`code`, `missing_evidence` or `decision`). A review whose only findings are missing evidence is a passed code review with validation pending: Harmony collects it itself (the live checks) and the final review waits for it, so no correction round is spent. A `decision` finding (a criterion that cannot be met within the approved scope or permissions) escalates before any correction, with no round spent; a pass may list neither code nor decision findings. Any code finding takes a correction. A failed review with no well-formed findings stays a fail, eligible for correction and never a pass.
- **Progress between rounds.** A review that repeats the previous review's finding on an unchanged checkout, with a correction between them, stops automatic corrections (no progress). If the correction changed the checkout but the review's finding and typed findings are identical, the next correction gets one targeted diagnosis instead and the whole correction budget stays available. An escalated card rests in Blocked. Returning it to To Do and starting it after a decision continues the same workflow without repeating that escalation: after a scope or permission decision, the correction runs under the scope and permissions as they then stand.
- **Interruptions.** If a queued workflow's worker is killed, a small supervisor process waits for the task's worker lock to be free and advances the queue. Once the evidence settles the workflow, it resumes as the same workflow on its next phase, within `recovery_retries`, and the card stays In Progress. A record that is missing, incomplete or invalid, or a run that may still be live, still holds the queue for a decision and is never relaunched. If the machine restarts, the supervisor is gone too: restarting launches nothing, and Run next resumes the work.
- **Escalation.** When a limit or the authorization runs out, the task parks with the specific reason and moves to Blocked, and independent queued work continues. Every retry and escalation is kept in the workflow's `recovery` record in `.workflow/executions/<task>.json`.
- **Separate gates.** A passed review still stops at the human release gate. Commit, merge, release and deployment keep their own permissions.

**Session results.** `GET /api/queue` (`results`) and `nlh task results` retain the account of the session, derived from existing tickets, ledgers and graphs: completed and unfinished tasks, validation and review outcomes, recovery attempts, PR and other result links, and the decisions actually needed. The Execution queue no longer displays a Session results section; task details and history retain the underlying evidence. Validation lists only the checks of the workflow's plan: a pass from an earlier checkout reads `stale` and a check with no record reads `missing`, so `passed` always means the checkout as it is now. A session starts when a task is queued on an idle queue.

For more on CLI options, use `nlh --help`, `nlh record --help`, and the in-repository [workflow](../harmony/direct-workflow/README.md) and [Companion/approval](../harmony/task-board/README.md) guides.

## Per-task branches (opt-in)

Add `"branches": {"base": "main"}` to `execution` in `harmony.json` to give every task its own branch. `base` is the approved project base and is required; `prefix` defaults to `task/` and `remote` to `origin`. Without this setting Harmony runs no git commands here. Features, bug fixes and improvements are all treated the same way.

- **Kickoff.** Before any provider starts, the task continues its recorded branch; if it has none, a new one is created from the base. The branch name, base revision, workflows and checkpoints are recorded in the task's execution ledger (`.workflow/executions/<task>.json`).
- **Same work, same branch.** Corrections, continuations, retries and resumed sessions all use the recorded branch, and an interrupted creation finishes instead of making a second one. Work merged into the base retires the branch, so later work gets the next generation (`-g2`). A squash merge can't be detected this way, so that task stays on its old branch; if that branch was deleted, Start refuses and names the next action.
- **Switching.** The checkout changes branch only when no other writer is active, no merge or rebase is in progress, HEAD is not detached and nothing is staged, unstaged or untracked. Otherwise nothing is switched, stashed or discarded. Start refuses and claims nothing, or a workflow already claimed stops before its next provider, and either way the message names the next action. A task's own uncommitted work on its own branch stays in place when it resumes.
- **Checkpoints.** Execution approval never permits a commit. `nlh task branch checkpoint --task-id N --path P --message M` binds exact paths and content, and requests the existing `commit` approval, which requires a passed review. After approval, `nlh task branch apply --task-id N` or the next queue advance makes one commit of only those paths and records the verified result on the request. Other staged, unstaged and untracked work stays as it was, and changed content needs a new request. Commit hooks still run, but if one changes the commit's paths, content, subject or checkpoint trailer, the commit is undone and refused. Any edits the hook made stay in the working tree for you to review.
- **Unfinished work.** `--wip --by NAME` records a human's explicit authorization of an unfinished commit. Its message starts with `WIP:` and its trailers carry the real review state; it satisfies no commit approval.
- **Queue.** The queue advances only when the checkout is clean or the previous task's authorized checkpoint leaves it clean. Otherwise it holds with the next action, and the waiting order and tickets stay unchanged. Polls never commit. You don't need to run `$wrap` between tasks.
- **Automatic checkpoints (opt-in).** Record a standing authorization once, with **Allow automatic checkpoints** in the queue panel or `nlh task branch authorize-checkpoints --by NAME`. When a queued task then passes validation and independent review, its worker's exit commits its reviewed changes on its own branch and starts the next approved task, with no commit approval to click, no `$wrap` and no Run next.
  - *What it covers.* Workflows the queue dispatches after the authorization was recorded, or the tasks named with `--task-id`. Tasks that finished earlier are not covered unless named. It never pushes, opens a PR, merges or deploys, and each next task still needs its own execution approval. Changing it doesn't change what any execution approval covers. `--revoke` or **Disable automatic commits** ends it.
  - *What it records.* Each commit goes through the ordinary `commit` request. The decision names the authorization and who gave it, the commit carries a `Harmony-Authorization` trailer, and the verified result is recorded on the request. The final review and release gate stay open for later, and the next task doesn't wait for them.
  - *What is committed.* The paths this task's writer and correction phases changed, as the independent review saw them. The worker records this around each phase in the ledger's `branch.changes`, and the reviewer phase records every uncommitted path with its content (`reviewed.seen`). A path a phase changed that also held other work (mixed ownership), and a path a human recorded as restored by this task (`nlh task branch reconcile ... --state restored --into-task`), are committed only when the last passing review saw exactly their current content; the checkpoint names them under `covers` with why each counts. A restored path whose record names the bytes of an earlier draft (a correction edited the restored work after the human recorded it) is still covered when the review saw its current content, and the checkpoint then refreshes that reconciliation to the bytes it commits (`refreshed`, with the earlier record kept), so the successor's handoff compares the holder's accepted commit with what was reviewed. An uncommitted path nothing attributes to the task (no recorded phase changed it and no reconciliation restores it) is never committed automatically, even when the review saw it: it is named in the hold with its reason, and `nlh task branch checkpoint --task-id ID --path ...` names it as this task's work, which the standing authorization then commits where the review saw it (`covers.named`). Other staged, unstaged and untracked work stays exactly as it was and holds the queue before the next task, with the paths named.
  - *Mixed-only work.* A completed workflow whose reviewed change is mixed paths only (no owned path) is still a recorded change: a later review of the same branch keeps its review record (`reviewed_earlier`), the audit never reads it as *no code*, and a human's commit of exactly the mixed content the review saw is recognised as that work.
  - *When it holds instead.* A failed or unreviewed workflow, a mixed path the last review did not see as it is now, a change or branch move after the review, a partly staged path, or a refusing hook commits nothing and holds with the reason, which is also kept in the queue history (`handoff_held`).
  - *Interruptions.* Repeated or interrupted advances finish the same checkpoint and start the next task once. A machine restart launches nothing by itself, so the next advance (Run next) finishes the handoff.
  - *Harmony developing itself.* When the Harmony package is inside the project's own checkout, entering a task branch replaces the code on disk, so a base branch without this handoff would otherwise take over mid-queue. Every worker and supervisor therefore runs from a frozen copy under `.workflow/runtime/<digest>`: with task branches, the accepted committed package (the approved base with every accepted task's work), so a worker never runs an older activation's copy that lacks accepted work, nor anything unaccepted. Each worker records which copy it runs, and the queue holds while a worker of an older Harmony is still live. Validation and providers still work on the checkout's code. Copies aren't removed automatically; delete old ones only when no worker is running.
  - *Work that predates phase records.* A workflow that ran before phases were recorded has nothing proving which files are its own. Name its paths with `nlh task branch checkpoint`, and authorize that task with `--task-id`. The commit is made only if every required check passed on the checkout exactly as it is now. Otherwise, approve the commit in Inspect.
- **Separate gates.** Kickoff and queue transitions never touch a remote. Nothing here merges, deploys, force-pushes or pushes a protected branch, and PR review, merge and release keep their own gates.

Try this in a scratch repository before enabling it on a real one. The tests in `harmony/task-board/tests/test_task_branches.py` cover it with isolated repositories and simulated runners.

## End-of-day closeout

Invoke `$wrap` in the existing terminal rooted at the actual development checkout.
Daily wrap is an administrative routine, not a new Kanban task: never allocate a
task number for an invocation or put a daily wrap card in the active board. Keep
delivery evidence in ignored `.workflow/` records; any legacy closeout card stays
archived and preserves its history. Closeout saves verified records; it
does not start, retry or complete another task's workflow.

Every wrap also follows the authoritative [durable-lesson contract in
AGENTS.md](../AGENTS.md#durable-lessons-at-wrap), including its compact template,
recurrence handling and lesson-ID summary/checkpoint requirements. Capture lessons
before authorized Git delivery; the contract preserves urgent recovery priority
and does not expand delivery authorization.

1. **Establish the snapshot.** Confirm the current branch, destination remote and
   active recorder/worker evidence. A board label alone does not prove that a
   writer stopped. Inspect relevant recent commits, working-tree changes,
   existing test/review results and pending gates; do not launch a new
   investigation or rerun broad verification just to close the day.
2. **Save the handoff.** Keep task status and approval/review gates in their
   canonical tickets and graphs. Refresh each relevant checkpoint, remove stale
   conclusions and retain evidence pointers before replacing its live context.
   Record failed reviews, deferred work, the next action and its owner honestly.
   Runtime tickets, checkpoints, streams and local settings stay uncommitted in
   `.workflow/`, `.direct-runs/` and other ignored/local configuration paths.
   With per-task branches enabled, `nlh task branch wrap --json` lists each
   recorded branch with its commits, checkpoint labels, changed files (for the
   documentation update) and a prepared draft PR. It changes nothing.
3. **Review the intended commit.** Separate reviewed work from unfinished or
   unrelated changes. Stage explicit files or reviewed hunks, then inspect the
   complete index diff and `git diff --cached --check`. When tasks share a file,
   verify the staged version separately and leave excluded working-tree edits
   intact. A private WIP backup needs explicit WIP authorization and must retain
   its failed/pending review label; it is not an accepted feature.
4. **Use the existing authorization.** Commit and ordinary branch push require
   their own authorization. If already granted for this closeout, proceed without
   asking again. Preserve every task's release, merge and publication gates.
   Verify the destination is the intended private development repository before
   pushing private history; public release follows the separate release process.
5. **Commit and verify the push.** On the reviewed feature branch, with only the
   intended changes staged:

   ```sh
   git diff --cached --check
   git diff --cached --stat
   git commit -m "Describe the reviewed checkpoint"
   closeout_branch="$(git branch --show-current)"
   git push --set-upstream origin "$closeout_branch"
   git rev-parse HEAD
   git ls-remote --heads origin "refs/heads/$closeout_branch"
   git status --short
   ```

   Compare the exact local and remote SHAs. Report a rejected push or mismatch;
   do not force-push, merge or publish as a recovery shortcut. Preserve any
   excluded work and report it explicitly.

   With per-task branches enabled, push outstanding commits with
   `nlh task branch wrap --push --authorized-by NAME` (this closeout's
   authorization) or `--publish-approved-only` (branches whose exact tip holds a
   current `publish` approval). Request that approval with
   `nlh task branch publish --task-id N`; commits made after it need a new one.
   Each push sends the exact tip, is fast-forward only and is checked against the
   remote. A push under a `publish` approval is recorded on that request. A
   closeout's named authorization is recorded on the branch only, so it does not
   satisfy a declared publish gate.
   Create the prepared draft PRs with their listed `gh pr create --draft`
   commands, passing each `body` on stdin; Harmony does not create them.
6. **Record delivery.** Save the commit, destination and verified remote SHA in
   the existing closeout evidence. Update the affected implementation checkpoints
   without creating a wrap task or changing their acceptance. Summarize what was saved locally,
   committed and pushed separately from what remains unreviewed, unmerged or
   unreleased. Name the next owner and required decision for unfinished work.

[← Back to Harmony](../README.md)


## Developing Harmony directly

Use Codex to develop and repair Harmony itself. Keep its board/checkpoints/evidence for tracking, but do not start a self-modifying managed implementation workflow or make routine direct work depend on execution approvals. Required independent review/final human acceptance and release gates remain authoritative. Test orchestration in isolated instances with simulated providers; keep the real queue paused unless explicitly authorized otherwise.

An approved continuation that encounters a busy checkout keeps its exact pending intent and consent, enters the waiting queue, and activates its new graph only when admitted. Queue membership means running/waiting work, not a parked historical failure. Failed attempts remain on the task board and in Inspect/history; the operational queue does not render a competing parked recovery panel.

Worker readiness checks the exact validation command grants from the actual invocation, rather than treating any Bash grant as sufficient. Use the generated canonical command forms. Equivalent-looking interpreter spellings or Git option orderings are not automatically covered. Local integration is handled by separately authorized coordinator operations; ordinary workers gain no Git integration, push or deployment grants. Claude external native-tool evidence writes remain unproved by host temporary-directory checks; keep evidence in the project or use separately configured, explicitly scoped provider permissions. No paid permission probes or blanket grants are added.


### Verified local completion and completion notifications

Tasks default to automatic local completion after implementation, independent review,
required current validation, applicable served-version proof and every declared gate
pass, and the worker/recorder lock is released. The existing graph release node records
this local closeout with a deterministic reason; it does not record a human decision or
grant `release_granted`, commit, push, merge, publication or deployment permission.
The existing closure/cycle record remains the source of truth. Interrupted bookkeeping
finishes idempotently on the next reconciliation/read. Operator pause still prevents
successor dispatch; a completed result or notification dismissal never resumes it.

Select final human acceptance explicitly in the reviewed scope/criteria (for example,
"Require final human acceptance before closing"). Existing tickets with
`release_required: true` also retain that requirement. Previously declared workflow-complete requirements, release grant contracts,
final-review requests/decisions and reviewed scope/criteria explicitly requiring final
human acceptance/review remain human gates. Harmony-generated promises of "your final
review" do not add a user requirement. Offers expose completion policy and its source.

An explicit user clarification is recorded separately through
`nlh task completion-policy --task-id ID --expected-revision N --human-acceptance automatic --note "USER INSTRUCTION" --by NAME`
(or `required`), the Companion `POST /api/tasks/ID/completion-policy` endpoint, or
`set_task_completion_policy` in the local tools. This records the user instruction and
provenance without altering prior offers, approvals, graph or execution history. Repeated
requests are idempotent. For an already completed result, current validation, review,
checkout and worker-settlement evidence are checked before reconciliation; missing or
stale proof produces a diagnostic, never a provider call. This choice does not authorize
execution, reset usage, bypass Stop, or grant Git delivery/deployment permission.

Recently completed shows current Done results from their existing closure timestamps for
24 hours, including overnight results; expiry and reopening remove them without deleting
history. Completion notifications are persisted in this browser's local storage, scoped
to the canonical workflow directory and completion cycle. They appear once, can be
dismissed with the labelled X, and time out after 15 seconds. A reopened task completing
a new cycle can notify again. Clearing browser storage resets delivery memory; blocked
storage retains deduplication only for the current page. Notifications never write tasks
or control queue progress. Historical completed execution badges stay in Inspect rather
than duplicating current completion on cards or resurfacing after reopen.

`examples/task-105-validation.example.json` is the task-specific validation fragment for
#105, with explicit AC6 browser-proof mapping. Merge it with the project's existing
`jsdom_path` for a #105 proof profile; do not apply its criterion numbers globally to
unrelated tasks or reuse an old approval for changed execution settings. Direct Codex
validation uses this profile without starting a managed run. Real Chrome exercises both
fixture notification/reload interactions and real isolated Companion approval handlers;
providers in execution tests are simulated.

### Inspect reports and downloads

Inspect puts pending decisions before its concise summary and groups retained execution
steps by workflow cycle. Current concerns are separate from historical failures whose
present relevance is unverified. Structured review evidence is associated with its run,
graph cycle and source stream; an earlier definition's passing review is historical.
Direct Codex graph handoffs are labelled separately and create no model-run usage.

Download logs exports retained task-owned records, public transcripts and evidence as a
ZIP, including content beyond the report's excerpts. Its manifest identifies unavailable,
redacted, malformed or size-limited records. HTML snapshots and copying serve separate
reading purposes. Inspect and log downloads do not run models, checks or workflow
transitions. The persistent Back control returns to the previous in-app view, or Tasks
for a direct link.

### Completed-run context and glob dependencies

After a recorded implementation or correction completes, the coordinator refreshes the
existing checkpoint from its final public result and explicitly named evidence files.
The receiving phase retries this idempotently after an interrupted settlement. Writer
results and verification limits remain unverified claims, with source run and evidence
pointers; canonical validation and independent review remain authoritative. Obsolete
instructions to wait for implementation are replaced. A revision conflict causes one
reread and merge, preserving newer decisions and next actions. Missing/malformed sources
are named truthfully. If the checkpoint cannot be updated, receiving context includes
the bounded result and the limitation without overwriting newer state or looping.

Literal glob reads retain a known project directory boundary, so changed matching data
(for example `docs/*.json`) selects its consuming test and invalidates its previous pass.
Unchanged valid evidence remains reusable; unrelated directories and genuinely
unbounded scans remain subject to the existing broad-dependency suppression.

### Stop orchestration while continuing direct work

Companion's **Stop orchestration** persists a stop barrier in the existing execution queue before requesting interruption. Queue/manual managed dispatch, subsequent phases and automatic recovery remain fenced until **Resume orchestration** is chosen. Resumption of an explicit stop restores any pre-existing operator pause. When only an operator pause remains, Resume checks managed-worker settlement before clearing it. Neither action launches work itself. Use the existing task Start/Resume or Run next action afterward. Reloading Companion does not resume execution.

Managed provider and validation subprocesses run in private process sessions. Their owning recorder/coordinator observes the barrier and sends graceful interruption only to the session it created, retaining its worker/delivery lock until shutdown is confirmed. A non-exiting worker or uncertain recorder keeps **Stopping…** visible and prevents resumption. Companion, the independent Codex session, task/checkpoint tools, refresh and supported telemetry stay available. There is no new On/Off mode, provider setup requirement or force-kill UI. Interrupted managed Companion activation enters its existing rollback path.

Direct implementation can use the existing graph and final **Review changes** control without granting managed execution. Such a handoff is explicitly marked `source: direct-codex`, has no provider run IDs, links completed implementation evidence, and binds an independent passing review to the saved definition and exact scoped file hashes/modes. The review's digest is bound into the graph. Missing/stale evidence blocks acceptance. The existing human `workflow_complete` decision completes that handoff only; `authorization.granted` stays false, so Start still needs its own execution authorization. No provider tokens, timings or runs are invented. The content-bound review artifact and diff viewer are shared with local-commit review, while its displayed approval terms explicitly exclude Git actions.

For direct task work on an existing feature branch, explicitly associate it once with
`nlh task branch adopt-direct --task-id N`. This records ownership in the existing
execution ledger without switching branches, launching workers or granting commits.
Bind intended paths with `nlh task branch checkpoint --task-id N --path FILE --message TEXT`.
The existing reviewed commit gates still apply. An explicitly human-authorized unfinished
checkpoint can instead use the existing `--wip --by NAME` option; it is never inferred
from implementation permission or a managed queue's standing authorization.

Codex task completion automatically applies a bound direct checkpoint after checking
completion gates. Exact-content approval, unrelated staged/unstaged work preservation,
and interrupted-commit recovery use the existing checkpoint implementation. Changed
content or unresolved approvals hold completion with an actionable error. Completion
without a bound checkpoint grants no Git permission and does not commit anything.

New repository notifications recommend **Try Managed**. First-time users with no task history see a dismissible
first-workflow guide. **Create your first task** opens instructions and a copyable prompt for the Codex CLI;
task creation stays in Codex, then the user reviews and approves execution in Harmony. Existing users do not see
the guide when switching modes. **Track only** and **Not now** are secondary choices. Claude reports
a repo at startup and Codex on its first prompt. To discover a repo directly from its terminal, run `harmony`
while Companion is already running. It reuses that Companion. Opening a folder alone emits no notification.
**Remove** in Settings turns a project Off and hides it and its cards while retaining execution history. Passive CLI
activity keeps it removed. Restore it under **Removed projects**, or explicitly run `harmony` in that repo.

Selecting **Managed** automatically prepares execution configuration. Valid existing `harmony.json` settings are
reused without rewriting the file; missing execution/validation settings are merged while preserving configured
roles, budgets and unrelated fields. Static discovery finds pytest, unittest and package `test` scripts in the
repository and its components. It runs no project code, installs nothing and calls no model. For ambiguous or missing checks, the coding agent inspects the repository during task preparation and supplies its native commands and working directories through `prepare_task_definition`. Preparation fills only a missing project validation profile and retains detected checks. The operator reviews the commands with the other execution terms in **Approve & start** or **Approve & queue**. Missing required validation blocks the run.

Native checks use generated adapters in `.workflow/managed-checks` through the existing validation harness. The
execution offer discloses the native command and directory, and task approval is still required before running it.

Python discovery compares local `.venv` and `venv` environments against installed pytest metadata and exact project
dependency pins without importing project code. It selects the sole matching environment; multiple matching or
unusable environments require an explicit choice. Readiness checks the configured local environment too. Dependency
metadata participates in validation identity, so repairing an environment invalidates earlier evidence.

Generated adapters preserve native runner errors. A pytest collection failure caused only by unavailable external
dependencies uses bounded validation recovery, without spending a code correction or claiming an independent review.
Real assertions and mixed or unrecognised failures remain code defects. Repeated validator findings on unchanged code
and runtime stop ineffective corrections; a new native failure or changed runtime permits another attempt. The blocker
includes the underlying error and links the complete log.

New automatically prepared projects and new offers using native adapters with default settings receive a 20-provider-minute
budget unless a project or task budget is configured. The approval displays these terms. Existing claims retain their
approved limits; usage carries across approved continuations. This budget is checked before each provider phase and
does not interrupt an admitted phase. The correction ceiling remains a secondary guard; budgeted follow-through only
continues when the findings show progress. Generated native subprocesses have a ten-minute timeout.

For a focused pytest check, writing roles may use `python3 -B .workflow/managed-checks/test_project_HASH.py --focus
tests/test_file.py::test_name` from the repository root. The adapter uses the canonical check's interpreter and component
directory and accepts only test paths inside that component's `tests/` directory. The coordinator still owns the full
validation pass. Selecting Managed again upgrades an exact stock legacy adapter; edited adapters are preserved.
An unchanged checkout can reuse passing evidence; source changes conservatively rerun native checks because
their full dependencies cannot be inferred. These adapters do not claim browser or live proof: task-specific
criteria still require the matching evidence. Broken or altered settings/adapters are preserved and reported.


## Managed continuation transactions

Chat, Companion Start/Prepare, the execution queue and `nlh task continue --task-id ID`
use the same transition plan. Preparing an offer never launches, queues, clears an unrelated
blocker or grants execution. Exhausted historical graphs, current lane placement, a paused
repository and a busy checkout do not prevent preparation. Existing progress and an already
approved pending operation are returned rather than allocated again. Material scope, provider,
permission, verification or limit changes require one new bound decision; evidence freshness
alone requires validation, not renewed consent.

Fresh tasks also use this shared operation record. A paused Managed repository permits
read-only offer preparation; only explicit approval of its exact scope, role settings,
validation and budget permits that one fresh operation to run. Activation, dispatch
and worker preflight recheck the operation's Stop snapshot. A subsequent Stop revokes
it. Repeated preparation and launch requests reconcile the same operation; the rest
of the queue remains paused. Off and Track only never gain managed execution.

An explicit continuation adopts a successful recorded implementation when its provenance and
current checkout can be established. Historical validator failures remain validation records,
not independent reviews. The old graph is preserved byte for byte. The existing execution ledger
journals approval activation before archive, successor graph, ticket and claim writes. Automatic
budgeted follow-through journals its graph rollover too. Retries finish the same operation;
worker/recorder locks, durable dispatch tokens and recorded ownership prevent duplicate workers.
Conflicting or uncertain records stop with a diagnostic instead of being overwritten.

A continuation offer states its **additional** provider-minute/spend allowance. Activation starts
measurement for that grant; known unspent allowance carries forward, lifetime history is retained,
and unknown historical usage remains unknown. Routine recovery spends the same grant and retry
allowance. Provider-minute limits gate phase admission, not hard termination of an admitted
phase. Initial graph ceilings remain explicit; existing budgeted follow-through permits productive
corrections within the approved allowance and no-progress guards. Projects without a configured continuation
budget are offered 20 additional provider minutes for review, never granted them silently.

`nlh task continue --task-id ID --additional-minutes 20 --run-only --json` prepares a scoped
offer while other tasks remain paused. Only approval of that offer permits this operation to
bypass the captured pause state. A subsequent global Stop or repository pause revokes the
permission and reaches owned-child stop monitors. `--dispatch` reconciles work already authorized;
it never approves a pending offer. Busy checkout and interrupted launch bookkeeping retain consent.
No continuation grants commit, push, merge, publication or release permission; configured final
human acceptance stays in place.

Workers may report an actionable scope/access blocker as one `HARMONY_BLOCKER` JSON line with
`class: scope_permission_decision`, `reason`, `decision_needed` and evidence paths. This records
a stop for the required decision, never a test pass. Native runtime selection, failure classification,
focused-test permissions, executable claim checking and validator repetition detection remain the
existing engine's responsibility. Required validation is not silently narrowed to get past a failure.

Environment-only native launch failures, missing test tools and temporary Vite cache permissions stay on the existing bounded validation-recovery path, even when a custom unittest wrapper raises a generic RuntimeError. Mixed or unknown assertions remain code failures. Exhausted environment recovery stops with its original evidence and consumes no code-correction round.


### Stopped executions and environment recovery

An execution claim preserves ownership and history; it does not prove progress.
The shared transition planner classifies every `stopped` claim as needing recovery,
with or without an `interruption` marker. `awaiting_gate` remains held and
`recovery_required` remains uncertain. Only dispatch-pending, launching and active
claims count as progress; recorder and worker checks remain authoritative.

CLI `task continue`, card Start, connected chat execution decisions, approved-operation
advancement and queue current/parked recovery use that rule and the shared recovery
function. Marker-based provider retry and explicit environment resolution are distinct
recovery kinds inside that function. Neither creates a new workflow, approval or budget.
A race that stops the claim after Start planning returns recovery-required rather than
falling through to legacy replacement.

A resolved environment hold requires an explicit `environment_resolution` declaration
(card Start or chat decision JSON; CLI `task continue --dispatch --environment-resolution FILE`).
It binds `workflow_id`, `execution_sha`, `approval_request_id`, `decision_sha` (the exact
recorded hold digest), and `stop_sha` (the current state/reason/updated-at digest),
with `kind: restore_approved_environment`, a `note`, and readable `evidence` paths.
The chat offer supplies the recovery digests. This is the caller's attestation, under
explicit user authority, that the environment has been restored within the original
permissions; agents must not infer it from passing tests or supply it for a genuine
request for broader scope/access. It records who resolved which stop and hashes the
evidence. It is not a fabricated human execution-approval event. Additional scope or
permissions require their own authority through the existing approval machinery.

Before committing recovery, Harmony holds the worker lock, rejects live/uncertain
supervisors or foreign ownership, verifies retained approval and effective terms, Stop
and cancellation, graph consistency, checkout admission and ledger-accounted budget.
For an environment resolution it collects/reuses the approved validation profile and
rechecks these guards afterward. The original decision is retained; an exact resolution
event prevents it from blocking subsequent phases again. Test failures describing bad
data must remain findings where the approved obligation is measurement; this recovery
path does not change test thresholds or acceptance criteria.

Stop producers audited: user Stop/cancellation and repository pause; preflight/authority/
settings or graph changes; exhausted budget; branch/admission failures; missing or failed
validation and runtime environment errors; writer diagnoses and reviewer decisions;
provider interruption/KeyboardInterrupt; graph phase/start/run-ID conflicts; worker loss
reconciliation and dispatch failure. Markerless stops without a classified environment/decision hold may be rechecked by
an explicit Continue: current admission, authority, graph, ownership and budget must
all pass, and the existing recovery allowance is enforced where configured. Legacy
manual workflows without an unattended allowance retain their explicit Start semantics.
Automatic queue recovery keeps unknown markerless stops held. No retained claim is
automatically promoted to progress. Explicit Stop retains revocation semantics.

Separate eligibility remains intentional for activating an already-approved **new**
continuation (`task_continuation.start_approved`), terminal/pre-provider queue retries,
release/delivery gates, and queue decision `continue` (advance past a parked task).
These are not resumption of an active stopped claim. Dispatch token and worker preflight
checks remain separate defense-in-depth checks.


### Supplemental increments on an unfinished execution

An explicit user instruction such as “five additional provider minutes” can extend
an existing authorized execution without replacing its original terms or resetting
usage. `record_budget_extension` (Companion `POST /api/tasks/ID/budget/authorize`,
or `nlh task extend-budget`) records the exact increment, original execution SHA,
current task revision, stable user-decision reference and quoted instruction.
An offer argument alone is not consent. Recording authorization launches nothing.
Repeat the same decision reference across retries and interfaces; it reconciles
one grant. A different pending increment must settle before another is recorded.

Continue activates the recorded increment at a worker-free boundary through the
existing ledger journal and grant machinery. An interrupted write resumes the same
transition. Original approval settings stay immutable; every admission check uses
the effective total and its original accounting epoch. Thus 20 minutes plus 5 is 25
minutes total, even if the last admitted phase finished at 20.40 minutes. Busy or
uncertain ownership retains consent. Stop, withdrawn approval, changed semantic
terms, unrelated blockers and ordinary task-only admission still apply. A pure
budget stop consumes no worker-recovery retry. No increment grants Git delivery,
deployment, release, or general queue dispatch permission.

### Worker readiness and retained execution contracts

New managed offers bind a narrow worker-readiness command. After consent and
before spending a provider phase, Harmony checks existing unittest/pytest
harness imports using the read-only validation filesystem profile with networking
disabled. Collection may execute import hooks, so this pass cannot connect to a
production database. It never runs test bodies or requires future assertions to
pass. Each actual worker must then run the exact approved readiness command as
its first shell command, before edits or review. Only captured successful tool
output establishes that access; completion prose does not. Large later logs do
not erase that receipt. Old claims and matching pending offers retain their
original command contract through Continue and budget extension.

Declare external dependencies in the existing validation profile when applicable:

```json
"validation": {
  "test_suites": [{"directory": "tests", "pattern": "test_metrics.py"}],
  "requires": ["disposable_fixture"],
  "readiness": [{
    "kind": "disposable_fixture",
    "argv": ["python3", "scripts/check_synthetic_fixture.py"],
    "cwd": "."
  }]
}
```

Probe kinds are `environment`, `disposable_fixture` and `read_only_measurement`.
Commands must be read-only, use the approved interpreter and directory, and check
the intended dependency identity as well as availability. A fixture probe must
verify a disposable synthetic target; a successful production measurement never
substitutes for fixture readiness. Harmony does not create databases, change
connection targets, broaden permissions or omit tests. Exact argv, directory and
kind are shown in Run details and bound to execution consent. Keep secrets out of
command arguments and handoffs.

Known PostgreSQL fixture signals in selected Python harnesses require an explicit
disposable-fixture probe before paid work. This bounded inspection is conservative,
not universal dependency discovery: declare dynamically selected dependencies with
`requires`. Native runners without a safe supported collection entry point need
an `environment` probe; Claude-only runs need one to prove imports without adding
a Codex dependency. Undeclared fixture availability remains unknown, never ready.
Actual dependency probes run under worker permissions before implementation;
network-dependent probes are not run in the network-disabled import pass.

An access/import readiness hold is an environment obligation, not a failed code
review. Restore the unchanged approved environment and use supported Continue
with its bound environment resolution. Harmony rechecks access and resumes the
unfinished phase without requiring unimplemented tests to pass, resetting usage,
adding budget, moving the card to To Do or unpausing the general queue.

Reports distinguish direct completion from independent review and reported checks
from captured command results. Current phase, budget and blockers are projected
from canonical records beside historical cycles. Validation reuse additionally
binds interpreter, import/dependency paths and database-selection environment
identity; changed or unknown runtime reads stale consistently across outcome,
queue and report. A successfully completed measurement may legitimately contain
data-quality FAIL findings.

Guarded connector preparation/decision requests have a bounded 30-second response
deadline (ordinary reads retain five seconds). A timeout reports an unknown
outcome because the service may already have recorded the operation. Reconcile
the same task/request; do not infer failure, retry with a new card or manufacture
new consent. Older already-running adapter processes retain their original
deadline until reconnected. Legacy repository origins share one catalogue within
each completed-work scan, refreshed for every later scan and authorization check.
