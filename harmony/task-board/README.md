# Task board

The companion page: **Observability** and **Tasks**, a small local Kanban-style
board of the Tasks in `<workflow-dir>/tickets/<id>.json`.
Python standard library only — no npm, no framework, no build step. It shows
work and records planning metadata; it never executes, authorizes or routes
anything.


## Run it

```bash
python3 task-board/server.py [--repo <repo>] [--workflow-dir <dir>] [--runs-dir <dir>] [--port 8765]
```

Open the local browser file printed by the launcher. The installed `harmony`
command opens it automatically. After a Companion restart, use the new launcher
link if an existing tab reports an expired session. The server binds loopback.
Defaults: `--repo` is the directory above `task-board/`,
`--workflow-dir` is `<repo>/.workflow`, `--runs-dir` is
`$DIRECT_RUN_RECORDS_DIR`, else `<repo>/.direct-runs`. An empty or missing
tickets directory gives an empty board; nothing is seeded.

Page data refreshes automatically while the tab is visible, except during the
tour. Routine polling retains the last successful content, counts, focus and
scroll position. A failed refresh shows **Updates paused · Retry**; Retry reads
current data and restores polling. There is no permanent Reload control. The separate
**MCP connected** indicator requires a heartbeat from an initialized coding-agent
MCP client, including while idle. It becomes **MCP disconnected** when the last
client closes or its heartbeat expires after 15 seconds. **MCP not verified**
means no heartbeat has reached this Companion yet; it does not prove the MCP
configuration is missing. MCP connectivity and task tracking are separate from
orchestration. The header Stop/Resume control does not close the Companion or
the independent coding-agent session.
After updating Harmony, restart Companion and existing Codex sessions once to
load the new connection reporting. With multiple boards, the adapter reports
only to the board selected by a tool call; with one board it connects automatically.

## Setup and product tour

Setup distinguishes prerequisite readiness from a verified recorded workflow.
The optional five-step tour introduces the paired workflow, Tasks,
Observability, Inspect, and the Engineering Execution Report. Replay it from
**Tour**; completion and dismissal are saved separately from setup verification.
The Tasks example uses isolated sample cards with disabled lifecycle controls.
Closing the tour clears those samples and returns to real Observability.

The Engineering Execution Report opens with a plain-language purpose (picked
from the brief by fixed rules, never a model call) and a short summary: where
the task stands, validation, what needs attention (a blocker, a pending
decision, an unresolved failed check or readiness problem) and the next step.
A failed check counts as resolved only when a later captured run of the same
command passed; a passing review alone never clears it. A pass that skipped
tests is counted separately, not as a pass, and each skip stays named until a
later skip-free run of the same command is recorded. Preparation & readiness
stays collapsed, opening only while you edit there; the summary names a
definition decision with a control that opens it. Inside it a readiness problem
is named with a short detail; a long one (permission, command or path lists) and
its remedy are under **Technical detail**. A DONE or cancelled task's readiness
is a collapsed **Restart preflight** of what a new run would need after Reopen,
never shown as a failure. Passed
checks, the full brief, criteria, verification records, model identity,
permissions, commands, paths and edits are collapsed under **Detailed records**
and **Run details**, retained unchanged and one click away.

Inspect keeps recorded runs in chronological order, with technical summaries,
review verdicts, duration, and processed tokens using Observability accounting
by run ID. **Run details** exposes captured agent output, tool activity, errors,
and supporting evidence. CLI success and agent claims do not establish verified
completion. The tour points to available evidence without creating execution or
approval events; it does not launch agents.

## Where the data lives

The ticket files are the single source of truth; there is no second task list
or tracking file. Under one lock (`tickets/.task-board.lock`) and one revision
counter (`board.revision`), the board writes back only:

- `board` — stage, owner, next action, gate, display title, verification,
  board notes, links, linked defects, priority, revision;
- the canonical **title** (the first title is kept as
  `lifecycle.original_title`), **details** (`scope.summary`) and **status**;
- `lifecycle` — origin, the current closure record and completion-cycle
  markers — and an appended `history` audit list (time, actor, action,
  revision, canonical before/after values, names of changed board fields).

It never writes `authorization`, `blocker`, `acceptance_criteria` (saved only by
the preparation path below), `definition_provenance`, `definition_proposals`, `routing`,
`review`, `approvals`, `required_approvals`, `gates`, `evidence_refs` or `id`,
and keeps unknown fields as they are. A payload naming a protected field is
refused with HTTP 403, any other unknown field with 400, and every check runs
before the single atomic write, so a refused request changes nothing. Every
write carries the revision the editor loaded; a stale write is refused with
HTTP 409. A ticket whose `history`, `lifecycle` or `scope` has a shape the
board does not understand keeps it: canonical edits to it are refused with 409
(board-only edits still work).

**Details vs board notes.** *Details* is the ticket's canonical
`scope.summary`; *Board notes* are board-only planning text in `board.notes`.

A stage is a visibility label, not permission to act, and moving a card is
never a review or an approval. The Done lane always matches the canonical
status: a DONE ticket shows in Done (whatever lane it was last stored in), a
non-DONE ticket never does, and a DONE card leaves Done only through *Reopen*.
No edit, PATCH or stage move sets DONE or CANCELLED (HTTP 409).

**Card actions.** Each card footer shows only its stage's actions, in a fixed
order: To Do — *Start · Queue · Inspect · Cancel*; In Progress / Blocked — *Inspect ·
Cancel*, plus *Review approval* for a genuine pending approval request or
*Move to To Do* for a stopped workflow; Done — *Inspect · Reopen · Archive*.
Archived cards show *Inspect · Reopen* (Cancelled) or *Inspect · Reopen ·
Restore* (Done). Start runs now and Queue adds the card to the execution
queue; there is no card editor and no manual Mark Done.

