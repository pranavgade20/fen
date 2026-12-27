"""Configure MCPs per process without rewriting shared login/config files."""
import json
import os
from pathlib import Path
import sys
import tomllib

tool = os.environ['FEN_AGENT']
config = json.loads(Path('/run/fen/client.json').read_text())
args = sys.argv[1:]
if args and args[0] == '--fen-shell':
    os.execvp('bash', ['bash', *args[1:]])
if tool == 'codex':
    command = ['codex', '--dangerously-bypass-approvals-and-sandbox', '-c', 'cli_auth_credentials_store="file"']
    # Overlay Fen's per-run MCP table; never edit the shared login config.
    servers = tomllib.loads(Path('/run/fen/mcp.toml').read_text())['mcp_servers']
    for name, settings in servers.items():
        for key, value in settings.items():
            if isinstance(value, dict):
                value = '{' + ', '.join(json.dumps(k) + '=' + json.dumps(v) for k, v in value.items()) + '}'
            else:
                value = json.dumps(value)
            command += ['-c', f'mcp_servers.{name}.{key}={value}']
elif tool == 'antigravity':
    # MCPs: ~/.gemini/config/mcp_config.json links to /run/fen/mcp.json (scripts/fen.py prepare_login_dirs).
    # --auto keeps Antigravity's own permission prompts, for a client that answers them (`agy acp` sends them as
    # session/request_permission). Headless -p runs can't answer them and deny instead.
    command = ['agy'] if config.get('auto') else ['agy', '--dangerously-skip-permissions']
elif tool == 'opencode':
    # MCPs, allowed permissions and manager instructions come from the run's config (scripts/fen.py
    # write_client_config), layered over ~/.config/opencode without rewriting it.
    os.environ['OPENCODE_CONFIG'] = '/run/fen/opencode.json'
    command = ['opencode']
else:
    # --mcp-config is variadic. A following boolean option must terminate it
    # before positional prompts or subcommands such as "auth login".
    # --auto: Claude's auto mode decides; prompts go to the PermissionRequest hook (permission.py), which asks the
    # run's approver through the host when one is configured.
    permissions = (['--permission-mode', 'auto', '--settings', '/usr/local/share/fen-auto-settings.json']
                   if config.get('auto') else ['--dangerously-skip-permissions'])
    command = ['claude', *permissions, '--mcp-config', '/run/fen/mcp.json', '--strict-mcp-config']
if config.get('manager') and tool != 'opencode':
    instructions = Path('/usr/local/share/fen-manager.txt').read_text()
    if tool == 'codex':
        command += ['-c', 'developer_instructions=' + json.dumps(instructions)]
    else:
        command += ['--append-system-prompt', instructions]
os.execvp(command[0], [*command, *args])
