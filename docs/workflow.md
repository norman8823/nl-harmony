# Managed workflows

Harmony coordinates native Claude Code and Codex processes through a persistent, explicitly approved task contract. Interactive task tracking does not require managed execution.

## Start a task

1. Enable **Managed** mode for the desired repository in Companion Settings.
2. Connect the provider(s) and configure the project's validation checks.
3. Create or select a task with scope and acceptance criteria.
4. Choose **Start** or **Queue**, then review the execution offer.
5. Select **Approve & start** or **Approve & queue** when the terms are correct.

Preparation and readiness checks do not authorize execution. Each queued task requires its own applicable approval. An eligible approved queue entry can run immediately when the queue is idle.

## Execution lifecycle

Mixed-provider workflows use Claude for implementation and correction, with Codex performing independent review. Single-provider managed workflows use separate sessions for these roles.

The worker implements the task, runs configured checks, and passes the changes and evidence to the reviewer. Actionable findings return to the implementer within approved correction limits. Completion requires applicable checks and review to pass; human acceptance is required only when configured.

Scope, validation profiles, roles, model choices and limits are part of the approved execution contract. Changed terms may require another approval. Time budgets control admission of subsequent provider phases, not hard termination.

## Queue and recovery

The queue serializes work against a shared checkout and honors explicit task dependencies. A worker's claim and recorder evidence determine whether it is safe to continue or admit another task.

When a task stops, inspect the existing workflow before proceeding. Harmony distinguishes code findings, validation or environment problems, transient provider failures and decisions requiring human approval. Retries and corrections remain within approved allowances. Never delete claims or records to force progression.

## Validation and context

Project-specific checks are required for managed execution. Configure them in the existing validation profile and review them as part of the execution offer. Harmony records check results and reuses evidence only while its inputs remain valid.

Durable task IDs associate scope, acceptance criteria, checkpoints, graphs and recorded runs. Default phase prompts project role-specific context from these records. A reviewer independently checks implementation, rather than treating the writer's account as evidence of success.

## Monitor and inspect

In Companion, open **Inspect** for execution cycles, validation results, review findings, recovery history and approvals. Observability attributes measured usage to the task and provider role.

```bash
nlh task readiness --task-id ID
nlh inspect ID
nlh follow
nlh task results --json
```

These commands inspect existing state; they do not start an execution.

## Per-task branches (opt-in)

Task branches and scoped commit checkpoints can be configured for sequential delivery. Execution, commit, merge and publication are distinct permissions.

## End-of-day closeout

Use the recorded task results and branch status to review actual outcomes. Publishing a branch requires specific authorization.

## Detailed reference

The versioned implementation reference contains exact API and CLI contracts, configuration schemas, validation profiles, continuation and recovery semantics, local delivery, branch operations and evidence formats.

- [Complete v0.1.1rc1 workflow reference](https://github.com/norman8823/nl-harmony/blob/v0.1.1rc1/docs/workflow.md)
- [CLI reference](cli-reference.md)
- [Troubleshooting](troubleshooting.md)
- [Example configuration](../examples/harmony.example.json)
