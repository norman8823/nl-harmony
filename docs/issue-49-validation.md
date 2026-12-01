# Issue #49 lifecycle implementation and acceptance evidence

Development task: calculator-board #4. Branch: `codex/issue-49-handoff-reproduction`.
This is review material, not release acceptance. Do not merge until the remaining
gates below are satisfied.

The reported sequence is preserved: a directly started predecessor receives one
execution approval, produces reviewed/validated UI, and a separately approved
queued successor needs its result. Previously the predecessor closed DONE with
uncommitted reviewed files and no actionable commit request. The successor's
guard correctly refused inheritance. The new integration was run before any
production edits: two cases, one intended contract failure and one passing
explicit task-scoped-grant control. LL-0011 records that distinction; the passing
control was never represented as an initial failure.
The original verifier accepted matching runtime/review hashes and real Chrome;
its receipt has null direct served-byte hashes, as do earlier implementation
receipts. Only corrected fixtures with non-null hash assertions establish direct
HTTP-byte comparison. Those receipts are preserved with this qualification,
rather than promoted to stronger evidence than it contains.

## Resulting behavior

- The initial Companion execution offer has an unchecked, explicit local
  checkpoint option. Consent is recorded atomically on that exact execution
  approval, scoped to its workflow and repository. It is not a standing grant
  for later workflows, another task, push, merge or deployment.
- Worker exit and explicit queue advancement finalize directly started and
  queued results through the existing branch intent, commit approval and
  verified commit journal. Applicable review, recorder, validation and delivery
  proof must hold before a reviewed commit executes, including an already
  approved intent. Polls never perform Git commits or launch work.
  On a shared board this uses each assigned repository's own mode and execution
  configuration, including when Companion's data project is Off. Paused/Off
  origins remain ineligible; one repository never borrows another's consent.
- Without prior checkpoint consent, finalization prepares an exact-content
  local commit decision. Companion shows its reviewed paths/diff and distinguishes
  awaiting local commit from checkpointed work. Approving it records the verified
  commit and advances already-approved successor work without another Start.
- Retry, fresh commit review, exact named-path legacy recovery, served-proof
  refresh and rechecking approved tests are available in Companion. Changed
  reviewed bytes, stale/failed proof, uncertain workers and Stop/Pause remain
  holds. Rechecking tests launches no model and monitors repository pause/Stop.
- Persisted execution decisions and commits recover through canonical journals.
  Identical replays neither grant changed terms nor duplicate a commit or launch.
  The startup coordinator recovers eligible persisted work while respecting
  project mode and pause state. No managed workflow is enabled by installation.

## Codex tool consent

Settings offers explicit persistent approval for exactly
`harmony_local.start_task` and `harmony_local.update_task_checkpoint`, plus
revocation. Both remain write operations in MCP annotations. This grants no
execution, budget or Git permission. Adapter identity is checked before granting;
revocation remains available if the adapter/client is unavailable. Configuration
updates check the observed revision, preserve all unrelated parsed settings and
create a private backup. Ambiguous/unsupported layouts are refused.

