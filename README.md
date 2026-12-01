# Harmony

Technical preview candidate: **0.1.1rc1** (`v0.1.1rc1`).
🤝

*by NL Intelligence*

**Better Together.**

Harmony is an open-source orchestration and observability toolkit for developers using both Claude Code and OpenAI Codex. It brings planning, implementation, review, task management, and resource visibility together, without adding another hosted platform to manage.

**Less managing. More building.**

![How Harmony works: Codex plans and reviews, Claude implements, and humans approve](docs/images/workflow.png)

## The best of both worlds.

A coding assistant can write a function. Building and maintaining software takes more: a clear plan, the right context, a second set of eyes, and a record of what happened when the session ends.

Harmony gives those steps a shared structure. **Codex plans and independently reviews. Claude implements and addresses the findings.** When extra investigation is useful, bounded read-only agents can work in parallel on a pinned commit, then return evidence to the workflow. One primary writer owns the changes.

The process remains deliberately controlled. Harmony records task state, dependencies, handoffs, and approvals; agents or operators explicitly launch the underlying coding CLIs. It is **not** an autonomous one-prompt development pipeline.

## Built for work that doesn't fit in one conversation

**Pick up where you left off.** Harmony's lightweight, CLM-inspired context system keeps a compact working picture of each task: decisions, constraints, evidence, and what to do next. Durable checkpoints and resumable task graphs help a new session continue without rediscovering the project.

**Spend tokens on progress, not repetition.** Selective context loading, concise agent handoffs, and a command-output summarizer keep noisy logs and unnecessary rereads out of the model's immediate context while preserving the original evidence. Focused checks and bounded correction cycles aim to avoid repeating work. Actual savings depend on the task; Harmony does not promise a particular reduction.

**Keep every task accountable.** Work has a canonical task ID, acceptance criteria, recorded runs, and a verification history. Automatic completion requires the applicable workflow checks and approvals. Manual closure is marked differently, and archived work keeps its evidence.

**See what your models actually did.** Harmony attributes measured tokens to providers, models, roles, and tasks; distinguishes fresh input, cached input, output, and estimated costs; and shows available Claude and Codex allowance readings with their measurement times. Unknown data stays unknown.

**Approve with confidence.** A human can approve, defer, or request specific changes at a bound workflow gate. Permission to commit is not permission to merge or publish, and an approval is not treated as proof that an action succeeded.

## Meet Harmony Companion

Companion is a local browser window that brings the moving pieces together. Upon launch you will see two tab views.

**Tasks** is a persistent Kanban board to create, edit, track, close, reopen, and archive development work.
**Observability** shows measured allowance, model/role contributions, cache reuse, and the latest task. Open **Inspect** for the underlying workflow graph, run details, review evidence, and approval history.

![Harmony Companion with Observability and Tasks views](docs/images/companion-observability-tasks.png)

*Harmony Companion brings task management and model observability together: track work on the Kanban board, monitor allowances, and see model-level token usage and cache reuse.*

![Harmony Inspect view showing run-level diagnostics](docs/images/companion-inspect.png)

*Inspect a task to explore its workflow, agent runs, review evidence, approval history, and detailed resource usage.*

## Install and start

