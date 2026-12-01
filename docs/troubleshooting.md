# Troubleshooting

Find the issue that matches what you see. For first-time setup, start with the
[five-step guide](../README.md#install-and-start).

## The installer stops before finishing

Check that Python and Codex are available:

```bash
python3 --version
codex --version
```

The local connection needs Python **3.11 or newer** and a recent Codex CLI with
hook support. If either command is missing, follow the installation links in the
[setup guide](../README.md#install-and-start), then reopen your terminal.

Run `bash install-local.sh` again from the Harmony folder. If it still fails,
keep the error message; it identifies the step that needs attention.

## CLI compatibility and verification limits

The release candidate was checked locally on macOS with Claude Code **2.1.312**
and Codex CLI **0.166.0**. Version/help inspection confirms the installed CLIs;
launch-contract regressions use simulated provider responses. This is not a
claim that every older/newer CLI or an authenticated model run was retested.
Python **3.11+** is required. Linux is supported by the portable launcher but
was not freshly exercised for this candidate.

For the managed workflow, install and sign in to both CLIs independently, then
use the Setup checks before approving paid work. CLI presence and writable
temporary directories do not establish authentication or Claude native-tool
permission to write outside the project. Keep evidence in the project unless
the approved provider permissions explicitly cover another location. Codex-only
setup provides task tracking; it is not a Codex-only implementation/review workflow.

## The terminal says “nlh: command not found”

Use the full command from the setup guide:

```bash
~/.local/share/harmony/venv/bin/nlh companion
```

This works without changing your terminal settings. If you chose a custom
installation location, use the executable path printed by the installer instead.

## Companion says “address already in use”

Companion may already be running. Find its terminal, press **Ctrl+C**, then start
it again from the same Harmony folder. Stop the existing instance before opening
another one.

If you cannot find that terminal, this command identifies the program listening
on the default port on macOS or Linux systems with `lsof` installed:

```bash
lsof -nP -iTCP:8765 -sTCP:LISTEN
```

Check which program it is before stopping it; another application may use that port.

## The browser does not open

Look in the Companion terminal for **Harmony companion on**, followed by a local
address. Copy that address into your browser and select **Tasks**. Keep the
Companion terminal running.

## Codex does not create a card

1. Check that Companion is running and the browser can load its board.
2. Close and reopen Codex if it was open when you installed Harmony.
3. If Codex shows **Hooks need review**, review and approve **Connecting to Harmony**.
   Choosing **Continue without trusting** leaves the connection inactive.
4. Give Codex an actual work request. Ordinary questions do not need new cards.

To check the installed connection and discover running boards, run:

```bash
~/.local/share/harmony/venv/bin/nlh codex status
```

The result reports `hook_installed`, `active_boards`, and `ready`. This checks
configuration and running boards; it does not prove a hook has been approved or
an already-open Codex session has reloaded its settings.

Companion and Codex CLI must run on the **same computer**. Codex cloud tasks on
another machine do not automatically sync to your local board. If several
Companions are running, tell Codex which board to use.

## Codex asks me to review the hook again

Review is expected on the first installation or when the hook settings change.
Ordinary restarts should remember approval, and updates preserve it when the
settings stay unchanged.

Update Harmony using the steps below. On the next Codex launch, review the
**Connecting to Harmony** hook and approve it. Then exit and reopen Codex without
reinstalling Harmony. If it asks again, note whether it says **new** or **changed**
and include your Codex version when reporting the issue. Repository trust is a
separate Codex prompt.

## A follow-up creates a duplicate card

Tell Codex which existing task to continue:

> Continue Harmony task #10 for this work. Reuse that card for follow-up messages.

Use your actual task number. A task represents one problem across prompts, turns,
and runs. Separate problems get separate cards; similar titles alone do not prove
two tasks are the same. Keep existing records while clarifying which card to use.

## Work is finished but the card is still open

Tell Codex:

> Refresh Harmony task #10 and record completion with a summary. If completion
> is refused, show me the exact error.

Use your actual task number. Successful completion moves the card to **Done**
with **Completed by Codex**. Simple CLI tasks do not need a second Companion
review; lack of a task graph alone does not prevent completion.

A task using a formal workflow may have explicitly declared checks or approval
gates. Codex should report the actual outstanding requirement. A stale-revision
error means it must refresh the card before trying again.

## My cards disappeared after restarting

Companion stores cards in the board folder's `.workflow/` directory. Starting it
from a different folder can open a different board.

Stop Companion and restart it from the same folder you used before. To select
that folder explicitly:

```bash
~/.local/share/harmony/venv/bin/nlh --project /path/to/your/board-folder companion
```

Replace `/path/to/your/board-folder` with your existing board folder. Also check
**Archived** in the Tasks view. Updating Harmony does not require deleting task data.

## Allowance or token numbers are unknown or stale

This can mean no supported run data is available or a provider reading could not
be refreshed. It does not mean usage was zero. See the
[measurement questions in the FAQ](faq.md#what-does-harmony-measure).

## Update or restart Harmony

To update, open a terminal in your existing Harmony folder:

```bash
git pull --ff-only origin main
bash install-local.sh
```

Stop Companion with **Ctrl+C**, then start it again from the same board folder:

```bash
~/.local/share/harmony/venv/bin/nlh companion
```

Close and reopen Codex too. To restart without updating, just stop and start
Companion; you do not need to reinstall it.

## Guided setup and local diagnostics

Start with **Settings → Recheck** in Companion. Open **Diagnostics** for paths and every individual check. Checks do not launch models, change credentials, or repair configuration automatically. Keep the existing board directory when restarting.

Settings shows one row each for Codex and Claude Code:

- **Installed** means the CLI was found on `PATH`. It does not mean signed in, connected, or verified.
- **Connected** appears only when the CLI itself reports a signed-in session. Companion's default checks do not ask, so **Installed** is normal until `$harmony-setup` checks sign-in in Codex.
- **Not installed** links to that tool's installation guide.

**Close**, **Skip for now**, and **Escape** remember that you dismissed Setup, so it does not reopen on the next visit. Choose **Setup** in the header to reopen it. If the choice cannot be saved, Setup stays open with an error; check that the Companion terminal is still running. **Harmony setup complete!** appears only after a recorded planner, implementer, and independent reviewer workflow passes verification.

| Symptom | Corrective action |
| --- | --- |
| Codex is missing | Follow the [Codex CLI installation guide](https://developers.openai.com/codex/cli/). Open a new terminal, run `codex --version`, then Recheck. |
| Claude Code is missing | Follow the [Claude Code quickstart](https://code.claude.com/docs/en/quickstart). Check `claude --version`, then Recheck. Alternatively choose **Continue with Codex only**. |
| CLI is installed but not signed in | Run `codex login status` or `claude auth status --json` in your normal terminal. If needed, run `codex login` or `claude auth login` yourself, then repeat the status check. A Claude Max subscription login does not need an API key. |
| Credentials work in a terminal but a restricted process says otherwise | Treat authentication as unknown in the restricted process. Verify in the normal terminal before changing sign-in. Do not print credentials or account details. |
| Automatic tracking or MCP is unavailable | Run `nlh doctor --json`. Check that the Codex prompt hook uses the intended Harmony Python with `-m harmony.codex_bridge`, and `harmony_local` uses the paired environment with `-m harmony.local_mcp`. If repair is needed, run `nlh codex install` from that installation. Restart Codex, review its **Connecting to Harmony** hook, and keep Companion running. Do not replace unrelated hooks or MCP servers. Configured does not mean live: check Companion's MCP status. |
| `$harmony-setup` is missing or outdated | Run `nlh skill install` from the intended Harmony installation, then restart Codex. Known stock versions upgrade with a backup. A customized skill is preserved: review and merge its differences rather than deleting it. Use the configured `CODEX_HOME` if customized. |
| Companion is not reachable | Run `harmony --project /path/to/existing-board-project` in a terminal and keep it running. Open the URL it prints; use the configured port rather than assuming 8765. Do not start a new board to recover existing cards. If a port is occupied, inspect the existing process before choosing another port. |
| A new card has its criteria only in the details, or a tool refuses `acceptance_criteria` | Diagnose the adapter before assuming a source defect. A running Codex session keeps the tool list it loaded, and the installed copy is separate from a source checkout. Check the task's readiness (**connected coding-agent adapter**) and `nlh doctor`, which compares the installed version and schema with each running Companion. If they differ, run `bash install-local.sh` from the intended version, then restart the Codex session and Companion once no work is running. Meanwhile a labelled *Acceptance criteria* list in the details is still saved as structured criteria; for an older card, use Inspect → Prepare. |
| Source-tree and installed checks disagree | Run `"$HOME/.local/share/harmony/venv/bin/nlh" doctor --json` for the default installation (or your selected custom CLI). Compare the executable paths under **Setup → Diagnostics** with the hook and MCP interpreter paths. Python environments sharing a base interpreter can still have different packages. A source-tree difference alone does not justify reinstalling or changing a working connection. |

For opt-in authentication diagnostics, run `nlh doctor --json --check-auth`. Local setup, authentication, live MCP connectivity, and recorded successful execution are separate facts. Setup readiness alone does not prove an end-to-end workflow passed.

### Claude-only tracking

For automatic tracking, install the global Claude hook once with `nlh claude install`. Open Claude Code in the
repository, then select **Track only** for that repository in Companion **Settings**. New repositories start Off.
The choice is remembered and takes effect on the next prompt. Both provider checkboxes may stay enabled for
managed work in other repositories. The commands below are available for explicit task selection and manual recording.

Choose **Continue with Claude only** in Settings. From your project, use `nlh task start --task-id ID --json` to continue an existing task or `nlh task start --title "Describe the work" --json` to create one. Replace `ID` below with the returned task ID. Use the Python environment where Harmony is installed to locate the bundled release guard.

```bash
D="$(python3 -c 'from pathlib import Path; import harmony; print(Path(harmony.__file__).parent / "direct-workflow")')"
nlh record --task-id ID --role writer -- \
  claude -p "Work on the task described here" --output-format stream-json --verbose \
  --settings "$D/release-settings.json"
```

Companion shows the card and its recorded activity while you work directly in Claude Code. Observability shows the token counts reported by recorded Claude runs. The weekly allowance is a separate account reading from Claude Code and shows when a supported reading is available. For managed execution, select at least one provider in Settings; the selected provider handles all roles when used alone. Readiness checks the actual providers and permissions assigned to the workflow.

## Claude cannot edit a file

Inspect the recorded invocation, session working directory, requested path, and the stream's `permission_denied` / final `permission_denials` fields. Distinguish a Claude permission denial from an operating-system error such as `EACCES`, `EPERM`, or a sandbox refusal. Do not disable safeguards to investigate.

Claude's [file permission syntax](https://code.claude.com/docs/en/permissions#how-path-patterns-match) uses two leading slashes for absolute paths. For example, to approve only `/private/tmp/demo/arithmetic.py`, the invocation must contain:

```text
--allowedTools Read 'Edit(//private/tmp/demo/arithmetic.py)' 'Bash(python3 -B -m unittest -v)'
```

`Edit(/private/tmp/demo/arithmetic.py)` in a CLI flag instead anchors under the working directory and does not approve that absolute file. Confirm the actual canonical path; symlink targets also participate in permission checks. Keep the required `--settings <installed-package>/direct-workflow/release-settings.json` PR guard and use the existing Harmony recorder. Propose a correction for the specific file and obtain any needed retry approval; do not grant unrestricted Edit or bypass permissions. No persistent security change is necessary for a corrected per-invocation rule.

Task #66 demonstrated this distinction: the first writer could not edit the function; an approved correction using the exact absolute rule succeeded, and an independent review passed. Retain failed evidence and use a new run ID for corrections.

A writer can finish with exit 0, `subtype: success`, and `is_error: false` while reporting a denied edit. These describe completion of the CLI conversation, not fulfillment of the coding task. Inspect permission denials, actual file contents, test output, and fresh independent review. Harmony records CLI and review outcomes separately.

## Models before the first workflow

Open Codex and run `$harmony-setup`. Before any launch, it must show planner, implementer, and reviewer model IDs, provider, configured reasoning effort, and configuration source. Explicit user choices override defaults; existing configured models are preserved. Missing or ambiguous resolution requires clarification, not an invented default or silent cheaper substitute. Review the exact commands, scope, usage estimate, and approval before launching. Measured tokens may be much higher than prompt size because CLI instructions and repeated tool turns count too.

Companion does not execute CLIs in the browser or provide a model-selection panel. That panel is a future enhancement. Do not change credentials, security settings, or provider configuration automatically.

## Still stuck?

Include the error message, what you were trying to do, and these version outputs
when reporting the issue:

```bash
~/.local/share/harmony/venv/bin/nlh --version
codex --version
python3 --version
```

[← Back to Harmony](../README.md)
