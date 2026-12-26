#!/usr/bin/env python3
"""Explicit root-only integration test on an initialized fen host.

Creates two temporary runs, makes requests to example.com, tests browser screenshots
and network restrictions, then verifies monitor blocking and disposable cleanup.
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

root = Path(__file__).resolve().parents[1]
cfg = json.loads((root / "host.json").read_text())
if "components" in cfg and not {"codex", "claude", "playwright"}.issubset(cfg["components"]):
    raise SystemExit("Select Codex, Claude Code and Playwright with fen update --select before this test")
state = Path(cfg["state"])
workspace = Path(tempfile.mkdtemp(prefix="fen-test-", dir=cfg["home"]))
os.chown(workspace, cfg.get("uid", 1000), cfg.get("gid", 1000))
shutil.copy(root / "tests/probe.py", workspace / "probe.py")
os.chmod(workspace / "probe.py", 0o644)
(workspace / "probe-config.json").write_text(json.dumps({
    "prefix": cfg["prefix"], "blocked_networks": cfg["blocked_networks"]}))
(workspace / "probe-config.json").chmod(0o644)
processes, logs, records = {}, {}, {}


def fen(*args, **kwargs):
    return subprocess.run(["python3", "-I", str(root / "scripts/fen.py"), *args], check=True, **kwargs)


try:
    for tool in ("codex", "claude"):
        logs[tool] = tempfile.TemporaryFile(mode="w+")
        processes[tool] = subprocess.Popen(
            ["python3", "-I", str(root / "scripts/fen.py"), "run", "--workspace", str(workspace),
             tool, "--", "--fen-shell", "-c", "python3 /workspace/probe.py"],
            stdin=subprocess.DEVNULL, stdout=logs[tool], stderr=logs[tool])
    deadline = time.monotonic() + 240
    while not all((workspace / (tool + ".ready")).exists() for tool in processes):
        if any(p.poll() is not None for p in processes.values()):
            raise RuntimeError("A sandbox probe exited early")
        if time.monotonic() > deadline:
            raise RuntimeError("Timed out waiting for probes")
        time.sleep(1)
    records = {tool: json.loads((workspace / (tool + ".ready")).read_text()) for tool in processes}
    assert len({record["run_id"] for record in records.values()}) == 2
    registry = json.loads((state / "registry.json").read_text())
    for tool, record in records.items():
        name = registry[record["run_id"]]["agent_container"]
        container = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]
        assert not container["HostConfig"]["ReadonlyRootfs"]
        assert container["HostConfig"]["CapDrop"] == ["ALL"]
        capabilities = {cap.removeprefix("CAP_") for cap in container["HostConfig"]["CapAdd"]}
        assert {"SETUID", "SETGID", "CHOWN"}.issubset(capabilities)
        assert not {"NET_ADMIN", "NET_RAW", "SYS_ADMIN"}.intersection(capabilities)
        assert set(container["NetworkSettings"]["Networks"]) == {"mcp"}
        assert container["NetworkSettings"]["Networks"]["mcp"]["IPAddress"] == registry[record["run_id"]]["agent_ip"]
        expected = ".codex-docker" if tool == "codex" else ".claude-docker"
        assert any(m["Source"] == cfg["home"] + "/" + expected for m in container["Mounts"])
    fen("block", records["codex"]["run_id"])
    (workspace / "continue").touch()
    for tool, process in processes.items():
        assert process.wait(timeout=90) == 0, tool + " probe failed"
    active = json.loads((state / "registry.json").read_text())
    for record in records.values():
        run_id = record["run_id"]
        assert run_id not in active
        assert not (state / "runs" / run_id / "config").exists()
        assert not (state / "secrets/agents" / run_id).exists()
        for name in ("fen-" + run_id, "fen-browser-" + run_id):
            assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0
        events = [json.loads(line) for path in (state / "events").glob("*.jsonl")
                  for line in path.read_text().splitlines() if json.loads(line).get("run_id") == run_id]
        assert {"agent", "browser"}.issubset({e["role"] for e in events})
        assert any(e.get("url", "").startswith("https://example.com/") for e in events)
        assert "not-for-logs" not in json.dumps(events)
        assert all(e["schema_version"] == 1 for e in events)
    for tool in processes:
        fen("run", "--workspace", str(workspace), tool, "--", "--version")
        directory = ".codex-docker" if tool == "codex" else ".claude-docker"
        assert (Path(cfg["home"]) / directory / "fen-validation-marker").read_text() == records[tool]["run_id"]
        # A fresh run loses system/package changes while bind-mounted files survive.
        fen("run", "--workspace", str(workspace), tool, "--fen-shell", "-c",
            "test ! -e /fen-write-test && ! command -v hello && "
            f"test -s /workspace/{tool}.persistent-marker")
    # Claude's variadic --mcp-config option must not consume the subcommand.
    fen("run", "--workspace", str(workspace), "claude", "auth", "--help", stdout=subprocess.DEVNULL)
    print("PASS: writable disposable roots, sudo and package installs, persistent bind mounts, "
          "root egress restrictions, parallel browsers, screenshots, audit attribution/redaction, "
          "policy blocking, cleanup, and native CLI entrypoints")
finally:
    for process in processes.values():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
    if records:
        fen("unblock", records["codex"]["run_id"])
    for tool, log in logs.items():
        log.seek(0)
        print(tool + ":\n" + log.read())
        log.close()
    for directory in (".codex-docker", ".claude-docker"):
        (Path(cfg["home"]) / directory / "fen-validation-marker").unlink(missing_ok=True)
    shutil.rmtree(workspace)
