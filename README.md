# Fen

Disposable Claude Code and Codex containers, with one browser per run and a single audited HTTP(S) gateway. This repository contains the Compose project, images, gateway, firewall, launcher, MCP source, deployment scripts, and tests. It does not depend on sibling checkouts.

```sh
cd ~/projects/my-project
fen run codex
fen run claude
```

Each invocation runs `docker compose run --rm`, mounts the current directory at `/workspace`, starts its own Playwright MCP browser, and removes both containers on exit. Login state persists in the directories below. Runs share the same CLI account; they do not share browser sessions.

Agents have a writable container filesystem and passwordless `sudo`. They can
install packages, edit system files and start processes inside the container.
The writable layer—including `/usr`, `/etc`, `/root`, `/tmp`, and ordinary home
files—is discarded when the run ends. It uses Docker's disk storage, not a
size-limited RAM filesystem.

**Bind mounts persist.** Changes to `/workspace`, CLI login directories and the
Codex npm cache below modify the host files directly, including when made with
`sudo`. Browser artifacts and audit logs also persist outside the disposable
container.

| Host path | Container path |
| --- | --- |
| `~/.codex-docker` | `/home/codex/.codex` |
| `~/.npm-codex-docker` | `/home/codex/.npm` |
| `~/.claude-docker.json` | `/home/claude/.claude.json` |
| `~/.claude-docker` | `/home/claude/.claude` |
| Current project directory | `/workspace` |
| Per-run browser output | `/artifacts`, read-only in the agent |

## Deploy to a host

Use a dedicated **Debian 13** machine or VM with SSH and passwordless sudo (root SSH also works). The operator account must have UID 1000; bootstrap creates the named account if it does not exist. Allow roughly 8 GB for images/builds and 6 GB RAM per busy agent/browser pair. The 64-run address pool is an upper bound, not a capacity recommendation.

From this checkout:

```sh
python3 scripts/deploy.py your-ssh-alias --user agent \
  --blocked-network YOUR_SERVER_PUBLIC_IP/32
```

For a VM behind a hypervisor, also block the hypervisor's public IP. Use a real address in place of the placeholder. SSH aliases, identity files, and jump hosts come from your usual `~/.ssh/config`.

Alternatively, copy/clone the repository to `/opt/fen`, then run on the server:

```sh
sudo sh /opt/fen/scripts/bootstrap.sh agent \
  --blocked-network YOUR_SERVER_PUBLIC_IP/32
```

Bootstrap installs Docker, Compose, nftables and systemd units; builds all images; generates a host-specific CA and service credentials; and starts the gateway. It keeps source at `/opt/fen` and private runtime state at `/var/lib/fen`. It does not install an SSH key for a newly created operator account: add your normal public key there, or enter it with `sudo -iu agent` from the administrative account.

Run from a project directory owned by the operator:

```sh
mkdir -p ~/projects/example
cd ~/projects/example
fen run codex login --device-auth
fen run codex

fen run claude auth login
fen run claude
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

The CLI starts as UID 1000 for native Claude/Codex compatibility and normal
project-file ownership. `sudo` grants root inside the container without a
password. Proxy settings and certificate trust are preserved for root commands;
APT also has explicit proxy configuration.

The narrow sudoers entry permits the operator to launch runs and view status. Administrative commands require sudo. Do not add agents to the Docker group. For a fresh operator account without general sudo access, execute administrative commands from your original SSH admin account.

## Network boundary

```mermaid
flowchart LR
    A[Disposable Claude / Codex] -->|HTTP proxy or authenticated MCP API| G[Gateway]
    B[Per-run browser] -->|HTTP proxy| G
    G -->|MCP| B
    G -->|HTTPS + service credentials| M[Google / Missive containers]
    M -->|HTTP proxy, limited destinations| G
    G -->|Public TCP 80 / 443| I[Internet / native inference / remote MCPs]
    G --> L[Daily audit JSONL]
    P[Trusted monitor policy] --> G
```

* `mcp` is an **internal Docker network**. Agents and browsers have no external network attachment.
* nftables also blocks direct internet access, private destinations, host access, peer connections, external DNS, UDP, IPv6 and arbitrary TCP tunnels. Removing proxy environment variables cannot open another exit.
* Only the gateway joins `fen_egress`. It can reach public HTTP/HTTPS and designated DNS resolvers. Blocked CIDRs are checked both in the proxy and against actual packet destinations.
* Agents reach gateway ports 8080/8081. Only the gateway reaches the browser and credential services. Nothing is published to a host port.
* HTTPS is intercepted using a local CA. Agents receive its **public certificate**; only the gateway receives its signing key. Applications with certificate pinning or no HTTP proxy support fail instead of bypassing inspection.
* The gateway validates upstream certificates, rejects unknown clients, associates source IPs with runs, and authenticates MCP calls with temporary per-run tokens. Browser containers cannot call credential-bearing MCP routes.
* Agents have disposable writable roots and passwordless sudo, with a bounded set of filesystem/user-management capabilities. They receive no network-administration, raw-socket or general system-administration capabilities, host devices, Docker socket, or host administrator files. Docker's default seccomp/AppArmor confinement and resource limits remain in effect.
* The gateway, browsers and credential services retain non-root users, dropped capabilities, `no-new-privileges` and read-only roots.

The firewall loads before Docker at boot. Reloads replace Fen's own nftables tables atomically and do not flush unrelated rules. `fen run` refuses to start without the firewall tables and a healthy gateway. A failed gateway or audit write prevents onward requests. Host root remains trusted and can change these controls.

This is Docker isolation on a shared kernel. Browser Chromium currently runs with its internal sandbox disabled inside its separate container. Allowed public HTTPS can still carry arbitrary application data; monitoring does not by itself prevent exfiltration. The agents can read their own shared login state and project files. Mounting the same project or sharing login directories deliberately shares that data between runs.

## MCPs

All clients see MCP endpoints through `http://gateway:8081/mcp/<name>`. Agents receive only their temporary gateway key. The following integrations are included:

