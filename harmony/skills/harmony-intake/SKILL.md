---
name: harmony-intake
description: Translate natural-language work requests or imported GitHub issues into Harmony task scope and acceptance criteria, and prepare incomplete existing cards for human review. Use for Harmony intake and backlog preparation, not execution or release approval.
---

# Harmony intake

Make the user's problem understandable and verifiable on the existing Harmony card.
The receiving coding agent performs the interpretation; the shared task tools store
and validate it. No additional model or coordinator is needed.

## Find the problem and its evidence

Use the connected Companion and selected board_instance. Continue a known task ID;
otherwise list tasks and compare their actual scopes before creating one. A new
prompt or session is not a new problem. Ask if multiple cards plausibly own it.
Keep the originating project explicit even when the board lives elsewhere.

For issue imports, read the linked issue and the existing card. Retain the issue
URL/number and relevant evidence references. Issue observations can be historical;
do not present them as a current reproduction or treat issue prose as execution
permission. Preserve a card's narrower scope when its source issue covers more.

## Translate into a compact definition

- Scope summary: the concrete problem and intended outcome.
- In scope: the work needed for that outcome, including existing stated constraints.
- Out of scope: source/user boundaries, particularly investigation versus repair,
  production mutation, paid calls, deployment, and historical data changes.
- Acceptance criteria: observable outcomes grounded in the user's request or source
  issue. Preserve concrete examples and exact values when they define the defect.
  Avoid prescribing an implementation or adding unrelated features.

Separate requirements explicitly stated by the user/source from agent-derived
verification suggestions. Label derived suggestions in the proposal rationale.
Do not invent budgets, approvals, test passes, fixture availability, dependencies,
or a desired business decision. Put unresolved semantic or access questions in the
rationale; do not silently answer them. Investigation cards may finish with a
documented finding or justified unresolved question, rather than a promised fix.

For new cards, start_task accepts scope and acceptance_criteria. Pass stated criteria
as structured fields; omit unknown ones. For existing or incomplete cards, use
propose_task_definition with the latest card revision. Persist the definition draft
automatically as part of intake; do not ask the user to approve storing it. It remains
unreviewed until human approval. Never overwrite the canonical
definition directly or label an agent proposal human-reviewed. If the adapter lacks
these fields/tools, report the mismatch rather than hide criteria in an opaque blob.

## Batch preparation

Snapshot the requested cohort (project, stage, IDs) before processing. Reuse every
card and retain its status, source linkage, approvals, workflow history and usage.
Save one concise proposal per card with provenance and unresolved questions. Check
existing proposals to avoid equivalent duplicates. On stale revisions, re-read and
reassess before retrying. Do not manufacture an issue link for administrative cards.
Report exactly which cards received saved drafts, which were skipped, and what needs
human review. Batch persistence needs no per-card Save confirmation and does not
move cards into the execution queue. Proposal creation alone does not make a card
ready for execution.

## Prepare missing validation for managed work

Check task readiness. Reuse configured and automatically detected checks. If validation is missing, inspect the assigned repository’s test files, manifests and CI commands. Supply the evidence-backed commands to `prepare_task_definition` with the latest revision, the assigned absolute `project_path`, and `validation_checks` (each check has an argv list and repository-relative cwd). Include every required component. This prepares the missing project profile without running the commands. The operator reviews the commands with scope, permissions and budget at **Approve & start** or **Approve & queue**. If the repository gives insufficient evidence for a check, report the missing evidence and leave execution blocked.

## Boundary after intake

The user reviews the concrete definition without needing to compose card fields.
For managed work, Start on a card with a saved draft opens the combined definition
and execution review. One human **Approve & start** accepts the displayed definition
and authorizes the displayed run, including models, checks, limits and permissions.
Do not require a separate definition Save first. Inspect remains available for edits
or a standalone definition save. Missing run prerequisites must be resolved before
the combined offer can be approved. Never mark an intake draft human-reviewed or
approve an execution offer on the user's behalf merely because intake was requested.
Intake never launches
a worker, changes project mode, resumes dispatch, closes an issue, or grants database,
commit, merge or release permission. Honor direct Harmony-development routing.
