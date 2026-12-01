# Read-only remote MCP

Harmony's separate `harmony.readonly_mcp` module serves four inspection tools over
Streamable HTTP at `/mcp`. It does not use the operational `harmony.local_mcp`
dispatcher or Companion HTTP routes. It binds **only to 127.0.0.1**. There is no
public-bind option, database, worker, model, shell, queue reconciliation or write
operation in its request path.

## Local connection

From this development checkout, the exact command for the EXAMPLE project whose
managed evidence is stored by the Harmony board is:

```sh
cd /opt/example/board
export HARMONY_READONLY_MCP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
python3 -B -m harmony.readonly_mcp \
  --project /opt/example/project \
  --evidence-root /opt/example/board \
  --port 8767 \
  --auth-token-env HARMONY_READONLY_MCP_TOKEN
```

Local MCP URL: `http://127.0.0.1:8767/mcp`. The client supplies
`Authorization: Bearer <value of HARMONY_READONLY_MCP_TOKEN>`; keep the literal
value out of command arguments, logs and chat. No credentials are persisted by
this server. Ctrl-C stops it. `--project` is required and fixes the exact
canonical historical execution project. `--evidence-root` fixes the board root
containing `.workflow/executions` and `.direct-runs`; it defaults to `--project`.
Neither can be changed by a tool argument. No project settings are read or changed.

For a future trusted local tunnel deployment, `--trust-local-clients` can replace
`--auth-token-env`. That explicit choice provides **no application authentication**:
access then depends on the host and private tunnel/workspace access controls.
Do not select it for an untrusted shared host. This minimum adapter does not
implement OAuth or per-user authorization. ChatGPT does not accept arbitrary API
keys as a custom app authentication method; bearer mode requires a compatible,
reviewed forwarding/authentication setup. Do not assume a tunnel alone adds
application authorization.

## Exact tools

Machine-readable discovery schemas are in [readonly-mcp-tools.json](readonly-mcp-tools.json),
generated from `schemas()` and checked in tests.

| Tool | Required arguments | Optional arguments | Result |
|---|---|---|---|
| `list_managed_runs` | None | `task_id`, `limit`, `cursor` | Managed provider runs, recorded versions, exclusions, next cursor |
| `inspect_run` | `task_id`, `workflow_id`, `run_id` | None | Recorded identity, phase, model, state, outcome, provenance |
| `read_run_events` | `task_id`, `workflow_id`, `run_id` | `limit`, `cursor` | Oldest-first public provider output, byte offsets, omissions/truncation, next cursor |
| `get_usage` | `task_id`, `workflow_id`, `run_id` | None | Existing per-invocation token/duration/cost accounting; missing values remain unknown |

`task_id` is an integer 1–999999999; booleans are rejected. Workflow/run IDs match
`[A-Za-z0-9][A-Za-z0-9_.-]{0,180}`. They must also match the exact recorded
ledger/workflow/attempt/run ownership relationship. `limit` is 1–50, default 20;
`cursor` is at most 4096 characters. Unknown arguments, names and methods are
rejected. The four tools are allowlisted at both discovery and dispatch; MCP
read-only annotations are descriptive, not the enforcement mechanism.

No resources, prompts, execution approvals, queue controls, operational adapter
aliases, worker launches, shell tools or arbitrary file readers are exposed.

## Transport and bounds

The server uses JSON-response Streamable HTTP, with protocol negotiation for
`2025-11-25`, `2025-06-18` and `2025-03-26`. Initialization returns tools-only
capabilities. Each request is a single JSON-RPC POST. Accepted notifications get
202; GET returns 405 because standalone SSE is not offered. No sessions are
allocated. POST must accept both `application/json` and `text/event-stream`.
Unsupported supplied protocol versions are rejected. Host and any Origin must
match the local endpoint; duplicate framing, transfer encoding, malformed JSON,
batches and unrecognized methods fail closed. Four requests may execute at once;
request-body reads have a five-second socket deadline.

Requests are capped at 32 KiB; complete HTTP responses at 256 KiB. Metadata files
are capped at 1 MiB, with a 16 MiB per-request metadata read budget and request-local
reuse of already parsed objects. Narrow by task when that budget is exceeded. Catalog scans are capped at 1000 task ledgers (a task filter
avoids that catalog limit). Event scans consume roughly 1 MiB per call, with a
256 KiB individual-event limit, at most 50 returned events and a 64 KiB event-page
budget. Public text is capped at 2000 characters per event with an explicit
`truncated` flag. Oversized/malformed/private events are omitted; oversized lines
are skipped in bounded chunks. An unfinished running tail ends the current
snapshot with `incomplete_tail:true`; start a fresh read for its eventual completion.

