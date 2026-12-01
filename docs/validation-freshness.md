# Validation evidence freshness

Each `execution.validation.test_suites` entry may declare `freshness`. The declaration
is part of the execution settings and approval digest, and is shown in the execution
offer. It grants no additional filesystem, network or command permission.

```json
{
  "directory": "tests",
  "pattern": "test_snapshot.py",
  "freshness": {
    "environment": ["PGSSLMODE", "TEST_DATABASE_URL"],
    "files": ["requirements.lock", ".workflow/fixtures/generation.json"],
    "external": {
      "mode": "snapshot",
      "identity_file": ".workflow/fixtures/snapshot-selection.json"
    }
  }
}
```

`environment` lists variable names, never values. `files` lists explicit repository-relative
files whose contents select dependencies or fixtures. Lists have at most 32 unique items.
Files must resolve inside the repository and be readable regular files of at most16MiB.
Missing files, empty snapshot identity files and inputs changing during validation leave
evidence incomplete. Only combined digests and policy labels are stored; input values,
file contents and individual secret hashes are not added to logs or evidence.

External modes:

- `mutable`: run again at each collection. The recorded result is a dated observation;
  it never establishes that the external system remains unchanged. It cannot refute a
  reviewer's current-failure claim automatically.
- `snapshot`: the identity file selects an explicitly immutable snapshot/fixture.
- `historical`: the identity file selects an explicitly historical measurement.
- `none`: the suite is independent of mutable external state. Its declared environment
  and file inputs still apply. This explicit declaration can distinguish an offline
  suite from a profile that also requires database checks.

Snapshot/historical mode is an approved contract: the check must actually use the selected
immutable object or historical measurement. A nonempty identity file alone does not prove
that behavior. Include that linkage in implementation evidence and independent review;
do not label a live mutable database as a snapshot by writing an arbitrary marker.

Known database harness signals and profile-level fixture/measurement requirements default
to mutable when no explicit mode is declared. Arbitrary external services cannot all be
inferred; their inputs must be declared. Existing persisted plans are checked against their
retained approved settings before reuse, and re-derived at the next worker boundary.
Unchanged independent offline checks retain their existing reuse behavior. For PGSSLMODE,
declare it on the database-dependent suite: changing it invalidates that suite without
invalidating an unrelated offline suite.

These checks apply to collection, reviewer evidence, report/completion consumers and live
validation. They neither provision fixtures nor authenticate to or query databases.
