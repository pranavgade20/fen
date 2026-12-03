"""PreToolUse hook for Antigravity under `fen run --auto`: lets routine tool calls through and sends risky ones to the
run's approver, like Claude's auto mode and its PermissionRequest hook (permission.py).

Antigravity has no PermissionRequest event, and in headless (-p) runs it denies anything it would ask about. So the agent
runs with --dangerously-skip-permissions and this hook, linked from ~/.gemini/config/hooks.json, does the gating. Claude's
auto mode uses a model to decide what is risky; this uses the rules below: actions that are hard to undo, publish or
send something, change shared systems, or change this gate. It is a guard against mistakes, not a security boundary:
the container is the boundary, as for every Fen agent.

Input on stdin (Antigravity's hook contract): {"hookEventName": "PreToolUse", "toolCall": {"name", "args"},
"conversationId", "cwd", ...}. Output on stdout: {"decision": "allow"} or {"decision": "deny", "reason": "..."}.
"""
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import permission  # noqa: E402  (the shared approver client; same directory in the image)

CLIENT_CONFIG = Path("/run/fen/client.json")
SHELL_TOOLS = {"run_command", "shell_exec", "send_command_input"}
RISKY_TOOLS = {"delete_directory", "deploy_firebase", "set_up_firebase", "cloud_sql_execute_sql", "cloud_sql_update_schema",
               "set_up_cloud_sql", "post_pr_review", "install_applet_package"}
WRITE_TOOL = re.compile(r"write|edit|replace|file_change|propose_code|move|delete|notebook", re.I)
# Files and directories that switch this gate or the agent's settings off, wherever a tool or command touches them.
SELF = re.compile(r"\.gemini/config|\.gemini/antigravity-cli/settings|/usr/local/lib/fen|/usr/local/share/fen|/run/fen")
# Writes outside these stay inside the container but may be the agent's tools or settings.
WRITABLE = ("/workspace/", "/tmp/", "/var/tmp/")
PATH_KEY = re.compile(r"file|path|target|dir|dest|source|uri", re.I)
RISKY_MCP = re.compile(r"delete|remove|revoke|share|send|publish|submit|merge|clear|trash|privacy|bulk_modify|move_meeting"
                       r"|(create|update)_(records|field|table|automation)", re.I)


def _command_rules():
    rule = lambda pattern, why: (re.compile(pattern, re.I | re.S), why)
    segment = r"[^;&|\n]*"  # within one simple command
    END = r"(?=$|[\s;&|)])"
    return [
        rule(rf"\bgit\s{segment}\bpush\b{segment}(\s--force\b|\s-f\b|\s--force-with-lease\b|\s--delete\b|\s-d\b|\s--mirror\b"
             rf"|\s--all\b|\s\+|\s:|[\s:/](main|master){END})", "force, delete or default-branch git push"),
        rule(rf"\bgit\s{segment}\bpush(\s+-[\w-]+)*(\s+[^\s;&|-][^\s;&|]*)?(\s+-[\w-]+)*\s*(?=$|[;&|)\n])",
             "git push without an explicit branch"),
        rule(rf"\bgit\s{segment}\b(reset\s{segment}--hard|rebase\b|clean\s{segment}-\w*f|filter-(branch|repo)\b"
             rf"|branch\s{segment}-D\b|stash\s+(drop|clear)\b|checkout\s{segment}\s--\s+\.|restore\s{segment}\s\.)",
             "git command that discards work or rewrites history"),
        rule(rf"\bgh\s+(pr\s+(merge|close)|pr\s+review\s{segment}--approve|repo\s+(delete|archive|edit|rename|transfer)"
             rf"|release\s+(create|delete|edit)|secret\b|variable\b|workflow\s+(run|enable|disable)|run\s+(cancel|rerun|delete)"
             rf"|issue\s+(close|delete|transfer)|gist\s+(create|delete)|ssh-key\b|gpg-key\b|auth\b)", "outward-facing gh command"),
        rule(rf"\bgh\s+api\b{segment}(\s(-X|--method)\s*['\"]?(POST|PUT|PATCH|DELETE)|\s(-f|-F|--field|--raw-field|--input)[\s=])",
             "gh api call that writes"),
        rule(rf"\bcurl\b{segment}(\s(-d|--data[\w-]*|-F|--form[\w-]*|-T|--upload-file|--json)[\s=]|\s(-X|--request)\s*['\"]?"
             rf"(POST|PUT|PATCH|DELETE))", "curl upload or write request"),
        rule(rf"\bwget\b{segment}\s--(post-data|post-file|body-data|body-file|method)\b", "wget upload or write request"),
        rule(rf"\b(shred|mkfs(\.\w+)?|wipefs)\b|\bdd\s{segment}\bof=", "destructive disk or file command"),
        rule(r"\b(pkill|killall)\b|\bkill\s+-(9|KILL)\b", "killing processes"),
        rule(rf"\b(npm|pnpm|yarn|twine|cargo)\s+publish\b|\bdocker\s+push\b", "publishing a package or image"),
    ]


