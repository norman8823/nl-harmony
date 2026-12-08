# Lessons learned

Follow the authoritative [durable-lesson contract and entry template in
AGENTS.md](../AGENTS.md#durable-lessons-at-wrap). Retrieve only applicable entries.
Existing entries below retain their original structure and provenance; add a
stable ID and the compact fields when next substantively updating a relevant
lesson, without migrating or reinterpreting the historical collection.

### LL-0001 — Resolve wrap delivery authority before partial delivery
Task/date: #185 / #186; 2026-11-15.
Layer(s): primary authorization; contributing context.
Status: confirmed (observed behavior); original user intent remained uncertain.
- What happened: An earlier task prohibited push. The later “run wrap then commit”
  was interpreted as lifting only commit permission, although default `$wrap`
  includes push and draft PR creation. Commit `b9aead3` was saved locally without
  attempting those steps. The user inspected the rule and explicitly authorized
  full delivery, overriding the earlier no-push restriction.
- Failed invariant: Resolve the current delivery scope before acting; every omitted
  wrap step must have a stated restriction or demonstrated blocker.
- Detection gap: The earlier restriction and newer skill invocation were not
  reconciled explicitly. Lack of authorization was asserted without distinguishing
  that interpretation from an actual push/PR failure.
- Prevention principle: This was a local scope-reconciliation failure. At the
  authorization layer, reconcile current user instructions, remaining task-specific
  limits and the selected wrap mode. Default wrap includes scoped commit, normal
  feature push and draft PR; extra emphasis alone does not select local-only.
  Explicit user restrictions still win; clarify a material unresolved conflict
  before delivering a partial wrap. Merge and public release stay separate.
- Correction and verification: The user explicitly resolved the conflict. This
  wrap checks the private destination and records delivery in
  `.workflow/evidence/task-186/wrap-delivery.json`; prior observed behavior is in
  `.workflow/evidence/task-185/wrap-delivery.md`.
- Limits / unresolved questions: The original ambiguous wording does not establish
  intent retrospectively. This rule does not waive content, identity or review gates.
- Related lessons / recurrence history: First recorded occurrence; no equivalent
  delivery-scope lesson was found in the existing entries.

### LL-0002 — A failed validation command must block the commit command
Task/date: #185 / #186; 2026-11-15.
Layer(s): primary orchestrator; contributing evaluation.
Status: confirmed.
- What happened: A credential scan matched redaction-pattern/private-key-header
  fixtures and raised an assertion. The shell continued to the following commit
  command, creating authorized commit `b9aead3`. Postcommit checks verified the
  intended scope, bytes and absence of recognized real credential material.
- Failed invariant: A commit command must not execute unless all required
  precommit checks have succeeded.
- Detection gap: Header-only matching produced a false positive, and command
  sequencing lacked an explicit failure dependency. The scanner's failure was
  visible but did not control the subsequent command.
- Prevention principle: This was a local command-orchestration defect. In the wrap
  runner, make validation and commit dependent checked operations; use checked
  subprocess calls or appropriate shell failure propagation. Distinguish synthetic
  fixtures from real credentials without suppressing genuine findings.
- Correction and verification: #185 postcommit proof is retained in
  `.workflow/evidence/task-185/wrap-commit-verification.json`. The current wrap
  invokes commit only after checked scope, content and whitespace validation;
  its receipt is `.workflow/evidence/task-186/wrap-delivery.json`.
- Limits / unresolved questions: No shared runner was changed. This incident does
  not prove a credential leak, and heuristic scanning is not exhaustive assurance.
- Related lessons / recurrence history: First recorded occurrence; separate from
  LL-0001 because process failure propagation differs from consent interpretation.

## Consent must reach an effective, recoverable budget transition

**Incident and cause:** EXAMPLE #134 retained an explicit five-minute extension, but the
stopped-workflow offer returned its original 20-minute terms before considering
the increment. Recording the instruction alone did not bind an effective grant.

**General rule:** When approval and activation are separate, reconcile an approved
increment by a stable decision identity through an idempotent, recoverable
transition. Preserve the original terms and accounting epoch; do not reset usage
or infer consent from an offer argument.

Runtime upgrades must retain the command contract of an existing claim or matching
pending offer. Re-deriving that operation as a new offer can falsely make unchanged
Continue or an approved supplement stale. Superseded or changed-scope offers do
not pin a future workflow to the old contract.

**Preservation:** Shared `harmony/task_budget.py` authorization/activation uses the
existing execution ledger, budget grants and worker locks. Regression coverage in
`harmony/task-board/tests/test_budget_extension.py` exercises interrupted and
concurrent requests, stale offers, Stop, original authority and accounting.
Task #166 adds old-contract Continue/extension migration regressions and matching
versus declined/changed-scope offer tests.

**Evidence and limits:** Task #165 evidence lives under
`.workflow/evidence/task-165/`; EXAMPLE #134 is the live regression case. Focused tests
use isolated ledgers and simulated providers. Live verification and independent
review results are recorded in that task’s checkpoint; this incident does not
establish that every future authorization transition is correct.

### LL-0018 — Keep live board read failures recoverable
Task/date: Harmony #164; live reload occurrences in #224 and #225, 2026-11-24.
Layer(s): primary orchestrator; contributing evaluation. Cause of slow board reads unknown.
Status: confirmed for the refresh failure and observed recovery.
- What happened: In #164, a tracked read failure stopped polling. After a
  reconnect, Inspect could also reuse an unchanged-content key while a dependency
  remained stale. In #224 and #225, an updated Companion could answer queue reads
  while its full board initially failed to load. In #225, one full board response
  took 38 seconds, beyond the browser's 30-second deadline. The view recovered
  and showed the revised queue and To Do card.
- Failed invariant: A failed read must leave later polls and manual retry able to
  update the view. The normal read deadline can still be exceeded on the live board.
- Detection gap: Existing recovery tests cover an outage and foreground refresh.
  They do not characterize the live board's response time after a restart.
- Prevention principle: Keep bounded reads recoverable and cache only complete
  Inspect results. When checking a live UI, verify the view after recovery as well
  as the canonical read, since a responsive queue endpoint alone says little about
  the full-board response.
- Correction and verification: The existing refresh loop keeps polling with
  bounded reads and one active refresh. Tests in `test_kanban_live_refresh.py`
  and `test_toolbar_refresh.py` cover recovery and retained reader state. Evidence
  in `.workflow/evidence/task-164/` records eight passing focused tests and recovery
  from an eight-second outage. `.workflow/evidence/task-225/result.md` records the
  slow reload and correct live projection. No latency correction was made in #225.
- Limits / unresolved questions: Hidden-tab suspension was not verified in #164.
  Two unrelated toolbar failures reproduced before that repair. The cause and
  frequency of the slow full-board reads remain unknown.
- Related lessons / recurrence history: LL-0008 covers the board's projection of
  queue and preparation state. This entry retains #164's original refresh lesson.

### LL-0003 — Verify native worker prerequisites before paid implementation
Task/date: #134/#150/#166; recurrence #195, 2026-11-16; recorded 2026-11-17;
calculator preparation recurrence (isolated task #1), 2026-11-20.
Layer(s): primary evaluation; contributing context and model preparation.
Status: confirmed for the retained incidents.
- What happened: Earlier workers lacked readable checkpoints, safe imports or
  disposable databases. In #195, static readiness and authentication passed for a
  non-Git arithmetic fixture; Claude fixed it and canonical tests passed, but
  Codex refused review because the directory was not a Git worktree. The same
  missing prerequisite made checkout fingerprinting unavailable. Zero retries
  correctly stopped the attempt; no trust bypass or ledger repair was used.
  The calculator setup review found that installed jsdom and successful Python
  discovery could still hide a missing or malformed JavaScript harness: discovery
  captured its probe failure without raising. A configuration created during the
  dependency install could also differ from the profile checked before it.
- Failed invariant: Before paid implementation, establish the actual native
  client's required environment and evidence identity, not just binaries/files.
- Detection gap: Existing access/import receipts did not test the reviewer's Git
  prerequisite. Synthetic fixtures also initially omitted canonical ledger and
  attempt fields; those harness errors were retained and corrected separately.
- Prevention principle: Preflight every role's documented prerequisites, working
  directory, fixture shape and fingerprint. Keep fixture/environment recovery
  separate from code correction. Disclose checks that cannot be completed without
  a model call; never substitute production or require unfinished assertions pass.
- Correction and verification: Existing `harmony/worker_readiness.py`, versioned
  offers, shared environment recovery and `test_worker_readiness.py` preserve
  access/import safeguards. #195's separately approved fresh Git fixture had a
  baseline commit, stable fingerprint and control logs outside the worktree;
  canonical five tests, actual Codex review and automatic completion passed.
  Native Git-prerequisite enforcement was not added to Harmony readiness.
  The separate calculator seed now runs its actual DOM harness's import-only probe,
  checks the final local profile before reporting setup success, and installs dev
  dependencies explicitly. Broken-harness and concurrent-profile checks refused
  without overwriting task history or the competing profile. The unimplemented
  calculator still produced four expected application failures; import readiness
  did not require them to pass. Evidence: `.workflow/evidence/task-1/calculator-setup-receipt.json`.
- Limits / unresolved questions: Dependency detection remains bounded; dynamic
  dependencies need declarations. One successful provider pair does not prove all
  CLI environments. Native permissions are broader than an exclusive filesystem
  jail; #195 disclosed this and obtained explicit acceptance before execution.
- Related lessons / recurrence history: This updates the legacy worker-access
  lesson rather than creating a second preflight rule. Earlier #166 collection
  shortcuts (side-effect-free assumptions and broad import-error waivers) were
  rejected; network-disabled/read-only import checks and actual worker receipts
  remain required. #167's earlier arithmetic acceptance remains independent
  evidence. See `.workflow/evidence/task-166/`, its `acceptance/`, and
  `.workflow/evidence/task-195/provider-smoke/REPORT.md`,
  `.workflow/evidence/task-195/smoke2-preparation/REPORT.md` and
  `.workflow/evidence/task-195/smoke2-execution/REPORT.md`.

### LL-0004 — Keep current verification, historical evidence and reported claims distinct
Task/date: #163/#166/#167/#171/#185; recurrence #195, 2026-11-16;
recorded 2026-11-17; first-run recovery recurrence, 2026-11-20;
issue #49/task #4 fixture-evidence recurrence, 2026-11-21.
Layer(s): primary evaluation; contributing orchestrator (presentation), context;
model (issue #49 fixture implementation and review assumptions).
Status: confirmed for the recorded projection failures and issue #49 fixture-protocol gap.
- What happened: Earlier reports confused completion prose, captured checks,
  referenced files and historical snapshots. #195 then lost a recorded historical
  PASS in the summary: current-scope `verification.independent_review` was null,
  so the UI overwrote the retained prior-definition review with null. The actual
  sixth live check caught this despite portable tests passing.
  The first-run recovery investigation later found that a passing readiness test
  supplied configuration in memory and patched the stage directly; it did not
  exercise the missing Settings control or the path from the visible board.
  In issue #49, fixture runtime handlers reversed URL-to-source mappings. The
  production verifier accepted runtime-reported hashes and real Chrome, while
  direct served-byte hashes were null. Reports and independent review described
  stronger exact-byte evidence than those receipts contained. A pre-PR field
  audit exposed this; adding non-null URL/hash assertions failed before repair.
- Failed invariant: Preserve historical verdicts and their scope without treating
  them, availability references or completion prose as current acceptance.
  A claimed direct-byte comparison requires a non-null fetched hash matching
  the reviewed bytes, not merely an aggregate `verified` state.
- Detection gap: Existing report tests did not compose an absent current review
  with recorded prior-definition history. Receipt parsing had previously also
  depended incorrectly on a presentation-size limit; metadata shape and owning
  project lookup were separate earlier gaps.
  Seven DOM cases were also skipped in the operator's run. Running them with
  jsdom established their own behavior, but only a composed DOM/HTTP test exposed
  the missing controls and unsolicited hidden-board previews.
  Issue #49 asserted aggregate verification and path coverage, but not the
  fetched-hash fields. Earlier historical-scope prevention did not validate this
  protocol seam; the review repeated the same assumption.
- Prevention principle: Project canonical current state separately from history;
  label evidence availability and reported checks explicitly. Include coordinator
  validation as well as provider commands. In presentation, retain the newest
  recorded prior-definition verdict with an explicit current-unreviewed qualifier;
  never infer current PASS from historical PASS or hide historical FAIL.
  At fixture protocol boundaries, assert the evidence fields needed by the
  claim and use a negative control whose runtime advertises current hashes but
  whose HTTP route serves stale bytes.
- Correction and verification: `execution_report.py` preserves current-cycle and
  runtime rules; the #195 `app.js` fallback changes presentation only. Five new
  focused methods cover PASS/FAIL/other verdicts, current precedence, empty history
  and unknown/unverified applicability. Focused 21 and public 30 tests passed;
  six exact live checks passed, including download and protected-state assertions.
  The exact previously failing live assertion was retained.
  `test_first_run_ui.py` now drives the served interface through real loopback
  HTTP to a pending offer. `test_first_run_setup.py` retains the calculator's
  browser/delivery evidence gaps after a bare command is configured.
  Issue #49 handlers now advertise URL → source path and require non-null,
  matching fetched/reviewed/runtime hashes for each changed static asset. A
  stale-HTTP control must hold checkpoint/successor work until Companion
  verification succeeds. Before/after logs and the corrected baseline replay
  are tracked in `docs/issue-49-validation.md`; old receipts are preserved and
  their stronger earlier descriptions explicitly qualified in LL-0011.
- Limits / unresolved questions: These projection/fixture corrections change no
  approval, completion or applicability semantics; issue #49's lifecycle changes
  are recorded separately in LL-0011. Existing histories were not rewritten. Reviewers cannot attest to
  automatic closure/accounting that occurs after their verdict; #195's coordinator
  separately verified final ledger settlement. These checks do not certify a
  future changed release snapshot; see LL-0005.
  The 2026-11-20 flow fixtures simulate provider prerequisites. Their success is
  neither visual-layout proof nor proof of the Mac-only calculator's execution.
- Related lessons / recurrence history: Retains the legacy reported-versus-captured
  rule. #167 coordinator tests counted without duplicate provider commands. #166's
  lost offer response required reconciliation of the same request (not assuming
  failure); catalogue scans shared one bounded snapshot without stale assignment
  caching. #171's public JavaScript/HTML mismatch and #185's metadata/reference
  fixes remain evidence, not universal attestations. Preservation includes
  `tests/test_execution_report.py`, `test_inspect_readability.py`, bounded worker
  receipt parsing and `.workflow/evidence/task-166/` and `.workflow/evidence/task-185/` plus
  `.workflow/evidence/task-195/repair/`.

### LL-0008 — Keep preparation states separate from execution
Task/date: #169; first-run recovery recurrence, 2026-11-20.
Layer(s): primary orchestrator; contributing evaluation.
Status: confirmed.
- What happened: Preparing 16 EXAMPLE cards added unreviewed definitions without
  changing their To Do stages, but the UI promoted them into Execution queue and
  requested run previews. In the first-run recurrence, a complete definition with
  missing project validation was similarly promoted, hiding its useful Inspect
  path behind a failed preview. Hidden Kanban rerenders also requested previews
  while the user was repairing setup in Inspect.
- Failed invariant: A preparation requirement must retain an actionable path to
  preparation; rendering a hidden view must not request execution previews.
- Detection gap: The earlier fix covered unreviewed definitions, not complete
  definitions with known missing configuration. Direct readiness tests bypassed
  the visible board and actual Settings writes.
- Prevention principle: Classify intake, preparation and pending execution from
  their own facts. Preserve real pending approvals, retain Inspect for unconfigured
  cards, and request previews only when the relevant view is visible.
- Correction and verification: `awaitingManagedApproval` retains its draft guard
  and now excludes known unconfigured projects without an actual pending request.
  `managedCardReview` defers hidden-view previews. `test_kanban_intake.py` retains
  its original coverage; `test_first_run_ui.py` starts at the real Blocked card,
  follows Inspect and Settings, and asserts the exact authorized HTTP writes.
- Limits / unresolved questions: Definition preparation and command selection do
  not supply browser evidence, fixtures, execution approval or implementation.
  The new DOM tests do not establish pixel layout or actual provider success.
- Related lessons / recurrence history: Assigns an ID to the prior "Definition
  drafts belong to intake, not execution" lesson. In #235 (2026-12-01),
  missing validation still sent the operator to Settings to supply a command
  and working directory. The earlier browser test explicitly expected that
  detour. When discovery is inconclusive, let the preparing agent inspect the
  repository and propose checks, then show them with the existing execution
  terms. Preparation alone must leave dispatch and approval untouched.
  The passing and failing managed journeys in `test_project_setup.py` exercise
  real native commands with simulated providers. Earlier evidence follows.
  `.workflow/evidence/task-169/` evidence (34 intake checks and 16 live cards).
  See LL-0004 for the limits of passing readiness tests.

Recurrence, Harmony #224 / EXAMPLE #204, #207, #212 and #223, 2026-11-24.
The four approval cards appeared under Execution queue, and moving them out of
To Do had removed their only Queue control. The live queue had no entries. The
rendering path must offer staged placement for a runnable approval card that
lacks queue membership. Earlier tests started with queue entries already present
and checked the approval button label alone. The staged approval description now
also explains the separate Start action. The board DOM regression tests placement
from an approval card using the whole-board response. The four live placements
and the preserved #204 approval were checked against Companion's persisted queue
and ticket records. See `.workflow/evidence/task-224/result.md` and LL-0017.

Recurrence, Harmony #225 / EXAMPLE #223, 2026-11-24. After the queue recorded
#223's removal, the board immediately showed it as an approval candidate in the
same panel and counted four members instead of three. #224 restored queue access
without checking the inverse transition. The panel now uses persisted waiting
entries and the current queued workflow. Nonmember reviews stay on the Kanban
card. The regression follows Remove through refresh and compares all four
tickets. Live Companion reproduced the original mismatch and showed the correct
projection after the update, with the three approvals and #223's deferred
decision preserved. See `.workflow/evidence/task-225/result.md`.


Recurrence, Harmony #239 / reported EXAMPLE #238, 2026-12-03.
- What happened: The reported Stop revoked #238's earlier approval while its
  queue row still said Awaiting approval. Inspection confirmed that every
  ineligible row received that label, but its decision controls required an
  existing request. The disposable HTTP/Chrome replay queues an approved task,
  pauses its repository again, then reviews and approves a fresh request in the
  same row. By live verification, #238 had already left the queue and reached a
  separate stopped validation decision; that workflow was not replayed live.
- Layer(s): primary orchestrator (queue projection/action); contributing
  authorization (Stop invalidates scoped consent as designed), evaluation.
- Failed invariant: Awaiting approval implies a currently bound pending request;
  missing or revoked authority retains an in-place request-only recovery action.
- Detection gap: Earlier placement tests began with requests already present and
  asserted inline decisions. They did not compose Stop with retained membership.
  In this repair, the API error check passed but the added Chrome blocker test
  failed: unchanged-board polling skipped rendering the new local row error.
  Explicit queue rendering after preparation now covers that boundary.
- Prevention principle: Derive pending status from current binding, execution
  settings and Stop snapshot; let the row prepare an offer through the existing
  request path without removing/readding the task or granting execution.
- Correction and verification: Review approval opens the existing dialog;
  confirmation uses the existing bound decision route. Preparation failures show
  their remedy on the row. Queue identity/order and pause survive preparation,
  cancellation and confirmation. To Do flows remain unchanged. Tests/evidence:
  `.workflow/evidence/task-239/result.md` and `test_queue_review_approval.py`.
- Limits / unresolved questions: Providers are simulated; real #238's later
  validation recovery is outside this repair. No release or acceptance granted.


## Interactive observations are not managed-worker outcomes

**Incident and cause:** A direct-Claude hook created generic session-named cards.
Their observational usage records omitted managed model/CLI outcomes, leaving card
cancellation pending forever under managed-run settlement rules.

**General rule:** Intake identifies a problem, not a session. Cancelling passive
tracking detaches observation of an independent CLI; it must not invent its exit,
kill it, or weaken the evidence required for a managed worker.

**Preservation:** The hook refuses unlinked fallback creation and ignores cancelled
cards. Cancellation explicitly records interactive detachment, while managed attempt
IDs and worker locks retain their proof barriers. Focused tests cover later hooks,
historical records, managed exclusion and explicit task selection.

**Evidence and limits:** `.workflow/evidence/task-171/` records 11 focused passes and
actual cancellation/archive of 130/170 with identical telemetry hashes. Eighteen
broader cancellation error subcases reproduce on the prior runtime; this is not a
clean whole-suite claim or an assertion that either Claude process exited.

### LL-0005 — Verify the exact public projection and every test process's origin
Task/date: #188/#189/#195, 2026-11-16; recorded 2026-11-17.
Recurrence: calculator development #4 / issue #49, 2026-11-20–21.
Layer(s): primary evaluation; contributing context.
Status: confirmed.
- What happened: The cutter substituted `release/README.public.md`; that template
  omitted established intake instructions even though the private README contract
  passed. A complete cutter stopped in CLI tests. Public-only documentation fixed
  the gap. An extra provenance harness then failed two subprocess tests because
  its in-process import path was not inherited as PYTHONPATH by child processes.
- Local delivery recurrence (#233/#212, 2026-11-26): The original checkout had pre-existing edits, the completed ledger dropped its recovered base, and Vite returned HTML at the runtime-report URL. A base alone could not identify reviewed bytes. The first successful probe missed the history transition. Bound the corroborated reflog/recorder base to the reviewed fingerprint, preserved it through completion, and rechecked the built assets and both Chrome widths through installed Companion. The report belongs to the reviewed preview launcher. A plain dev-server restart requires fresh verification. Evidence: `.workflow/executions/212/212-w1.served.json`.
- Publication recurrence (#242, 2026-12-04): rc3 passed all artifact
  and runtime gates, but the cutter's Git tree omitted the Pages landing
  page, prior installation guides, and the new guide referenced by README.
  Primary evaluation, contributing orchestrator (public projection).
  The runtime gates did not check Pages source against the prior public tree
  or resolve release-facing install links. Public publication should keep
  supported install paths working and retain prior guides. Inspect the candidate
  diff against the deployed Pages branch before advancing it, and verify links
  from the public release and public README. The approved commit and wheel were
  published as a prerelease via their exact tag. Anonymous downloads, hashes,
  fresh install, and in-place upgrade passed using release-body instructions.
  Public main continued to serve the existing site until the follow-up was
  approved. The Pages-only follow-up at `cb1d521` restored the prior site and
  guides and published the rc3 guide. Anonymous requests confirmed the new
  links and byte-identical older guides and release assets.
  Evidence: `.workflow/evidence/task-242/public-candidate/publication.md`.
  Prevention implemented in #243: the cutter retains public Pages files and
  every version guide. Post-publication tooling validates the explicit tag
  and public wheel against the approved checksum before advancing the
  permanent guide and homepage version. The closeout checks the served guide,
  README and copyable prompt. The first #243 deployment broke the primary
  install journey by navigating straight to raw Markdown. The copy handler
  passed when tested in isolation, but the browser never reached the prompt
  from the main action. The corrected homepage and closeout verify the user
  path from the primary button to the visible prompt. An early anchor check
  also passed by URL while the prompt was below the viewport. The lazy
  screenshot lacked reserved dimensions; adding them allowed the final
  read-first layout to retain the prompt after the walkthrough and pass the
  live viewport and copy checks. Manual setup is a text link at the prompt;
  the hero's GitHub link points to the repository homepage. See
  `.workflow/evidence/task-243/result.md`.
- Failed invariant: Release claims must bind to exported bytes and actual import
  origins for every process, including commands launched from unrelated directories.
- Detection gap: Private-source success did not cover template substitution;
  Python import setup in one process was incorrectly assumed to cover its children.
- Prevention principle: Test the actual projection, record cwd/interpreter/module
  origins, and propagate required environment to subprocesses. Keep mandatory
  portable passes separate from declared live checks; retain failed attempts.
- Correction and verification: The public template now documents stated criteria,
  proposals and preparation versus execution authority. The unchanged exact public
  test, 90 related intake cases and explicit-origin rerun passed. Final cutter
  passed 2,563 portable checks with six declared live skips; those six separately
  passed on identical public source. Source manifests, wheel bytes and installed
  identity were checked; privacy/history rules were not weakened.
- Limits / unresolved questions: This proves the captured working-tree candidate,
  not a later main commit or publication. A normal committed-main cut is still a
  separate required procedure after integration. Documentation changes require a
  new source manifest even when runtime code is unchanged.
  In #49, root-suite subprocess imports again required an absolute PYTHONPATH.
  In #235 (2026-12-01), the bridge and MCP suites again lost the checkout
  when their subprocesses changed directory. The earlier guidance was absent
  from the local test invocation. Supplying the absolute checkout on PYTHONPATH
  made all 38 cases pass. This confirms source-tree behavior only. See
  `.workflow/evidence/task-235/`.
  Recurrence, #246, 2026-12-05. The unrelated-directory MCP test imported the
  older package installed in its interpreter. Its discovery got HTTP 401,
  while the current adapter passed in-process. Primary context, contributing
  evaluation. The subprocess must use the same candidate as its parent.
  An explicit source PYTHONPATH restored the source-tree regression, and
  exact-wheel checks independently proved installed identity. The initial
  synthetic replacement also changed the provider-time decision text consumed
  by recovery. Preserving the supported generic decision string and running the
  original browser regression caught the difference that the release digest
  check alone cannot catch. See `.workflow/evidence/task-246/`.
  After integration with PR #48, two public-export audits failed on its completion
  notification fixture. Untouched accepted main first failed earlier on an
  existing fixture syntax error; correcting only that error in a disposable
  archive reproduced the same audit failures. These remain unresolved upstream
  failures, not a passed public cut or permission to weaken its audit. Evidence:
  `.workflow/evidence/issue-49/implementation/upstream-public-audit*.log` and
  `root-suite-delivery.log`. Compare like source projections and retain any
  normalization needed to expose a later failure; a baseline failure alone
  does not establish that two runs failed for the same reason.
  #200 launcher recurrence, 2026-11-24: after feature commit `d4584bc`, the
  shared checkout was observed on `main` at `6d5d341`; its Evidence constructor
  lacked `board_root`. The task200 launcher imported that mutable checkout and
  raised TypeError after the hidden key prompt. Who changed the branch and when
  is unknown. Earlier verification covered feature code but not the prepared
  launcher after a branch switch. The invariant is that a launcher must load
  its reviewed runtime independently of the board directory's active branch.
  Local prevention implemented: task200 launcher loads a hash-verified snapshot
  of committed `d4584bc` from ignored evidence storage, verifies constructor and
  import origin before prompting for credentials, and keeps board scope separate.
  Its `--check-runtime` and real local HTTP startup passed while checkout stayed
  on main; 202 task/queue/project files retained hashes and mtimes. Tunnel/key
  were mocked, so this is not live tunnel or ChatGPT-refresh acceptance. Evidence:
  `.workflow/evidence/task-200/runtime-source-check.json` and
  `launcher-source-verification.json`. This recurrence extends the same import
  provenance principle; prior guidance did not pin the launcher source lifetime.
  #221 cutover recurrence, 2026-11-24: the restart helper rejected the previous
  Companion because its working directory contained `harmony`, even though the
  directory was the same frozen runtime as its first `PYTHONPATH` entry. The
  guard confused an identical import origin with a different checkout shadowing
  it. A local evidence wrapper accepted only the identical resolved directory
  and retained the process, runtime-hash, served-file and idle checks. The new
  process used `-P` and the unmodified helper verified and replaced it on the
  next cutover. The repository helper still rejects that legacy launch shape.
  Evidence: `.workflow/evidence/task-221/restart.py`, `restart.log` and
  `restart-final.log`. A fixture for an identical prior cwd is a possible follow-up.
- Related lessons / recurrence history: Extends #171's exported HTML/JavaScript
  mismatch noted in LL-0004. Evidence: `.workflow/evidence/task-189/readme-parity/`
  and `.workflow/evidence/task-195/repair/REPORT.md` plus
  `.workflow/evidence/task-195/smoke2-execution/REPORT.md`.

- Recurrence, #244, 2026-12-05: the frozen-runtime activation helper refused the
  live direct-checkout launch before signalling it. The old launch-shape guidance
  did not cover this runtime. A task-local cutover verified PID/argv/cwd, API
  identity, served bytes, idle workers and paused dispatch, then reused guarded
  stop/start into the frozen updated package. No product guard was weakened.
  Evidence: `.workflow/evidence/task-244/restart-checkout.log`; pause and served
  identity verified in `after-restart.json` there.

- Release verification recurrence (#244, 2026-12-05): the live installation page
  reported Copied, while the in-app browser clipboard reader returned empty.
  Primary evaluation; contributing authorization/tool boundary. An attempted
  clipboard-permission grant was rejected by automatic approval review and did
  not run. Visible prompt text and Copy confirmation were verified without a
  grant; direct clipboard contents remain unverified. Keep UI success and actual
  data readback distinct in evidence; never broaden permissions merely to turn
  an unavailable observation into a pass. The prior provenance guidance did not
  explicitly distinguish these browser observations. Evidence and limits:
  `.workflow/evidence/task-244/rc4/result.md` and `public-browser.json`.

### LL-0006 — Preparing a pending choice must not mutate competing approval authority
Task/date: #189, 2026-11-16; recorded 2026-11-17; first-run setup recurrence, 2026-11-20.
Layer(s): primary authorization; contributing persistence.
Status: confirmed.
- What happened: Preparing return-for-corrections saved proposed continuation terms
  onto the canonical ticket. The substantive ticket hash changed and prematurely
  invalidated the competing pending final-acceptance choice. Safety review also
  found an initial missing-hash downgrade that could fall back to legacy checks.
  Later, choosing validation in a paused project incremented its stop generation,
  while saving an unpaused project's setup called queue advancement. An initial
  recovery form could also combine its answer with changed pause controls.
- Failed invariant: Both pending alternatives remain valid until selection or a
  genuine underlying state change; selection invalidates the competing choice.
  Setup-only writes must preserve pause/stop authority and must not wake dispatch.
- Detection gap: Preparation and approval bindings were not tested as a composition
  of simultaneous alternatives; malformed supplemental authority needed negatives.
- Prevention principle: Keep proposed terms separate from authoritative state until
  selection. Bind all applicable offered terms, fail closed on missing integrity
  data, and preserve stale-decision rejection and identical-decision idempotency.
- Correction and verification: Shared continuation/store/request code retains
  canonical terms and binds the full pending offer with a supplemental digest.
  `AlternativeBindings` in `test_return_for_corrections.py` covers both orders,
  repeats, stale/replayed choices and malformed bindings. Independent safety review
  reproduced and rechecked the corrected downgrade. Global removal of continuation
  terms from bindings was rejected.
  First-run recovery now uses an explicit `setup_retry` guard for both opening
  setup and saving its answer. Registry checks enforce unchanged Managed controls;
  actual enable/resume alone wakes dispatch, and a deliberate repeat Pause still
  revokes old task-only offers. `test_first_run_setup.py`, `test_first_run_ui.py`
  and the existing fresh-admission pause regression verify these distinctions.
- Limits / unresolved questions: Existing historical pending records were not
  migrated. Focused repair checks did not by themselves resolve unrelated baseline
  failures; those were reconciled later. No universal authorization-safety claim.
- Related lessons / recurrence history: Distinct from the older budget-consent
  activation lesson: this concerns pending alternatives, not activating an increment.
  Evidence: `.workflow/evidence/task-189/binding-repair/REPORT.md` and its review.

### LL-0007 — Classify private helper failures separately from public runtime acceptance
Task/date: #195/#196, 2026-11-16; recorded 2026-11-17.
Layer(s): primary orchestrator; contributing context (stale prerequisite).
Status: confirmed refusal; remediation remains deferred.
- What happened: The private runtime builder rejected its required symbol
  `task_continuation.py: def _admission_problem`, absent from accepted source.
  Operator UI refresh was not forced. The exported public runtime independently
  passed all six live checks; the user classified the private issue as nonblocking.
- Failed invariant: A private tool's prerequisites must reflect accepted interfaces;
  a private helper rejection must not be mislabeled a public runtime failure.
- Detection gap: The public projection intentionally excludes private helpers, so
  its checks do not establish private builder compatibility. The native build
  attempt exposed this separate prerequisite mismatch.
- Prevention principle: Attribute a failure to the layer actually tested. Preserve
  safety checks and record a bounded tooling follow-up instead of weakening a gate
  or expanding release stabilization automatically.
- Correction and verification: Task #196 records motivation, scope, criteria,
  dependencies and the exact refusal as POST-RELEASE / NOT BLOCKING v0.1.
  No builder fix or forced activation was implemented.
- Limits / unresolved questions: The operator Companion was not refreshed by this
  attempt. Removal history and the smallest safe prerequisite replacement still
  need investigation; public success does not establish private tooling health.
- Related lessons / recurrence history: Evidence:
  `.workflow/evidence/task-195/repair/local-ui-build.log` and Task #196 checkpoint.

### LL-0009 — Recheck recovery eligibility at the state change
Task/date: First-run recovery for calculator #2; isolated development card #1, 2026-11-20.
Layer(s): primary orchestrator; contributing persistence and evaluation.
Status: confirmed.
- What happened: The first recovery control inferred "unstarted" from a Blocked
  stage before examining execution ownership, selected an action by matching
  diagnostic prose, and sent a generic stage patch. Review also found a case with
  retained queue dispatch history but no surviving ledger or ticket kickoff.
- Failed invariant: A pre-run recovery action may move only a task with no managed
  claim or live/uncertain work, checked again against canonical state at mutation.
- Detection gap: The original test checked the happy-path action identifier and
  manually patched a fixture. It did not exercise stale controls, ownership races,
  retained dispatch history or the route's protected-field boundary.
- Prevention principle: Share structured eligibility between presentation and a
  narrowly scoped server mutation. Recheck revision and canonical ownership under
  the existing queue, board, ledger and graph lock order; refuse uncertain state.
  Harmless failed-preflight or request-only approval metadata must remain usable.
- Correction and verification: `task_readiness.reopen_pre_run` changes only the
  stage and its audit record after the shared guard. `test_first_run_recovery.py`
  covers claimed/prior/live/queued/worker/graph records and inert metadata;
  `test_first_run_http.py` covers stale/repeated requests, protected fields and
  definition/authority preservation. `test_first_run_ui.py` verifies explicit
  recovery after a stale click, with no automatic retry or provider invocation.
- Limits / unresolved questions: This is the pre-run lane repair, not recovery
  of a started workflow or reconstruction of missing execution evidence.
- Related lessons / recurrence history: Separate from LL-0008's presentation
  classification and LL-0006's setup/approval authority preservation.

### LL-0010 — Preserve explicit proof independently of inferred requirement wording
Task/date: Calculator first-run continuation, isolated task #1, 2026-11-20.
Layer(s): primary evaluation; contributing persistence and orchestrator.
Status: confirmed.
- What happened: The calculator's four accepted criteria were classified as
  ordinary text. Their explicit `proves` mappings to existing tests were discarded
  unless the tests were also declared as future `creates`. A suite could therefore
  pass without the exact promised tests. Initial migration review also caught
  unaffected held v2 plans becoming stale, valid live/async checks being rejected,
  and stopped-environment recovery reusing a cached plan with omitted bindings.
- Failed invariant: Every explicit approved test binding remains an obligation;
  unrelated passing output cannot satisfy it. Upgrades preserve already complete
  approved proof without silently accepting incomplete evidence or granting work.
- Detection gap: Binding tests concentrated on browser keywords and future tests.
  They did not compose ordinary wording, existing methods, held prior-version
  workflows and cached environment recovery. A replay fixture also attached an
  AC7 mapping globally to tasks that did not own that criterion.
- Prevention principle: Use inference to discover additional evidence needs, never
  to discard an explicit contract. Compare old plan coverage with immutable
  approved settings and keep check-result identity separate from plan completeness.
- Correction and verification: `task_evidence.derive` retains ordinary source and
  applicable live bindings and identifies async test methods. Version-3 plans keep
  existing per-check hashes; v2 plans remain valid when all approved mappings are
  present. Recovery re-derives missing coverage before reusing results. Focused
  regressions cover every calculator binding, missing/renamed/skipped methods,
  live and async checks, unaffected held closure, and stale recovery cache. The
  request-only calculator integration preserved pause and launched no provider.
  Evidence: `.workflow/evidence/task-1/calculator-seed-receipt.json` and the
  ordinary-binding regression logs saved with this task.
- Limits / unresolved questions: Source inspection remains static. A held passing
  workflow whose old plan omitted required proof uses the existing Return for
  corrections request; this repair does not invent authority to run new work.
  The calculator itself is still unimplemented and no rendered result is claimed.
- Related lessons / recurrence history: LL-0003 covers real harness prerequisites;
  LL-0004 separates readiness, collected proof and completion claims.

### LL-0011 — Compose direct completion with the next queued task
Task/date: Calculator development task #4, issue #49, 2026-11-20–21; reported calculator #2 → #3.
Layer(s): primary orchestrator; contributing evaluation; model (implementation omissions found in independent review).
Status: confirmed for the reproduced missing commit-decision and later ledger-settlement paths.
- What happened: A directly started #2 received one execution approval, wrote
  three UI files, passed real canonical validation and independent simulated
  review, and passed exact served-file checks in desktop/narrow Chrome. It
  closed DONE without a checkpoint or pending commit decision. Queued #3's
  approval remained valid, but the branch guard held it on #2's uncommitted
  files and directed the user to CLI checkpoint/Run next. A separate case with
  an explicit task-scoped checkpoint grant committed exactly those files and
  launched #3 once with the files inherited.
- Failed invariant: A verified result must expose its unresolved local commit
  decision before a successor discovers it; execution approval never grants
  Git authority, and an unresolved checkpoint must keep the successor held.
  A successor must also inherit every eligible predecessor checkpoint only
  after its completion ledger is durable, without needing an intervening GET.
- Detection gap: Existing queue handoff coverage starts its predecessor inside
  the queue. Its success does not establish the direct-start/no-commit-grant
  completion path. Fixture setup failures (missing browser profile, automatic
  validation disabled, unsupported browser navigation) were corrected before
  counting the contract assertion as reproduction evidence. The first journey
  fixture called a reconciling GET before queue dispatch; detached-worker
  coverage was needed to expose the later settlement race.
- Prevention principle: Compose direct start, verified completion, explicit Git
  consent and successor approval in one integration. Proposed production
  prevention belongs in durable completion finalization outside GET/poll and
  Git-sensitive locks, reusing canonical checkpoint authority and safety guards.
  Settle completion before deriving successor carry; keep inconsistent records
  held in pure readers, with explicit Companion recovery through the canonical
  operation.
- Correction and verification: Added
  `harmony/task-board/tests/test_issue49_handoff_integration.py`; before-fix
  run has one intentional contract failure and one passing grant control.
  Logs, persisted records, screenshots and preservation hashes:
  `.workflow/evidence/issue-49/reproduction/`. No production correction yet.
  Evidence qualification on 2026-11-21: the original phrase "exact served-file
  checks" above describes acceptance by the runtime-hash verifier plus Chrome;
  that original receipt has matching runtime/review hashes but null direct
  served-byte hashes. It alone does not establish direct HTTP-byte comparison.
  Earlier implementation receipts also had that limit. Only corrected fixture
  runs with asserted non-null fetched hashes add direct comparison; original
  and earlier implementation receipts remain preserved. See recurrence LL-0004.
  Implementation continuation on 2026-11-20 supersedes that last current-state
  note while preserving the before-fix evidence: canonical finalization now
  prepares/executes scoped checkpoints, and Companion approval resumes the
  already-approved successor. Independent review found the first implementation
  still bypassed finalization in the real no-queue runner and bypassed proof
  checks for approved intents; it also found partial-ready, replay, continuation
  hashing, Stop-during-recheck and damaged-graph edges. Guards now cover the
  actual runner and commit execution boundaries, with explicit Companion proof
  recovery. A further review found board-root-only finalization missed Managed
  foreign projects when Companion's data project was Off. Finalization now
  resolves each assigned repository and its own mode/configuration; a regression
  covers commit approval and successor launch without touching the data checkout.
  A 2026-11-21 detached-worker recurrence exposed a second boundary: #2's
  checkpoint and DONE ticket existed, but its ledger remained `awaiting_gate`.
  Recursive queue advancement had no exited-task identity; #3 started from the
  old base without carrying #2. Earlier fixture GETs had reconciled that ledger,
  hiding the defect. Finalization now invokes canonical reconciliation after
  worker exit and before checkout locking. DONE-but-unsettled work is held by
  accepted-work and clean-checkout guards; Companion can finish metadata-only
  finalization without requesting an impossible no-code commit. Three actual
  detached-worker journeys passed with predecessor settlement before successor
  claim, exact successor base/carry assertions and four scripted provider phases.
  Nine focused finalization controls passed; broader results and retained failed
  attempts are in `docs/issue-49-validation.md`.
- Limits / unresolved questions: The original journey simulates readiness and
  dispatch. The added process fixture uses real workers and readiness receipts,
  with scripted provider CLIs, authentication and sandbox interfaces. Neither is
  real-provider acceptance or actual MCP permission-modal verification. The
  original reproduction did not prove Companion repair or crash recovery;
  subsequent journey tests now prove important repair/interruption paths, not
  exhaustive crash coverage. Calculator #2/#3 records remain unchanged. A queue
  hash differs from the original baseline; its provenance is unresolved and
  documented in `preservation-after.json`, rather than silently rolled back.
  Read-only inspection finds original #3's approval retained without a ledger or
  queue entry, and its old offer records a missing mobile-validation suite.
  Recovery of that legacy state remains unverified; new queued-task tests do
  not authorize synthesizing queue membership or widening the old offer.
- Related lessons / recurrence history: LL-0004 separates test proof from live
  acceptance. LL-0009 covers a different, pre-run recovery invariant. This entry
  establishes neither a missing task-scoped-grant implementation nor permission
  to commit the real calculator's files.

### LL-0012 — Verify tool trust separately from execution approval
Task/date: Calculator development task #4, issue #49, 2026-11-20.
Layer(s): primary authorization; persistence attribution for the original repeated prompts is uncertain.
Status: hypothesis for the original prompt recurrence; scoped configuration behavior confirmed.
- What happened: The user reported repeated Codex prompts for both `start_task`
  and `update_task_checkpoint`. Actual user configuration had neither per-tool
  override. The installed Codex 0.171.0 strict parser accepted the documented
  keys; fresh real clients loaded/revoked them. After explicit user opt-in, only
  those two modes were changed, backed up and verified in two fresh clients.
  Review caught that the first consent editor also required a healthy adapter
  to revoke; revocation was corrected and tested under adapter/client failure.
- Failed invariant: Durable tool trust must remain distinct from task execution
  and Git consent; a user must be able to revoke it after adapter/client failure.
- Detection gap: Configuration strings and MCP annotation tests cannot establish
  actual permission-modal behavior. The original prior-consent mechanism and
  whether the client forgot it were not observed; no causal claim is made.
- Prevention principle: Keep writes truthfully annotated, use supported per-tool
  client consent with verified adapter identity, preserve unrelated policies, and
  permit narrowing consent without a healthy integration. Validate loaded state
  separately from actual tool-call/modal acceptance across reopened sessions.
- Correction and verification: Companion Settings provides scoped opt-in and
  revocation. Seven consent tests passed, including actual client loading and
  unavailable-client revocation. Actual user configuration preservation and
  two fresh-client reads are retained in
  `.workflow/evidence/issue-49/implementation/consent-preservation.json` and
  `actual-loaded-consent.json`. Both tools retain `readOnlyHint: false`.
- Limits / unresolved questions: Actual repeated permission-modal acceptance is
  still unverified and remains a release gate; no model invocation was used to
  pretend otherwise. Existing sessions must reopen to load the preferences.
- Related lessons / recurrence history: LL-0006 separates preparation from
  competing authority; LL-0004 separates recorded configuration from live proof.
  Recurrence, #246, 2026-12-05. The first authenticated browser wrapper also
  refused a public Tour asset, and live jsdom fixtures initially lacked the
  proper browser and adapter credentials. Primary evaluation, contributing
  context and authorization. A local credential check must preserve public
  assets, authenticate each legitimate caller and keep fresh consent operator-only.
  Isolated authentication checks did not cover all normal callers. Allowing
  same-origin static reads without sending the token and teaching the existing
  fixture harnesses to use explicit principals restored those journeys.
  An already-running pre-upgrade adapter could no longer discover the updated
  listener. The new adapter connected through the same owner-only registry.
  Reconnect after upgrading the adapter's installed code. The initial
  activation helper also performed discovery for legacy listeners, and its
  liveness probes touched unrelated registrations. Keep legacy identity
  checks direct and discover the protected listener only after an HTTP 401.
  Activation regressions cover identity and signal scope. See
  `.workflow/evidence/task-246/first-run-final.log` and
  `.workflow/evidence/task-246/package-smoke.json`.

### LL-0013 — Wait for the owned browser before deleting its profile
Task/date: Calculator development task #4, issue #49, 2026-11-21.
Layer(s): primary orchestrator; contributing evaluation.
Status: confirmed for the cleanup-ordering defect.
- What happened: A 270-case UI run failed with `ENOTEMPTY` while removing a
  Chrome cache directory. The harness signalled Chrome, waited a fixed 100 ms,
  and deleted its profile despite not observing process/stream closure. Existing
  filesystem retries did not prevent that failure. A delayed-close regression
  then failed at premature profile removal before the implementation changed.
  The original page outcome and exact cache writer were not captured separately.
- Failed invariant: Remove a generated browser profile only after the owned
  browser and its streams close; a termination request is not that evidence.
- Detection gap: The startup-abort control covered retry/unavailability, but
  never delayed the successful browser's close notification. Cleanup could also
  mask an earlier page failure, so the original page cannot be called a pass.
- Prevention principle: At the browser lifecycle boundary, observe the owned
  child's close event with bounded waits and escalation. Retain the profile and
  report an error if closure remains uncertain; preserve page assertions.
- Correction and verification: The harness now waits for close after SIGTERM,
  escalates only that child to SIGKILL after five seconds, and retains the profile
  if another bounded wait fails. The negative control and both passing cleanup/
  startup controls are in `.workflow/evidence/issue-49/implementation/browser-cleanup-*.log`.
  Independent review found no ownership/security blocker. Full runs and refreshed
  packaged-runtime proof are tracked in `docs/issue-49-validation.md`.
- Limits / unresolved questions: The delayed-close injection confirms ordering;
  it does not establish the original cache writer's identity. Separate full-run
  HTTP/browser timeouts passed focused unchanged assertions; host contention is
  a hypothesis, not a verified cause or a claim that this correction fixes them.
- Related lessons / recurrence history: LL-0004 distinguishes current verified
  evidence from reported or historical outcomes. No universal browser rule is
  inferred beyond this owned-process/profile lifecycle.
- Recurrence, #244, 2026-12-05: the first correction UI driver again waited for
  final Approve without preparing the fresh request; teardown surfaced only the
  owned-Chrome close error. The existing #242 note was not consulted before that
  driver was built. Explicit Offer final review, a reloaded decision panel and a
  desktop viewport completed the journey. Earlier click attempts reported missing
  or off-viewport controls; exact rendering-race attribution remains uncertain.
  Evidence: `.workflow/evidence/task-244/updated-journey.log`,
  `updated-journey-final.log` and passing `updated-journey-desktop.log`.
  Preserve the first page error separately from teardown remains proposed.

### LL-0014 — Recognize stock wrapper upgrades in readiness
Task/date: Harmony #221, observed on EXAMPLE #204, 2026-11-24.
Layer(s): primary orchestrator; contributing evaluation.
Status: confirmed.
- What happened: Companion rejected five configured EXAMPLE wrappers as changed.
  All five byte-matched its older append-focus template. Setup could already
  upgrade that version, while readiness knew only the current output and directed
  the operator to edit the validation profile.
- Failed invariant: A reproducible stock wrapper has a setup upgrade path, and
  wrapper-only migration preserves the exact validation policy and refuses edits.
- Detection gap: Existing readiness tests covered missing and edited wrappers.
  They did not check that readiness and retry classified the same older bytes.
- Prevention principle: Share exact stock recognition across diagnosis and
  mutation. Verify each wrapper against its configured command and check that the
  supported retry preserves the config bytes and pause state.
- Correction and verification: Readiness offers Update project checks and retry
  migrates exact stock files. Tests cover both recognized versions, freshness
  declarations and edited-wrapper protection. Live migration upgraded five files
  and all five suite readiness checks passed. Evidence under
  `.workflow/evidence/task-221/` includes `before.json`, `migration-ready.json`
  and `after.json`.
- Limits / unresolved questions: Arbitrary edits and unrecognized templates still
  require explicit operator action. Static readiness does not run native suites.
- Related lessons / recurrence history: LL-0008 covers usable preparation paths.
  #172 repaired the shared profile and validated the then-current wrappers.

### LL-0015 — Require frontend context before inferring served UI evidence
Task/date: Harmony #221, observed on EXAMPLE #204, 2026-11-24.
Layer(s): primary evaluation; contributing orchestrator.
Status: confirmed.
- What happened: The criterion `source/servicer/year/layout` described how to
  stratify source filings. The global UI expression matched `layout` and inferred
  browser, jsdom and loopback delivery requirements for the data task.
- Failed invariant: Inferred served UI proof requires frontend context. A data
  task keeps its full configured suite coverage, and explicit proof remains bound.
- Detection gap: Genuine viewport and UI fixtures exercised positive cases.
  The classifier lacked data criteria reusing ordinary presentation vocabulary.
- Prevention principle: Share the frontend-context decision between evidence
  planning and suite selection. Regress ambiguous terms alongside UI surfaces and
  viewport language without weakening explicitly named evidence.
- Correction and verification: Regressions cover source stratification, fixed-width
  data and fixture layout, plus genuine UI tasks that still need browser and delivery
  evidence. The live #204 preview listed all five checks with no infrastructure
  gaps or browser widths and granted no execution. See
  `.workflow/evidence/task-221/preview.json` and `scoped-final.log`.
- Limits / unresolved questions: Wording inference is heuristic. Existing explicit
  proof and reviewed served-file checks remain part of the validation contract.
- Related lessons / recurrence history: LL-0010 preserves explicit test bindings
  independently of wording inference.

### LL-0016 — Apply checkout admission to combined approval and Start
Task/date: Harmony #222, 2026-11-24.
Layer(s): primary orchestrator. Interface placement contributed to the report.
Status: confirmed.
- What happened: Companion rendered the combined review in the Execution queue
  panel. Its direct Start path admitted a second workflow on an unpaused checkout
  with task branches disabled, while the registered queue correctly held the
  successor. An isolated HTTP replay captured both worker locks held.
- Failed invariant: Approval entry points must honor a busy checkout and existing
  queue placement before they make a new claim.
- Detection gap: Prior combined-button tests used an idle checkout. Serial queue
  tests entered through a different endpoint and could not detect the overlap.
- Prevention principle: Reuse the checkout admission decision under the kickoff
  lock for combined approval, and retain the exact approval in the queue when held.
- Correction and verification: The busy combined approval now records the approval
  and waits in the queue; its regression runs the original route, observes the
  incumbent lock, and verifies one successor after exit. Evidence is in
  `.workflow/evidence/task-222/focused-final.log`.
- Limits / unresolved questions: The known overlap was reproduced with simulated
  workers. Other standalone Start surfaces retain their separate behavior.
- Related lessons / recurrence history: LL-0008 distinguishes preparation and
  execution; LL-0011 covers proof and completion before a successor handoff.

### LL-0017 — Persist queue start and distinguish a successful task from a hold
Task/date: Harmony #222, 2026-11-24.
Layer(s): primary orchestrator; contributing evaluation.
Status: confirmed.
- What happened: Existing queue adds and approvals attempted advancement
  immediately. Its legacy handoff treated review awaiting a gate as a successful
  queue outcome and could advance independent work after a settled failure. That
  policy did not support the requested upfront approval and stop-on-failure run.
- Failed invariant: A prepared serial queue dispatches only after explicit start,
  advances in order after verified completion, and stops before an approved
  successor on a terminal validation failure or unresolved completion decision.
- Detection gap: Existing tests covered eager queue behavior, passing review, and
  failure parking separately. They omitted three upfront approvals with one start.
- Prevention principle: Persist preparation and start in the canonical queue, reuse
  the worker-exit callback, and keep completion and failure on existing board and
  queue authority. Cover approvals, real validation and handoffs in one fixture.
- Admission recurrence (#248, 2026-12-05): Independent review found that a
  standalone recovery could re-read placement after a serial head was staged.
  Explicit Continue could then attach that head. The automatic path now retains
  standalone placement through the checks and rechecks placement under the
  dispatch lock. A regression stages a serial head after the checks and confirms
  the queue stays staged.
- Correction and verification: The three-task Companion fixture reaches Done on
  each task after one start. Separate fixtures verify a failed required check holds
  the next task and explicit final acceptance releases it. The DOM fixture verifies
  the staged approval and Start labels. See `.workflow/evidence/task-222/result.md`.
- Limits / unresolved questions: Legacy non-staged callers still use their original
  advancement policy. Fixture providers are simulated. Broader pre-existing
  errors reproduced from the pre-change source in `baseline-comparison.log`.
- Related lessons / recurrence history: LL-0008 covers preparation authority;
  LL-0011 covers reviewed completion, checkpoint provenance and successor safety.

Recurrence, Harmony #224, 2026-11-24. The original fixture assumed registered
tasks and an unpaused repository. In EXAMPLE, staging had to preserve a current
decision-bound continuation offer, and explicit Start had to work with separate
task-only approvals while general dispatch stayed paused. Admission now checks
each exact, current task scope. Staging preserves an existing matching offer
and performs no advancement. The paused-repository three-task regression covers
staging, approvals without launch, serial handoff and later invalidation by a
fresh Pause or Stop. The live verification stopped at staging. See
`.workflow/evidence/task-224/result.md`.

### LL-0019 — Amend validation without discarding a stopped workflow
Task/date: Harmony #226 / EXAMPLE #204, 2026-11-25.
Layer(s): primary authorization; contributing orchestrator and evaluation.
Status: confirmed for the stopped admission path and the baseline findings.
- What happened: Three managed checks stopped #204 before its next independent
  review. The same 40 pytest outcomes and diagnostics reproduced on unchanged
  EXAMPLE commit `f934cbbd02af`. Companion offered unchanged recovery or a bounded
  continuation only after settlement, so neither could present the task-only
  exceptions while the stopped claim and graph still existed.
- Recovery through recorder stdin (2026-11-26, #233/#212): The card showed an approved 90-minute cap while a worker cited the earlier 35-minute limit. Checking the approval or dispatch alone missed the usable prompt. The disposable Chrome regression now follows the real card into correction recorder stdin, checks the cap and remaining allowance against retained usage, and replays the click while ownership is held. Substituting 35 at prompt construction failed the test. Prior edits and approval survived. Providers were simulated. See `test_kanban_provider_time.py` and `.workflow/evidence/task-233/kanban-90-final.log`.
- Review handoff recurrence (#233/#212, 2026-11-25, orchestrator and evaluation):
  Approval and six checks succeeded, then the review prompt treated the combined
  amendment as a validation exclusion and indexed its absent baseline. Browser
  dispatch verification ended before prompt construction. Each supported offer
  kind must reach the worker with its own meaning. The prompt now handles
  combined terms explicitly. The combined-decision regression constructs the
  review prompt from the persisted approved request. See
  `.workflow/evidence/task-233/review-handoff-tests.log`.
- Browser verification recurrence (#233/#212, 2026-11-25, evaluation): The
  server saved the offer, but older loaded JavaScript assumed the new combined
  amendment contained an exclusion map. Fresh disposable Chrome had matching
  client/server versions and missed the exception. The pending decision must
  remain readable across an upgrade. The installed server now distinguishes
  capable browsers, and the current renderer validates required terms by kind.
  Replayed the older bundle against the live response and opened the real card
  with the current bundle. The original tab's exact build is unknown. See
  `.workflow/evidence/task-233/{mixed-runtime-trace,live-open-panel}.log`.
- Recurrence (#233 for EXAMPLE #207/#212, 2026-11-25): Continue returned HTTP 409
  when a scope-only proposal repeated all six saved criteria. The prior fixture
  omitted criteria and resumed at review. Compare ordered criteria with the
  audited definition, verify the saved proposal, and derive the unfinished phase
  from the retained graph. Installed Inspect offered exact execution consent
  for `correct-1` using both existing scope decisions. After approval the recorder
  confirmed one launch. Repeated Continue returned the same run without dispatch.
  See `.workflow/evidence/task-233/approved-resume.json`. See `.workflow/evidence/task-233/live-inspect.txt`
  and `.workflow/evidence/task-233/final-tests.log`.
- Recurrence (#233 reopened for EXAMPLE #212, 2026-11-25): Verifying the first
  resumed correction missed a later readiness stop. The recorder classified the
  failed fixture probe, then the worker recorded a decision for the same run.
  Continue used the later event and reran project checks. Recovery now retains
  the decision binding, uses the matching readiness event and permits retry of
  its exact attempt when the checkout fingerprints agree. Installed Inspect
  resumed `correct-2`; the worker's fixture receipt passed and the graph recorded
  the phase completed. Evidence: `.workflow/evidence/task-233/correct2-result.json`.
- Recurrence (#233, EXAMPLE #212, 2026-11-25): A third definition proposal
  required additional provider time. Saving first retired the claim needed by
  the separate budget operation. The earlier single-term recovery tests missed
  this ordering constraint. Bind the proposal, increment, total cap and prior
  usage to one execution decision, and verify both bindings before dispatch.
  On a disposable copy, a mismatched cap stayed paused with a card-level
  reason. The corrected decision retained 17.49 minutes, added 15 once and
  issued one dispatch token across approval replay. The live click remains the
  operator's decision. Evidence: `.workflow/evidence/task-233/kanban-result.json`.
- Failed invariant: A material profile change needs its own exact decision and
  must preserve the approved implementation, graph, spend and queue position.
  Routine permission checks and further reviews use the current approval.
- Detection gap: Unchanged recovery and fresh continuations had separate tests.
  Neither covered baseline evidence and a changed profile on a stopped serial head.
- Prevention principle: Bind the stopped claim, checkout, evidence hashes and
  precise exceptions through the existing execution decision. Pytest's built-in
  deselection uses prefixes, so exact node comparison is required to retain
  similarly named tests. A stale offer must leave the previous consent in place.
- Correction and verification: Isolated Companion tests cover amendment, reuse of
  the same graph, independent review, completion, and serial successor admission.
  Local rehearsal and the pending live offer are recorded in
  `.workflow/evidence/task-226/result.md`.
- Limits / unresolved questions: Live completion requires the pending material
  change approval and review. The shared EXAMPLE validation profile stays in place.
- Related lessons / recurrence history: LL-0005 for exact baseline provenance and
  LL-0017 for serial queue authority and holds.

### LL-0020 — Verify Harmony MCP payload constraints before writing
Task/date: Harmony #229, 2026-11-25.
Layer(s): primary model for request construction; contributing context for the checkpoint schema.
Status: confirmed.
- What happened: Intake returned HTTP 400 when the caller sent different values
  in `details` and `scope.summary`. The refreshed board showed no new card. Intake
  succeeded with one structured summary. The first checkpoint write then returned
  HTTP 400 for a string `plan`. A forced read confirmed the checkpoint revision
  had stayed at 1, and the retry with a list advanced it to 2.
- Failed invariant: An intake request carries one canonical scope summary, and
  checkpoint writes use each handoff field's expected type.
- Detection gap: The caller missed the intake schema guidance to use structured
  scope instead of `details`. The checkpoint tool exposes `handoff` as a generic
  object, so its schema did not expose the type of `plan` before the write.
- Prevention principle: Send structured scope once. Use the canonical
  `HANDOFF_FIELDS` types when constructing checkpoint payloads. A typed tool
  schema derived from that contract is a possible follow-up.
- Correction and verification: The corrected requests created task #229 and
  saved its checkpoint. See `.workflow/checkpoints/229.json`,
  `harmony/task-board/store.py` and `harmony/direct-workflow/task_checkpoint.py`.
- Limits / unresolved questions: The tool schema was unchanged. No additional
  checkpoint field types were exercised by these failures.
- Related lessons / recurrence history: #240, 2026-12-04 repeated the string
  `plan` rejection; a forced read confirmed revision 1 and a list payload saved
  revision 2. The prior guidance was not consulted before the write, and the
  generic tool schema still did not expose the field type. No schema change was
  made. At wrap the server also refused dropping an existing evidence pointer
  and a completion summary over 500 characters. Preserve prior evidence refs
  when replacing the list and keep completion summaries within that limit.
  Refused writes were refreshed before retry. Evidence:
  `.workflow/checkpoints/240.json`.

- Recurrence, #244, 2026-12-05: a string `plan` again failed with HTTP 400;
  forced read confirmed revision 1, then a list saved revision 2. The applicable
  type lesson was not consulted before writing; the generic MCP schema remains
  unchanged. Evidence: `.workflow/checkpoints/244.json`.

- Release closeout recurrence (#244, 2026-12-05): rebuilding evidence_refs from
  the newest checks omitted earlier retained pointers; checkpoint persistence
  refused the write and preserved the old context. Primary context, protected
  by persistence. Refreshing and merging existing refs with new ones saved the
  handoff. Type-valid fields are insufficient: list replacement must also retain
  provenance. Earlier type guidance did not prevent this manual list rebuild.
  Evidence: `.workflow/checkpoints/244.json`; no ticket or release artifact lost.

### LL-0021 — Recheck external blockers when resuming Track Only work
Task/date: Harmony #226–228, 2026-11-25.
Layer(s): primary orchestration (direct-agent handoff), contributing context.
Status: confirmed
- What happened: Three Harmony cards recorded waits on EXAMPLE #204 or #207 in
  their next-action text. #204 completed and #207 resumed independent review,
  but the cards still showed Blocked when Codex returned. Codex checked the
  tickets, graphs and queue, ran 37 isolated regressions and closed all three.
- Failed invariant: At a direct-agent handoff, a Blocked stage should describe
  a condition that current evidence still supports.
- Detection gap: The cards had neither execution ledgers of their own nor a
  structured link to the external milestone. The managed reconciler returns
  early without a same-task ledger. Queue settlement checks queue members.
- Prevention principle: On resuming Track Only work, use the blocker recorded
  in the checkpoint to locate the authoritative decision or graph, then use
  the existing progress or completion action according to the card's criteria.
- Correction and verification: The three ticket histories record direct
  completion. Evidence is in `.workflow/graphs/204.json`,
  `.workflow/graphs/207.json` and `.workflow/checkpoints/226.json` through
  `228.json`. The ledger guard is in `harmony/task_execution.py`, in `reconcile`.
- Limits / unresolved questions: This correction works when an agent revisits
  the card. Unattended milestone tracking was neither implemented nor tested.
- Related lessons / recurrence history: LL-0011 covers queue handoff after
  completion. This incident involved separate cards awaiting external evidence.


### LL-0022 — Generated validation output must not invalidate checkout evidence
Task/date: Harmony #240, 2026-12-04.
Layer(s): primary evaluation; contributing orchestrator.
Status: confirmed.
- What happened: In a fresh Git repository without log ignore rules, `collect`
  fingerprinted the checkout, created and wrote a real passing check's log, then
  rejected its evidence because Git included that new untracked log. The same
  regression passes after excluding only untracked logs matching Harmony's
  generated validation/live log path and filename. See
  `.workflow/evidence/task-240/{before,after,targeted}.log`.
- Failed invariant: Writing Harmony's own validation output must not change the
  identity of the project inputs being validated.
- Detection gap: Existing runtime-evidence fixtures mocked the fingerprint and
  runner; real fingerprint tests did not run collection and log creation together.
- Prevention principle: Keep generated output distinct from validation inputs at
  the fingerprint boundary. Exercise real Git, collection and log output without
  relying on repository ignore configuration; do not exclude all workflow files.
- Correction and verification: `test_validation_logs.py` checks acceptance and
  reuse with retained logs, rejection of source/test/untracked/managed-script and
  ordinary-log mutations, and coverage of tracked generated-looking logs.
- Limits / unresolved questions: The reporter's exact Git settings remain unknown.
  The exclusion recognizes current generated filenames; new naming conventions
  require corresponding coverage. Continue recovery is separate (LL-0023).
- Related lessons / recurrence history: LL-0003 covers realistic Git prerequisites;
  its outside-worktree logs did not exercise this output/input collision.

### LL-0023 — Verify stopped-task recovery separately from validation repair
Task/date: Harmony #240, 2026-12-04.
Layer(s): primary orchestrator; contributing evaluation.
Status: confirmed; diagnosed and corrected in #241 (2026-12-04).
- What happened: The existing workflow harness with real Git/checks and stub
  providers completed implementation, then stopped before review on the old log
  fingerprint rejection. With the fingerprint fixed, shared Continue returned
  `held`, `dispatch: false`, and “resolve the recorded blocker before Continue.”
  Neither a second implementer nor the configured stub reviewer ran. A direct
  real collection on that stopped checkout passed under the fix. Evidence:
  `.workflow/evidence/task-240/continue_probe.py` and `continue.log`.
- Failed invariant: Repairing validation should permit an authorized stopped task
  to reach its unfinished review without repeating completed implementation.
- Detection gap: Passing collection alone says nothing about stopped-claim
  admission. Prior recovery tests covered other explicit recovery states.
- Prevention principle: Pair validation repair with a stopped-workflow Continue
  probe through dispatch and reviewer invocation. Diagnose the retained hold in
  the existing recovery mechanism as separate work; do not weaken evidence guards.
- Correction and verification: Initially no recovery correction was implemented; #240 was scoped
  to validation. #241 diagnosed the hold: shared Continue requests explicit resume
  without `verify_environment`, so `_resume_environment` refuses a missing
  resolution before running validation. The existing environment investigation
  action supplies that verification intent and reaches the stub reviewer once,
  preserving the approval, original escalation and 2/2 retry counters. Repeated
  Continue at dispatch_pending dispatches nothing. Evidence:
  `.workflow/evidence/task-241/diagnosis.md` and `diagnosis.log`. The user stopped
  this follow-up at diagnosis; no recovery branch was added then. On subsequent
  explicit authorization, #241 routed only explicit managed missing-evidence
  Continue through the existing guarded verification. Normal-entry regressions
  verify one reviewer/no repeated writer, fresh pass, failure/mutation refusal,
  unchanged retry counters/history, duplicate dispatch refusal and preserved
  automatic/scope holds. See `test_validation_continue.py` and
  `.workflow/evidence/task-241/continue-tests.log`.
- Limits / unresolved questions: Local stub-provider evidence only. The #240
  cause was originally unresolved; #241 establishes the routing distinction.
  Existing explicit rechecks do not spend/reset exhausted automatic retry
  counters. The now-implemented explicit recheck does not authorize further
  automatic retries or resolve other blocker categories. No paid providers used.
- Upgrade verification (#242, 2026-12-04): released rc2 reproduced the stop; installed rc3 preserved approval/history and reached review FAIL → correction → review PASS after one Continue, then UI acceptance to DONE. Evidence: `.workflow/evidence/task-242/result.md`. The first accepted report retained old stop text in Current concerns; its then-unconfirmed cause was subsequently diagnosed and corrected in LL-0026. Installed-package testing extends the earlier in-checkout probe; stub providers remain the limit.
- Related lessons / recurrence history: LL-0019 covers other stopped-workflow
  recovery paths; LL-0022 records this probe's validation trigger.
- Recurrence (#248, 2026-12-05, orchestrator and authorization): Independent
  review found that settling a crashed writer had omitted its recorded scope or
  permission decision. Reconciliation now applies the decision before marking
  an interruption resumable, with a regression at recorder exit. The first
  automated recheck also wrote a retry event that hid its own active hold.
  Recovery now keeps the exact blocker identifiable across retry accounting.
  Isolated real-provider journeys verified one writer per workflow, standalone
  correction after injected worker loss, and a serial pre-model readiness
  recheck. See `.workflow/evidence/task-248/real-standalone.json` and
  `.workflow/evidence/task-248/real-serial.json`. Actual provider denials and
  exhausted allowances still require their existing resolution.


### LL-0024 — Clear request state before rendering replacement controls
Task/date: Harmony #241, 2026-12-04.
Layer(s): primary orchestrator (Companion presentation); contributing evaluation.
Status: confirmed.
- What happened: After Continue returned held, Inspect re-rendered while the task
  remained in `environmentChecks`. The new button inherited “Investigating…”.
  Finally reset the detached old button. Clearing the set before rendering fixed
  that, but the browser then exposed the held reason in a hidden Tasks panel.
  Moving existing feedback into Inspect made the reason available; a viewport
  assertion further caught it outside the retained scroll position.
- Failed invariant: When a request finishes, the visible replacement controls
  reflect completion and the operator can see the result or next action.
- Detection gap: Earlier UI coverage verified the request payload, not the
  resulting button state and visible feedback after an actual server response.
- Prevention principle: Update request state before rendering; put existing
  feedback in the active view and verify viewport visibility after scrolling.
  Resetting only the original event target is insufficient across a redraw.
- Correction and verification: `continueEnvironment` clears busy state before
  refresh; `say` reuses feedback in the visible panel and scrolls Inspect feedback
  into view. Real Chrome with disposable workflow checks covers held then passing
  Continue, plus one stub reviewer. Evidence: `.workflow/evidence/task-241/`
  `ui-before.log`, `continue-tests.log` and `ui-regressions.log`.
- Limits / unresolved questions: No unrelated async controls audited; real paid
  provider or remote runtime behavior was not tested.
- Related lessons / recurrence history: LL-0023 covers the distinct backend hold.

### LL-0025 — A passing upgrade smoke does not qualify the release candidate
Task/date: Harmony #242, 2026-12-04.
Layer(s): primary evaluation; contributing context.
Status: confirmed.
- What happened: Installed rc2→rc3 smoke reached UI-accepted DONE, but the release cutter stopped after 1748 board tests on an unattended-queue assertion expecting old approval wording. Actual text requested Review approval on the queue row. See `.workflow/evidence/task-242/result.md` and `release-verification/board-tests.txt`.
- Failed invariant: A release-qualified candidate must pass the complete required release gate, independently of its targeted smoke result.
- Detection gap: Prior targeted validation/recovery and packaging checks did not include this queue assertion. Why the earlier queue change missed it is unknown.
- Prevention principle: Keep release qualification separate from targeted success; preserve fail-fast results and report remaining checks as unverified. Review the stale expectation against intended behavior before changing it.
- Correction and verification: Initial candidate retained as unqualified. On explicit follow-up in #242, the assertion now expects Review approval and also checks queue ineligibility/no dispatch; existing approval-review tests exercise consent before eligibility. Full release rerun evidence is retained under task-242. No approval guard changed.
- Later verification (#242, 2026-12-04): corrected queue assertion and final portable rerun passed2697 tests with6 allowed live exclusions; exact-wheel upgrade reached accepted DONE. An intervening process-browser checkpoint timeout reproduced once, then passed twice unchanged and in the full rerun. Cause unresolved; retain failures, do not silently reclassify them. An isolated system-interpreter attempt failed stub imports and was corrected to use installed-candidate Python. Evidence: `.workflow/evidence/task-242/final-result.md` and `process-*.log`.
- Limits / unresolved questions: Six live-publication checks remain unverified; no public release or real-provider claim. Intermittent process-test timing needs separate diagnosis if it recurs.
- Related lessons / recurrence history: LL-0023 covers the distinct successful stopped-task recovery proof.

### LL-0026 — Terminal task presentation must precede retained stop metadata
Task/date: Harmony #242, 2026-12-04.
Layer(s): primary orchestrator presentation; contributing evaluation.
Status: confirmed.
- What happened: Installed upgrade recovery reached UI-accepted DONE, but Current concerns repeated the old validation stop. `blocker_row` returned a retained board gate before checking terminal status. Evidence: `.workflow/evidence/task-242/upgrade/accepted.log`.
- Failed invariant: A resolved stop remains history and must not be presented as a current blocker on a completed task.
- Detection gap: Recovery tests ended at awaiting_gate; initial upgrade acceptance exposed terminal rendering.
- Prevention principle: Interpret terminal state before projecting retained gate metadata; do not erase history to fix presentation.
- Correction and verification: Terminal check moved before gate projection; regression checks stopped visibility, completed suppression, and unchanged persisted ticket/ledger. Exact-wheel upgrade verification is recorded under task-242.
- Limits / unresolved questions: No workflow-state or approval mutation; retained ledger snapshot is not rewritten.
- Related lessons / recurrence history: LL-0023 covers recovery; LL-0024 covers request UI lifecycle.

### LL-0027 — Live release checks need complete evidence and rendered-state assertions
Task/date: Harmony #242, 2026-12-04.
Layer(s): primary evaluation; contributing context.
Status: confirmed.
- What happened: B4 on an isolated final-wheel Companion initially hit onboarding dialogs and an archived preparation target. Dense checks then counted collapsed evidence paths via textContent and omitted referenced graph-review JSON from copied fixtures. Task80 had also reached accepted DONE since its historical-review wording was hard-coded. Evidence: `.workflow/evidence/task-242/b4-checks.log`, `b4-dense-diagnose.log`, `b4-live80.log`.
- Failed invariant: A live check must exercise the final runtime with complete retained evidence and assert visible behavior appropriate to the recorded lifecycle.
- Detection gap: Portable runs intentionally skip these six live checks; fixture assumptions had aged outside that coverage.
- Prevention principle: Prepare isolated onboarding/data prerequisites, copy graph-referenced evidence, use rendered text for visible-opening limits, and preserve truthful review scope across evolving retained records.
- Correction and verification: Test-only corrections preserve word limits, raw-history exclusion, review PASS/scope limits and state-preservation checks. Runtime/wheel payload unchanged. All attempts and final B4 results retained separately.
- Limits / unresolved questions: Missing historical links remain unavailable; no evidence is fabricated. Real-provider journeys are separate from these browser/activated stub-accounting checks.
- Related lessons / recurrence history: LL-0025 separates portable qualification from live acceptance; LL-0023 requires end-to-end recovery proof.

- Recurrence, #244, 2026-12-05: the first failing-validation regression inherited
  a fixture without a budget/unattended collection policy, so a failing test file
  alone did not exercise coordinator collection. Enabling a bounded budget made
  real validation fail and kept the task unaccepted; permitted bounded correction
  could still run, so the assertion checks no reviewer and no acceptance rather
  than forbidding existing recovery. Earlier rendered-state guidance did not
  establish that the fixture enabled the mechanism under test. Evidence:
  `.workflow/evidence/task-244/return-regressions-verified.log` and
  `return-regressions-pass.log`; no production validation policy changed.

### LL-0028 — Saved final-review feedback needs a reachable correction action
Task/date: Harmony #244, 2026-12-05.
Layer(s): primary orchestrator (Companion UI); contributing evaluation.
Status: confirmed.
- What happened: Installed rc3 completed a disposable implementation, validation
  and independent stub review. Request changes saved all 256 feedback characters.
  After reload, Inspect offered only Offer review again, while the existing
  return-for-corrections POST accepted that same state without dispatch.
- Failed invariant: A saved request for corrections must expose preparation of
  the existing bounded correction offer beside the feedback, before any launch.
- Detection gap: Existing correction tests covered an undecided final approval;
  API success did not prove a founder could reach it after recording a decision.
- Prevention principle: Exercise persisted decision states from their visible UI
  entry point. Reuse existing offers/guards; show complete proposed scope before
- Recurrence, #246, 2026-12-05. The first upgrade fixture used Queue to create
  a pending item while the stopped task was still eligible. The existing
  queue reconciled it to launching before the upgrade. Primary evaluation.
  To prove a stopped grant survives an upgrade, assert the actual stopped
  state at the cutover. The fixed fixture paused the repository first and
  requested an offer without queuing. The rc4 in-place upgrade then preserved
  the grant, attempt history, bound settings and pending offer. Separately, the
  browser's download-ready message preceded the completed ZIP on disk.
  Waiting for the browser's download to finish verified the manifest on the
  restarted Companion. Access to the pre-existing Chrome tab was unavailable;
  the live browser check used an isolated profile. Evidence:
  `.workflow/evidence/task-246/retained-upgrade-final.log` and
  `live-verification-final.log` in the same directory.

  approval, independently of shortened summary text.
- Correction and verification: Inspect now prefills an editable scope, derives
  existing validation/review evidence, and exposes full scope above existing
  approval controls. The rc3-saved task reached correction, fresh validation,
  independent stub review and fresh human acceptance to DONE; two approval replays
  dispatched nothing. Original graph and founder decision survived. Evidence:
  `.workflow/evidence/task-244/rc3-endpoint.json`, `updated-terminal.json`,
  `updated-journey-desktop.log` and `return-regressions-pass.log`.
- Limits / unresolved questions: Providers simulated; no paid-provider or pilot
  machine verification. Numeric example exists only in the disposable fixture.
  Existing Inspect requires Offer final review after correction; board refresh
  prepares it automatically. No release or permission policy was changed.
- Related lessons / recurrence history: LL-0006 protects competing pending choices;
  LL-0023 distinguishes preserved-state recovery from isolated component success;
  LL-0013 records the browser-driver final-gate mistake.
- Recurrence / follow-up (#244, 2026-12-05): Packaged baseline succeeded, but
  required Prepare correction → Prepare correction offer → Approve & run →
  reload → Offer final review → Approve. Reachability alone did not meet the
  intended two-decision journey. The earlier prevention was insufficient because
  it checked completion without evaluating the required human interactions.
  Send now composes the existing offer/approval with exact scope, displayed
  revision and settings checks; Inspect polling prepares only corrected managed
  final reviews. This supersedes the preceding limitation about Offer final
  review for that journey; unrelated/manual gates retain their behavior.
- Additional observed failure: Paused correction correctly held dispatch, but
  the response was inside collapsed history. Correction-send results now stay
  visible in Inspect. A browser assertion catches the difference between a
  correct response and visible actionable feedback. Repository pause, empty
  queue and zero launches were verified together.
- Input boundary finding: The pilot's 256 characters were saved intact, but
  native Chrome insertion into rc3's maxlength field reduced a 1,066-character
  synthetic note to 1,000 and lost its final instruction before saving. The
  original API rejection claim applies to submitted payloads, not browser input.
  The correction editor now retains over-limit text and refuses sending visibly;
  whitespace normalization requires review before sending. Final installed-wheel
  Chrome tests retained the whole over-limit insertion and carried an approved
  990-character note, including its tail, into provider stdin unchanged.
- Follow-up verification: Both wheel upgrades start from untouched rc3 snapshots
  outside the source checkout. One correction and one fresh independent review,
  preserved original graph/decision, stale refusal, pending-offer reload, duplicate
  click/replay safety, automatic final approval and explicit acceptance passed.
  Evidence: `.workflow/evidence/task-244/simplified/result.md`. Stub providers only;
  paste uses native CDP text insertion, not the OS clipboard. No global resume,
  new workflow state, release or permission policy change.
