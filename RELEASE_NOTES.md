# Harmony v0.1.1rc3

Release candidate prepared for final publication approval; not yet tagged or published.

- Passing managed validation no longer rejects its own generated log as a checkout change in fresh Git repositories. Source files, tests, untracked project files and managed-check scripts remain covered.
- Explicit Continue can revalidate a managed missing-evidence stop under its existing approval, preserving retry counters and stop history before independent review. Other blockers retain their resolution requirements.
- Continue clears Investigating and displays held reasons in the visible Inspect panel.
- Completed tasks no longer show resolved stops as current concerns; execution history is retained.
- Queue approval review can refresh missing, stale or revoked approval after Stop.

Install the locally built `harmony_nlh-0.1.1rc3-py3-none-any.whl` in an isolated environment for verification. Release tagging, public installation links and publication remain separate steps.
