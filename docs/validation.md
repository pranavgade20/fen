# Validation

Validated on 2026-10-20 on the existing Hetzner agent VM, using Debian 13,
Docker 26.1.5 and Compose 2.26.1. The Fen project used its own Docker networks,
runtime directory and images alongside the prior installation.

Passing checks:

* All six images built from this repository.
* Compose validates with every profile enabled.
* 20 controller/gateway unit tests, 27 Google MCP tests and 15 Missive tests.
* Two concurrent disposable runs, one Codex and one Claude, each with its own
  source IP, browser container, browser session and screenshot directory.
* Successful HTTPS through the MITM proxy. Direct public TCP and UDP DNS,
  host SSH, direct credential-service access, direct browser access, metadata
  endpoints and the configured hypervisor public IP were inaccessible.
* Writable agent root filesystems with passwordless sudo. Agents could install
  a package through the audited proxy and write system files; both changes
  disappeared in a fresh run. Project and login files survived.
* Root inside an agent could not open raw sockets, reach the host or credential
  services directly, or bypass the proxy for internet access. The agent
  capability set excludes `NET_ADMIN`, `NET_RAW` and `SYS_ADMIN`.
* Read-only artifact mounts, no Docker socket and only the internal `mcp`
  network attached to agents. Browsers, the gateway and credential services
  keep read-only roots, dropped capabilities and `no-new-privileges`.
* Screenshots produced through Playwright were readable by the corresponding
  agent. Shared CLI login-directory files survived container replacement.
* Audit events identified agent and browser traffic by run and redacted a
  sentinel query value. Blocking one run denied subsequent traffic while the
  other continued.
* Agent/browser containers and temporary MCP keys/configs were removed after
  each run. Screenshot artifacts and run metadata remained.
* The installed launcher worked from the normal UID 1000 SSH account.
* Claude 2.1.296 and Codex 0.162.1 native entrypoints ran successfully.
* Codex device login and Claude browser login both produced their normal
  interactive sign-in URLs. Neither sign-in was completed; authenticated model
  inference was not tested.
* Live MCP initialization and tool discovery succeeded for Playwright
  (25 tools), OpenAI docs (5), Airtable (46), Fireflies (20), Google (33) and
  Missive (19), using existing credentials copied only within the VM.

The tests are in `tests/`. MCP tool discovery verifies transport and
authentication to the MCP endpoint; it does not verify every downstream
account operation. No email was sent and no external account data was modified
by these checks. The old installation's launchers were not replaced.
