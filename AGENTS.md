# Development workflow

Develop and repair Harmony directly through Codex. Use Harmony orchestration
for other projects, not to modify its own checkout. For Harmony development,
keep the board, checkpoints and evidence current without launching a managed
workflow or requiring routine execution approvals. Preserve explicit final
human acceptance and release gates. Keep automatic dispatch paused unless
the user explicitly authorizes its resumption.

Use this existing checkout for development. Do not create another worktree unless
the user requests one. Public releases are separate, explicit work; follow the
repository's release documentation and never push private history to a public repository.

Begin future features on their own feature branches before editing. Preserve
unrelated working-tree changes when creating or switching branches.

## Development guardrails

| Guardrail | Required behavior |
|---|---|
| Human effort | A change must not increase the number of required human interactions without explicit justification. |
| Product intent | Evaluate the proposed solution against the user's objective, not merely the literal wording of the request. |
| Approval continuity | One execution approval covers all authorized phases and routine recovery. |
| Recovery ownership | Agents diagnose and attempt recovery. Humans make decisions requiring additional authority. |
| State preservation | Recovery preserves completed work, workflow history and valid approvals. |
| UI completeness | Every actionable blocked state must provide an appropriate next action in the UI. |
| End-to-end verification | A working API or passing unit test does not establish a working user experience. |
| Regression prevention | Every fix must preserve previously verified user journeys. |
| Generalization | Fix the underlying failure category, not just the ticket that exposed it. |
| Complexity restraint | Reuse existing mechanisms before introducing new abstractions, screens or workflow states. |

## Durable lessons at wrap

This is Harmony's authoritative lesson-capture requirement for every wrap,
including local-only, noncommitting and blocked closeouts. It takes precedence
over generic wrap lesson formats, entry-count limits and summary wording; Git
authorization and delivery rules remain unchanged.

When beginning related work or diagnosing a recurring failure, consult only
applicable entries in `docs/lessons-learned.md`. Do not inject the entire file
into prompts. Lessons are evidence-informed guidance, subordinate to current
user instructions and verified current state.

At wrap, use the current session and relevant evidence to capture every
meaningful problem encountered. Before adding an entry, check relevant existing
lessons. Update a matching cause/principle with the new occurrence, what changed
and why the previous prevention was insufficient. Create a separate entry only
for a materially different cause or principle. Do not retrospectively audit
every historical task or infer lessons from completion summaries alone.

For each problem, record these distinctions concisely:

1. **What happened?** Give the observed sequence: trigger, relevant intermediate
   states, actions and outcome, with concise evidence references. Describe failed
   approaches when they provide reusable information; separate observations,
   causal hypotheses and verified conclusions.
2. **Which layer was responsible?** Identify the primary layer as model,
   orchestrator, context, persistence, authorization or evaluation. Tag supported
   contributing layers and explicitly mark uncertain attribution.
3. **Which invariant failed?** State the concrete, testable condition that should
   always have remained true.
4. **Why wasn't it caught earlier?** Identify the evidenced detection gap, such
   as missing/misleading tests, incomplete observability, stale evidence or an
   incorrect assumption. Record unknowns instead of inventing a cause.
5. **What principle prevents recurrence?** Distinguish a local defect from a
   broader design deficiency where the evidence supports it. Name the smallest
   appropriate prevention mechanism and the layer/location where it belongs.
   One incident does not establish a universal rule.

Use this compact entry format in the existing Markdown knowledge base:

```markdown
### LL-<stable ID> — <descriptive title>
Task/date:
Layer(s): primary; contributing or uncertain attribution
Status: hypothesis | confirmed | superseded
- What happened:
- Failed invariant:
- Detection gap:
- Prevention principle:
- Correction and verification:
- Limits / unresolved questions:
- Related lessons / recurrence history:
```

Assign the next unused `LL-0001`-style ID; never reuse or renumber IDs. Include
task IDs and dates for the original incident and later occurrences. Distinguish
implemented corrections/prevention from proposed follow-up and link verification
evidence. Record remaining uncertainty and applicability conditions. Keep entries
concise and searchable by ID, descriptive title and layer tags; store detailed
logs, transcripts and payloads elsewhere and link them. Never include credentials,
sensitive payloads or unnecessary personal information.

Preserve provenance and meaningful history. Explicitly supersede incorrect
conclusions, retaining their prior rationale and links to the replacement; do not
silently rewrite them. Preserve legacy entries; assign an ID/template when a
relevant entry next receives a substantive update, without a historical migration.
A lesson suggesting future work does not authorize tasks, new gates or scope
expansion, and does not authorize implementing its proposed prevention during wrap.

Save lessons before authorized Git delivery, but never delay an urgent stop,
recovery or handoff. In that case, record unknowns and a follow-up pointer in the
existing checkpoint; complete the lesson when evidence is available. Link relevant
lesson IDs in the task checkpoint. In the wrap completion summary list IDs added,
updated or superseded and their saved/committed state. If no meaningful new lesson
or update emerged, state exactly: **No new durable lessons.** Do not manufacture
an entry.

## Deliver Companion UI updates locally

