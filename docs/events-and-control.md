# Event and control contract, version 1

Audit files are UTF-8 JSONL, one complete event per line, named by UTC day. Files are append-only from the application's perspective, not cryptographically tamper-proof. Host root and the gateway remain trusted. The dashboard reads these logs through a read-only collector and receives neither gateway secrets nor the Docker socket.

Common fields:

| Field | Meaning |
| --- | --- |
| `schema_version` | Currently `1` |
| `time` | Unix timestamp, seconds with fractional precision |
| `flow_id` | mitmproxy flow ID; joins request, response and completion events |
| `run_id` | Unique invocation ID; `null` for shared services or unknown clients |
| `tool` | `codex`, `claude`, `opencode` or `antigravity`; `null` for shared services |
| `role` | `agent`, `browser`, `service`, or null |
| `source` | Source container IP |
| `event` | Event type |

Event types:

* `connect`: TLS CONNECT hostname and port. Inner HTTP requests have separate flow IDs. SSH relay connections carry `lane: ssh`, and their `flow_id` is the tunnel's own.
* `request`: `lane` (`network`, `inference`, `mcp`), `method`, redacted `url`, redacted `headers`, and `llm` (`responses`, `chat`, `messages`, or null).
* `response_headers`: `status`, original redacted `url`, upstream `route` and redacted `headers`.
* `complete`: status after a completed HTTP response.
* `denied`: policy/authentication failure and `reason`.
* `terminated`: an active flow killed by the asynchronous policy watcher.
* `error`: upstream transport failure; deliberately omits exception text that might contain secrets.
* `websocket_end`: end of an upgraded connection.
* `tunnel_end`: end of an SSH tunnel, with bytes `sent` and `received` and its `duration` in seconds. A tunnel cut by a dropped grant or policy ends with `terminated` instead.
* `llm_start`: a model call on a Responses WebSocket, with a distinct `call_id`, method `WS`, and `transport: websocket`. Handshakes and `generate: false` warmups do not create calls.
* `llm_update`: model, cumulative server `usage`, and completion/error `result` when available. HTTP `call_id` equals `flow_id`; WebSocket turns append a sequence number. Events retain the underlying network `flow_id` for correlation.

Headers are ordered `[name, value]` pairs so duplicate headers survive. Query parameter names survive but every query value becomes `[REDACTED]`. Sensitive-header names use a conservative credential-related pattern. URL paths, arbitrary header values, and resource names may contain private information.

MCP routing rewrites a request's destination after its incoming audit event. `response_headers.route` records the upstream hostname. The gateway does not parse MCP request bodies, so a `/mcp/gmail` event does not name the specific tool or include its arguments. Shared service outbound requests cannot yet be correlated reliably to the originating run.

## Policy

`/var/lib/fen/control/policy.json` is mounted read-only into the gateway:

```json
{
  "schema_version": 1,
  "blocked_runs": ["20261020-120000-example"],
  "blocked_hosts": ["example.com"]
}
```

Blocked hosts match the exact lowercase hostname and subdomains. A blocked run includes its agent and browser. The gateway checks each request synchronously and checks active HTTP/WebSocket flows and SSH tunnels approximately every 250 ms. Missing/malformed policy or an audit failure terminates the gateway; Docker restarts it, and no alternate network route opens.

Trusted writers must take an exclusive `flock` on `control/.policy.lock`, preserve fields they do not manage, write valid JSON to a new file in that directory, and atomically rename it onto `policy.json`. Make the resulting file readable by gateway UID 1000. The host commands and example monitor follow this convention. Do not truncate the live policy file in place.

Policy is the only capability an async monitor needs to change network access. Run monitors as separate trusted processes or containers with read-only events, writable control, no Docker socket and no general network. A monitor is powerful: it can also remove blocks. If multiple monitors need independent permissions, add an arbiter rather than giving each unrestricted access to this file.

This policy interface controls onward network traffic, not CPU execution or filesystem writes. `fen stop RUN_ID` is a separate trusted host action that removes the agent and its browser. Already-delivered bytes cannot be withdrawn. Current blocking is run/host based; path-specific allow/deny rules and content inspection are future work.

Shared MCP services may finish operations that were dispatched before a run was blocked. Their downstream calls carry the service identity, not the originating run identity.

## Agent management

`fen ls`, `fen read RUN_ID`, `fen write RUN_ID`, `fen patch`, and `fen kill RUN_ID` operate
on the host's registered runs. `kill` stops the launcher before removing the
agent and browser, while preserving saved MCP results. `stop` remains available for
existing administrative scripts.

