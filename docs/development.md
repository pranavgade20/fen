# Develop and update Fen

Keep your source in an ordinary directory on the host, such as `~/projects/fen`.
It can be a Git checkout or a plain directory. Install once:

```sh
cd ~/projects/fen
./install.sh
```

The installer sets up dependencies and services and remembers the absolute
source path. It chooses the existing UID 1000 account as the operator, or creates
`agent` if necessary. No bare Git remote, deployment hook, or manual copy to
`/opt/fen` is required.

| Path | Purpose |
| --- | --- |
| `~/projects/fen` | Editable source; the filesystem update source |
| `/opt/fen` | Installed, root-owned runtime used by `fen` and systemd |
| `/var/lib/fen` | Private credentials, logs and run state |

Edit and test in the source directory, including with `fen run codex` or
`fen run claude`. Changes made inside the sandbox persist in this directory.
When ready, run from the **host shell**:

```sh
fen update
```

This copies the current source, including uncommitted changes and new files,
removes obsolete installed source, refreshes dependencies, rebuilds images,
and updates services. It never pulls or modifies your checkout. `.git`, `.env`,
`host.json`, local state and build caches are excluded from the source copy.
Existing host configuration and private runtime state remain in place.

Existing agents keep their current images; launch new runs to use rebuilt
images. Updating the shared gateway can briefly interrupt active connections.
Updating requires administrative sudo access, just like installing.

If you prefer to update directly from a Git remote, install with its URL:

```sh
./install.sh git@your-git-host:team/fen.git --ref main
fen update
```

Without `--ref`, the installer records the repository's default branch at
installation time. Updates fetch that same branch; an explicit tag stays on
that tag. Git fetches use the invoking administrator's credentials.

To move the filesystem source, switch to a different source, or migrate an old
installation, rerun `./install.sh` from the desired directory (or pass a Git URL).
Existing network settings, blocked networks, operator, state path, credentials
and login state are retained without repeating the original flags.