After every Companion UI update, restart the local Companion on port 8766
with the updated runtime. Reload the open Companion tab, then verify the
changed behavior at `http://localhost:8766` before reporting completion.
Keep orchestration and automatic dispatch paused throughout the restart
and verify that dispatch is still paused afterward.

## Connect work to Harmony

When the global Harmony prompt hook supplies a verified active Companion, use
its selected board_instance and the harmony_local MCP list_tasks/start_task tools
for intake, even if the user's work is in another repository. These tools call
the existing Companion outside the agent's filesystem sandbox; do not request
cross-repository file-write access or create a second local ticket store just because
the terminal's current directory differs. The instructions below are the fallback
when no global connection is configured (including isolated cloud tasks).

With the local tools, keep the same card synchronized using `update_task`:
`In Progress` when work begins, `Blocked` with an actionable `next_action` when
waiting on human input or a dependency, and `Next` only for queued work.
Resume the same card when the blocker clears. Call `complete_task` with a factual
summary when the requested outcome is complete and checks pass, before reporting
completion. Ending a turn or run is not completion. Use the latest returned
revision; refresh and reassess on conflicts. Declared approval and workflow gates
remain enforced; completion is labeled Completed by Codex with the summary.

## Keep the task checkpoint current

Every task has one compact checkpoint (created minimal, all fields unknown).
The MCP `start_task` returns its compact context once per MCP connection; later
unchanged starts and reads in that connection (by task ID or the same external
ID) return a small `unchanged` envelope. Nothing is cached across connections.
The CLI is stateless: `nlh task start --json` returns the full context every
time unless you retain the returned `context_version` and pass it back as
`--known-context-version V` on repeat calls. Omit it in a fresh session. After
context compaction, or whenever you no longer hold the content, retrieve it
with only the task ID (`get_task_checkpoint` with `force`, or
`nlh --project . task checkpoint get --task-id ID --force --json`).
Ticket, board and graph fields in it are authoritative over the handoff.

As the active agent, update the handoff (`update_task_checkpoint`, or
`nlh --project . task checkpoint update --task-id ID --expected-revision N --from FILE --json`)
at an approved plan, an implementation/review handoff, a blocker, completion and
a deliberate session handoff. Keep it concise: decisions, relevant files,
unresolved findings, evidence pointers and the next action. Never store
transcripts, logs or diffs; put them in evidence files and reference the path.
Pass the checkpoint revision you read; when refused as stale, re-read and
reassess the newer handoff, never overwrite it blindly. A checkpoint does not
change task identity, status, approvals, gates, authorization, a custom
allocator's numbering or execution history, and no checkpoint write or read
calls a model.

At the start of a Codex cloud task **or terminal session**, and before beginning
a new problem in an existing conversation, connect the work to a Harmony card:

1. A task is the problem being solved, not a prompt, turn, session or recorded
   run. Continue using the task ID already established in this conversation or
   `HARMONY_TASK_ID`. Multiple turns and runs must keep that same card.
2. If no task ID is known, run
   `.venv/bin/nlh --project . task list --all --json` and inspect the tickets'
   scope and existing checkpoints/evidence. Reuse the task for the same problem,
   including when continuing in a different Codex thread. Do not equate a similar
   title with the same task. If several tasks plausibly match, ask which to
   continue instead of allocating another card.
3. Link an existing card with
   `.venv/bin/nlh --project . task start --task-id ID --source codex --json`.
   An explicit task ID takes precedence over inherited thread context. To link
   an otherwise unlinked Codex thread, also pass `--external-id "$CODEX_THREAD_ID"`
   when that variable is set. Do not rebind a thread that already belongs to a
   different problem; keep using the selected task ID instead.
   Repeat calls are safe. Preserve the returned `task_id` for later turns and
   pass it to `nlh record --task-id ID` and other task operations.
4. Only when this is a new problem with no existing card, run
   `.venv/bin/nlh --project . task start --title "Concise problem title" --details "User goal and scope" --criterion "A criterion the user stated" --source codex --json`.
   Pass the definition the user stated: `--details` (scope summary), optional
   `--in-scope`/`--out-of-scope`, and one `--criterion` per acceptance criterion
   (MCP `start_task`: `scope` and `acceptance_criteria`). Never invent criteria;
   when none were stated, omit them and the card is created incomplete. For an
   incomplete or existing (legacy) card, record a definition only as a separate
   proposal (`nlh task prepare propose`, MCP `propose_task_definition`) for the
   user to review; a human saves it. An agent-stated or proposed definition is
   not human-reviewed, and intake and definition preparation never authorize
   execution.
   If the conversation is already linked to a different problem, use `--new` to
   ignore inherited task/thread IDs. Retain the returned task ID thereafter.

If `.venv/bin/nlh` is unavailable, use `python3 -m harmony.cli` with the same
arguments from this checkout. Do not invent thread IDs, silently overwrite a
conflicting identity, or create a card on every follow-up prompt. An unavailable
board service does not block this CLI: it writes the canonical local ticket
store directly. Report any store error before proceeding without a card.

New cards are BACKLOG and do not grant execution, release or approval permission.
Keep operational state in ignored `.workflow/` and `.direct-runs/` directories.
