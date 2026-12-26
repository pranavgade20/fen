"""Shared validation for the Slack user setup guide and the Fen secret command."""
import json
import re

# Filenames use the first DNS label or a legacy alias. Keep both labels for requests.
WORKSPACE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
SUBDOMAIN = re.compile(rf"{LABEL}(?:\.{LABEL})?")
TOKEN = re.compile(r"xoxc-[A-Za-z0-9_-]+")
COOKIE = re.compile(r"xoxd-(?:[A-Za-z0-9+/=_-]|%[0-9a-fA-F]{2})+")
# The original example credentials match the prefix and character rules.
PLACEHOLDERS = {"token": "xoxc-placeholder", "cookie": "xoxd-placeholder"}


def parse(value):
    error = "slack-user-session expects JSON with subdomain, token and cookie."
    try:
        data = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{error} Check the syntax at line {exc.lineno}, column {exc.colno}.") from None
    except (ValueError, RecursionError):
        raise ValueError(error) from None
    fields = {"subdomain": SUBDOMAIN, "token": TOKEN, "cookie": COOKIE}
    optional = {"route": re.compile(r"[A-Z][A-Z0-9]{1,31}(?::[A-Z][A-Z0-9]{1,31})?"),
                "version_ts": re.compile(r"[0-9]{10,11}")}
    if not isinstance(data, dict):
        raise ValueError(f"{error} Supply a single object.")
    # Only name known fields. Unexpected keys and values can contain secrets.
    if missing := fields.keys() - data.keys():
        raise ValueError(f"{error} Missing {', '.join(sorted(missing))}.")
    if data.keys() - fields.keys() - optional.keys():
        raise ValueError(f"{error} Remove extra fields.")
    for key, pattern in {**fields, **optional}.items():
        if key not in data:
            continue
        if not isinstance(data[key], str) or not pattern.fullmatch(data[key]) or data[key] == PLACEHOLDERS.get(key):
            raise ValueError(f"{error} Invalid {key} format.")
    return data
