---
name: harmony-setup
description: Set up and diagnose Harmony's local Claude Code and Codex workflow, then guide an explicitly approved first task.
---

# Harmony assisted setup

Use this skill when the user invokes `$harmony-setup` or asks to configure Harmony's multi-agent workflow.

1. Start with `nlh doctor --json`. Explain each unmet prerequisite in plain language. This command is read-only.
2. If Companion is not running, guide the user to start it with `harmony` from the board directory or `harmony --project PATH`. Do not create a new board directory or alter existing Harmony configuration or task data.
3. Use the Companion **Setup** button for the prerequisite checklist. **Recheck** refreshes the checks; **Skip** closes the wizard and **Setup** reopens it.
4. If the Codex connection is missing, explain that `bash install-local.sh` installs the local CLI, preserves existing Codex settings, and registers this skill. Never replace unrelated hooks or MCP servers.
5. Confirm Claude Code is installed and signed in using the user's own CLI. Do not request credentials, print secrets, or start an agent run to test authentication.
6. Report remaining unmet checks. Ask before making a model call or starting any paid model run.
7. Only if the user wants a first coordinated task, help define its scope and acceptance criteria. Keep the work in the user's project and follow its existing authorization rules. A setup check or wizard action never authorizes implementation, commit, merge, or publication.