`fen manage codex|claude|opencode` grants read/write access to all Fen runs for the
configured operator account. Its `fen_agents` MCP has exactly two tools:
`read` (omit `run_id` to list agents, otherwise capture terminal text) and
`write` (paste text and submit Enter). The container's `fen read` and `fen write`
commands use the same requests.

A per-manager Unix socket is mounted at `/run/fen-management/fen.sock`; ordinary
workers receive an empty directory. The host dispatcher rejects all other
operations and unexpected fields, including raw requests to start/kill agents,
patch capabilities, or register MCPs. Management authority does not include
adding Docker. Host operators retain the full CLI. Explicit host-authorized
Docker access provides broader authority independently of this socket.

Custom MCP definitions live in the operator's `~/.fen/mcp.json` as an
`mcpServers` object. `fen mcp add` edits it without sudo and does not enable a
provider by default. `add --transport http NAME URL` and `add NAME --url URL`
accept the Claude and Codex setup conventions; stdio uses `add NAME -- COMMAND`.
`list`, `get`, `remove`, and `add-json` operate on this same catalog. Read-only
commands do not contact MCP servers. Plain output masks header/environment
values; JSON output contains the full saved configuration.
`--add mcp:NAME` selects it for a run. Configuration writes
use a lock and atomic replacement, with mode 0600. The catalog is not mounted
into agents. Each run has a private `custom-mcps.json` snapshot outside its
container mounts; it is deleted on run cleanup. Registry/listing records carry
names, never custom header credentials. HTTP definitions become per-run gateway
routes with header injection after authentication; private destinations remain
blocked. Only selected stdio commands, arguments, and environment values are
copied into the agent's read-only configuration mount.
Removing a catalog entry does not revoke an existing run: its snapshot remains
usable across unrelated capability patches. Use `fen patch --drop mcp:NAME`
to revoke that run's grant. A removed definition cannot be granted to new runs.

Custom stdio MCPs run inside the agent under its ordinary permissions. Native
clients use a transparent wrapper that stops the process group when the grant
is dropped or its definition changes. The stable Fen MCP bridge provides
`list_tools` and `call_tool` for live additions, with a bounded 120-second stdio
request timeout. Its discovery client advertises no sampling or roots support;
native stdio connections preserve the client's full protocol exchanges. Stdio
grants are process/configuration controls within the agent, not a separate
filesystem or credential security boundary.

Each new run has a host-only `runs/RUN_ID/control.sock` for synchronous capability
patches. It is outside all container mounts. Updates serialize through the run's
controller and the registry lock, and update the per-run client configuration
and gateway grant list. `mcp:NAME` drops also terminate active MCP streams on the
next policy check; already-dispatched service operations may still complete.
The stable `fen` MCP discovery/call bridge reads the current grant list on every
call, allowing live additions in clients that cache native tool catalogs.

The optional Docker socket is a per-run relay in the read-only config mount,
owned by the agent UID with mode 0600. Dropping Docker closes the listener and every
existing relay connection. The optional GitHub token is a separate mode-0600
file, never part of registry records, Docker environment variables, or command
arguments. The `gh` wrapper reads it for each invocation; the Git credential
helper uses the same wrapper. Dropping a grant cannot revoke copied credentials
or undo host actions already performed through Docker.

An `ssh:NAME` grant is resolved once with the operator's `ssh -G NAME` and
stored in the run record as host, port, user and key paths; the gateway grant
list names each `HOST:PORT`. Its port joins the firewall's `ssh_ports` set,
which keeps ports added while Fen is running until the next firewall reload.
The run's own `ssh-agent` runs on the host (in a helper container inside
Docker Desktop's VM on macOS), holding Fen's key and the private keys the
grants' configuration names. Keys are read on the host and loaded over stdin;
the agent is served through a relay at `ssh-agent.sock`, owned by the agent UID with
mode 0600. The run's config mount holds only public keys, a generated
`ssh_config` with each grant's `Host` block, and a `known_hosts` with granted
hosts' pinned keys. Dropping the last `ssh:` grant stops the agent and relay;
dropping any one unloads its keys and closes its tunnels on the next policy check.
The `ssh` capability sets `ssh_any` on the run's gateway entry, so the relay
admits any public `HOST:PORT`, and adds the range 1-65535 to `ssh_ports`. Its
generated `ssh_config` ends with a `Host *` block using `accept-new` and the
shared home's `~/.ssh/known_hosts`.

