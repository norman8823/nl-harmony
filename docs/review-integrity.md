# Optional advice and verification-integrity observations

Independent reviews keep the existing `findings` contract (`code`,
`missing_evidence`, `decision`). Required correctness, security, acceptance and
project-policy defects belong there. A reviewer may separately include:

```json
{"verdict":"pass","summary":"Requirements met","findings":[],"advisories":[{"summary":"Optional naming suggestion"}]}
```

`advisories` is optional, with at most 20 entries of 1–1000 characters each.
Only `summary` is accepted per entry. Valid advice is retained in review JSON
and the Inspect report's `review_evidence.advisories`; it does not participate
in correction prompts, repeated-finding identity or decision routing, and
creates no tickets. Old verdicts remain readable. An explicit fail remains a
fail when it contains only advice. Malformed advice rejects a pass and keeps a
fail unclassified, including after evidence reload; it cannot use the
missing-evidence route to become a pass.

The existing reviewer context now includes one verification-integrity section.
It compares canonical branch-owned and checkpoint-owned paths with the recorded
branch base, using the existing checkout fingerprint. It never chooses its own
baseline. Unrelated paths are excluded; mixed ownership, unrecorded changes to
owned paths, an unavailable base, unreadable source and a changed checkout are
reported as unknown, never clean. It does not change workflow routing or gates.
Legacy claims retain their existing prompt contract.

Initial observations cover removed Python test definitions, removed test files,
new Python skip/xfail/expected-failure decorators, actual suppression comments
(`noqa`, `type: ignore`, `pyright: ignore`, `pylint: disable`, `ruff: noqa`,
`pragma: no cover`), and basic JavaScript test skips and suppression comments.
Recognized setup/check manifests (including `harmony.json`, `pyproject.toml`,
`pytest.ini`, `package.json` and the package lockfiles already recognized by
project setup) are named for review when changed. Strings and documentation are
not interpreted as markers. Python syntax is parsed without importing or
executing it. JavaScript strings/templates are skipped; ambiguous slash/regex
syntax is explicitly unknown. No alias resolution or TypeScript parser is added.

These are observations, not defects: legitimate renames, replacements, platform
skips and justified suppressions remain possible. The reviewer must independently
judge the reachable effect on the task's requirements. Assertion equivalence,
coverage targets and arbitrary configuration thresholds are not analyzed.

Inspection is limited to 100 owned paths, 256 KiB per source, 2 MiB total source
and 400 retained observations. Bounds or parsing failures produce unknowns.
Each observation contains rule, file, line, detail and a bounded supporting diff;
removed definitions use base-side locations, added markers use current-side
locations. For large sources, bounded base/current excerpts replace diff alignment. The context preview is bounded, counts overflow and points to the
content-bound JSON (the pointer is relative to the canonical Harmony workflow
directory containing the checkpoint) in `.workflow/executions/<task>/verification-integrity-<hash>.json`.
Reports are regenerated for review, not reused as evidence for another checkout.
No extra model pass, suite, installation, network access or repository-provided
command is invoked by the inspector. Existing Git provenance readers remain in use.

The design takes the required/optional distinction and anti-weakening motivation
from [code-review-and-quality](https://github.com/addyosmani/agent-skills/blob/main/skills/code-review-and-quality/SKILL.md)
and [constraint-driven-development](https://github.com/addyosmani/agent-skills/blob/main/skills/constraint-driven-development/SKILL.md).
Their broader workflows and skill pack are not installed or adopted. Implementation
and wording are original; existing Harmony authorization and human release gates
remain in force. Benefits such as fewer correction loops are unmeasured.