The supported per-tool keys and values are documented in the official
[Codex MCP configuration guide](https://developers.openai.com/codex/mcp) and
[configuration reference](https://developers.openai.com/codex/config-reference).
The installed Codex CLI **0.171.0** accepted these keys through its strict parser.
Tests also started fresh real app-server processes and read their effective
configuration across two restarts and revocation. These checks invoke no model.

The user expressly opted in during this task. Only these two preferences were
applied to the actual user configuration; two fresh actual clients confirmed
both effective modes are `approve`. Existing Codex sessions must reopen to load
them. These observations do **not** establish actual permission-modal behavior
for model-initiated tool calls; that acceptance gate remains open.

## Reproduction and regression commands

Run from the checkout with Python 3.11+, local socket access, Node 22+, Chrome,
and jsdom. Set `HARMONY_JSDOM_PATH` to the machine's actual node_modules directory.
For subprocess tests launched from unrelated directories, make the checkout
importable via an absolute `PYTHONPATH` or install Harmony in the test interpreter.
The final local run used macOS 26.5, Python 3.14.6, Node 22.18.0,
Chrome 157.0.8103.79, Git 2.51.0 and Codex 0.171.0.

```sh
export HARMONY_JSDOM_PATH=/path/to/node_modules
export PYTHONPATH="$PWD:$PWD/harmony/task-board:$PWD/harmony/task-board/tests"
python3 -B -m unittest test_issue49_handoff_integration test_issue49_process_integration test_lifecycle_finalization -v
python3 -B -m unittest test_task_kickoff test_queue_handoff test_branch_unattended_queue test_completion_notifications test_task_branches test_workflow_smoothing test_task_continuation test_unattended_queue test_composed_acceptance test_issue49_handoff_integration test_issue49_process_integration test_lifecycle_finalization -q
python3 -B -m unittest test_companion_ui test_approval_placement test_execution_approval_placement test_local_commit_review test_task_readiness test_project_settings test_project_execution test_stopped_recovery test_stop_orchestration test_worker_readiness -q
python3 -B -m unittest discover -s tests -q
python3 -B -m unittest discover -s harmony/direct-workflow/tests -q
```

Set `HARMONY_ISSUE49_EVIDENCE_DIR` to a **new** output directory when running the
journey fixture to retain ticket, graph, ledger, recorder, queue, browser proof,
screenshots and machine-readable `timeline.json` per case. All paths are synthetic
temporary project data; no real calculator task is reset or recreated.

The integration exercises real temporary Git, production Companion HTTP handlers,
the in-process worker and recorder, canonical offline validation, served-file
hashes, and real desktop/narrow Chrome. Native Companion clicks cover initial
checkpoint consent and commit approval. Existing fixture seams simulate provider
responses, process dispatch, capability probes and the newer worker-readiness
boundary. Independent code review is separate from those deterministic provider
responses. A green fixture is not real-provider acceptance.

`test_issue49_process_integration` additionally uses the real dispatcher,
detached supervisors/workers, recorder and worker-readiness receipts. Its three
cases complete both tasks through automatic checkpoints, a native Companion
commit-approval click, and Companion retry after an externally refused Git hook
is repaired. Companion does not rewrite the user's hooks.
There is no parent-side worker invocation or queue advancement. Scripted provider
CLIs supply responses, authentication and sandbox interfaces; native provider
permissions and sandbox enforcement remain unverified. Assertions require one
execution approval per task, four scripted provider phases, no duplicate launch
or commit, the exact predecessor checkpoint as successor base, its carried entry,
and predecessor ledger settlement before successor claim. Set
`HARMONY_PROCESS_JOURNEY_EVIDENCE` to a new directory to retain these records.

## Independent review and failures retained

A separate read-only reviewer examined the transitions and final diff. Findings
led to corrections for commit-before-verification, an approved-intent proof
bypass, missing direct-runner finalization, continuation settings hashing,
partial-checkpoint readiness, completed approval replay, redirected adapter
identity, revocation under client failure, Stop/Pause during revalidation, and
damaged graph rendering. Final code-review signoff is conditional on the stable
full regression runs passing.
The final review also caught the shared-board gap described above. Its regression
starts a foreign task directly, completes it while the data project is Off,
checks startup/pause recovery, approves its exact commit, and observes its
already-approved foreign successor launch once. The data checkout stays intact.

Retained intermediate failures are saved in ignored local evidence:
`.workflow/evidence/issue-49/reproduction/` and
`.workflow/evidence/issue-49/implementation/`. The first broader lifecycle run
executed 983 tests and reported 16 failures (including repeated imported fixture
classes). The first UI/security run executed 270 tests and reported eight
failures. Assertions were updated only where contracts deliberately changed:
pending Companion commit requests, recoverable/idempotent approval outcomes and
the `Approve & run` label. Existing final-gate label assertions were also aligned
with the already-shipped presentation. A pre-existing doubled line-continuation
character was repaired so workflow-smoothing tests could be collected.

The first root-suite run reported two unrelated-directory import failures.
An absolute checkout import path resolved them. The branch was then rebased onto
accepted private main `d2af88c33efa8e1cebf0c050b36644366d7f48ef` (PR #48),
preserving its verified-app completion links. Its root suite reports two
public-export audit errors in `test_completion_notifications.py` (a fixture
endpoint that the public export excludes). A disposable archive of that same accepted base
reproduces them after correcting only its existing doubled line-continuation
syntax error; untouched base stops at that earlier syntax error. No audit was
weakened and no unrelated release-tool change was included. The archive checks
and all intermediate failures are retained, including the first archive attempt
that lacked the test fixture's required Git index.

The 1,005-case lifecycle delivery run had one terminal live-output timeout;
the 270-case UI/security run had one Chrome navigation timeout. A focused repeat
also failed. These are retained in `relevant-suite-delivery.log`,
`ui-security-suite-delivery.log` and `timing-failures-rerun.log`. Preventing idle
machine sleep is being tested without changing product code or relaxing
assertions. The unchanged focused cases subsequently passed; a complete run
before the final ledger correction also passed 1,005 lifecycle and 271 UI/security
cases. These are historical results, not acceptance for the later correction.

The subsequent unchanged-source sequential run executed 1,005 lifecycle cases
with one error (two-task journey queue-add HTTP timeout), one failure (native
commit approval waiting for Checkpointed) and one skip. Its 270-case UI/security
run had one profile-cleanup `ENOTEMPTY` failure and two skips. A focused repeat
of the exact two journey cases kept all deadlines/assertions, retained journals,
and profiled real handlers: both passed; the slowest queue/approval handler was
1.33 seconds. Host load averages of 16–23 were observed, but causation remains
unverified. These failures are not relabeled as passes.

The cleanup failure exposed a separate defect: the browser harness deleted the
profile after signalling Chrome and sleeping 100 ms. A new delayed-close control
failed before correction. The harness now observes the owned child's close with
bounded graceful/forced waits before removal; unresolved closure retains the
profile and fails. Both cleanup/startup controls pass, and independent review
found no ownership/security blocker. LL-0013 records the evidence and limits.
Final full-suite and refreshed runtime results below supersede earlier runtime
receipts for the packaged harness; earlier logs remain historical evidence.

The new detached-worker journey then caught a handoff race hidden by the older
fixture's board GET: predecessor checkpoint/DONE preceded durable ledger
completion. Recursive queue advancement could omit it from accepted work and
launch the successor from the old base. The successor's inherited-file assertion
failed twice and parked safely. Canonical completion reconciliation now occurs
before checkout locking and successor dispatch; unresolved ledger settlement is
a distinct hold, including clean/no-code work. Companion offers workflow
finalization for that hold. The three real-process cases passed after correction,
and nine focused finalization controls passed. Retained attempts include an early
unsupported fixture test-pattern rejection and a later fixture assertion against
an aggregate readiness field that canonical history does not retain; the test now
checks actual per-attempt readiness receipts. No production readiness check was
relaxed.

The first full run after the ledger correction executed 1,010 cases with one
failure and one skip: a carry-forward control still expected the old CLI-directed
recovery sentence. The returned Companion action was correct and the hold was
enforced. Its assertion now checks the intended Companion action and automatic
continuation, retaining the hold/inheritance assertions; the focused control
passed. The failed full run remains in `relevant-suite-settlement-final.log`.
The 271-case UI/security run then passed with two live-only skips. Only the
unrelated carry-forward assertion changed afterward; its production/UI sources
remain identical. The complete lifecycle rerun is recorded separately in
`relevant-suite-reviewed-final.log`.

A subsequent receipt-field audit caught a fixture protocol error: both handlers
advertised source → URL instead of URL → source. Their aggregate verifier state
and rendering passed, but direct served hashes were null. A new non-null assertion
failed in `direct-fetch-before.log` before the handlers were corrected. The
fixtures now require fetched, runtime and reviewed hashes to match for every
changed static asset. A stale-HTTP negative control advertises current runtime
hashes while returning old bytes, and requires both checkpoint and successor to
stay held until Companion verification succeeds. The early rerun was deliberately
interrupted after 196 seconds; its partial log remains historical, not acceptance.
LL-0004 and LL-0011 qualify the earlier reports and independent-review assumption.
Corrected focused results, isolated pre-fix replay and the final broad rerun are
recorded below; no production verifier code was changed for this fixture repair.
All 17 corrected journeys passed (14 primary, three detached-worker), including
the stale-byte hold and Companion recovery. The same corrected two-case fixture
was replayed against isolated pre-fix source: one intended missing-commit-decision
failure and one passing existing-grant control, with non-null matching fetched
hashes in both. See `direct-fetch-after.log` and
`reproduction/baseline-exact-fetch.json`; the final 1,011-case lifecycle rerun
uses `relevant-suite-exact-fetch-final.log`.

The stable-source manifest and exact loaded runtime hashes are retained. A
previous lifecycle rerun overlapped a source correction and failed its runtime
hash assertion; that run is not acceptance evidence.

## Preserved records and local delivery

The original before-fix log, fixture records, desktop/narrow screenshots and
428-record baseline remain under `.workflow/evidence/issue-49/reproduction/`.
The same current primary regression was replayed against isolated source export
`a38b30e3c09e51adef5f075d7f7a455658613494`: one intended missing-commit-decision
failure and one passing task-scoped-grant control. No production checkout edits
were needed for that replay.

Existing calculator #2/#3 ticket, graph and execution-ledger records still match
their original baseline hashes. Only development task #4 was intentionally updated. The
calculator queue hash also differs; its mtime predates this session's MCP task
updates, but the hash-only baseline cannot establish its cause. Its revision-2
queue has no entries/current/history and retains the existing task-2 grant.
That uncertainty is recorded in `preservation-after.json`; no rollback, task
reset or real-calculator checkpoint was attempted.
Read-only inspection of original task #3 also finds no execution ledger or queue
entry, despite its retained approved execution request. That old offer itself
records a validation infrastructure hold: the mobile criterion has no named
narrow-browser suite in the profile. The new journey proves queued approved
successors; it does not prove recovery of this legacy missing-queue state or
authorize silently requeueing old approved cards. Original-project recovery
still needs applicable validation terms and explicit checkpoint authorization.

The development Companion on port **8766** was restarted from the final frozen
runtime, with all 56 reported loaded source hashes matching this checkout.
Fresh desktop/narrow Chrome Settings checks passed without overflow, and
automatic dispatch remains disabled. Runtime identity and screenshots are in
`local-runtime.json`, `runtime-served-final.json` and
`local-browser-settlement-verified/`. The final frozen runtime is
`4915c89b01052ced`; its packaged browser helper also matches this checkout.
The user's calculator Companion on port 8791 was left alone. Reloading the
user's existing tab remains blocked by denied computer-use permission.

Evidence directories are ignored local artifacts, not files silently included
in the PR. A scoped summary is included in `docs/issue-49-evidence.json`.
The retained journey cases include durable Git bundles, recorder and
validation records, browser proof, and machine-readable `timeline.json` files.
The both-complete case records one execution approval per task, two verified
checkpoints and exactly two simulated launches. Provider/model and MCP-modal
fields remain explicitly unverified rather than invented.

LL-0011 and its original evidence are preserved with an explicit implementation
continuation. LL-0004 records the fixture-evidence qualification;
LL-0005 records the export/import verification recurrence;
LL-0012 records scoped tool consent and its actual-modal verification limit;
LL-0013 records the browser lifecycle correction.

## Remaining acceptance gates

- Clean real-provider two-task calculator acceptance on macOS, with one initial
  approval per task and no terminal handoff, including actual usage/budget and
  intervention accounting. The original task #3's missing queue/ledger and
  recorded mobile-validation profile hold must be assessed without changing
  task identity or silently replacing its approval.
- Actual Codex tool calls and permission-modal counts after trusted opt-in,
  reopening sessions, explicit opt-out and a protected write-tool control. Loaded
  configuration evidence cannot certify this interaction.
- Exhaustive crash injection at **every** issue-listed write boundary and the
  entire failure matrix. Current composed tests cover important boundaries,
  including approval persistence and commit-before-ledger interruption, but are
  not described as exhaustive crash testing.
- Reload of the user's existing open Companion tab: computer/browser automation
  access was denied in this session. Fresh local browser verification is tracked
  separately and does not stand in for that reload.
- Final human acceptance and release approval. No merge, public publication,
  real calculator checkpoint, task reset, or automatic-dispatch resumption is
  authorized by these test results.

## Issue acceptance coverage

| Requirement | Evidence and limits |
| --- | --- |
| A: direct predecessor with scoped consent | Journey fixture checkpoints exact reviewed calculator files and dispatches the approved successor once; the both-complete case verifies both tasks through their final checkpoints. |
| B: no checkpoint consent | Real Companion commit-approval click releases the already-approved successor; held, stale-content and declined-then-refreshed paths retain its execution approval. |
| C: failure/recovery controls | Existing branch/queue controls cover no-code, failed review and correction, changed/dirty/staged/untracked work, hook refusal/modification, revocation, busy checkout and interrupted workers. New journey/finalization cases cover failed/current served proof, partial checkpoints, approved-test recheck with Pause, damaged graph and shared-board origins. This is not every combination of the matrix. |
| D: crash/restart | Existing `test_queue_handoff.Recovery` exercises request-before-record, intent-before-decision, decision-before-commit, commit-before-record and record-before-dispatch. Kickoff/queue controls exercise unclaimed dispatch and undispatched claims. New journey cases exercise persisted execution approval and commit-before-branch-record recovery. Exhaustive injection at every review/proof/write boundary remains unverified. |
| E: Companion browser journey | Desktop/narrow Chrome covers initial scoped consent and native commit approval; PR #48's Open app behavior is retained and included in completion-notification controls. Fresh port-8766 Settings checks pass. Existing-user-tab reload remains blocked. |
| F: durable Codex trust | Installed strict parser and fresh real app-server configuration reads confirm both exact tool modes across restarts/revocation. Actual model-initiated tool calls, modal counts, opt-out interaction and protected-write modal control remain unverified. |

## Final results

| Check | Result |
| --- | --- |
| Final lifecycle suite | 1,011 tests; OK, one live-only skip; 1,241.019 seconds. |
| UI/security suite | 271 tests; OK, two live-only skips; 272.801 seconds. |
| Corrected direct-fetch journeys | 17 tests; OK (14 primary, three detached-worker). Included in the lifecycle suite. |
| Focused finalization controls | Nine tests; OK. Included in the lifecycle suite. |
| Codex consent controls | Seven tests; OK, including installed strict parser and fresh effective configuration. Included in the root suite. |
| Root/export suite | 200 tests; FAILED with the same two inherited audit errors and two dependency skips; 34.552 seconds. |
| Direct-workflow suite | 375 tests; OK. |
| Live-runtime controls | Three tests; OK, against frozen runtime `4915c89b01052ced`; 32.546 seconds. |

The final lifecycle manifest is unchanged across its complete run. The passing
UI/security run used identical production and UI sources; later changes affected
only the carry-forward assertion and the two issue-specific integration fixtures.
These execution counts overlap and must not be summed as unique tests.
Table durations are reported by unittest; the JSON records wrapper elapsed time.
Local-runtime and fresh desktop/narrow verification are complete as recorded above.
The live controls separately ran the three checks skipped by the broad suites:
activated-runtime validation accounting in a synthetic project, execution-phase
badges, and read-only desktop/narrow Inspect. They use provider stand-ins and do
not establish real-provider acceptance. Root skips are missing `setuptools` and
the optional official MCP client SDK. The final export diagnostics match the
earlier accepted-base findings exactly; staging the new evidence added no new
audit finding. Final logs are `root-suite-final.log`,
`direct-workflow-suite-final.log` and `live-runtime-controls-final.log`.