Terminal operations run as the operator through tmux or screen, with bounded
text input and serialized operations per run. Reading returns a snapshot of
terminal text and scrollback; writing pastes text and submits Enter. These
operations do not infer whether an agent is idle or whether a task completed.
The manager socket is removed when its launcher exits; other agents remain running.
Restart existing managers after updating: their running host controller retains
the previous dispatcher until restarted.

## Dashboard

`fen dashboard` is an unprivileged curses UI. Its internal `dashboard --stream`
collector reads only the registry and audit files, emitting snapshots once per
second over a pipe. The UI can send a call ID over the collector's input pipe
to read that call's captured payload; IDs cannot specify arbitrary paths and
symlink capture files/directories are rejected. Only that exact collector invocation is added to the
operator's passwordless sudo commands; the UI has no command execution controls.

For Summary and LLM Calls, the collector tails the two newest daily JSONL
files starting within the last 2 MiB of each. It reads at most 4 MiB per
refresh and retains up to 1,000 recent flows for these tabs.

Opening Network sends a boolean history request over the existing pipe.
Between snapshots the collector sends batches of network event fields,
reading every daily JSONL file from the beginning and then following new
appends. The unprivileged UI joins the batches in a private temporary SQLite
database, searches the redacted metadata locally and fetches only the rows
needed for display. The index lasts for the dashboard session. Search text
stays in the UI and the collector accepts no file paths or SQL.

Both readers retry incomplete appended lines and count and skip malformed
or oversized lines. Requests and lifecycle events are joined by `flow_id`.
Completed HTTP responses do not overwrite denied/error states.
Successful CONNECT events are omitted from request tables to avoid counting
TLS setup as another HTTP request; rejected CONNECTs remain visible.

The LLM Calls tab uses an exact generation-endpoint allowlist, independently
of the broader `inference` lane. Older logs use the same allowlist to classify
POST requests; health, auth, model listing and token counting are excluded.
WebSocket model turns appear individually here; their HTTP handshake remains
in Network. Network includes every lane. Shared services retain their service
identity without attributing their requests to a particular run.

Model payloads are stored in `events/llm/CALL_ID.json`, with mode 0600. These
files contain request JSON, generated text/tool calls, model, server-reported
token usage and capture notes. They are updated atomically during streaming
and read only on demand by the collector. Prompts and output are private
content; headers and query values still receive their usual redactions.
Body capture forwards the original HTTP chunks and WebSocket messages unchanged.
Request copies (encoded and decoded) and output text are each limited to 1 MiB;
large SSE events are skipped with a note and decoding stops after 64 MiB per
response. Unsupported content encodings and truncation are explicit in details.
Usage fields are cumulative counters, not a sum of token-count updates. Missing
counts remain unknown. No per-token IDs or costs are inferred.

New calls receive payload capture after the gateway update. Existing audit
records cannot recover old prompts/output. Retention of daily JSONL files and
per-call JSON files is an operator decision. Terminal control characters in
captured content are displayed as text, never executed.

## Permission approver

`fen run --auto --approver PATH claude` starts Claude in auto permission mode with a PermissionRequest hook
(`images/permission.py`, registered by `images/auto-settings.json`). The hook connects to a per-run socket mounted at
`/run/fen-approval/fen.sock`; the host side lives in the run's launcher (`approval_server`), outside every container
mount. Runs without an approver get an empty directory, and the hook prints nothing.

For each prompt the launcher opens `PATH`, which must be a Unix socket owned by the operator or root, writes one JSON line
and reads one JSON line:

```json
{"type": "permission_request", "run_id": "20261020-120000-example", "account": "alice", "workspace": "/home/agent/w",
 "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}, "cwd": "/workspace", "session_id": "...", "permission_mode": "auto"}
```

```json
{"behavior": "allow", "updatedInput": {"command": "rm -rf build/cache"}}
{"behavior": "deny", "message": "Ask in the thread first", "interrupt": false}
```

