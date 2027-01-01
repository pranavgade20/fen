# Fen

Disposable Claude Code, Codex, OpenCode and Antigravity CLI containers, with an optional browser per run and a shared, audited HTTP(S) gateway.

If you want to use Fen from Slack, set up [Slack Bot for Fen](https://github.com/pranavgade20/slack-bot).
Mention the bot to start a Claude Code session for that thread. You can reply
and approve tool requests directly in Slack.

![How Fen works. The controller starts a sandbox for each agent run and sets rules on a shared gateway. The gateway proxies web traffic, routes MCP calls to the browser and services, relays approved SSH connections, and logs requests and decisions.](docs/fen-architecture.png)

By default, the sandbox can reach the internet only through the [gateway](#network-boundary).
The browser and Fen’s containerized [MCP servers](#mcps) also use its proxy for outbound requests.

## Quick start

On [Linux or macOS](#install-and-update), run this as your usual user.

```sh
git clone https://github.com/pranavgade20/fen.git && bash fen/install.sh
```

Use **↑/↓** to move, **Space** to check or uncheck agents and integrations,
and **Enter** to install. Press **Q** to cancel. The gateway and firewall are
always included. You can change your choices later with `fen update --select`.

From a project directory, start one of the agents you selected. Use your own
[agent account](#install-and-update) to sign in.

```sh
cd ~/projects/my-project
fen run codex
fen run claude
fen run opencode
fen run antigravity
```

Each invocation runs `docker compose run --rm`, mounts the current directory at `/workspace`, starts its own Playwright MCP browser if enabled, and removes the run containers on exit. The browser runs only while the run holds `mcp:playwright`; `fen run -d mcp:playwright` starts no browser, and `fen patch` starts or removes it live. Login state persists in the directories below. Runs share the same CLI account; they do not share browser sessions.

Interactive runs start in a named **tmux** session, falling back to **screen**
when tmux is unavailable. Disconnecting SSH or detaching leaves the agent and
its browser running. After reconnecting to the same server as the same account:

```sh
fen ls                       # List active agents and their run IDs
fen resume                   # List sessions with their numbers
fen resume 1                 # Reattach to session 1
fen resume RUN_ID            # Reattach to a particular agent
```

Detach with **Ctrl-b, then d** in tmux, or **Ctrl-a, then d** in screen.
Resuming detaches any previous terminal still attached to that session.
Exiting the agent normally ends the run and cleans up its containers. Sessions
survive connection loss, but not a server reboot. All commands use the same run
IDs shown by `fen ls`.
Session numbers follow the current list and can change as sessions end; run IDs
remain stable.

Piped/scripted runs stay in the foreground and preserve their exit status.
Use `fen run --foreground codex` to opt out explicitly, including when managing
your own terminal session. If neither multiplexer is installed, interactive
runs fail with installation guidance.

## Manage agents

```sh
fen run --detach codex       # Start a worker in the background; print its ID
fen ls
fen ls --json                # Machine-readable list
fen read RUN_ID              # Last 200 lines of terminal text
fen read RUN_ID --lines 50
fen write RUN_ID "Run the tests and fix any failures"
cat task.txt | fen write RUN_ID
fen kill RUN_ID              # Stop the agent and its browser; keep saved MCP results
fen vnc 1                    # View and control session 1's browser in noVNC
fen vnc RUN_ID               # Or name the run
fen vnc 1 playwright_2       # A run's second browser
fen forward 1 3000           # Open session 1's port 3000 at http://localhost:3000
fen forward RUN_ID 3000 --local-port 8080

fen manage codex             # Or: fen manage claude
```

`write` sends literal text and submits Enter. `read` returns a terminal snapshot
and available scrollback, including the agent's terminal UI; it is not a
structured conversation transcript. Successful input delivery does not mean
the agent has finished, or was ready to accept a prompt. Inspect its terminal
before writing. Detached startup is asynchronous, so a new run may take a
moment to appear in `ls` and become ready. Foreground runs without a multiplexer
appear in `ls` and can be killed, but cannot be read, written to, or reattached.

`vnc` serves noVNC on a free loopback port (or `--port`) and prints a URL
carrying a one-time token; on macOS it also opens the URL. Each viewer is a
`docker exec` stream to x11vnc, which starts on first use and listens only on a
Unix socket inside the browser container, so no network path or firewall rule
is added. Sessions are numbered as in `fen resume`. Run one `fen vnc` per agent to watch several at once; several viewers
can share one browser. On a remote host, forward the port with `ssh -L`.

`forward` listens on a loopback port (the same port by default, or
`--local-port`; 0 picks a free one) and carries each connection to that port
inside the agent container, the same way: one `docker exec` stream per
connection, with no published port or firewall rule. The server inside can bind
to `127.0.0.1` or all interfaces. If nothing is listening there, the connection
closes and `fen` prints the error. Ports below 1024 usually need `--local-port`.

`ls` reports Docker's actual container state. A registry entry whose launcher
has died and whose container is gone is marked `stale`; clean it up with
`fen kill RUN_ID` or `sudo fen gc`. Docker query failures are reported as errors.
`ls --json` also includes the current capabilities and whether the launcher is alive.

`manage` starts the same isolated agent with a `fen_agents` MCP exposing exactly
**read** and **write** for all Fen agents belonging to the operator account.
`read()` lists agents; `read(run_id="RUN_ID")` captures a terminal;
`write(run_id="RUN_ID", text="...")` submits text. The container's `fen read`
and `fen write` commands use the same interface.

Only manager containers receive the Unix socket. The host rejects every other
operation on that socket, including capability patches, worker startup and
container removal. Managers cannot grant Docker access through this interface.
Use the host CLI to start, stop or patch agents. Exiting a manager leaves other
agents running.

Fen pins each workspace directory before startup, so renaming or replacing its
path cannot redirect a detached worker to another host directory. Pins are
released after the containers stop; `sudo fen gc` also reclaims abandoned pins.

## Capabilities

Start from Fen's configured MCP defaults, then add or drop capabilities for one
run. Put Fen options before `codex` or `claude`; options after the agent name
belong to that agent.

```sh
fen run -a docker -a github -d mcp:gmail codex
fen run --add mcp:gmail --drop mcp:playwright claude
fen manage -a github codex

fen patch --add docker --drop mcp:gmail RUN_ID
fen patch -a github -a mcp:gmail fen-RUN_ID
fen patch -d docker -d github RUN_ID
fen patch -a ssh:my-server RUN_ID      # a Host from ~/.ssh/config
fen patch -a ssh RUN_ID                # any public host, with the agent's own keys
```

Flags are repeatable and applied in order. `-a` means `--add`, and `-d` means
`--drop`; use `--detach` to start a background session. `patch` changes the
current set, while `run` and `manage` start from the default set.

* `mcp:NAME`: enable or disable a configured MCP. Built-in names are `playwright`,
  `gmail`, `missive`, `slack`, `slack_user`, `airtable`, and `fireflies`.
  Select integrations at install time or with `fen update --select`. New runs
  include the selected integrations once configured, except `slack_user`,
  which must always be added explicitly. Adding an MCP does not provision credentials or start services;
  use `sudo fen up` after configuring a new service.
* `mcp:NAME_N`, for N from 1 to 9: another copy of a granted MCP, listed to
  the agent as `NAME_N`. Each `playwright_N` gets its own browser, with its own
  tabs and logins, even when `share_browser` is on; other copies share their
  MCP's service and credentials. `fen run -a mcp:playwright_2 -a
  mcp:playwright_3 claude` gives an agent three browsers. Extra browsers take
  addresses from a pool of 63 shared by all runs, freed when they are dropped.
  Run `fen update` once so the firewall admits them.
* `github`: use the operator's GitHub.com credentials with `gh` and HTTPS Git.
  First run `gh auth login --hostname github.com` on the host as the operator.
  Fen copies the current token into a private per-run file, read by `gh` on each
  invocation. Git's credential helper uses that wrapper too, and GitHub SSH
  remote URLs are rewritten to HTTPS. Repeat `fen patch -a github RUN_ID` to
  refresh an expired or rotated token. Host GitHub configuration is not mounted.
* `ssh:NAME`: let the agent `ssh NAME` (and `scp`, `rsync`, Git over SSH) the
  way you would. `NAME` is a `Host` from your `~/.ssh/config`, or a plain
  hostname. Fen resolves it with `ssh -G` as the operator, so `HostName`,
  `Port`, `User` and `IdentityFile` all apply, and the agent reaches exactly
  that host and port. ProxyJump/ProxyCommand hosts, private addresses and
  passphrase-protected configured keys are refused. Keys stay on the host: each
  run gets its own `ssh-agent` (`SSH_AUTH_SOCK`) holding the keys your config
  names for its granted hosts, plus Fen's key (`fen ssh-key` prints it, for
  hosts that should trust Fen rather than you). The agent can use those keys
  only on granted hosts, and only while the grant lasts. It cannot copy them.
  Host keys come from your `known_hosts`, or are scanned on first grant, then
  pinned in `/var/lib/fen/ssh/known_hosts` (`~/.fen/state/ssh` on macOS); a
  changed key fails the connection. Edit that file to accept a key you have
  checked. Adding a grant again (`fen patch -a ssh:NAME`) rereads your config.
  Granting `github.com` does not change Git's GitHub remotes, which stay on
  HTTPS for the `github` capability.
* `ssh`: let the agent SSH to any public host on any port, with whatever keys
  it has: its own in `~/.ssh` (the shared, persistent home) or Fen's key in the
  run's `ssh-agent`. Unknown host keys are trusted on first use and remembered
  in `~/.ssh/known_hosts`; hosts pinned by `ssh:NAME` grants stay pinned.
  Traffic still goes through the audited relay, and private addresses, blocked
  networks and monitor policy still apply (see `ssh_networks` below for
  tailnets and other private ranges). While any run holds `ssh`, the
  gateway's firewall admits every port for SSH; dropping it closes the run's
  tunnels to hosts it has no `ssh:NAME` grant for.
* SSH reaches only public addresses unless you name private IPv4 ranges with
  `fen config ssh_networks 100.64.0.0/10` (Tailscale's range; comma-separate
  several, or set it empty to remove them). The gateway and firewall pick
  it up immediately, for SSH only. Ranges overlapping loopback, link-local
  (cloud metadata), Fen's own networks or blocked networks are refused.
* `docker`: forward the host Docker socket at `/var/run/docker.sock`. Docker,
  Compose, and Buildx clients are installed in the image. This grants control
  of the host Docker daemon, including access to host files and networks.
  Bind-mount source paths in Docker commands refer to the host filesystem.

Live patches preserve the running container, terminal, and conversation.
Docker uses a per-run Unix socket relay; dropping it closes existing relay
connections and prevents new connections. Dropping an `ssh:NAME` grant closes
that host's open SSH connections within about 250 ms. Dropping GitHub removes the supplied
credential for subsequent commands. Neither drop reverses completed host
actions or revokes credentials an agent has already copied.

Fen generates `/run/fen/mcp.toml` for Codex and `/run/fen/mcp.json` for Claude
and Antigravity (whose `~/.gemini/config/mcp_config.json` is a link to it), and
`/run/fen/opencode.json` for OpenCode (loaded through `OPENCODE_CONFIG`)
without rewriting shared login configuration. Drops revoke gateway access,
including existing MCP streams. Clients can cache their initial tool catalog,
so a small `fen` MCP is always available: its `list_tools` and `call_tool` tools
discover and use providers added during a conversation. Existing native MCP
tools keep their usual names; newly granted providers need no CLI restart.

Run `fen update` to install these changes, then start new sessions. Sessions
created before this feature cannot be patched live.

Agents have a writable container filesystem and passwordless `sudo`. They can
install packages, edit system files and start processes inside the container.
The writable layer—including `/usr`, `/etc`, `/root`, `/tmp`, and ordinary home
files—is discarded when the run ends. It uses Docker's disk storage, not a
size-limited RAM filesystem.

**Bind mounts persist.** Changes to `/workspace`, the home directory, CLI login
directories and the Codex npm cache below modify the host files directly, including when made with
`sudo`. Saved MCP results (in the workspace) and audit logs also persist
outside the disposable container.

| Host path | Container path |
| --- | --- |
| `~/.fen-home` | `/home/codex`, `/home/claude`, `/home/opencode`, `/home/antigravity` (shared by every run; the mounts below sit inside it) |
| `~/.codex-docker` | `/home/codex/.codex` |
| `~/.npm-codex-docker` | `/home/codex/.npm` |
| `~/.claude-docker.json` | `/home/claude/.claude.json` |
| `~/.claude-docker` | `/home/claude/.claude` |
| `~/.opencode-docker` | `/home/opencode/.local/share/opencode` (provider logins and sessions) |
| `~/.antigravity-docker` | `/home/antigravity/.gemini` |
| Current project directory | `/workspace` |

## Presets

Save a `fen run` command line under a name, then start it with `fen NAME`:

```sh
fen preset add good-morning -a mcp:slack_user codex '$good-morning'
fen good-morning              # fen run -a mcp:slack_user codex '$good-morning'
fen good-morning --detach     # extra fen run options go before the saved ones
fen preset list
fen preset remove good-morning
```

The arguments after the agent name are passed to it as usual, so
`codex '$good-morning'` opens Codex with `$good-morning` as its first prompt (a
Codex skill in the shared `~/.codex-docker`). Presets run in the current
directory unless they include `--workspace`.

Presets are saved in `~/.fen/presets.json` (mode `0600`), as each preset's list of
`fen run` arguments; they are checked when saved and need no sudo. Names use
lowercase letters, digits and hyphens and cannot shadow a `fen` command.

## Register custom MCPs

Run these commands as the operator on the host; registration needs no sudo:

```sh
# Claude-style HTTP setup; Codex's --url form also works.
fen mcp add --transport http issues https://example.com/mcp
fen mcp add issues --url https://example.com/mcp --header "Authorization: Bearer $TOKEN"
fen mcp add --transport stdio --env API_KEY="$TOKEN" local-tools -- npx -y example-mcp-server

fen mcp list
fen mcp get issues
fen mcp get issues --json
fen mcp add-json another '{"type":"http","url":"https://example.com/mcp"}'
fen mcp remove another

fen run --add mcp:issues codex
fen manage --add mcp:local-tools claude
fen patch --add mcp:issues RUN_ID
fen patch --drop mcp:issues RUN_ID
```

Definitions are saved with mode `0600` in `~/.fen/mcp.json`, using the familiar
[`mcpServers` format](https://code.claude.com/docs/en/mcp):

```json
{
  "mcpServers": {
    "issues": {
      "type": "http",
      "url": "https://example.com/mcp",
      "headers": {"Authorization": "Bearer ..."}
    },
    "local-tools": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "example-mcp-server"],
      "env": {"API_KEY": "..."}
    }
  }
}
```

Registration makes a custom MCP available; it does **not** enable it by default.
Repeat `fen mcp add` to replace a definition, paste an entry with `add-json`, or
edit the JSON directly. `--transport` / `-t` accepts `http` or `stdio`;
`--header` / `-H` and `--env` / `-e` are repeatable. Transport is inferred when
omitted, so `fen mcp add NAME URL` still works. Everything after `--` belongs
to the stdio command.

`list` and `get` show saved custom definitions without connecting to servers.
Their normal output masks header and environment values; `--json` includes the
full configuration. `list --json` emits an `mcpServers` object, while
`get NAME --json` emits an entry accepted by `add-json NAME JSON`.

Changes apply on the next run or capability patch. Removing a saved definition
prevents new grants; existing agents retain their snapshot until explicitly
dropped with `fen patch --drop mcp:NAME RUN_ID`. Names cannot replace built-in
MCPs, `fen`, or `fen_agents`. Headers and environment values are stored literally.

HTTP endpoints use Streamable HTTP through Fen's audited gateway, with the
existing public-destination and port 80/443 restrictions. Header credentials
stay outside agent mounts. Legacy SSE transport and interactive OAuth login
are not implemented for custom definitions.

Stdio commands run **inside the agent container**, using container paths and
installed tools. Native clients use a stdio wrapper; providers added during a
conversation are also available through the stable `fen` MCP's `list_tools`
and `call_tool`. Dropping a stdio grant stops the processes launched by these
wrappers. Those processes share the agent's filesystem and authority; dropping
a grant cannot undo work or revoke credentials already copied by the agent.
The host catalog is never mounted into agents.

Update the installed runtime and rebuild the agent/gateway images with
`fen update` before using these features. Start new managers to receive the
read/write-only interface; already-running controllers retain their old code.

## Dashboard

```sh
fen dashboard
```

The live terminal dashboard has three tabs:

* **Summary:** registered agents, manager/worker roles, ages, workspaces, and
  recent request counts.
* **LLM Calls:** model-generation requests, with their agent, model, HTTP status,
  completion state, and server-reported input/output token counts. Health,
  authentication, model-listing, and token-counting requests are excluded.
* **Network** shows the full history in the daily audit logs, newest first.
  It includes HTTP(S), inference, MCP, browser and shared-service requests,
  plus denied connections.

Use **Tab** or **1/2/3** to switch tabs, **Up/Down** or **j/k** to select rows,
and **Page Up/Down** to scroll. **Enter** opens request details; for model calls,
**r** shows the request payload and **o** shows generated output, tool calls, and
the server's full token-usage counters. On the Summary
tab it filters calls to the selected agent. **a** returns to all agents,
**Esc** closes details, and **q** quits. Quitting leaves agents running.

In **Network**, press **/**, type a search and press **Enter**. Search matches
literal text regardless of case in URLs, methods, status, run and flow IDs,
UTC timestamps (such as `2026-10-20`), headers and other request metadata.
Redactions stay in place. Model payloads are excluded from search. **Esc**
cancels editing or clears the applied search. Use **Home** for the newest
match and **End** for the oldest. Search respects the selected agent.

Opening Network builds a temporary index from all available daily audit files.
While indexing, recent traffic stays visible and search results grow as
older logs are processed. The index uses local temporary disk space and is
removed on exit. New requests and status updates arrive every second.

Summary and LLM Calls still cover up to 1,000 recent flows, starting with
the last 2 MiB of each of the two newest daily files. Streaming requests
remain marked as streaming until completion. Shared-service requests are
identified as services when their originating agent is unknown.

Model capture supports OpenAI Responses, Chat Completions, Claude Messages,
and individual Codex Responses WebSocket turns, excluding connection warmups.
Request JSON and generated output are saved in private per-call files and
loaded only when inspecting a call. HTTP streaming continues normally. JSON
and SSE payloads support identity, gzip, deflate, and zstd encodings; unsupported
or malformed payloads are marked in the details. Request capture and generated
output are each capped at 1 MiB, with an explicit truncation notice. Provider
token counts are shown as reported, including cache counters in details;
missing usage stays unknown. No token or cost estimates are invented.

Payload capture applies to new calls after the gateway is updated. Older calls
remain inspectable as metadata, with a notice when their payload is unavailable.
Headers and query values retain their redactions. Captured prompts and output
persist alongside the audit logs under `events/llm`; log retention must also
account for those files.

The UI runs as the operator and receives a read-only stream from a narrowly
authorized collector; it needs no Docker socket or credentials. Use an
interactive terminal (`ssh -t` for a remote command). Run `fen update` to refresh
the dashboard and its collector permission.

## Install and update

Allow roughly 8 GB for images and builds and 6 GB RAM per busy agent/browser pair.
The installer builds locally. Review it before running it on a trusted host.

* **Linux** needs a systemd host with nftables and sudo access. Debian 13 is
  the baseline. The installer uses apt, dnf or pacman to install dependencies.
  On fresh Debian or Ubuntu hosts without suitable Compose and Buildx packages,
  it adds Docker's signed apt repository. If you already run Docker, make sure
  Compose v2 and Buildx are available. Fen installs into `/opt/fen` and keeps
  private state in `/var/lib/fen`.
  Your account becomes the operator. Use `--user NAME` to choose another
  non-root account. When run directly as root, the installer uses the UID 1000
  account if present or creates `agent`.
* **[macOS](#macos)** uses Docker Desktop and runs as your own user. Install
  Homebrew first or provide Python 3.11+, Git, OpenSSL, tmux and Docker Desktop.
  Finish Docker Desktop's first-run setup if prompted.

```sh
git clone https://github.com/pranavgade20/fen.git && bash fen/install.sh
```

The checklist initially selects all agents, Playwright and Google Workspace.
Google Workspace stays inactive until you [import credentials](#mcps).
In basic terminals, type numbers separated by spaces to toggle items,
then press Enter on a blank line. With no terminal, a fresh install uses the
defaults. For a scripted install, choose one of these commands from the checkout.

```sh
bash install.sh --defaults
bash install.sh --components codex,playwright,slack_user
bash install.sh --help        # List all component names and host options
```

Select at least one agent. Fen fetches the Google Workspace (`gmail`), Slack
as you (`slack_user`) and Missive submodules only when selected. A recursive
clone fetches all three. To give agents access to Slack through a bot token,
use the [slack-mcp directory](https://github.com/pranavgade20/slack-bot/tree/main/slack-mcp)
in the Slack Bot checkout. The installer prints [setup instructions](#mcps) for the
integrations you choose. Selecting an integration does not sign you in.

Run `fen version` to see the installed commit, selected submodule revisions,
build time and containers still using older images. Use `fen version --json`
for the raw record. The installer checks the source's upstream with
`git ls-remote` and warns when a local checkout is behind.

Agents can read the version from the start of their run in
`/run/fen/version.json`, which omits host paths and source URLs. They can also
ask the gateway for its current version using their run key.

```sh
curl -s --noproxy gateway http://gateway:8081/version \
  -H "X-Agent-Key: $(python3 -c 'import json; print(json.load(open("/run/fen/client.json"))["token"])')"
```

The gateway reports the installed commit, install and build times, its start
time and the SHA-256 hashes of its code. If `runs_installed_code` is `false`,
run `fen up` to refresh the gateway. A `null` value means the expected code
hashes haven't been published yet. Both `fen build` and `fen up` publish them
in `$FEN_STATE/config/version.json`.

From any directory on the host, use the following commands.

```sh
fen config                       # Show saved choices and host settings
fen version                      # Show installed revision and build details
fen update                       # Keep the current selection
fen update --select              # Reopen the checklist
fen update --components codex,playwright,gmail  # Replace the entire selection
```

The initial install uses your checkout. By default, `fen update` fetches the
latest `main` from [GitHub](https://github.com/pranavgade20/fen) in a temporary
directory, rebuilds the selected images and refreshes services. Your checkout,
host settings, credentials, logs and login state stay in place. Deselecting an
integration stops its shared service and keeps saved credentials. Existing
agents keep their images until they exit. Refreshing the gateway can briefly
interrupt connections. Linux requires administrative sudo access for updates.

For an older installation, rerun `bash fen/install.sh` from a fresh clone once.
For local development, use `bash install.sh --local` inside your checkout to
include uncommitted changes on future updates. To follow a fork or pin a tag,
use `bash install.sh GIT_URL --ref BRANCH_OR_TAG`. See the
[development guide](docs/development.md) for details.

For a VM behind a hypervisor, block the hypervisor's public IP as well as any
additional host public IPs with `./install.sh --blocked-network ADDRESS/32`.
Use real addresses. `./install.sh --help` lists optional network and state
directory settings; subsequent updates retain them automatically.

Run from a project directory owned by the operator:

```sh
mkdir -p ~/projects/example
cd ~/projects/example
fen run codex login --device-auth
fen run codex

fen run claude auth login
fen run claude

fen run opencode auth login  # Pick a provider; for Kimi, Moonshot AI (API key) or OpenCode Zen
fen run opencode -m moonshotai/kimi-k3.1-pro   # `fen run opencode models` lists the rest

fen run antigravity          # Sign in from the first interactive run (remote OAuth: open the link, paste the code)
```

Antigravity (`agy`, Google's terminal agent) is a pinned native binary with auto-update disabled; bump
`CLI_VERSION` and the URLs and SHA-512 sums in the `antigravity` service of `compose.yaml` together, from
`https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json` (and
`linux_arm64.json`). It runs with `--dangerously-skip-permissions`; `fen run --auto antigravity` keeps Antigravity's own
permission prompts instead, for a client that answers them (`agy acp` sends each as `session/request_permission`;
headless `-p` runs deny them). `--approver`, `--account` and `fen manage` are Claude/Codex only. Headless runs (`fen run antigravity -p '...' --output-format json`) need a prior interactive sign-in.
Google documents that `agy` keeps its sign-in in the OS keyring (Secret Service over D-Bus), which the container
lacks. If sign-in does not persist across runs, the documented alternative is a Gemini API key (`"modelProvider":
"gemini"` in `~/.antigravity-docker/antigravity-cli/settings.json` plus `GEMINI_API_KEY`), which Fen does not pass
into containers yet.

OpenCode (`opencode-ai` on npm) runs any provider OpenCode supports, which is how Fen runs Kimi. Provider logins
(`~/.local/share/opencode/auth.json`) persist in `~/.opencode-docker`; settings such as a default `model` can go in
`~/.fen-home/.config/opencode/opencode.json`. Fen's per-run `/run/fen/opencode.json` sits above that file and holds
the run's MCPs, `"permission": "allow"` (the container is the boundary) and, for `fen manage opencode`, the manager
instructions. A project's own `opencode.json` still applies on top. Headless runs: `fen run opencode run '...'`.
`--auto`, `--approver` and `--account` are not supported. Kimi traffic goes through the gateway like any other
HTTPS request, but model capture only parses the OpenAI and Anthropic hosts, so Kimi calls are logged as network
requests without captured model output.

Claude runs skip permission checks by default (the container is the boundary). `fen run --auto claude` uses Claude's [auto mode](https://code.claude.com/docs/en/permission-modes.md) instead: its classifier approves routine actions, and anything it would ask about goes to a PermissionRequest hook. Without an approver you get Claude's normal prompt (in `-p` runs, a denial). With `--approver SOCKET`, Fen forwards each prompt to that Unix socket (owned by you) and applies its answer; see [the approver protocol](docs/events-and-control.md#permission-approver).

```sh
fen run --auto --approver /run/agi/approve.sock --account alice claude -p "..."
```

Runs with an approver can also propose work for later: the `fen` MCP gains a `schedule` tool (a prompt, and either one date-time or a daily, weekday or weekly time). Fen passes the proposal to the approver, which asks its person, keeps the schedule and starts the later run itself; see [scheduling through the approver](docs/events-and-control.md#scheduling-through-the-approver).

To keep several Claude accounts on one host, give a run an account name. Only that account's credentials and `.claude.json` are separate (in `~/.fen-accounts/NAME/`); every other `~/.claude` entry (memory, transcripts, settings, skills, plugins) links to the shared `~/.claude-docker`, so runs on different accounts share them. Entries created later only by an account run stay with that account.

```sh
fen run --account alice claude auth login
fen run --detach --account alice claude
```

Follow the native CLI login prompts. No inference API keys are needed for subscription login. Use the device/browser flow for remote login; no container callback ports are published. Normal Claude/Codex command arguments pass through:

```sh
fen run codex exec 'Describe this repository'
fen run claude -p 'Describe this repository'
fen run codex --fen-shell
```

`--fen-shell` opens a shell inside the same enforced container. CLI permission prompts and their nested sandboxes are disabled because Docker and the host firewall provide the boundary. The workspace is writable.

For example, inside that shell:

```sh
sudo apt-get update
sudo apt-get install -y jq
sudo bash
```

On Linux the CLI runs with the operator's UID and primary GID so project
files keep their normal ownership. Docker Desktop uses UID 1000 inside its VM. `sudo` grants root inside the container without a
password. Proxy settings and certificate trust are preserved for root commands;
APT also has explicit proxy configuration.

The narrow sudoers entry permits the operator to launch and manage agents.
Host administration still requires sudo. Do not add agents to the Docker group.
For a fresh operator account without general sudo access, execute administrative
commands from your original SSH admin account.

Terminal multiplexers run as the operator, with only the container controller
using sudo. Fen uses a separate tmux server named `fen` and starts sessions
without personal tmux/screen configuration.

## macOS

Fen also runs on a Mac with [Docker Desktop](https://docs.docker.com/desktop/setup/install/mac-install/)
(tested with Docker Desktop 4.95 on Apple silicon). Follow the
[quick start](#quick-start) as your regular user. These details differ on macOS.

* **No sudo.** Fen runs entirely as your macOS user, who already controls
  Docker Desktop. Run `fen up`, `fen gc`, `fen secret ...` etc. without `sudo`;
  Fen refuses to run as root on macOS.
* **Paths.** The installed runtime is `~/.fen/app`, private state is
  `~/.fen/state`, and the launcher is `~/.local/bin/fen` (add it to `PATH`).
  Login directories are in your home directory as on Linux.
* **Dependencies.** The installer uses Homebrew for missing dependencies, including
  Python, Docker Desktop and tmux, and starts Docker Desktop if needed. macOS's bundled
  screen 4.00 is too old, so resumable sessions require tmux.
* **Firewall.** Containers run inside Docker Desktop's Linux VM, so Fen loads
  the same nftables rules into that VM via a privileged helper container
  (`fen-vm:local`). The VM forgets them when Docker Desktop restarts; `fen up`
  and every `fen run` reload them. Run `fen up` after restarting Docker Desktop.
  The VM kernel lacks bridge connection tracking, so the bridge table admits
  gateway/service replies by source address and port instead of by connection
  state. Agents and browsers cannot spoof those addresses without `NET_RAW`.
* **Sockets.** Host Unix sockets cannot cross Docker Desktop's file sharing.
  Each run gets a VM-local volume at `/run/fen-management`. Small relay
  containers serve the management socket (managers only), forwarding to a
  loopback TCP port on the Mac authenticated with a per-run token, and the
  revocable Docker socket (`--add docker`, exposed through `DOCKER_HOST`).
  `--add docker` controls Docker Desktop's daemon.
* **Workspace pinning is weaker.** macOS has no `openat2` or bind mounts.
  Fen opens each path component without following symlinks, records the
  directory's identity, and rechecks it immediately before Docker mounts the
  path. Something that replaces the directory within that brief window could
  still redirect the mount elsewhere in Docker Desktop's shared folders.
* **Network name.** Fen's internal network is named `fen_mcp` to avoid
  colliding with other projects' `mcp` networks.
* There is no boot service; Docker Desktop restarts the gateway itself.
  Other runtimes (OrbStack, Colima) are untested.

## Network boundary

```mermaid
flowchart LR
    A[Disposable Claude / Codex] -->|HTTP proxy or authenticated MCP API| G[Gateway]
    B[Per-run browser] -->|HTTP proxy| G
    G -->|MCP| B
    G -->|HTTPS + service credentials| M[Google / Missive containers]
    M -->|HTTP proxy, limited destinations| G
    G -->|Public TCP 80 / 443, granted SSH| I[Internet / native inference / remote MCPs]
    G --> L[Daily audit JSONL]
    P[Trusted monitor policy] --> G
```

* `mcp` is an **internal Docker network**. Agents and browsers have no external network attachment.
* nftables also blocks direct internet access, private destinations, host access, peer connections, external DNS, UDP, IPv6 and arbitrary TCP tunnels. Removing proxy environment variables cannot open another exit.
* Only the gateway joins `fen_egress`. It can reach public HTTP/HTTPS, the ports of granted SSH hosts and designated DNS resolvers. Blocked CIDRs are checked both in the proxy and against actual packet destinations.
* Agents reach gateway ports 8080/8081, and 8082 for SSH. Only the gateway reaches the browser and credential services. Nothing is published to a host port.
* The SSH relay accepts `CONNECT HOST:PORT` only from agents with an `ssh:NAME` grant that resolved to that host and port (or the `ssh` capability, for any public host), connects to the public address it checked, and relays bytes without decrypting them. It logs who connected where, for how long and how many bytes moved, never the content.
* HTTPS is intercepted using a local CA. Agents receive its **public certificate**; only the gateway receives its signing key. Applications with certificate pinning or no HTTP proxy support fail instead of bypassing inspection.
* The gateway validates upstream certificates, rejects unknown clients, associates source IPs with runs, and authenticates MCP calls with temporary per-run tokens. Browser containers cannot call credential-bearing MCP routes.
* Agents have disposable writable roots and passwordless sudo, with a bounded set of filesystem/user-management capabilities. By default they receive no network-administration, raw-socket or general system-administration capabilities, host devices, Docker socket, or host administrator files. Explicit `--add docker` grants host Docker access beyond this boundary. Docker's default seccomp/AppArmor confinement and resource limits remain in effect for the agent container.
* The gateway, browsers and credential services retain non-root users, dropped capabilities, `no-new-privileges` and read-only roots.

The firewall loads before Docker at boot. Reloads replace Fen's own nftables tables atomically and do not flush unrelated rules. `fen run` refuses to start without the firewall tables and a healthy gateway. A failed gateway or audit write prevents onward requests. Host root remains trusted and can change these controls.

This is Docker isolation on a shared kernel. Browser Chromium currently runs with its internal sandbox disabled inside its separate container. Allowed public HTTPS can still carry arbitrary application data; monitoring does not by itself prevent exfiltration. The agents can read their own shared login state and project files. Mounting the same project or sharing login directories deliberately shares that data between runs.

## MCPs

Built-in and custom HTTP MCPs use `http://gateway:8081/mcp/<name>`, reached through a small bridge inside the agent (`images/mcp_http.py`) that holds the run's temporary gateway key. Custom stdio MCPs run locally inside the agent.

The bridge keeps large results out of the model's context. A tool result over 20,000 characters is written to `/workspace/.fen/mcp-output/<mcp>/` (git-ignored) and replaced by a receipt: path, size, JSON shape and a short preview. Binary content such as downloads and attachments is always written to a file. Every tool also accepts an optional `save_to` path (under `/workspace` or `/tmp`) to send its result straight to a file; with several output files, `save_to` is a directory. Screenshots stay visible inline unless `save_to` is given. In the other direction, `read_from` maps argument names to files, for example `{"records": "/workspace/records.json"}`, so large inputs never pass through the model either: a file for a string argument is sent as text, and others are parsed as JSON. Tools that already define a `save_to` or `read_from` argument keep their own. Credentials, grants and auditing are unchanged: everything still passes through the gateway.

The browser shares no files with the agent. Screenshots, downloads and other files Playwright writes stay in the browser container's `/tmp`, and a wrapper there (`images/playwright-files.mjs`) attaches them to the tool result (up to 25 MB each), where the bridge saves them. Files in the workspace cannot be uploaded to pages.

### Host settings and guided setup

Run `fen config` on the host to see saved settings and available setup guides. Use `fen config --help` to see the commands without loading any settings. On Linux, Fen requests sudo for administrative operations. Setup guides run as your user.

```sh
fen config share_browser             # Show one setting
fen config share_browser true        # Change it
```

An integration can supply its own [setup script](docs/development.md#integration-setup-scripts). Fen passes the remaining arguments and the terminal through to it.

### Browser logins

For sites an agent has to log in to, put the password in `$FEN_STATE/secrets/browser.env` (dotenv, e.g. `CODERBYTE_PASSWORD=...`). Only the gateway reads it; browsers and agents never get the file. To log in, the agent calls `browser_type` (or `browser_fill_form`) with the secret's **name** as the text and a `reason` (which site and task). The gateway asks the run's approver (Slack Allow/Deny), and only on Allow does it put the value into that one call. It also replaces the value (raw, JSON-, JS- and URL-encoded) with `<secret>NAME</secret>` in every browser response, so echoed code and page content don't return it to the agent. After an approved login the value is in that page until it navigates away, so code the agent runs there could read it; that is the accepted exposure for the approved session. See [browser secrets](docs/events-and-control.md#browser-secrets). Changes to the file apply to the next call.

### Sharing one browser

By default each run gets its own browser with an in-memory profile. To have runs share one browser instead, so agents see the same tabs, cookies and logins:

```sh
fen config share_browser true    # sudo on Linux; fen config lists settings
```

Runs started afterwards use the shared browser (`fen-browser-shared`, at `<prefix>.5`); running ones keep what they started with. It starts with the first run that is granted Playwright and stops when the last one ends or drops the grant, losing its profile. `fen vnc` on any of those runs shows the same browser. Its web traffic is attributed to `shared-browser` rather than a run, so block it with `fen block shared-browser`; blocking a run still cuts that agent off from the browser. Agents can act on each other's pages, and files with the same name overwrite each other in the browser's output folder.

The following integrations are included:

| MCP | Runtime / credentials |
| --- | --- |
| `playwright` | Dedicated browser per invocation; no shared browser profile |
| `gmail` | Separate HTTPS container; Gmail, Calendar, Docs, Sheets, Forms and Drive |
| `missive` | Separate HTTPS container; Missive token stays there |
| `slack` | Separate HTTPS container; Slack bot token stays there. Reads every channel the bot has been invited to; channel writes only after approval |
| `slack_user` | Reads as you, including DMs, search and files. Optional private uploads and unsent drafts. Cannot send. Requires an explicit grant |
| `airtable` | Remote MCP; token injected by gateway |
| `fireflies` | Remote MCP; token injected by gateway |

Choose integrations at install time or with `fen update --select`.
Playwright needs no credentials. For the other integrations,
transfer credentials directly to the host, outside the repo. Run the relevant
commands below, omitting `sudo` on macOS.

```sh
# Directory contains token.json and, optionally, oauth-client.json.
sudo fen import-google /secure/path/google

# Pipe values; do not put tokens in command arguments or tracked files.
sudo fen secret missive-token < /secure/path/missive-token
# Optional Slack bot
sudo fen config slack_mcp_source /path/to/slack-bot/slack-mcp
sudo fen build
sudo fen secret slack-token < /secure/path/slack-bot-token   # xoxb- bot token
sudo fen secret airtable-token < /secure/path/airtable-token
sudo fen secret fireflies-token < /secure/path/fireflies-token
sudo fen up
```

New runs receive the enabled MCPs automatically except for `slack_user`, which requires an explicit grant. Restart existing runs to pick up newly enabled integrations. Services load credentials at startup; use `sudo docker compose --project-directory /opt/fen restart gmail missive slack slack-user` after changing credentials in already-running services.

For initial Google authorization, follow the trusted local stdio setup in [the gsuite-mcp README](https://github.com/pranavgade20/gsuite-mcp#readme), then import the resulting token file. Google OAuth remains an interactive account authorization step. OAuth access tokens for remote MCPs may expire; refresh them with their issuer and replace them using `fen secret`. Fen does not currently implement an OAuth refresh manager for Airtable or Fireflies.

Gmail draft/label operations, Docs/Sheets editing, Google Forms (read forms and responses; create, edit and publish forms; no sharing) and Drive filing (create folder, upload, save Gmail attachment, rename/move own files; `drive.file` scope, no permanent delete or sharing) are enabled. `drive_trash_file` and `drive_trash_files` (own files, restorable for 30 days) are enabled only behind the gateway's confirmation: see [MCP tool confirmation](docs/events-and-control.md#mcp-tool-confirmation). Drive files move as local files: `drive_download_file` results are saved by the MCP bridge (use `save_to`), and `drive_upload_file` takes `read_from: {"content_base64": "/workspace/file.pdf"}`, which the bridge base64-encodes. Email sending and Calendar writes are disabled. Missive drafts and adding shared labels (`add_conversation_labels`, add-only) are enabled and sending is disabled. Creating shared labels (`create_shared_labels`, create-only) is enabled behind the gateway's confirmation. The separate `slack` bot can post messages, upload files, create channels, set channel details and invite existing members. Its write tools are in the gateway's `confirm_tools`, so each call waits for the run's approver (Slack Allow/Deny). Reactions are off. It reads the public and private channels the bot has been invited to (not DMs), so `/invite` and removing the bot control access. These flags are in `compose.yaml`. The slack service is built from `slack_mcp_source`, which must be a checkout agents cannot write to (never a run workspace), since that code holds the token; after pulling new slack-mcp code, run `sudo fen build && sudo fen up`. Remote Google setup and arbitrary server-file download tools are disabled to protect the service's credentials.

### Reading Slack as you

`slack_user` reads your channels, DMs, group DMs and search results. DMs appear as `@Person` in `list_channels`. Fen builds the pinned [Slack User MCP](https://github.com/pranavgade20/slack-user-mcp) submodule. When upgrading from the bundled service, `fen update` fetches this source and keeps your saved sessions.

The service connects directly to each workspace using a Slack web session and requires no Slack app installation. It is read-only by default. The gateway blocks sending, scheduling and file sharing through `slack_user` even when drafts and private uploads are enabled.

Grant it explicitly to one run at a time. One grant covers all configured workspaces. Use each tool's `workspace` argument to select one.

```sh
fen run -a mcp:slack_user claude
fen patch -d mcp:slack_user RUN_ID
```

**Manage workspaces on the Fen host.** Select Slack as you with `fen update --select` if you skipped it during installation. To add or refresh a workspace, run `fen config slack_user --login`. At the hidden prompt, paste one complete cURL request from your signed-in Slack workspace and press Enter. Keep the request out of shell history, chat and logs.

| Command | Effect |
| --- | --- |
| `fen config slack_user --list` | Show saved names and Slack domains locally. This does not test whether Slack still accepts each session. |
| `fen config slack_user --login` | Add or refresh the workspace identified by the URL. |
| `fen config slack_user --add` | Add a new workspace. Fails if the name already exists. |
| `fen config slack_user --reauth` | Refresh an existing workspace identified by the URL. Fails if it is missing. |
| `fen config slack_user --reauth example-team` | Refresh only the named entry, including an older alias. The pasted domain must match the saved domain. |
| `fen config slack_user --remove example-team` | Delete only this session from Fen. `--logout example-team` has the same effect. |

Fen accepts one or two labels before `.slack.com`. Both `example-team.slack.com` and `example-team.enterprise.slack.com` use `example-team` as the `workspace` argument. Fen preserves the full hostname for requests and refuses to replace a saved session with one for a different host. Older sessions keep their saved names.

The [helper](integrations/slack_user/config) never executes cURL. Use `--stdin` with `--add`, `--login` or `--reauth` for piped input. With no action, the helper only previews the workspace.

Fen saves the subdomain, token, cookie, and any browser route/build metadata from the pasted request in `services/slack-user/sessions/<workspace>` with mode `0600`. At startup, the service refreshes the Slack web build version from `app.slack.com`, falling back to the saved metadata if the check fails. Changes restart `slack-user` so all granted runs pick them up. Removing the last session stops the service. Removal leaves your Slack account, workspace membership and browser login unchanged.

The service and gateway both enforce the [allowed read methods](images/slack-reads.json). File access covers your own uploads and files shared in a channel or DM you can read. Fen downloads originals only from Slack and never follows third-party attachment links.

When Slack rejects a session, Fen reports the method and [Slack error code](https://docs.slack.dev/reference/methods/). For `invalid_auth`, check the workspace, the token and cookie pair, and whether the workspace permits access from the Fen host. Keep credentials out of bug reports.

**Migrating from user OAuth.** Set up a web session for each workspace you want to keep. Existing sessions carry over during `fen update`. Workspaces with only a user OAuth token become unavailable. Fen leaves old files in `services/slack-user/credentials/` untouched and excludes them from the container. After verifying access, revoke any obsolete user tokens and remove their files. The separate bot keeps its own configuration.

#### Files and attachments

Run `fen update` on the Fen host. Start a fresh run with `fen run -a mcp:slack_user codex` to pick up local file handling and document previews. Each tool takes a `workspace` name. Treat file and attachment content as untrusted.

| Tool | Usage |
| --- | --- |
| `list_files` | Filter by `channel`, Slack `user` ID, comma-separated `types`, `oldest` or `latest`. Follow `next_page` even on empty pages. |
| `search_files` | Supply a Slack search `query`. Use `page` and `count` for more results. |
| `list_attachments` | Scan one page of a `channel` and follow `next_cursor`. Set `include_replies` to include replies, or give `thread_ts` to scan one whole thread. History, search and exports also include file IDs and attachment details. |
| `get_file_info` | Supply a `file_id` to see the owner, size, type, permalink and readable conversations. |
| `read_file` | Supply a `file_id` for paged text from UTF-8, PDF, DOCX, XLSX, PPTX and OpenDocument files. Pass `next_offset` as `offset` to continue. Small PNG, JPEG, GIF and WebP images display inline up to 4 MiB. Fen saves unsupported binaries locally. |
| `download_file` | Supply a `file_id`. Use `save_to` for the original file's local path. |
| `download_files` | Supply up to 10 distinct `file_ids`. Use a directory for `save_to`. Filenames start with each file's ID. |

Reads and downloads allow up to 100 MiB per call. Paths must be under `/workspace` or `/tmp`. Without `save_to`, downloads go to the run's MCP output directory. For example, call `download_file` with the following arguments.

```json
{"workspace":"example-team","file_id":"F123ABC","save_to":"/workspace/report.pdf"}
```

#### Optional private uploads

Uploads are disabled by default. Enable them on the Fen host for all configured workspaces. On macOS, omit `sudo`.

```sh
sudo fen config slack_user_uploads true
sudo fen up
```

Call `upload_file` with a filename and either `text` or binary content. Provide `title` and `alt_text` if useful. For a local file up to 32 MiB, let Fen encode the bytes.

```json
{"workspace":"example-team","filename":"report.pdf","read_from":{"content_base64":"/workspace/report.pdf"}}
```

The result includes a `file_id`. Fen completes the upload privately with Slack's web upload flow and rejects channel, thread and comment fields. If Slack doesn't confirm completion, check your files before trying again. To disable uploads, run `sudo fen config slack_user_uploads false` and `sudo fen up`.

#### Optional Slack drafts

Enable draft creation for workspaces with a web session on the Fen host.

```sh
sudo fen config slack_user_drafts true
sudo fen up
```

This exposes `create_draft` to runs with `mcp:slack_user`. Supply `workspace`, an existing channel or DM ID in `channel_id`, and Markdown-style `text`, up to 10 existing `file_ids`, or both. Headings, bold, italic, strikethrough, inline code, code fences, links, quotes, bullet/ordered lists, and Slack links/mentions are converted to Slack rich-text blocks. Add `thread_ts` to draft a reply. Existing files can be attached with uploads disabled.

```json
{"workspace":"example-team","channel_id":"D123ABC","text":"Here’s the report.","file_ids":["F123ABC"]}
```

The draft stays in Slack for you to review, edit and send manually. Fen never retries a draft request. If Slack returns no draft ID, check **Drafts & sent** before trying again. The web client's `drafts.create` method is undocumented and may change.

Use `list_drafts` to read active drafts, including their rich-text blocks, files and destinations. `update_draft` takes a `draft_id` and optional replacement `text` or `file_ids`; omitted content, files and destinations are preserved. Updating never sends or schedules the draft.

To turn drafting off, run `sudo fen config slack_user_drafts false` and `sudo fen up`. The setting applies to every configured workspace.

The bot is a separate grant. To exclude its approval-gated sending tools from a run, use `fen run -d mcp:slack -a mcp:slack_user codex` when the bot is configured.

Native Codex/Claude inference URLs and subscription authorization pass through the inspecting proxy. Optional gateway routes `/openai/v1/*` and `/anthropic/v1/*` support API keys installed with `fen secret openai-key` or `fen secret anthropic-key`; they are not substituted for your normal CLI login.

## Logs and future monitors

```sh
fen status
sudo fen urls
sudo fen urls --run RUN_ID
sudo fen events --run RUN_ID
sudo fen block RUN_ID
sudo fen unblock RUN_ID
fen kill RUN_ID
sudo fen gc
```

`urls` emits JSONL containing time, run ID, role, method and URL. `events` emits the full versioned event stream. Records live in `/var/lib/fen/events/YYYY-MM-DD.jsonl`. They include HTTP requests and response headers, inference, MCP routes and browser resources/redirects. This is a request history, not just a list of top-level pages.

Authorization/cookie/credential headers, URL user information and query values are redacted. Model request payloads and generated output are captured separately for the dashboard; other HTTP and WebSocket bodies are not recorded. Paths, headers, prompts and generated output can contain private data. Keep logs private.

Daily files and saved MCP results are **not automatically deleted**. Arrange disk alerts, backup and explicit archival/retention. A full audit disk stops forwarding. Saved MCP results are in each project's `.fen/mcp-output`.

The monitor contract is documented in [docs/events-and-control.md](docs/events-and-control.md). The sample [monitors/watch.py](monitors/watch.py) can watch logs and block runs after seeing a specified host:

```sh
sudo python3 /opt/fen/monitors/watch.py --deny-host example.com
# Add --enforce to actually update the policy. Default is observation only.
```

`fen dashboard` displays agents, model calls and network activity. The log schema, run IDs and policy file also provide integration points for an AI monitor. Async decisions cannot retract bytes already delivered; use a preconfigured blocked-host policy for prevention. Shared Google/Missive outbound calls are attributed to the service, while the incoming MCP call is attributed to the run.

## Development and verification

The source and update workflow is documented in
[docs/development.md](docs/development.md). The development checkout is separate
from the installed runtime so editing source does not change active services.

```sh
python3 -m unittest discover -s tests -p test_controller.py -v
python3 -m unittest discover -s tests -p test_config_helpers.py -v
python3 -m unittest discover -s tests -p test_sessions.py -v
python3 -m unittest discover -s tests -p test_install.py -v
python3 -m unittest discover -s tests -p test_capabilities.py -k slack -v
python3 -m unittest discover -s tests -p test_slack_files.py -v

# Run the standalone Slack user tests with Node.js 24.
git submodule update --init -- vendor/slack-user-mcp
(cd vendor/slack-user-mcp && npm ci --ignore-scripts && npm test)

# After fen build, exercise every Slack user tool offline.
sudo docker run --rm -i --network none fen-slack-user:local node --input-type=module < vendor/slack-user-mcp/tests/slack-image.mjs

# On an initialized Docker host:
sudo docker run --rm --network none --entrypoint python \
  -e GATEWAY_TESTING=1 -v /opt/fen:/src:ro -w /src \
  fen-gateway:local -m unittest discover -s tests -v
sudo python3 /opt/fen/tests/integration.py

# On macOS (integration.py is Linux-only):
docker run --rm --network none --entrypoint python3 -e GATEWAY_TESTING=1 \
  -v "$PWD":/src:ro -w /src fen-gateway:local -B -m unittest discover -s tests -v
python3 -m unittest discover -s tests -p test_macos.py -v
```

The gateway tests import mitmproxy, so run them in the gateway image rather
than installing mitmproxy on the host.

The controller and session tests need only Python; live session tests use tmux
and screen when installed. They simulate a lost terminal connection, send
multiline input, read output, and reattach to the same process with each backend.

The Docker integration test creates two disposable runs, installs a package using sudo through the audited proxy, tests forbidden network paths as both the normal user and container root, takes independent screenshots, verifies shared login mounts, blocks one run while the other continues, and checks cleanup and logs. Fresh runs must lose system/package changes while retaining project and login files. It does not log in to or purchase inference from either provider.

Use `fen update` to refresh the installed source, dependencies and images.
Existing runs must be restarted to gain new behavior. Use `sudo fen gc` after
a killed launcher or host crash.
Artifacts are preserved. Back up private state and CLI login directories
separately from the repository; a new host needs new native logins or an explicit
credential migration.

Compose one-off lifecycle follows [Docker's `compose run` behavior](https://docs.docker.com/reference/cli/docker/compose/run/); the network uses [Compose internal networks](https://docs.docker.com/reference/compose-file/networks/). The interception and control hooks use [mitmproxy's event API](https://docs.mitmproxy.org/stable/api/events.html).

## License

Fen is available under the [MIT License](LICENSE). Third-party components retain their own licenses.
