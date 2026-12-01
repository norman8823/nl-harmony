---
name: harmony-setup
description: Set up and diagnose Harmony's local Claude Code and Codex workflow, then guide an explicitly approved first task.
---

# Harmony assisted setup

Use this skill when the user invokes `$harmony-setup` or asks to configure Harmony's multi-agent workflow.

1. Prefer the installed Harmony executable: if executable, run `"$HOME/.local/share/harmony/venv/bin/nlh" doctor --json`. Otherwise use an installed `nlh` found on PATH. Use `python3 -m harmony.cli doctor --json` only when no installed CLI is available, and label it as a source-tree check. Preserve a user-selected custom installation. Explain unmet prerequisites from the returned JSON. Do not recommend reinstalling from a source/installed discrepancy alone; inspect the configured hook and MCP interpreter paths first.
2. If Companion is not running, guide the user to start it with `harmony` from the board directory or `harmony --project PATH`. Do not create a new board directory or alter existing Harmony configuration or task data.
3. Use the Companion **Setup** button for the prerequisite checklist. **Recheck** refreshes the checks; **Skip** closes the wizard and **Setup** reopens it.
4. If the Codex connection is missing, explain that `bash install-local.sh` installs the local CLI, preserves existing Codex settings, and registers this skill. Never replace unrelated hooks or MCP servers.
5. Distinguish the diagnostic evidence:
   - CLI presence and a configured Harmony connection establish local setup only. `ready=true` does not prove authentication, hook trust, a live MCP connection, or completed multi-agent execution.
   - Authentication requires a status result. If the chosen doctor supports `--check-auth`, use it for read-only status probes. Otherwise use `claude auth status --json` and `codex login status`. For Claude, read `loggedIn`, `authMethod`, and `subscriptionType`; `loggedIn=true` with `claude.ai` and `max` is a valid Claude Max login. Do not require an API key for subscription authentication.
   - A failed, unavailable, or sandbox-dependent probe means authentication is unknown. A sandbox can hide macOS credentials and return `loggedIn=false` while the user's normal terminal returns true. Honor the normal-terminal result; verify there before proposing sign-in changes. Never infer logout from a missing CLI, missing telemetry, or a setup check.
   - Multi-agent execution requires recorded successful runs for the relevant task and providers, plus any required review. Use an explicitly identified task's evidence, such as `nlh inspect TASK_ID`. Without that evidence, report execution as unverified. Installation and authentication alone are insufficient.
6. Report setup, authentication, and execution separately. Avoid printing account details or credential output. Ask before making a model call or starting any paid model run; diagnostics never launch such a run.
7. Only if the user wants a first coordinated task, help define its scope and acceptance criteria. Keep the work in the user's project and follow its existing authorization rules. A setup check or wizard action never authorizes implementation, commit, merge, or publication.
