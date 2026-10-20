# Develop on the server

The current agent VM has:

| Path | Purpose |
| --- | --- |
| `/home/agent/repos/fen.git` | Bare Git remote, receiving pushes |
| `/home/agent/projects/fen` | Development checkout owned by the SSH user |
| `/opt/fen` | Installed runtime used by `fen` and systemd |
| `/var/lib/fen` | Private runtime credentials, logs and run state |

The bare remote rejects branch deletion and non-fast-forward pushes. Pushing
updates the Git remote; pull in the development checkout when you are ready.
There are no deployment hooks. The checkout has its own Git object files
instead of hard links to the bare remote's objects.

## From your computer

The SSH alias `hetzner-agents` connects to the agent VM through your existing
`hetzner` alias. On your own computer, use the SSH key already authorized on
both machines:

```sshconfig
Host hetzner-agents
    HostName 10.77.31.2
    User agent
    ProxyJump hetzner
    IdentityFile ~/.ssh/id_ed25519
    IdentitiesOnly yes
    ServerAliveInterval 30
```

The workspace checkout already has `origin` and an upstream for `main`.
After committing changes:

```sh
cd fen
git push
```

For a new checkout on another computer:

```sh
git clone hetzner-agents:/home/agent/repos/fen.git
```

## On the agent VM

```sh
ssh hetzner-agents
cd ~/projects/fen
git pull --ff-only
fen run codex
# Or:
fen run claude
```

Edits and Git commits made inside the sandbox persist in the checkout because
it is mounted at `/workspace`. Run network Git operations such as `git push`
from the host SSH shell. The server checkout's `origin` is the local bare repo;
that path is not mounted inside agent containers.

Set your Git commit identity once if it is not already configured:

```sh
git config user.name "Your Name"
git config user.email "you@example.com"
```

To share server-side edits back to your computer:

```sh
# On the server, after committing:
git push

# In your computer's checkout:
git pull --ff-only
```

If both checkouts have new commits, reconcile them explicitly before pushing.
Do not force-push over the other checkout's work.

## Install a reviewed revision

Editing the development checkout does not update the running gateway or agent
images. From the host SSH shell, after reviewing and committing a revision:

```sh
cd ~/projects/fen
git archive HEAD | sudo tar --no-same-owner --no-same-permissions -xf - -C /opt/fen
sudo fen build
sudo fen up
```

The archive contains tracked source files only; `.env`, `host.json`, credentials
and runtime state remain outside Git. Newly launched agents use the rebuilt
images. Existing runs continue with their existing images until they exit.

To prepare the same Git layout on another initialized host:

```sh
mkdir -p ~/repos ~/projects
git init --bare --initial-branch=main ~/repos/fen.git
git --git-dir="$HOME/repos/fen.git" config receive.denyNonFastForwards true
git --git-dir="$HOME/repos/fen.git" config receive.denyDeletes true
```

Push `main` from your source checkout, then on that host:

```sh
git clone --no-hardlinks ~/repos/fen.git ~/projects/fen
```