| MCP | Runtime / credentials |
| --- | --- |
| `playwright` | Dedicated browser per invocation; no shared browser profile |
| `openaiDeveloperDocs` | Remote public endpoint |
| `gmail` | Separate HTTPS container; Gmail, Calendar, Docs, Sheets and Drive |
| `missive` | Separate HTTPS container; Missive token stays there |
| `airtable` | Remote MCP; token injected by gateway |
| `fireflies` | Remote MCP; token injected by gateway |

Playwright and OpenAI docs work without additional credentials. Enable the others using your existing account credentials. Transfer credentials directly to the host, outside the repo, and run:

```sh
# Directory contains token.json and, optionally, oauth-client.json.
sudo fen import-google /secure/path/google

# Pipe values; do not put tokens in command arguments or tracked files.
sudo fen secret missive-token < /secure/path/missive-token
sudo fen secret airtable-token < /secure/path/airtable-token
sudo fen secret fireflies-token < /secure/path/fireflies-token
sudo fen up
```

New runs receive the enabled MCPs automatically. Restart existing runs to pick up newly enabled integrations. Services load credentials at startup; use `sudo docker compose --project-directory /opt/fen restart gmail missive` after changing credentials in already-running services.

For initial Google authorization, follow the trusted local stdio setup in [the vendored Google README](vendor/gsuite-mcp/README.md), then import the resulting token file. Google OAuth remains an interactive account authorization step. OAuth access tokens for remote MCPs may expire; refresh them with their issuer and replace them using `fen secret`. Fen does not currently implement an OAuth refresh manager for Airtable or Fireflies.

Gmail draft/label operations and Docs/Sheets editing are enabled. Email sending and Calendar writes are disabled. Missive drafts are enabled and sending is disabled. These flags are in `compose.yaml`. Remote Google setup and arbitrary server-file download tools are disabled to protect the service's credentials.

Native Codex/Claude inference URLs and subscription authorization pass through the inspecting proxy. Optional gateway routes `/openai/v1/*` and `/anthropic/v1/*` support API keys installed with `fen secret openai-key` or `fen secret anthropic-key`; they are not substituted for your normal CLI login.

## Logs, artifacts and future monitors

```sh
fen status
sudo fen urls
sudo fen urls --run RUN_ID
sudo fen events --run RUN_ID
sudo fen block RUN_ID
sudo fen unblock RUN_ID
sudo fen stop RUN_ID
sudo fen gc
```

`urls` emits JSONL containing time, run ID, role, method and URL. `events` emits the full versioned event stream. Records live in `/var/lib/fen/events/YYYY-MM-DD.jsonl`. They include HTTP requests and response headers, inference, MCP routes and browser resources/redirects. This is a request history, not just a list of top-level pages.

Authorization/cookie/credential headers, URL user information and query values are redacted. Request/response bodies and WebSocket messages are not recorded. Paths and other headers can still contain sensitive data. Keep logs private.

Daily files and browser artifacts are **not automatically deleted**. Arrange disk alerts, backup and explicit archival/retention. A full audit disk stops forwarding. Browser output is at `/var/lib/fen/runs/RUN_ID/artifacts`; the corresponding agent sees the same files at `/artifacts`.

The monitor contract is documented in [docs/events-and-control.md](docs/events-and-control.md). The sample [monitors/watch.py](monitors/watch.py) can watch logs and block runs after seeing a specified host:

```sh
sudo python3 /opt/fen/monitors/watch.py --deny-host example.com
# Add --enforce to actually update the policy. Default is observation only.
```

There is no dashboard or AI monitor yet. The log schema, run IDs and policy file provide their integration points. Async decisions cannot retract bytes already delivered; use a preconfigured blocked-host policy for prevention. Shared Google/Missive outbound calls are attributed to the service, while the incoming MCP call is attributed to the run.

## Development and verification

The Git workflow for pushing to the host and developing there is documented in
[docs/development.md](docs/development.md). The development checkout is separate
from the installed runtime so editing source does not change active services.

```sh
python3 -m unittest discover -s tests -p test_controller.py -v

# On an initialized Docker host:
sudo docker run --rm --network none --entrypoint python \
  -e GATEWAY_TESTING=1 -v /opt/fen:/src:ro -w /src \
  fen-gateway:local -m unittest discover -s tests -v
sudo python3 /opt/fen/tests/integration.py
```

The integration test creates two disposable runs, installs a package using sudo through the audited proxy, tests forbidden network paths as both the normal user and container root, takes independent screenshots, verifies shared login mounts, blocks one run while the other continues, and checks cleanup and logs. Fresh runs must lose system/package changes while retaining project and login files. It does not log in to or purchase inference from either provider.

To update: deploy this repository again, or run `sudo fen build && sudo fen up` after updating `/opt/fen`. Existing disposable runs retain their images until exit. Use `fen gc` after a killed launcher or host crash. Artifacts are preserved. Back up private state and CLI login directories separately from the repository; a new host needs new native logins or an explicit credential migration.

Compose one-off lifecycle follows [Docker's `compose run` behavior](https://docs.docker.com/reference/cli/docker/compose/run/); the network uses [Compose internal networks](https://docs.docker.com/reference/compose-file/networks/). The interception and control hooks use [mitmproxy's event API](https://docs.mitmproxy.org/stable/api/events.html).
