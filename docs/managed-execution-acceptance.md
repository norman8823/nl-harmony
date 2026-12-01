# Deterministic managed-execution acceptance

Run the composed regression from the Harmony checkout:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:harmony/task-board:harmony/task-board/tests python3 -m unittest test_composed_acceptance -v
```

The four cases use a temporary Git repository, temporary board and queue, private
fake `claude`/`codex` executables, the real recorder subprocess, and small real
offline validation/readiness subprocesses. They require local socket access for
the temporary board. No paid provider or production task ledger is used.

The main case approves once, runs a writer, loses an actual disposable fixture
at reviewer readiness, and restarts recovery in a fresh Python coordinator.
Preauthorized restoration preserves the workflow, approval, attempts, usage and
stored evidence. Changed `PGSSLMODE` forces the affected fixture check to execute;
the unchanged offline check is reused. The fake reviewer independently reads the
source and detects a spelling defect, one correction fixes it, and rereview and
revalidation lead to verified completion. Ticket, graph, ledger, recorder and
queue are checked for agreement.

Three negative cases prove that repository Stop, changed file scope and exhausted
recorder-accounted budget remain blockers across coordinator restart.

The existing fixture controls capability checks, worker/supervisor dispatch and
the in-process worker boundary. It does not mock checkout fingerprints, freshness
identities, validation outcomes or recorder records. Fake provider events include
known synthetic usage; this tests accounting, not real provider prices.

The fixture explicitly has no final human-acceptance or release requirement, so
it can test automatic verified completion. That does not waive those gates on
real work. Passing these cases is deterministic integration evidence, not a live
provider soak result, a release approval, or permission to switch a project from
Track only to Managed.