**Execution queue** (`harmony/task_queue.py`, `GET /api/queue`,
`POST /api/queue/{add,remove,reorder,decide,run_again,advance}`, every write with the
queue's `expected_revision`). The panel above the lanes lists queued To Do
cards in order with ↑/↓ and *Remove*. Removing or reordering never cancels a
ticket, and the queue is separate from To Do: placement never authorizes
anything. Queueing an unapproved task files the usual execution approval
request; the task waits until it is approved. Its row offers *Review approval*,
which opens the existing approval dialog with current scope, checks and budget.
Missing, stale or Stop-revoked requests are prepared in place without changing
queue order or granting execution. Only *Approve* in the dialog records the
bound decision through the same route as Inspect; existing queue rules govern
dispatch. *Awaiting approval* means a valid pending request exists. Otherwise
the row shows that approval is required, or the preparation error and remedy.
To Do's *Queue* and *Start* confirmation flows are unchanged. Each
offer discloses the checks proportional to the change. A served UI change
(styles, layout, spacing, widths, with no queue, authorization, recovery or
backend wording) runs only the suites the profile marks `"ui": true`, and its
writer may run only those. A change that names UI and behaviour runs the whole
profile and is still a served change. When the project configures
`execution.delivery` (`{"url": "http://127.0.0.1:PORT", "page": "#kanban",
"activate": [argv]}`, loopback only), the offer of any change naming UI discloses
that local delivery, and a behaviour change whose reviewed diff touches a file
the runtime runs or serves (static assets, `.css`, `.html`, or a Harmony module
outside its tests) needs it too: the runtime reports every module of its
package, so its proof is the reviewed bytes running. A change of only docs or
tests needs no activation. Any other change runs the
whole profile. A profile without `"ui"` marks and a config without
`delivery` keep their existing shape and approval digests. State lives in
`.workflow/execution-queue/queue.json` under its own lock (queue → board →
ledger → graph). Polls and reloads never launch: a dispatch happens only on
*Queue*, *Run next*, approving a queued task's request, a *Retry*/*Skip*/
*Continue* decision, or a workflow worker's exit. Each dispatch goes through the normal
kickoff with a stored request id (replays never launch twice), revalidates
definition, models, authorization, environment and blockers, and runs only
queue advances after successful review or parks a safely stopped task that needs
human intervention. A parked task shows one account in the panel: what happened,
why it stopped, its recorded findings, validation, what remains and the next
action, with the bounded continuation offer and its decision beside them (see
`docs/workflow.md`). *Inspect & decide* opens the same account in the task's
report, and *Remove* leaves the ticket and history untouched. Parked work never
retries itself. A run that failed after its recovery limit offers *Run again*
beside its account: the card returns to To Do and the queue asks for a new
execution approval (a consumed approval never covers it; a standing ticket grant
still does), while the failed run and its limits stay as history. Unapproved waiting tasks keep their relative order, while the queue may
check later authorized tasks. Dependency blockers and all kickoff checks still
apply to each candidate. Commit, merge and publication stay separately gated.

Uncertain execution pauses the checkout with an explanation and recovery
controls; nothing launches until the recorder evidence and worker locks are
safe. This includes workflows started outside the queue. A safe outside failure
is recorded and parked instead of stopping independent work. Dispatch scans the
ledgers and checks worker locks even after a terminal result, so a missed exit
callback or early result cannot bypass an occupied checkout. Polls/reloads never
launch or settle anything. Old failure pauses migrate to parking on explicit safe
advancement. After a restart an interrupted dispatch is judged from the ledger; an
unclaimed candidate returns to its original waiting position, never launching twice.

The queue reconciles itself with each task's own records, by canonical task id,
on refresh, restart, completion and every advance. A Done task leaves the waiting,
parked and paused places (unless its execution is live or uncertain), and a parked
attempt replaced by a later workflow, such as an approved continuation, stops being
a second outstanding decision. If that later workflow fails, it returns as one
parked row. The results API retains earlier failed attempts. Passing review stays
*ready for your review* until final approval, and blocked work keeps its next
action on the card. Reconciliation edits only `queue.json`
and is idempotent. Failed attempts, reviews, approvals, correction ceilings and
evidence stay in the task's execution history, and nothing is started or granted.

**Unattended queues** (opt-in, `execution.unattended`; see `docs/workflow.md`).
Harmony collects the validation evidence itself before each independent review
(`harmony/task_evidence.py`), retries missing evidence and transient worker
failures within their own limits, and sends code defects to correction within
`correction_ceiling`. When a review repeats the same finding on a checkout the
correction between them left unchanged, Harmony records a no-progress diagnosis
and stops instead of spending the rest of the ceiling; the task gets the same
finding-scoped continuation offer as an exhausted review. Evidence is bound to a
content fingerprint of the checkout (Git blob ids, modes and untracked files),
so a checkpoint commit of identical content keeps it current. A reviewed served
UI result whose approval covered local delivery reads *awaiting local
activation*, not *ready for your review*, and its final review cannot be
offered, requested or approved, until Harmony proves the served version; its
card stays In Progress meanwhile. On a worker's exit (with or without a queue),
before the next dispatch and only while no worker or recorder holds the checkout
and it is still the one the review passed, the coordinator runs the approved
`activate` command (no shell), reads the runtime's own report (`GET
/api/runtime`: the project it serves and the hashes of the code it loaded and the
files it serves), compares every file of the reviewed change from its branch
base with the reviewed bytes and with the bytes fetched from it, and renders the
page in real headless Chrome at desktop (1280) and narrow (390) widths with the
packaged `browser_harness.js`. A changed Harmony module or served file the
runtime does not report fails, and so does a page still showing only *Loading…*
or *Could not load*. Activation and verification hold
`.workflow/executions/.delivery.lock` with the checkout lock, so no Start, queue
claim or provider phase begins until they finish. The lock names the activation
command's process and it is told `HARMONY_DELIVERY_TOKEN`, so its own idle
check, including `scripts/activate_runtime_candidate.py`'s probe with the
service's environment, recognises that delivery and nothing else. Transient
failures retry within the approved attempts (1 + `recovery_retries`) in the same
delivery, with the recovery backoff between them. A runtime serving another
project, or a checkout that changed since review, is never verified. Nothing a
caller labels is trusted; an unavailable browser or an unknown branch base
fails. The proof is recorded in
`.workflow/executions/<id>/<workflow>.served.json`. After the attempts the card
moves to Blocked and the result needs a decision: fix the local runtime, then
choose *Verify served version* on the card (or `nlh task served --task-id N`,
exit 0 verified, 3 failed). Independent queued work continues meanwhile. A small supervisor around each worker advances the queue
even if the worker is killed, and an interrupted queued workflow resumes on its
next phase while its evidence is settled and its limit allows. Uncertain evidence
still holds the checkout. The queue panel omits Session results. `nlh task
results` and the queue API retain completed and unfinished tasks, validation and
review outcomes, links and the decisions needed, derived from existing records;
task details and history retain the underlying evidence.

**Automatic checkpoints** (opt-in, with `execution.branches`). **Allow automatic
checkpoints** in the queue panel (or `nlh task branch authorize-checkpoints --by
NAME`) records a human's standing authorization in the queue state. A queued task
that passes independent review then has its reviewed changes committed on its own
branch at its worker's exit, through the ordinary `commit` request with the
decision naming the authorization, and the next approved task starts. Anything
uncertain holds with the reason; nothing is pushed or merged. *Stop automatic
checkpoints* (or `--revoke`) ends it; commits already made stay. See
`docs/workflow.md`.


## Task lifecycle

- **Chat intake** through Codex/Claude creates tasks using the existing tools
  and store; the board has no task-creation form. When this repo
  has `agent-orchestrator/intake.py`, its durable allocator is used as before
  (unassessed ⇒ BLOCKED at intake, `create_mode: "intake"`). Otherwise
  (`create_mode: "canonical"`) the store allocates the next numeric id above
  every id seen in `tickets/` (archives such as `12.closeout.json` included),
  `graphs/` and `checkpoints/`, under the lock, and creates the file
  exclusively (write a temporary file, then hard-link it into place), so an
  existing ticket is never replaced and an id is never reused. The ticket is
  `BACKLOG`, `authorization.granted: false`, no blocker, no acceptance
  criteria and no review. There is no delete.
- **Edit** (`PATCH /api/tasks/<id>`) changes title, details and status along
  with board fields; a canonical field is sent only when it changed. Editing
  the title clears an intake display title so the card shows the canonical
  title. It never sets or leaves DONE or CANCELLED (409).
- **Manual Mark Done is retired.** `POST /api/tasks/<id>/done`, a PATCH to
  status DONE or stage Done, and `task_close` approval requests are refused
  with HTTP 409 and write nothing. A task reaches DONE only through gated
  completion (`POST /api/tasks/<id>/complete`, or automatic completion from
  the task graph). Historical manual closures stay readable as *Manual
  closure*, unchanged, and can still be reopened.
- **Cancel** (`POST /api/tasks/<id>/cancel` with `{request_id,
  expected_revision[, reason]}`, or `nlh task cancel <id> --expected-revision
  N`) is one shared, idempotent service (`harmony/task_cancellation.py`).
  It first records a barrier on the ticket (`lifecycle.cancellation`,
  `cancel_request` history; pending approval requests are withdrawn) and in
  the execution ledger, under the board lock and then the ledger lock. From
  then on Start, approval continuation, dispatch, every phase launch of a
  running worker, completion, activity sync, edits of status or stage,
  Archive, Restore and Reopen are refused. The task becomes `CANCELLED` and
  archived (`cancel_final` history with its proof) only when the worker lock
  is free, the recorder shows no live or uncertain run and the ledger is
  settled; otherwise the response is 202 *pending*, with the reasons and what
  to do, and the board retries on each read. A repeated or concurrent request
  records one barrier; a stale revision is 409; a DONE task is reopened, not
  cancelled. Force-stop is not supported: nothing is killed or signalled, a
  phase already launched runs to its end and its real result is kept. A
  cancelled task never counts as Done.
- **Reopen** (`POST /api/tasks/<id>/reopen`) returns a DONE or CANCELLED task
  to To Do (stage `Next`): `READY` when it is explicitly authorized,
  unblocked and has acceptance criteria, else `BACKLOG` (or the BACKLOG/READY
  status asked for). It grants nothing, launches nothing and does not touch
  the graph; the closure, or the cancellation (into
  `lifecycle.previous_cancellations`), moves into `history`. A reopened card
  is visible in To Do again: an archived Done or a Cancelled card is no longer
  archived, and the archive and closure entries stay in its history.
- **Automatic Done.** Reading the board (`/api/board`, `/api/observability`)
  makes one explicit check per task — no background service. A task is closed
  automatically only when its graph (validated by
  `direct-workflow/task_graph.py`) has every node completed or skipped, the
  last completed review passed, the release node completed where the graph
  has one, `authorization.granted` and (where release is required)
  `authorization.release_granted` are `true`, there is no blocker, and every
  declared `required_approvals` / `approvals` / `gates` entry and any
  ticket-level `review` is positively approved, and every declared commit,
  merge or publish approval has verified successful execution recorded on its
  approved request (see Approvals). No graph, an invalid graph,
  no passed review, missing release approval or an unreadable gate keep it
  open; each card's `auto_done.reasons` says why. The closure is recorded with
  the graph's completion cycle (creation time + latest node completion; a
  `link` does not count as a new cycle). Sync only ever moves a task to DONE,
  so a manual closure is never reopened by it, and a task reopened after a
  completion is not closed again until the graph completes a new cycle.
  That completed graph is history, never continued: after editing the
  definition, Start (or Request approval) asks for a fresh execution approval
  for the revised work (neither the consumed approval nor a standing ticket
  grant covers it). The approved Start archives the old graph byte for byte to
  `executions/<id>/<id>-cycle-<created>.graph.json`, lays out a new one with
  the normal effective settings and claims the next workflow of the same task;
  ledger history and earlier approvals stay. The approval must be bound to
  exactly the stored completed graph (else a new offer is needed), and the
  transition is journaled in the ledger (`reopen_cycle`, then
  `reopened_cycles`) before anything is written, so an interrupted Start is
  reported unfinished and the next Start finishes that same transition. If
  only the claim was lost after the card was already marked In Progress with
  that Start's kickoff entry, Start (API or queue) on that card finishes the
  claim without a second entry, only while the recorded approval, definition,
  settings, new graph and archive all still hold and nothing of the task runs;
  otherwise it refuses and writes nothing. The card shows that state as
  "Revised workflow start interrupted" (never the previous cycle's outcome), with
  its next action and a **Finish start** control, which sends that same Start;
  no other In Progress card gets a Start. When the new cycle is claimed, a
  gate or next action that is still the previous workflow's own placement text
  is replaced by the new cycle's (the kickoff entry keeps the old text under
  `previous`); human edits, ticket blockers and pending approvals are left
  alone. The new cycle needs its own
  final review; acceptance is not commit, merge or deployment.

- **Declared testing.** A ticket with `testing_required: true` also needs a
  positively passed `tests` gate; a missing or failed one keeps it open. An
  agent's own text (a summary, a "done" claim) and the board's record check
  never close anything.
- **Activity.** On a board read, a run whose recorder proof holds
  (`run_observability` `active.confirmed`: the live recorder process for this
  task and role) moves its task to In Progress through
  `Board.sync_activity`: BACKLOG/READY become IMPLEMENTING (INVESTIGATING for
  planner/investigator, REVIEW for reviewer), an active status is kept, and
  `history` gets an `activity_start` entry naming the run. Only once per run,
  and never for a DONE task, an unauthorized one, one with a blocker, status
  BLOCKED, a card held in Blocked or a pending approval request. An archived
  flag never moves a task (a task that is still archived holds no other
  status than DONE unless it was written so by hand). An unconfirmed, interrupted or other task's run moves nothing.
- **Archive** (`POST /api/tasks/<id>/archive`, `.../restore`,
  `nlh task archive|restore <id>`) hides a DONE task in *Archived* (Tasks →
  Done header → *Archived (n)*) and shows it again. The Done count excludes
  archived cards; the Archived count is separate. Individual Done cards retain
  Archive, and archived cards retain Restore. There is no bulk Archive completed
  control. The existing bulk API remains available to its callers. Visibility only — `board.archived` on the same ticket, same path
  and id; history, evidence, approvals, graph and Inspect stay; nothing is
  archived automatically, deleted or renumbered. Archive never freezes Reopen,
  Edit or activity; the flag stays across status changes until a human
  Restores the card, and Restore is always offered on an archived card. An
  Archive/Restore alone does not make a pending approval stale.

No lifecycle action starts a worker, runs a command, merges or publishes.
**Inspect** on a task without run records shows its stored status, details,
closure, completion check, original title, follow-up relations and history.

## Card display

Lanes: *To Do* (the stored stage stays `Next`), *In Progress* (blue),
*Blocked* (amber), *Done* (green). Badges are compact; the full text is in the
tooltip and Inspect:

- **Completed by Codex** identifies a completion reported through the local
  Codex tools. Its tooltip and Inspect show the completion summary. Companion
  does not require another review. Earlier Codex closures stored as manual by
  `codex-lifecycle` display the same label without rewriting their history.
- **Completion** (DONE only), judged again from the workflow records with the
  automatic-completion rules: *Verified complete* for an automatic closure the
  records still support; *Closed by graph · records changed*; *Closed
  manually · Unverified* (or *· Verified* only when the workflow records fully
  hold, never from the record checkbox); *Done as recorded · Unverified*. Every
  DONE card hides its old next action, gate and settled approval badges (not
  deleted; Inspect keeps them). A compact *release / commit / merge / publish
  not authorized* badge shows while the current canonical records still lack
  that authorization. A manual closure never granted release, commit, merge,
  deploy or publication.
- **Phase badges** (*Planning*, *Implementing*, *Reviewing*) appear only for
  a recorder-confirmed live run of that role. An In Progress card without one
  shows *No confirmed run*; raw status badges are not shown.
- **Blocker row** shows only when something blocks the task: a recorded
  blocker, gate or approval request. A Blocked card whose only record is the
  board's free-text next action shows that text, marked as text only (no
  approval controls are made up from it); a Blocked card with nothing
  recorded shows *Blocker reason not recorded*. An unknown next action shows
  *Next action not recorded*, except on To Do cards, which omit the row. On a
  To Do card a stored placeholder (*Not recorded*, *TBD*, *N/A*, ...) counts as
  unknown for the next action and gate, so the next recorded source shows
  instead; the stored value is unchanged. These views are read-only.
- **To Do description**: a To Do card shows one short line under its title,
  the first sentence of the canonical details (`scope.summary`) that is not
  routing or provenance (*BACKLOG*, *Origin*, *Follow-up to*, paths, *Do not
  ...*), a placeholder, boilerplate that fits any task (*Keep existing behavior
  unchanged*, *All tests must pass*), a lead-in to a list or a restatement of
  the title, cut to 160 characters at a clause or phrase. Text after an
  *Acceptance criteria* or *Validation* heading is never used. Nothing suitable
  shows nothing. It is derived by fixed text rules on each read (no model call,
  no write); the full details and criteria stay in Inspect.
- **Cancelled / Cancellation pending** badges show a task's cancellation;
  a pending one also lists why it is not final yet.
- **Record checked / Record unchecked** is the editable `board.verification`
  (`verified` / `unknown`): a person checked this card against its ticket
  record and evidence. It is not testing or software verification.
  This badge does not filter or reorder the board.
- **Approval** badges are separate from completion and the record check.
  An intake warning shows as *unassessed at intake*.

## Approvals (conversation bridge)

An agent that reaches a human gate asks for a decision on one explicit,
existing task:

```bash
nlh approval request 9 --action workflow_complete --summary "..." \
    --evidence .workflow/evidence/x/report.md [--resolves-blocker]
```

The command records a request in the ticket's `approval_requests` (with a
`history` entry, under the board lock and revision) and prints an offer —
task, gate, typed action, request id and binding — with the exact
**Approve / Request Changes / Defer** commands. The same request shows in
**Inspect** with the same three buttons. Both call one store implementation
(`Board.request_approval` / `Board.decide`); the companion endpoints are
`POST /api/tasks/<id>/approval/request` and `.../approval/decide`, behind the
same Host/Origin guard as every write.

- **Final review.** When a task's last independent review passed and its
  release gate waits, the Companion's board refresh prepares the current
  `workflow_complete` request through these same checks, so the card shows a
  **Review** button that opens Inspect's Approve / Request changes / Defer. It
  runs under the board lock, is safe across refreshes and restarts, and asks
  only: it grants, closes, starts and commits nothing, and it never creates a
  commit request. A task that is not yet eligible shows what is unmet instead.
  A stale request is superseded (and kept) once the task is eligible. A Defer or
  Request Changes stands on that graph: nothing is re-offered until you choose
  **Offer review again** in Inspect
  (`POST /api/tasks/<id>/approval/final-review`) or a new passing review changes
  the graph. Agents may still prepare the request themselves with the command
  above; the Companion keeps a current one as it is.
- **Typed scopes.** `task_close` (manual closure) is retired: new requests and
  approvals of it are refused; older requests stay readable. `workflow_complete` completes the graph's *ready* release gate (all
  other nodes finished, a passing review, no invalid skip, execution granted,
  every other declared approval positive; a required `workflow_complete`
  approval is judged as the one being supplied, not as missing) through the shared `task_graph`
  transitions, records `authorization.release_granted` and
  `approvals.workflow_complete`, clears the ticket blocker only when the request
  named that exact blocker (`--resolves-blocker`), and lets the existing
  completion sync close the task. The grant is bound to the approved task's
  substantive content (without bookkeeping, status/closure or the approval
  records themselves) and to the graph cycle it completed: after a reopen with
  changed content or a new graph cycle, automatic Done needs a new approval
  (history keeps the old one). Without a managed workflow approval, an
  explicit legacy `release_granted` still counts. `commit`, `merge` and `publish` record only
  `authorization.commit_granted` / `merge_granted` / `publish_granted` (merge
  and publish need an approved commit) and return the authorized next action
  for the existing agent to perform with its ordinary tools; the record runs
  no git command and never sets `release_granted`. Commit, merge and publish
  are separate scopes: one never implies another.
- **Execute → verify → record → complete.** An approval is permission, never
  evidence that anything happened. Right after an approved commit, merge or
  publish, the existing agent performs exactly the bound action with its
  ordinary tools (the web backend runs nothing), verifies it, and records the
  result on that exact approved request:

  ```bash
  nlh approval execute 9 --request 9-commit-3 --action commit --binding <token> \
      --succeeded --result-ref <commit-sha> --evidence .workflow/evidence/x/git-log.txt
  # or --failed --note "what failed"
  ```

  `Board.record_execution` writes `approval_requests[i].execution` and a
  `history` entry under the board lock. It refuses a request that is not this
  task's, not approved (pending, superseded, deferred, changes requested), not
  the current `approvals.<action>`, a mismatched action or binding, task
  content changed since approval, or an action already recorded as succeeded;
  a success needs a result reference (a hex SHA for commit) and evidence. A
  failure keeps the approval for the same content — retry and record again;
  nobody is asked twice. An approved commit/merge/publish is bound to the task
  content and the work cycle (the task graph's creation time, so the expected
  release-gate transition keeps it; a rebuilt graph starts a new cycle).
  Every declared commit/merge/publish approval keeps the task open until the
  whole chain holds: approval, its approved request and the execution name the
  same task, action and binding, the decision approved that binding, content
  and work cycle are current, and the success names its result and evidence.
  Missing, failed, incomplete, unknown or earlier-cycle evidence is never
  success, and a new approval never inherits old evidence. A workflow approval
  may be recorded first; the success record then runs the existing completion
  sync, so the task closes without another human approval when every other
  condition holds. While execution is pending, the card's next action is the
  `nlh approval execute` command.
- **Legacy approvals are not grandfathered.** A commit/merge/publish approval
  with no approved request (a plain `"approved"` or a dict without
  `request_id`) never counts as executed, and a managed approval recorded
  before content/work-cycle binding (no `scope_sha`/`cycle`) cannot be shown
  current, so it needs a fresh approval. Migrate it with a current
  `nlh approval request` + decision for that action, then perform, verify and
  `nlh approval execute`.
- **Binding.** A request is bound to the task revision, a digest of the
  ticket's gate-relevant content and the graph's revision and content
  (`t<rev>.<ticket>-g<rev>.<graph>`; an identifier, not a secret). A decision
  must name the pending request, task, gate, action and binding exactly.
  Stale (an intervening substantive or board edit; visibility-only Archive/Restore
  preserves the binding), ambiguous, decided, wrong-task, wrong-gate,
  wrong-action and forged-field decisions are refused; every check —
  including the gate's prerequisites for Approve — runs before anything is
  written. Lock order is board lock, then the task's graph lock; the ticket is
  written before the graph, so a failed graph write leaves the task open.
- **Request Changes / Defer** record the decision and an actionable next step
  and grant, close or run nothing. **Request Changes needs feedback**: 1–1000
  characters after trimming (`--note` on the CLI); an empty, whitespace-only
  or longer note is refused by `Board.decide` itself, so neither the CLI nor
  HTTP can bypass it, and nothing is written. The feedback is stored as the
  decision's `note` (request and `history`). In Inspect, Approve and Defer
  decide at once; Request Changes first opens a labelled, required feedback
  field with *Submit changes* / *Cancel* (no request is sent until a valid
  submit). Drafts are kept per request and binding across the 3 s refresh
  and dropped once the request is decided, stale or cancelled; buttons are
  disabled while a decision is in flight. The result shows *Approved*,
  *Changes requested* or *Deferred* with the exact next step
  (`role="status"`; errors `role="alert"`). A decided request keeps a durable
  explanation on every reload — who decided, why it has no buttons, the
  feedback, and its stored `next_step` (served on each card's decided
  requests); an earlier Request Changes recorded without feedback says *No
  feedback was supplied with this earlier decision* and nothing is invented.
  An approved commit's next step says it permits that one commit only (merge
  and publish need their own approval). Asking again for the same bound request is
  a no-op; a changed or stale pending request is marked `superseded` (kept) and
  reissued. Requests and decisions are never deleted. Nothing is ever approved
  automatically or inferred from Done, a move or another action.

## Task identity

For seamless terminal intake from any repository on the same machine, run
`nlh codex install` once and restart already-open Codex sessions. A Companion
started with `nlh companion` advertises its live instance to the user-level
`UserPromptSubmit` hook. Codex receives the shared board's intake commands and
the originating project, checks continuations, and uses the native `harmony_local`
stdio tools to create or reuse the card through `POST /api/tasks/start`. The
adapter calls the existing loopback Companion, needs no third-party SDK, and
avoids filesystem writes to another repository from the agent's sandbox.
Codex creates or reuses the card
without a user-entered per-task command. Discovery verifies the live instance
at `GET /api/harmony-connection` using an owner-only adapter credential. That
credential can prepare and continue already-approved work. Fresh approvals
and operator settings use the browser's separate session.
`nlh codex status` shows configured hooks and reachable boards. Multiple boards
need selection; the hook is idle when no Companion is running. Local terminal
discovery does not automatically cross into a separate cloud machine.

New tasks are created through Codex/Claude chat tools, `POST /api/tasks`, or `nlh task start`.
The latter creates or reuses a canonical card before cloud or terminal work.
One card represents the problem across turns and runs, not one card per prompt.
`nlh task list --all --json` exposes existing scopes and session links for a
continuation check; `nlh task start --task-id ID` continues the selected task.
Stable source/external IDs (Codex defaults to `CODEX_THREAD_ID`) are linked on
the ticket under the board lock, so retries and concurrent starts reuse a card.
Pass an existing task ID when continuing in a different thread. Similar titles
alone do not establish identity. New cards carry the same BACKLOG/no-grant
defaults as canonical intake. Reuse preserves content, approvals and archive/closure state.
See the root README and `AGENTS.md` for startup instructions and terminal launchers.
Runs, reviews, corrections, handoffs and approvals continue an existing task
by its explicit id: `nlh record` refuses a numeric id with no ticket (a plain
non-numeric id stays a legacy standalone record) and unsafe ids;
`nlh approval` refuses missing, unsafe or unknown ids. `nlh task resolve
[--task-id ID]` (or `HARMONY_TASK_ID`) confirms an id and, with none, lists
open tasks and asks — nothing is guessed or text-matched. `nlh task relate 8
--follow-up-of 6` records the relation on the later ticket only; the earlier
card shows *Followed up by* read-only.

## Task definition, preparation and readiness

Agent intake (`POST /api/tasks/start`, MCP `start_task`, `nlh task start`)
accepts an explicit `scope` (`summary`, optional `in_scope` / `out_of_scope`)
and `acceptance_criteria`, validated by one shared function
(`store.clean_definition`) before anything is read or written. A new card stores
them with `definition_provenance` (`agent_intake`, not reviewed); a reused card's
definition is never changed by intake (409 with the remedy), and an identical
repeat is inert. Intake without criteria still creates the card; its
`definition.next_step` points to preparation. Nothing is invented and no
execution is granted. Projects with a custom intake allocator keep it: create
through the chat integration, then propose the definition.

When a new task carries no explicit criteria, its details' one labelled
*Acceptance criteria* list (numbered or bulleted) is copied verbatim into
`acceptance_criteria`, marked `criteria_source: labelled_details` and unreviewed;
the details stay as written. This is the Companion's and store's rule, so it also
holds for an adapter that only sends `details`. Unlabelled prose, several labels
or an invalid list record nothing. Structured agent intake and the existing
bound definition-preparation path carry criteria; there is no board creation form.

Preparation (`harmony/task_readiness.py`) is a separate, revision-bound path:
`POST /api/tasks/<id>/definition/propose|save|reject`, `nlh task prepare
propose|save|reject` and MCP `propose_task_definition` (proposals only; there
is no agent save tool). A proposal is labelled *Unreviewed* and bound to the
definition it was based on (*Stale* once that changes). Save writes only `scope`,
`acceptance_criteria`, `definition_provenance` (keeping the original brief) and
the proposal's review record, under the board and ledger locks. It never calls
Start, records a launch intent, grants `task_execute` or touches approvals, the
ledger or the stage. Proposal and review entries are bookkeeping and do not stale
a pending approval; a saved definition does, because it is part of the execution
digest. `PATCH` still refuses `acceptance_criteria`, `definition_provenance` and
`definition_proposals` (403).

`GET /api/tasks/<id>/readiness` (also `nlh task readiness`, MCP
`get_task_readiness`, and Inspect's *Preparation & readiness* panel) reports
read-only checks with remedies: definition, task state, running work, effective
configuration and models, the validation profile, each role's permissions as
read from its actual argv, cheap environment probes (executables, `python3`,
suites, jsdom, temporary directory) and authentication (always *unknown*: no
login or model call). The same capability checks run at Start, at the approval's
dispatch and before every phase. The probe is injectable (`readiness_probe` on
the server, `task_execution.PROBE`), so tests never probe the machine.

Each adapter heartbeat reports its version and a digest of its tool schemas.
`GET /api/mcp-status/adapters` compares them with the Companion's own, and
readiness shows the result as the *connected coding-agent adapter* check. An
adapter that reports nothing predates this. A mismatch stays *unknown* and never
blocks a run, because a run does not use the adapter. `nlh doctor` compares the
installed code with each running Companion.

## Card metadata fallback

When a card's board *next action*, *gate* or *owner* is unknown, the card
shows (read only, source in the tooltip) the pending or decided approval
request, the ticket blocker, the checkpoint handoff plan or the graph's next
step; a missing owner shows *Unassigned*. Nothing is written back, the editor
still edits the stored board fields, and no status is called approved without a
recorded decision.

Links are either an `http(s)` URL (a real anchor) or a repository-relative path
shown as copyable text. The board is not a file server: a stopped run's evidence
is requested by the id its account lists, never by a path, and only this task's
execution records and graph can come back.

## Card run line

A card may show one compact line, e.g. `15.2M tok · 17m 10s`: the task's
total tokens (processed input + output) and its duration over **completed**
runs. An active (not `DONE`) card with run records also lists each running
Harmony-managed run whose recorder proof holds (`active.confirmed`) as
`▶ <role> <elapsed>`; a live pid alone claims nothing (task phases show such a
run as `running (unconfirmed)`). A running run's provisional
tokens are never added. It comes from `direct-workflow/run_observability.py`
(`summarize_task_dir` → `card_metrics`) — the same calculation as
`run_observability.py summarize-task`; the server computes nothing itself.
Run records are matched by `task_id` equal to the card's numeric id. Tokens
are the sum of each run's per-invocation usage (session-cumulative counters
are never added) and appear only when every completed run reported input and
output; duration only when every run has one. An unknown metric is omitted;
no run count, separate in/out or cost is shown. Cards with no matching
records show no line; an interrupted run (recorder process gone, no final
record) is not shown as running.

## Observability tab

The page opens on **Observability**; **Tasks** (the board, at `#kanban`) is
the second and only other tab. `GET /api/observability` (read-only) returns, per task
with run records, `run_observability.task_observability`: the task summary
with attribution by provider/model and role, running snapshots (context,
cumulative tokens, time series, last measured time, phase), and the task
graph's phases with their linked runs. The page polls it every 3 s while the
tab is visible.

The tab is one calm panel with three parts, in this order (the current task's
parts appear only when it has them):

1. **Weekly allowance left** — two cards, Codex (Planner / Reviewer) and
   Claude (Implementer / Correction), from `GET /api/quota` (read-only,
   account-wide, independent of any task's tokens; see *Weekly allowance*
   below), fetched at page load on any tab and then on every 3 s *Live* tick
   (a cheap local read, so a new Claude status-line snapshot shows promptly;
   Codex is read by the server once a minute and Claude about every five minutes). Each card
   is in one state: *Checking weekly allowance…* (first check not finished);
   *Weekly allowance unavailable · reason* (no reading: CLI missing, not
   signed in, no status-line capture, or the page could not reach the server —
   a 404 says the running companion predates this and should be restarted);
   **fresh** — `100 − used %`, a bar, *Resets in …* when known, *Measured*
   time; **stale** — the last measured value, dimmed, with *Last measured … ·
   not refreshed: reason* (a failed refresh or fetch, or a reading older than
   two minutes for Codex or ten minutes for the native Claude collector);
   **expired** — its reset time passed: no bar, *a new
   reading is needed*, and the last measured time with why no newer reading
   replaced it (*not refreshed: reason*) and, for Claude, when the next
   bounded `/usage` check is due (an attempt time, never a measurement).
   A Claude collector reason on a stale, expired or unavailable card is
   followed by what to do about it, or that the next check needs no action.
2. **Current task** — chosen in order: the task of the newest run proven
   active (below; a live pid alone never selects); an In Progress board card (newest recorded
   activity, then higher id), even one without run records; the task with the
   newest recorded run. One phase line: *Review complete · Awaiting approval*
   only when the graph's last completed review passed and release is blocked
   or pending with nothing running; else the running, failed or blocked
   phase, else the next one neither completed nor skipped; the ticket status
   only without a graph. *Inspect ›* opens the full report.
   Below it, one *Running · <provider> <role> · <elapsed>* line per provider
   and role, only for a run proven active: its pid on this host executes the
   recorder itself — argv starts with a Python interpreter running
   `direct_run_recorder.py run`, `-m direct_run_recorder run` or
   `-m harmony.cli record`, or with `nlh record` — for this task and role
   (and run id when given), started no later than the record. A bare provider
   CLI, the quota reader, Python `-c` code or another script carrying recorder
   words, a dead or foreign-host recorder, or a reused pid never shows.
3. **Token usage** — one compact row per provider, model and role over the
   task's completed runs (`attribution.by_provider_model_role`): the readable
   model name with the exact id the provider reported (*requested; not
   reported* when it reported none, as Codex exec; *not split* for a mixed
   set), the provider's input + output, and *fresh in · cache read · cache
   write · out · N% cached input*. Only per-invocation usage is summed
   (session-cumulative `modelUsage` never is); a Claude run with several
   models (e.g. a subagent's) splits only when `modelUsage` sums exactly to
   its usage, and there are no per-subagent rows. Codex completion-only
   usage counts: its input is `input_tokens` (uncached + cache reads), and a
   cache write it did not report stays unknown, never zero. Cached share is
   cache reads over that provider's own input, shown only when both are
   known. An unknown part is left out of the row (it stays `null` in the
   data). There is no token chart. Each row has a compact horizontal bar in
   its provider colour: its share of the **recorded processed tokens** (input
   + output) of the task's completed, measured runs — not subscription
   allowance. The denominator is the sum of the known, finite, non-negative
   group totals only; a group without a recorded total gets no bar (never a
   zero one) and the caption names it as excluded; a known total of 0 is a 0%
   bar. With no known total there are no shares. The exact totals are in the
   row tooltip. Below the rows, *Cache reuse: N% of measured input* is the
   summed cache reads over the summed measured input of the groups where both
   are known (weighted, never an average of the row percentages; input is the
   backend's `input_total`, else Claude fresh + cache write + cache read /
   Codex fresh + cache read from known counters), plus the summed cache writes
   only when every counted group measured them; excluded groups are counted.
   It says nothing about money saved or allowance consumed.

Context, runs, per-run tables, list-cost estimates and diagnostics are not on
the overview; they stay in Inspect. The global header reports system state from
current controller and worker evidence: **Paused**, **Ready**, **Running** or
**Stopping…**. Uncertain evidence remains **Status unknown** rather than implying
activity. Historical run snapshots do not establish Running. Workflow stage is
shown separately in the existing execution queue card, without task numbers or
queue-empty text in its status label. Existing approval and recovery feedback
remains available. Resume does not launch work by itself.

### Weekly allowance

`direct-workflow/quota_telemetry.py` reads official sources only and keeps
no credential, account or credit field:

- **Codex** — one background worker owned by the companion server reads at
  startup and then every minute, whether or not a page is open; requests
  only return its latest result and never wait for a read. Each read starts
  `codex app-server` (stdio JSON-RPC, no shell, stderr discarded), sends `initialize` /
  `initialized` / `account/rateLimits/read`, applies any
  `account/rateLimits/updated` notifications seen while connected, and stops
  the process (10 s limit, bounded line size and message count); closing the
  server stops the worker and any read in progress. Only the
  general `codex` bucket is used, and only a window with
  `windowDurationMins` exactly 10080; conflicting weekly windows are
  unknown. Missing CLI, not signed in or a timeout reads as unavailable and
  keeps the last valid reading. `HARMONY_CODEX_QUOTA=0` turns this off.
- **Claude (primary)** — every 5 minutes one Companion per installation,
  whichever repository it serves (an flock on `claude-cli-quota.lock`; others
  read the cache `claude-cli-quota.json`, both in an owner-only
  `<tempdir>/harmony-<uid>/.workflow/telemetry/claude-cli-<install hash>/`) starts the unmodified `claude` CLI in
  a screen-reader pseudo-terminal (`--ax-screen-reader`, no tools, no MCP
  servers, hooks and remote control off for that process only) and types the
  built-in `/usage`, nothing else. "Current week (all models)" counts only
  from a pane rendered after the panel's "Refreshing…" marker that ends in its
  completed footer ("Usage credits", then "Esc to cancel") and shows no error; a
  trust or sign-in prompt is never answered (the reading is unavailable). The
  reading is current for 10 minutes; failures keep the last real reading, and
  rate limiting backs off up to an hour. `HARMONY_CLAUDE_CLI_QUOTA=0` turns this off.
- **Claude (fallback)** — Claude Code passes `rate_limits.seven_day` only to an
  interactive session's status line (Pro/Max, after the first response; not
  in `claude -p` runs, so recorded runs alone never provide it). Configure
  your own status line with a quota file inside this project's `.workflow`:

  ```json
  "statusLine": {"type": "command",
    "command": "python3 /path/to/harmony/direct-workflow/statusline.py --quota-file /path/to/project/.workflow/telemetry/claude-quota.json"}
  ```

  To keep an existing status line exactly as it is, wrap it instead: with
  `--capture-only` the script prints nothing itself, keeps the reading, and
  runs the command after `--` with the same stdin, its own output and exit
  status (no shell unless you write `sh -c`; 30 s limit):

  ```json
  "statusLine": {"type": "command",
    "command": "python3 /path/to/harmony/direct-workflow/statusline.py --capture-only --quota-file /path/to/project/.workflow/telemetry/claude-quota.json -- sh -c 'your existing status line command'"}
  ```

  `examples/claude-statusline-capture.example.json` is a portable form of
  this wrapper, with paths relative to the project root and
  `~/.claude/statusline.sh` as the preserved command. Merge its `statusLine`
  key into the project's `.claude/settings.local.json` (ignored by git; keep
  every other key in that file), replace the command after `sh -c` with your
  own if it differs, and start interactive `claude` from the project root so
  the relative paths resolve. Never commit that local settings file.

  The example sets `refreshInterval: 60`, so Claude Code also re-runs the
  status line every 60 s while a session is idle, not only after a response.
  The documented timer re-runs the command; it does not guarantee an
  upstream quota refresh. In a prompt-free resumed session, startup omitted
  `seven_day`, the first timer supplied a real reading, and later timers
  repeated it without a new API response. Identical payloads cannot reveal
  whether the provider checked the value again. The feed carries no
  measurement time of its own, so `measured_at` is the time Harmony first
  observed that exact used percent and reset. A payload with the same used
  percent and reset as the kept snapshot leaves the file untouched; only a
  change writes a new snapshot with a new time. An unchanged reading
  therefore turns *stale* after about two minutes on purpose: identical
  values cannot prove the allowance was measured again, and nothing sends a
  prompt or probe to force one.

  *Optional, every repository.* To capture from interactive sessions in any
  repository into one shared file, use
  `examples/claude-statusline-capture.user.example.json` in your user-level
  `~/.claude/settings.json`. Replace `/path/to/Harmony` with the absolute path
  of your Harmony checkout or installed copy, and the command after `sh -c`
  with your current `statusLine.command` exactly as it is. Merge only the
  `statusLine` key: keep your existing `statusLine` properties (such as
  `padding`) and every other setting, and never replace the file wholesale.
  Get explicit user approval before modifying global settings. Back the
  file up and review the merge before saving; nothing here applies it for you. The snapshot goes to
  `$HOME/.harmony/.workflow/telemetry/claude-quota.json`; start the companion
  with the same file:

  ```sh
  HARMONY_CLAUDE_QUOTA_FILE="$HOME/.harmony/.workflow/telemetry/claude-quota.json" nlh companion
  ```

  A project-level `statusLine` (as above) takes precedence over the user-level
  one in that project, so use one or the other per repository.

  Nothing edits your settings; this is opt-in. A payload without
  `seven_day` keeps the last reading. The companion reads `$HARMONY_CLAUDE_QUOTA_FILE`, else
  `<workflow>/telemetry/claude-quota.json`. This fallback is needed only when
  the automatic native-CLI collector is disabled or unavailable. An authenticated
  interactive session verified a real `seven_day` measurement
  after its first response. The integration must be configured for interactive
  sessions; do not rely on `claude -p` writers to invoke a status line.
  A project-local `statusLine` wrapper can preserve the user-level command
  and output without changing global settings. If a session omits `seven_day`,
  the quiet fallback or timestamped last measurement remains; tests use
  labelled fixtures, never an account reading.

**Inspect task** (overview link, or *Inspect* on any task card) opens the
full per-task report as a secondary view at `#inspect/<id>`; *Back* or
Escape returns to the tab it came from and restores focus. In the report,
values the provider did not report render as `unknown`.
Sparklines place points by measurement time; points without a valid time
are counted in the caption but not drawn. Codex usage whose scope is not one
fresh single-turn invocation (resumed thread, unknown argv, several turns)
keeps cumulative `unknown` and shows the reported turn usage apart as
*Reported, scope unverified*. Opened run telemetry stays open across polls.

## Tests

```bash
python3 -B -m unittest discover -s task-board/tests -p 'test_*.py'
```

Isolated temporary workflow and run-record directories; no live data is read.
`test_companion_ui.py` runs the served page in jsdom (`tests/dom_harness.js`);
it is skipped unless `HARMONY_JSDOM_PATH` (or `NODE_PATH`) points at a
`node_modules` directory containing jsdom.


