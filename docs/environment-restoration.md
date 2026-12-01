# Preauthorized disposable fixture restoration

An execution validation profile can offer one narrowly bounded restoration:

```json
{
  "restoration": {
    "kind": "disposable_file_fixture",
    "source": ".harmony-fixtures/seed.json",
    "target": ".harmony-fixtures/active.json",
    "sha256": "<64 lowercase hex SHA256 characters of the approved seed>"
  }
}
```

These exact terms appear in the existing execution offer and its approval digest.
Declare the target in the relevant suites' `freshness.files` so evidence is bound
to the fixture contents. No existing approval gains this permission retroactively.
The project must already contain the fixture directory and seed. Seeds and targets
are regular files of at most one MiB; every path component refuses symlinks.

The worker readiness probe checks the target identity. Only a stopped workflow
whose sole readiness failure is this declared fixture can automatically restore
it. The coordinator copies the hash-verified seed to an absent target, or verifies
an already identical target. It never overwrites differing data, creates
directories, runs repair commands, provisions a database or widens worker access.
A new database or file-access requirement remains a human decision.

Recovery holds the worker lock and checks unchanged approval, scope, ownership,
Stop and remaining budget before writing. A durable one-shot restoration claim
precedes the write. After a crash only an already-restored fixture may be verified;
an incomplete or failed restoration is held for a human, never retried blindly.
The bounded model-free worker readiness probe must then pass, and file identity
and authority are rechecked before the existing environment-resolution event is
recorded with workflow, decision, stop, offer and approval bindings. A later Stop
can leave the fixture restored but cannot commit resolution or dispatch a worker.

The same workflow and dispatch-token rules continue. No correction round,
provider budget, approval scope or attempt history is reset. One automatic
restoration attempt is allowed per workflow. Other environment failures continue
to use the explicit resolution mechanism. Human acceptance and release policies
are unaffected.