You'll need **macOS or Linux**, [Python 3.11+](https://www.python.org/downloads/),
[Git](https://git-scm.com/downloads), and [Codex CLI](https://developers.openai.com/codex/cli/).
Make sure you can open Codex and are signed in before continuing.

The full managed implementation/review workflow also needs authenticated Claude
Code. Codex-only setup below provides tracking, not single-provider orchestration.
See [compatibility and verification limits](docs/troubleshooting.md#cli-compatibility-and-verification-limits)
for the candidate's inspected versions and testing boundaries.

### Try a release wheel on a disposable board

From outside the Harmony source checkout, create a fresh environment and install the
downloaded wheel. Replace the example wheel path with its actual location.

```bash
python3 -m venv ./harmony-env
./harmony-env/bin/python -m pip install /path/to/harmony_nlh-0.1.1rc1-py3-none-any.whl
mkdir demo-project
git -C demo-project init
./harmony-env/bin/harmony --project "$PWD/demo-project" --port 0
```

Open the displayed loopback URL. In Settings, choose **Managed** for the disposable
project and configure the provider and validation checks shown by Setup. In **Tasks**,
select that project. From a second terminal in the directory containing
`harmony-env`, create a task:

```bash
./harmony-env/bin/nlh --project "$PWD/demo-project" task start --title "Check the greeting" --details "Read the greeting file" --criterion "Report the first line" --source codex
```

If the new task is unassigned, select **All projects**, open its **Inspect** view, choose **demo-project**, and click **Assign project**. Return to Tasks and select **demo-project**. Move the card to **To Do** if needed. Choose **Queue** on the card to inspect its scope, provider budget, and execution terms. Cancel to leave the task unchanged. **Approve & queue** authorizes it to run once eligible, including immediately on an idle queue. Refresh Tasks to see the waiting row, current workflow, or completed task. For a direct start, choose **Start**, inspect the terms, and select **Approve & start**.


### Work from any repository

Set up Harmony once, then use Codex in any project on the same computer.
Follow these steps in order.

**1. Download Harmony**

Open a terminal and paste:

```bash
git clone https://github.com/norman8823/nl-harmony.git
cd nl-harmony
```

**2. Install it**

In that same terminal, run:

```bash
bash install-local.sh
```

Wait for the installer to finish.

**3. Open Harmony**

Still in the same terminal, paste:

```bash
~/.local/share/harmony/venv/bin/harmony
```

A browser window opens. Click **Tasks** to see your board. Leave this terminal running.

For future launches, the installer also provides the short command `harmony`
in `~/.local/bin`. With that directory on your `PATH`, run this from the same
board directory:

```bash
harmony
```

To open that board from another directory, use:

```bash
harmony --project /path/to/board-project
```

Use the same board directory each time to keep your existing cards. The shortcut
also accepts `--config`, `--port`, and `--no-browser`; `nlh companion` still works.
Existing users should update their checkout and rerun `bash install-local.sh`
to install the shortcut. The installer preserves any existing command named
`harmony` and prints the full executable path if the short name is unavailable.

**4. Open Codex**

Open another terminal in the project you want to work on, then run:

```bash
codex
```

If Codex was already open during installation, close it and open it again.

On the first launch, Codex may show **Hooks need review**. Choose **Review hooks**,
check the **Connecting to Harmony** entry, and approve it. If Harmony is the only
hook listed, **Trust all and continue** also works. Review any other hooks before
trusting them: hooks can run commands outside Codex's sandbox.

This is normally a one-time approval. Ordinary restarts should remember it.

**5. Try your first task**

Type this into Codex:

> Create hello.txt containing "Hello from Harmony", then read it back to check it.

Watch the **Tasks** board. One card should appear, move to **In Progress**, then
**Done** with **Completed by Codex**. Open **Inspect** to see the completion summary.
For a small task, In Progress may only appear briefly.

Keep working normally in Codex. Follow-up messages about the same task reuse its
card. If Codex needs your input, the card moves to **Blocked** until work resumes.
Keep Companion running while you work.

### Define a task before execution

For a genuinely new task, record the scope and the acceptance criteria the user
stated. Use `nlh task start` with `--details`, optional `--in-scope` and
`--out-of-scope`, and repeat `--criterion` for each stated criterion. The MCP
`start_task` equivalent accepts `scope` and `acceptance_criteria`.

Never invent criteria. Without stated criteria, leave the definition incomplete.
Agent-stated definitions are not automatically human-reviewed. For an incomplete
or existing card, submit a separate proposal with `nlh task prepare propose`
(MCP `propose_task_definition`) for the user to review and save.

Intake and definition preparation never authorize execution. Preparation defines
the work; authority to run a managed workflow comes from explicit approval of its
execution offer, including scope and execution terms. The prepared definition and
execution offer can be reviewed together; saving a definition alone grants no
execution permission.

### Set up the full multi-agent workflow

The steps above connect **Codex task tracking** to Companion. To set up the full
**Claude Code + Codex** workflow, open a new Codex session and run:

```text
$harmony-setup
```

The existing Setup wizard starts with “Let's get Claude Code and Codex working together.”
It shows simple connection statuses and a **Copy command** button for `$harmony-setup`;
paths stay under troubleshooting. If Claude Code is unavailable, connect it or choose
**Continue with Codex only** for automatic task tracking, Kanban, and supported
observability. Before a coordinated launch, the skill shows the configured models for
planner, implementer, and reviewer and asks for approval; model substitutions require
explicit consent. See [setup troubleshooting](docs/troubleshooting.md).

Harmony ships with this built-in skill. It guides you through Claude Code setup,
readiness checks, and an optional first multi-agent task. The workflow uses
explicit agent launches and approvals rather than running autonomously.

## Help and guides

- [Troubleshooting](docs/troubleshooting.md)
- [Frequently Asked Questions](docs/faq.md)
- [Claude/Codex workflow guide](harmony/direct-workflow/README.md)
- [CLI command reference](docs/cli-reference.md)

## License

[MIT](LICENSE) · © 2026 NL Intelligence

### About NL Intelligence

NL Intelligence is an independent applied AI lab building practical tools and solutions to solve real-world problems.

Harmony is an open-source project by NL Intelligence.
