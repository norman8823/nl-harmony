# 🤝 Harmony

*by NL Intelligence*

**Local-first orchestration, execution control, task management and observability for coding agents.**

Harmony coordinates Claude Code and OpenAI Codex while retaining their native CLI interfaces, authentication, model settings and permission systems. It adds a persistent task model, bounded execution workflows, independent review, revision-bound approvals, context handoffs and per-run telemetry.

It supports both ordinary interactive coding sessions and managed execution. A developer can use a single provider for task tracking and observability, or combine providers in a structured development workflow. No separate hosted Harmony service is required.

[Product overview](https://norman8823.github.io/nl-harmony/) · [Release v0.1.1rc1](https://github.com/norman8823/nl-harmony/releases/tag/v0.1.1rc1) · [CLI reference](docs/cli-reference.md) · [MIT License](LICENSE)

## Architecture

The design separates the **control plane** (task state, approvals, queue admission and verification) from the **execution plane** (native coding-agent processes and local validation). Model output is evidence to evaluate, not authority to advance a workflow.

```mermaid
flowchart TD
    I["Companion · nlh CLI · agent hooks / MCP"] --> C["Task preparation, approvals & execution queue"]
    C --> W["Claimed workflow worker"]
    W --> P["Claude Code / Codex / local checks"]
    P --> R["Run recorder & verification evidence"]
    R --> S["Local task state and execution history"]
    C <--> S
    S --> I
```

| Layer | Implementation | Responsibility |
| --- | --- | --- |
| Interface | Python CLI, local HTTP server, vanilla JavaScript/CSS | Task intake, queue controls, Observability and Inspect views |
| Agent integration | Native CLI hooks, stdio MCP adapter | Map interactive work to canonical tasks; connect agents to the local board |
| Control plane | Python task preparation, execution and queue services | Resolve task identity, validate readiness, bind approvals, coordinate dispatch |
| Execution plane | Detached workers and native provider subprocesses | Execute an approved role and collect its result |
| Persistence | Local JSON records, JSONL event streams, file locks | Durable checkpoints, claims, workflow graphs, approvals and audit evidence |
| Observability | Provider-specific parsers and local read models | Attribute usage, execution outcomes and available quota without conflating them |

The runtime targets **Python 3.11+ on macOS and Linux**, uses the Python standard library, and has no third-party runtime Python dependencies or frontend build requirement. Git is used for repository identity, checkout state and optional task branches. The provider CLIs are installed separately.

### Operating modes

| Mode | Behavior |
| --- | --- |
| Off | No automatic tracking for the repository |
| Track only | Continue working directly in Claude Code or Codex; Harmony records task lifecycle and supported usage |
| Managed | Explicitly approve a task's execution terms and let Harmony coordinate implementation, validation, review and bounded corrections |

One or both providers can be enabled. Mixed-provider execution assigns distinct roles to Claude and Codex; single-provider managed execution uses separate sessions for implementation and review. Single-provider users do not need a second subscription to benefit from the task board and observability.

## Managed execution

The mixed-provider configuration separates planning, implementation and independent review. The default roles in the example configuration are:

| Role | Provider | Model | Effort |
| --- | --- | --- | --- |
| Implementation | Claude Code | `claude-opus-5-5` | medium |
| Independent review | Codex | `gpt-6.1-sol` | low |
| Correction | Claude Code | `claude-opus-5-5` | medium |

Planning can be performed interactively before approval. The managed worker executes the approved implementation/review contract; it is not an automatic planner or general-purpose model router. Models and supported effort settings are explicitly configurable.

A typical managed task follows this sequence:

1. Define the task's scope and acceptance criteria.
2. Review and approve its execution terms, including validation checks and limits.
3. Launch immediately or add the approved task to the execution queue.
4. Execute implementation, run the relevant checks, and independently review the actual changes.
5. Route actionable findings back to the implementer and repeat validation/review within the approved limits.
6. Record verified completion only when the applicable checks and gates pass.

```mermaid
flowchart TD
    A["Approved task"] --> B["Implementation"]
    B --> C["Validation"]
    C --> D{"Independent review"}
    D -->|Pass| E["Verified completion"]
    D -->|Actionable findings| F["Bounded correction"]
    F --> C
    C -->|Failed check needing correction| F
```

A managed execution approval does not authorize arbitrary additional work, committing, merging or publishing. Scope or execution-setting changes can require a fresh decision. Provider-time and retry limits control admission of subsequent phases; they are not hard termination guarantees for an already-running phase.

### Queue, ownership and recovery

- The execution queue serializes work against a shared checkout. Explicit dependencies determine eligibility; a task's presence on the board does not make it eligible to execute.
- A detached worker owns a claimed workflow through a lock and dispatch token. Worker exit and queue reconciliation use recorded state rather than assuming that a process has finished successfully.
- Queue and board updates use atomic file operations, revision checks and lock ordering to reduce conflicting state changes. Polling or refreshing Companion does not itself grant execution authority.
- The runtime distinguishes code defects, missing evidence, environment failures, transient provider failures, and decisions that require a human. Recovery or correction stays within applicable approval limits; uncertain ownership or exhausted limits stops progression.
- Optional per-task branches and explicitly authorized commit checkpoints support sequential changes without conflating verified completion with permission to publish. Optional read-only investigators are also supported by the direct workflow.

See [workflow documentation](docs/workflow.md) for the queue, validation contracts, recovery, branch handling and completion semantics.

## State and context

Harmony treats a task as a durable object rather than a conversation. A canonical task ID associates the definition, acceptance criteria, checkpoint, workflow graph, execution ledger and captured provider results across sessions.

| Local record | Purpose |
| --- | --- |
| `.workflow/tickets/` | Task identity, scope, acceptance criteria and lifecycle |
| `.workflow/executions/` | Workflow claims, phase history, validation and execution evidence |
| `.workflow/execution-queue/queue.json` | Queue ordering and dispatch state |
| `.direct-runs/` | Per-invocation records and provider event streams |

The checkpoint maintains a compact, revisioned handoff. It records decisions, relevant files, constraints, open questions and evidence references. Automated phase prompts are built deterministically from existing task state and tailored to the role: the reviewer receives the writer's claims as unverified, and correction receives the named findings and remaining approved scope.

Validation is part of the execution contract. Harmony supports configured project checks and evidence freshness assessment, including dependencies on relevant source and test inputs. Passing evidence is reused only when its validity can be established.

The design avoids requiring an agent to reconstruct orchestration state from conversation history. It is intended to reduce unnecessary context and repeated work, but does not claim a measured token or cost reduction across arbitrary workloads.

## Companion

Companion is a loopback-bound browser interface for task management, execution control and observability. It can track multiple local repositories from a single board.

### Tasks

Create and organize tasks, review execution terms, start or queue managed work, inspect blocked workflows and archive completed work. Interactive CLI tasks and verified managed tasks retain distinct completion provenance.

![Harmony Companion task board, Atlas example project](docs/images/atlas-tasks.webp)

### Observability

The recorder captures native provider output and associates it with a task, role, model and invocation. Companion exposes:

- Provider-reported fresh input, cache reads/writes and output tokens, where available.
- Model and role contributions, per-task usage, execution duration and cache reuse.
- Account-wide provider allowance readings with measurement timestamps, where supported.
- Detailed execution cycles, validation results, review findings, recorded approvals and downloadable redacted evidence through Inspect.

![Harmony Companion observability, Atlas example task](docs/images/atlas-observability.webp)

*The screenshots use illustrative project and usage data. Processed tokens are not subscription quota consumed or an actual billing statement. Missing measurements remain unknown, not zero.*

For terminal-based monitoring, `nlh follow` follows existing execution records without starting or stopping work. Inspect reports and the CLI expose the same underlying task evidence.

## Install and start

**Requirements:** macOS or Linux, Python 3.11+, Git, and at least one separately installed coding CLI ([Claude Code](https://code.claude.com/docs/en/overview) or [Codex](https://developers.openai.com/codex/cli/)).

### Agent-assisted installation

Paste the following into Claude Code or Codex on your local machine:

```text
Install Harmony using the instructions at https://norman8823.github.io/nl-harmony/install/0.1.1rc1.md. Ask before making changes, verify installation, and return the local Harmony Companion URL.
```

The [versioned installation guide](docs/install/0.1.1rc1.md) includes manual commands, SHA-256 verification of the published wheel and optional CLI integration. Install into an isolated Python environment; no service account or new API key is required by Harmony itself.

### Work from any repository

Once installed, launch Companion using the executable path provided by your installation:

```bash
harmony --project /path/to/board-project --port 0
```

If the executable is not on your PATH, use the full path to the installed environment's `harmony` entry point. Keep the Companion running.

To enable automatic tracking, use the appropriate integration from that environment:

```bash
nlh skill install
nlh codex install
nlh claude install
```

Install only the integrations you need. These modify the selected provider's local configuration; review the proposed changes and any required hook permissions, and restart existing coding-agent sessions. In Companion Settings, select the repository and **Track only** or **Managed** mode.

### Set up the full multi-agent workflow

Connect both authenticated CLIs and select the mixed-provider configuration in Companion. The bundled Codex setup skill (`$harmony-setup`) can guide setup. Create a task, configure applicable project validation checks, and review the execution offer before approving Start or Queue.

### CLI reference

| Command | Purpose |
| --- | --- |
| `nlh --version` | Installed release |
| `nlh doctor --json --check-auth` | Local readiness and provider authentication diagnostics |
| `nlh task list --all --json` | Existing task records |
| `nlh task readiness --task-id ID` | Read-only execution readiness assessment |
| `nlh inspect ID` | Task graph, checkpoints and execution evidence |
| `nlh follow` | Live read-only execution monitoring |
| `nlh task results --json` | Execution queue results |

Full invocation and configuration details: [CLI reference](docs/cli-reference.md) and [example configuration](examples/harmony.example.json).

## Repository structure

| Path | Responsibility |
| --- | --- |
| [harmony/cli.py](harmony/cli.py) | CLI entry points |
| [harmony/task-board/](harmony/task-board/) | Companion HTTP server, task store and static browser UI |
| [harmony/local_mcp.py](harmony/local_mcp.py) | Local MCP adapter |
| [harmony/task_readiness.py](harmony/task_readiness.py) | Task preparation and readiness checks |
| [harmony/task_execution.py](harmony/task_execution.py) | Execution contracts and workflow coordination |
| [harmony/task_execution_runner.py](harmony/task_execution_runner.py) | Detached execution worker and supervision |
| [harmony/task_queue.py](harmony/task_queue.py) | Queue admission and reconciliation |
| [harmony/phase_context.py](harmony/phase_context.py) | Role-specific context projection |
| [harmony/direct-workflow/](harmony/direct-workflow/) | Recorder, checkpoint, provider usage and direct workflow tooling |

## Design tradeoffs and current limitations

Harmony deliberately delegates coding to native provider CLIs rather than implementing its own inference client or general-purpose agent framework. That keeps the runtime small and uses the user's existing provider setup, but also creates dependencies on CLI behavior, authentication and available telemetry formats.

- This is an early release; interrupted phase handoffs may require manual inspection. Keep the existing state and evidence intact during recovery.
- The queue is serialized for a shared checkout. It is not a distributed scheduler or an unrestricted autonomous agent swarm.
- There is no automatic cross-provider model routing. Configure models and roles explicitly.
- Some provider usage and allowance readings may be missing or stale. Claude's native usage display is not a versioned machine-readable API.
- Local task records are not a centrally hosted multi-user service. Protect project state, logs and credentials; do not commit sensitive local runtime files.
- The runtime uses existing provider permissions and explicit execution/approval contracts. It is not a substitute for sandboxing, access control, or human review of consequential changes.

## Documentation and contributions

- [Architecture and workflow details](docs/workflow.md)
- [CLI reference](docs/cli-reference.md)
- [Direct workflow guide](harmony/direct-workflow/README.md)
- [Companion implementation notes](harmony/task-board/README.md)
- [Troubleshooting and compatibility](docs/troubleshooting.md)
- [FAQ](docs/faq.md)
- [Release notes](RELEASE_NOTES.md)
- [Issues](https://github.com/norman8823/nl-harmony/issues)

For a bug report, include the Harmony version, operating system, provider CLI version, relevant reproduction steps and sanitized diagnostics. Do not attach credentials, personal paths or private project data.

Contributions are welcome. Keep changes scoped, include relevant tests, and preserve the task lifecycle, approval and evidence invariants.

## License

[MIT](LICENSE) · © 2026 NL Intelligence
