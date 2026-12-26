# Develop and update Fen

The [standard installer](../README.md#quick-start) uses the checkout once.
Subsequent `fen update` commands fetch GitHub `main` in a temporary directory.
To work on Fen itself, opt into updates from a local directory.

```sh
cd ~/projects/fen
bash install.sh --local
# Edit and test, then run from the host shell
fen update
```

Local updates copy the current source, including uncommitted changes and new
files, remove obsolete installed source, rebuild selected images and refresh
services. Only use a checkout you trust. On Linux the installer runs code
from that checkout as root. Local state, Git metadata, captures, credentials
and build caches matching the installer exclusions are skipped.

| Path | Linux | macOS |
| --- | --- | --- |
| Installed application | `/opt/fen` | `~/.fen/app` |
| Private runtime state | `/var/lib/fen` | `~/.fen/state` |
| Launcher | `/usr/local/bin/fen` | `~/.local/bin/fen` |

To follow another Git repository, supply its URL.

```sh
bash install.sh git@your-git-host:team/fen.git --ref main
fen update
```

Without `--ref`, Fen follows that repository's default branch as of installation.
An explicit tag stays pinned. Git uses the invoking administrator's credentials.
Rerun the installer without `--local` or a URL to return to GitHub updates.
Host settings, login state and credentials persist across changes of source.
Use `fen update --select` to change which components are installed.

## Built-in integrations

[The catalog](../integrations/catalog.json) lists the integrations in the
checklist. Its keys are the MCP names used by the launcher. Each entry has a
label and can specify a default selection, Compose service, submodule source,
credential path relative to the state directory and setup instructions.
Add any required service definition to `compose.yaml` and review the gateway
and firewall policy in `scripts/fen.py` when adding a service.

## Integration setup scripts

Add an executable named `integrations/NAME/config` with a shebang, then run
`fen update` on the host. Fen discovers it automatically. You can use any
language installed on the host.

* Start the name with a letter and use up to 64 letters, digits, underscores
  or hyphens. Host settings reserve their names. Fen ignores symlinks.
* `fen config NAME` starts the script as the invoking user. It inherits the
  current directory and terminal. Locate sibling files relative to the script.
* Fen forwards all remaining arguments literally, including `--help`, and
  returns the script's exit status. Make `--help` usable before setup.
* Use the absolute launcher path in `FEN_BIN` for Fen operations. For example,
  a shell script can run `"$FEN_BIN" config share_browser`. Use stdin for
  `fen secret` and keep credentials out of arguments, logs and environment variables.

For development, preview your helper with
`python3 -I scripts/fen.py config NAME --help`. Installed Fen discovers helpers
only in its installed source. A project's working directory and the MCP
catalog cannot register host scripts.
