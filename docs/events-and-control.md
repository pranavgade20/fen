# Event and control contract, version 1

Audit files are UTF-8 JSONL, one complete event per line, named by UTC day. Files are append-only from the application's perspective, not cryptographically tamper-proof. Host root and the gateway remain trusted. A future dashboard should read this volume read-only and must not receive gateway secrets or the Docker socket.

Common fields:

| Field | Meaning |
| --- | --- |
| `schema_version` | Currently `1` |
| `time` | Unix timestamp, seconds with fractional precision |
| `flow_id` | mitmproxy flow ID; joins request, response and completion events |
| `run_id` | Unique invocation ID; `null` for shared services or unknown clients |
| `tool` | `codex` or `claude`; `null` for shared services |
| `role` | `agent`, `browser`, `service`, or null |
| `source` | Source container IP |
| `event` | Event type |

Event types:

* `connect`: TLS CONNECT hostname and port. Inner HTTP requests have separate flow IDs.
* `request`: `lane` (`network`, `inference`, `mcp`), `method`, redacted `url`, and redacted `headers`.
* `response_headers`: `status`, original redacted `url`, upstream `route` and redacted `headers`.
* `complete`: status after a completed HTTP response.
* `denied`: policy/authentication failure and `reason`.
* `terminated`: an active flow killed by the asynchronous policy watcher.
* `error`: upstream transport failure; deliberately omits exception text that might contain secrets.
* `websocket_end`: end of an upgraded connection. WebSocket bodies are not logged.

Headers are ordered `[name, value]` pairs so duplicate headers survive. Query parameter names survive but every query value becomes `[REDACTED]`. Sensitive-header names use a conservative credential-related pattern. URL paths, arbitrary header values, and resource names may contain private information.

MCP routing rewrites a request's destination after its incoming audit event. `response_headers.route` records the upstream hostname. The gateway does not parse request bodies, so a `/mcp/gmail` event does not name the specific tool or include its arguments. Shared service outbound requests cannot yet be correlated reliably to the originating run.

## Policy

`/var/lib/fen/control/policy.json` is mounted read-only into the gateway:

```json
{
  "schema_version": 1,
  "blocked_runs": ["20261020-120000-example"],
  "blocked_hosts": ["example.com"]
}
```

Blocked hosts match the exact lowercase hostname and subdomains. A blocked run includes its agent and browser. The gateway checks each request synchronously and checks active HTTP/WebSocket flows approximately every 250 ms. Missing/malformed policy or an audit failure terminates the gateway; Docker restarts it, and no alternate network route opens.

Trusted writers must take an exclusive `flock` on `control/.policy.lock`, preserve fields they do not manage, write valid JSON to a new file in that directory, and atomically rename it onto `policy.json`. Make the resulting file readable by gateway UID 1000. The host commands and example monitor follow this convention. Do not truncate the live policy file in place.

Policy is the only capability an async monitor needs to change network access. Run monitors as separate trusted processes or containers with read-only events, writable control, no Docker socket and no general network. A monitor is powerful: it can also remove blocks. If multiple monitors need independent permissions, add an arbiter rather than giving each unrestricted access to this file.

This policy interface controls onward network traffic, not CPU execution or filesystem writes. `fen stop RUN_ID` is a separate trusted host action that removes the agent and its browser. Already-delivered bytes cannot be withdrawn. Current blocking is run/host based; path-specific allow/deny rules and content inspection are future work.

Shared MCP services may finish operations that were dispatched before a run was blocked. Their downstream calls carry the service identity, not the originating run identity.

## Agent management

`fen ls`, `fen read RUN_ID`, `fen write RUN_ID`, and `fen kill RUN_ID` operate
on the host's registered runs. `kill` stops the launcher before removing the
agent and browser, while preserving artifacts. `stop` remains available for
existing administrative scripts.

`fen manage codex|claude` explicitly grants an agent management access over all
Fen runs for the configured operator account. A per-manager Unix socket is
mounted at `/run/fen-management/fen.sock`; ordinary workers receive an empty
directory at this mount point. The host controller accepts only list, start,
read, write, and kill requests. Worker startup accepts workspace paths beneath
the manager's `/workspace` and maps them to the host after validation. It cannot
start another manager or change credentials, policy, Docker configuration, or
arbitrary host mounts.

Terminal operations run as the operator through tmux or screen, with bounded
text input and serialized operations per run. Reading returns a snapshot of
terminal text and scrollback; writing pastes text and submits Enter. These
operations do not infer whether an agent is idle or whether a task completed.
The manager socket is removed when its launcher exits; workers it started have
independent launchers and remain running.