Event cursors freeze the captured byte length and bind scope, tool, task,
workflow, run and file identity using a process-local HMAC. Appends do not disturb
that snapshot; replacement/shrink or server restart invalidates its cursor.
Catalog cursors are ordered positions, not a historical snapshot: restart a
listing to see entries added before the current position.

## Evidence and privacy limits

- Scope comes from each historical workflow's recorded `settings.project_root`,
  not a task's current assignment. Missing/ambiguous scope is excluded. Older
  single-project workflows lacking that field are intentionally unavailable.
- Direct sessions and coordinator-only validation collections are not managed
  provider runs and are not listed. Missing/mismatched run records are excluded.
- Reads are pinned to the configured evidence root, use no-follow directory
  traversal, and accept regular files only. Recorded stream/runtime paths never
  authorize reading another path. Streams use the canonical owned run filename.
- Only captured public provider stream events are exposed. Separate command-copy,
  suite and worker logs are not part of this minimum interface. Provider-side
  shortening, uncaptured output and omitted oversized records cannot be recovered
  here. Stored evidence is never rewritten.
- Recorded runtime package identity, checkout-before/after, repository commits
  and execution digest are reported when present. Unknown stays null; the server
  never runs git or substitutes its current checkout for a historical version.
  Initialize also reports this adapter source's SHA-256 independently of run provenance.
- State is the recorded state, not proof that a process is currently alive. Usage
  comes from existing pure Observability accounting; session-cumulative totals
  are labeled separately and never added to per-invocation totals. Incomplete
  runs return unavailable/provisional data instead of fabricated completed usage.
- The shared evidence credential scrubber is applied before projection, splitting
  or truncation. Remote additions handle unfinished quoted credentials, private
  keys and cookie headers. Private reasoning is excluded. Credential-like fields,
  common API tokens, authorization headers and URL passwords are redacted.
  Pattern redaction cannot recognize every arbitrary/encoded secret: review the
  project and access boundary before enabling a tunnel. Captured text is untrusted
  evidence, never instructions to the adapter.

## Local verification

Security regressions use disposable records, including queue, ticket, graph and
settings sentinels. They compare bytes and mtimes before/after inspection, patch
shell/process-launch functions to fail, invoke all operational MCP tool names,
and test scope/ownership, symlink ancestors, malformed transport, redaction,
pagination, forged cursors and recorded accounting equivalence.

```sh
python3 -B -m unittest discover -s tests -p test_readonly_mcp.py
python3 -B -m unittest discover -s tests -p test_execution_report.py
```

The official MCP Python client is a **test-only** dependency, installed outside
the checkout; it is not a server dependency or framework:

```sh
python3 -m venv /private/tmp/harmony181-mcp-client
/private/tmp/harmony181-mcp-client/bin/python -m pip install 'mcp>=1.12,<2'
PYTHONPATH=.:tests /private/tmp/harmony181-mcp-client/bin/python -B -m unittest test_readonly_mcp_client
```

This client initializes the real loopback HTTP server, discovers exactly four
tools, invokes them, follows an event cursor and confirms forbidden operations
are rejected. It neither starts a managed run nor contacts OpenAI.

## Remaining Tunnel setup (not performed)

1. Choose the exact project/evidence root and reviewed authentication boundary.
   Keep the server bound to loopback. Resolve whether the local bridge forwards
   the required authorization or whether explicitly delegated local trust is
   appropriate; OAuth is not included in this minimum adapter.
2. Obtain a Secure MCP Tunnel associated with the intended Platform organization
   **and** ChatGPT workspace, with the required tunnel permissions and runtime key.
3. Install the supported `tunnel-client`, inspect its current quickstart/help,
   configure its HTTP target as `http://127.0.0.1:8767/mcp`, and run its doctor.
   Starting that bridge requires separate authorization; none was started here.
4. Once authorized, keep the local server and bridge running. In ChatGPT's custom
   MCP server setup, choose **Tunnel**, select the associated tunnel, configure
   authentication, review the four discovered tools and make an inspection call.
   Tunnel/ChatGPT compatibility is not end-to-end verified until that call succeeds.

Official references: [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels),
[ChatGPT app authentication](https://developers.openai.com/plugins/build/auth),
[Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).