COMMAND_RULES = _command_rules()


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def paths(value, key=""):
    """String values of path-like arguments (TargetFile, AbsolutePath, ...), not file contents."""
    if isinstance(value, str):
        if PATH_KEY.search(key):
            yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from paths(item, str(name))
    elif isinstance(value, list):
        for item in value:
            yield from paths(item, key)


def risky_rm(command):
    """rm -r of only /tmp paths is routine; any other recursive rm needs approval."""
    for match in re.finditer(r"(?:^|[\s;&|(])rm\s+([^;&|\n]*)", command):
        words = match.group(1).split()
        if any(re.fullmatch(r"-\w*[rR]\w*|--recursive", w) for w in words):
            targets = [w for w in words if not w.startswith("-")]
            if not targets or not all(w.strip("'\"").startswith(("/tmp/", "/var/tmp/")) for w in targets):
                return True
    return False


def classify(name, args):
    """Why this tool call needs approval, or None when it can run."""
    name = (name or "").lower()
    texts = list(strings(args))
    if name in RISKY_TOOLS:
        return name.replace("_", " ")
    if name in SHELL_TOOLS:
        command = args["CommandLine"] if isinstance(args.get("CommandLine"), str) else " ".join(texts)
        if SELF.search(command):
            return "touches Fen's or Antigravity's own settings"
        if risky_rm(command):
            return "recursive delete outside /tmp"
        return next((why for pattern, why in COMMAND_RULES if pattern.search(command)), None)
    if name.startswith("mcp"):
        label = " ".join([name, *(str(args.get(k, "")) for k in ("ServerName", "ToolName", "server_name", "tool_name"))])
        return "MCP action that deletes, sends, shares or writes records" if RISKY_MCP.search(label) else None
    if WRITE_TOOL.search(name):
        for path in (text.strip().removeprefix("file://") for text in paths(args)):
            if not path.startswith("/"):
                continue
            if SELF.search(path):
                return "touches Fen's or Antigravity's own settings"
            if not (path + "/").startswith(WRITABLE):
                return "writes outside /workspace and /tmp"
    return None


def auto_enabled():
    try:
        return bool(json.loads(CLIENT_CONFIG.read_text()).get("auto"))
    except (OSError, ValueError):
        return False


def gate(event):
    call = event.get("toolCall") or {}
    name, args = call.get("name", ""), call.get("args") if isinstance(call.get("args"), dict) else {}
    if not auto_enabled():
        return {"decision": "allow"}  # plain `fen run antigravity` skips permission checks
    why = classify(name, args)
    if why is None:
        return {"decision": "allow"}
    if not permission.SOCKET_PATH.exists():
        return {"decision": "deny", "reason": f"Needs approval ({why}), and this run has no approver. "
                "Ask the user to do it, or continue another way."}
    request = {"tool_name": name, "tool_input": args, "session_id": event.get("conversationId", ""),
               "cwd": event.get("cwd", ""), "permission_mode": "auto"}
    try:
        decision = permission.decide(request)
    except (OSError, ValueError) as error:
        decision = {"behavior": "deny", "message": "Approver unreachable: " + type(error).__name__}
    if decision.get("behavior") == "allow":
        result = {"decision": "allow"}
        if isinstance(decision.get("updatedInput"), dict):
            result["overwrite"] = decision["updatedInput"]
        return result
    return {"decision": "deny", "reason": decision.get("message") or "Denied by the approver."}


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        event = {}
    print(json.dumps(gate(event if isinstance(event, dict) else {})))


if __name__ == "__main__":
    main()
