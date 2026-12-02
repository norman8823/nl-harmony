# 🤝 Harmony

*by NL Intelligence*

**Local-first orchestration, execution control, task management and observability for Claude Code and OpenAI Codex.**

Harmony adds a persistent task model and deterministic workflow coordination to native coding-agent CLIs. Developers can track ordinary interactive sessions or approve managed work that uses distinct implementation and independent review roles.

[Product overview](https://norman8823.github.io/nl-harmony/) · [Release v0.1.1rc2](https://github.com/norman8823/nl-harmony/releases/tag/v0.1.1rc2) · [MIT License](LICENSE)

## Install and start

Requires macOS or Linux, Python 3.11+, Git, and at least one installed and authenticated coding CLI.

### Agent-assisted installation

Paste into Claude Code or Codex:

```text
Install Harmony using the instructions at https://norman8823.github.io/nl-harmony/install/0.1.1rc2.md. Ask before making changes, verify installation, and return the local Harmony Companion URL.
```

The [versioned installation guide](docs/install/0.1.1rc2.md) also includes manual commands and wheel checksum verification.

### Work from any repository

Launch the installed `harmony` executable with `--project /path/to/board-project`. Keep Companion running, install the relevant provider integration as documented in the installation guide, review hook permissions, and restart your coding-agent session. Select **Track only** or **Managed** for each repository in Settings.

## System architecture

Python 3.11+ (standard library), vanilla JavaScript/CSS, local HTTP, stdio MCP, Git and native provider CLIs. No third-party runtime Python dependencies, frontend build or hosted Harmony service required.

| Component | Design |
| --- | --- |
| [Companion](harmony/task-board/) | Loopback HTTP server and browser UI; task board, approvals, Inspect and observability |
| [Agent adapter](harmony/local_mcp.py) | Native CLI hooks and local MCP integration for task intake and updates |
| [Execution services](harmony/task_execution.py) | Shared readiness, approval contracts, workflow state and completion checks |
| [Queue](harmony/task_queue.py) | Serial admission against a shared checkout, dependencies and recovery |
| [Worker](harmony/task_execution_runner.py) | Detached execution of native provider processes and project checks |
| [Phase context](harmony/phase_context.py) | Deterministic role-specific handoffs from existing task state and evidence |

State and approvals are separate from model output. Local JSON/JSONL records, atomic writes, revision checks and file locks provide persistent task identity and execution history. Provider CLI authentication and permissions are retained.

## Managed execution

```mermaid
flowchart TD
    A["Approved task"] --> B["Claude: Implement"]
    B --> C["Validation"]
    C --> D{"Codex: Independent review"}
    D -->|Pass| E["Verified completion"]
    D -->|Findings| F["Claude: Bounded correction"]
    F --> C
```

The mixed-provider workflow assigns Claude implementation and corrections, with Codex performing independent review. Planning can take place before approval. Models and supported effort settings are configurable.

- **Task contracts:** Scope, acceptance criteria, checks and execution limits are reviewed before dispatch.
- **Queue:** Approved tasks can run sequentially, respecting explicit dependencies and checkout ownership.
- **Verification:** Structured findings drive bounded corrections; completion requires applicable validation and review evidence.
- **Recovery:** Distinguishes provider or environment failures from code defects and decisions requiring a human.
- **Authorization:** Execution approval does not grant permission to commit, merge or publish.

Optional per-task branches and read-only investigators are supported. See the [workflow guide](docs/workflow.md).

### Operating modes

| Mode | Behavior |
| --- | --- |
| Off | Disable automatic tracking for a repository. |
| Track only | Work directly in Claude Code or Codex while Harmony tracks tasks, progress and supported usage. |
| Managed | Coordinate explicitly approved implementation, validation, independent review and corrections. |

### Using one provider

Harmony does not require two subscriptions. In Companion Settings, enable your preferred provider and choose **Track only** or **Managed** for the repository. Managed execution uses separate sessions for implementation and review when only one provider is enabled.

| Capability | Codex only | Claude Code only |
| --- | --- | --- |
| Automatic task tracking and Kanban | Supported | Supported |
| Persistent task context | Supported | Supported |
| Recorded task-level token usage | When available | When available |
| Weekly allowance | Native Codex interface | Periodic native CLI `/usage` check |
| Managed execution | Supported | Supported |

To enable tracking, install the appropriate integration from the Harmony environment (`nlh codex install` or `nlh claude install`), review any required hook permissions and restart the coding-agent session. Open a repository in your agent and select **Track only** in Companion Settings.

Claude's allowance readings depend on its native CLI output rather than a versioned usage API, so readings may be delayed or unavailable. Missing measurements remain unknown.


### Set up the full multi-agent workflow

Connect both authenticated provider CLIs, select Managed for your project, configure validation and review a task's execution offer. The bundled Codex setup skill (`$harmony-setup`) provides guided setup.

## Companion

### Tasks

A persistent Kanban board across local repositories with task preparation, execution queue, approvals, dependencies, blockers and lifecycle history.

![Harmony Companion task board, Atlas example project](docs/images/atlas-tasks.webp)

### Observability

Provider-reported usage attributed to task, invocation, model and role. Includes fresh input, cache reads/writes, output, elapsed time, available account-wide allowances and Inspect reports for validation, review and corrections.

![Harmony Companion observability, Atlas example task](docs/images/atlas-observability.webp)

*Illustrative project and usage data. Unknown readings remain unknown; token counts do not represent actual billing or subscription quota consumed.*

## Durable state and context

Canonical task IDs link scope, acceptance criteria, checkpoints, workflow graphs and run evidence across sessions. Phase prompts are constructed from these records rather than requiring agents to reconstruct orchestration state from conversation history. Writers receive task constraints, reviewers receive explicitly unverified implementation claims, and corrections receive actionable findings.

- `.workflow/`: task state, approvals, execution and validation evidence.
- `.direct-runs/`: per-invocation records and provider event streams.

Keep local runtime data and credentials out of version control.

## CLI

| Command | Purpose |
| --- | --- |
| `nlh doctor --json --check-auth` | Setup and authentication readiness |
| `nlh task list --all --json` | Existing tasks |
| `nlh task readiness --task-id ID` | Execution readiness |
| `nlh inspect ID` | Task graph and evidence |
| `nlh follow` | Live execution monitoring |
| `nlh task results --json` | Queue session outcomes |

## Boundaries

Harmony is an early release, not a distributed scheduler or model router. Queue execution is serialized for a shared checkout; provider time limits govern admission of later phases, not hard termination. Interrupted handoffs can require manual inspection. Provider telemetry can be incomplete or stale. No universal token or cost savings are claimed.

## Documentation

- [Workflow guide](docs/workflow.md) · [CLI reference](docs/cli-reference.md) · [Example configuration](examples/harmony.example.json)
- [Troubleshooting](docs/troubleshooting.md) · [FAQ](docs/faq.md) · [Release notes](RELEASE_NOTES.md)
- [Issues and contributions](https://github.com/norman8823/nl-harmony/issues): include version, relevant reproduction steps and sanitized evidence.

[MIT](LICENSE) · © 2026 NL Intelligence
