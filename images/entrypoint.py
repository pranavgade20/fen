"""Configure MCPs per process without rewriting shared login/config files."""
import json
import os
from pathlib import Path
import sys
import tomllib

tool = os.environ['FEN_AGENT']
config = json.loads(Path('/run/fen/client.json').read_text())
os.environ['FEN_MCP_TOKEN'] = config['token']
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
else:
    # --mcp-config is variadic. A following boolean option must terminate it
    # before positional prompts or subcommands such as "auth login".
    command = ['claude', '--dangerously-skip-permissions', '--mcp-config', '/run/fen/mcp.json', '--strict-mcp-config']
if config.get('manager'):
    instructions = Path('/usr/local/share/fen-manager.txt').read_text()
    if tool == 'codex':
        command += ['-c', 'developer_instructions=' + json.dumps(instructions)]
    else:
        command += ['--append-system-prompt', instructions]
os.execvp(command[0], [*command, *args])