Only `tool_name`, `tool_input`, `mcp_server`, `session_id`, `cwd` and `permission_mode` leave the container; Claude's
`permission_suggestions` do not. Answers may carry only `behavior`, `message` and `interrupt` (deny) or `updatedInput`
(allow); permission updates such as rule or mode changes are never applied, so an approver can't switch a run to bypass
mode. Requests are answered concurrently and may wait up to an hour (the hook's timeout). If the approver is missing,
times out or answers invalid JSON, the request is denied and Claude sees why. Claude's deny rules still apply to an
allowed request.

## MCP tool confirmation

A route in `gateway.json` can list `confirm_tools` (set in `scripts/fen.py`; currently `gmail`: `drive_trash_file` and `drive_trash_files`; `missive`: `create_shared_labels`; `slack`: every write tool, i.e. `post_message`, `add_reaction`, `add_reactions`, `upload_file`, `create_channel`, `set_channel_details` and `invite_to_channel`).
For those tools the gateway buffers the JSON-RPC body and, before forwarding a `tools/call` (and before adding the MCP's
credential), asks the run's approver through a second per-run socket the launcher serves at
`$FEN_STATE/approvals/<run_id>.sock` (mounted read-only into the gateway at `/approvals`). The request uses the same
protocol as the hook, with `"tool_name": "mcp__<mcp>__<tool>"`, the call's arguments as `tool_input`, `"mcp_server"`
and `"permission_mode": "mcp_confirmation"`. Because the check runs in the gateway, an agent can't skip it by calling the
MCP route directly.

On `allow` the call is forwarded unchanged (`updatedInput` is ignored). On `deny`, a missing approver, an approver error,
a timeout (about an hour), a non-JSON body or a JSON-RPC batch containing such a call, the MCP never receives it: the
agent gets a tool error (or HTTP 400). Each decision is logged as an `mcp_confirmation` event with the run, MCP, tool and
outcome.

### Browser secrets

`$FEN_STATE/secrets/browser.env` (dotenv, in the gateway's `/secrets`) holds passwords for browser logins. Browsers and agents
can't read it. The gateway buffers every browser (`playwright`, `playwright_N`) `tools/call`, removes the optional
`reason` argument (the agent's bridge adds it to every browser tool), and looks for secret **names** in the arguments:

* Only `browser_type` (`text`) and `browser_fill_form` (a field's `value`) may use a secret. Any other tool that mentions
  a name is refused with a tool error.
* Without a non-empty `reason`, the call is refused with a tool error asking for one.
* Otherwise the approver is asked with `"permission_mode": "browser_secret"` and `tool_input` =
  `{"reason", "secrets_used", ...the arguments}`, which still hold the name, not the value. On allow, the gateway replaces
  a `text` or field `value` that is exactly a secret's name with the value and forwards the call. On deny, no approver,
  or a timeout, the browser never receives the call. The event is logged as `mcp_confirmation` with `secrets` (names).

Browser responses are streamed through a filter that replaces each value (raw, JSON-escaped, JS single-quote-escaped and
URL-encoded) with `<secret>NAME</secret>`, holding back a short tail so a value split across chunks is still caught;
`accept-encoding` is dropped on browser requests so responses stay uncompressed. The threat model is accidental or
prompt-injected disclosure outside an approved login: once a login is allowed the value is in the page, and code the agent
runs there (`browser_evaluate`, `browser_run_code_unsafe`) could read or transform it until the page moves on.

## Scheduling through the approver

Runs with an approver get a `schedule` tool on the `fen` MCP (`images/mcp.py`), so an agent can propose a task for a
later run: `prompt`, plus either `at` (one ISO 8601 date-time with an offset) or `every` (`daily`, `weekdays`, `weekly`)
with `time`, `timezone` and, for weekly, `weekday`. Fen keeps no schedule and starts nothing by itself. The tool sends
the proposal over the hook's socket as a permission request, and whoever approves it owns the timer and the later run:

```json
{"type": "permission_request", "run_id": "20261020-120000-example", "tool_name": "mcp__fen__schedule", "mcp_server": "fen",
 "permission_mode": "schedule", "tool_input": {"prompt": "Check that PR 12 merged", "at": "2026-12-22T15:00:00+00:00"}}
```

```json
{"behavior": "allow", "updatedInput": {"id": 7, "prompt": "Check that PR 12 merged", "at": "2026-12-22T15:00:00+00:00"}}
{"behavior": "deny", "message": "at is in the past"}
```

An approver that takes the schedule on validates it, asks its person, saves it and answers `allow` with what it saved as
`updatedInput`; the agent sees that as the tool's result. `allow` without `updatedInput` means the approver knows
nothing about scheduling, and the tool reports that nothing was scheduled. Only requests with
`"permission_mode": "schedule"` are proposals: Claude's own auto-mode prompt about calling the tool arrives first with
its usual mode, and an approver can allow that one without asking, since the tool then asks itself. The call waits as
long as any permission prompt (about an hour). Runs without an approver are not offered the tool.
