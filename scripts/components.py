"""Components used by both the installer and the installed launcher."""
import json
from pathlib import Path

AGENTS = {"codex": "Codex", "claude": "Claude Code", "opencode": "OpenCode", "antigravity": "Antigravity"}
INTEGRATIONS = json.loads((Path(__file__).resolve().parents[1] / "integrations/catalog.json").read_text())
COMPONENTS = AGENTS | {key: item["label"] for key, item in INTEGRATIONS.items()}
DEFAULTS = [*AGENTS, *(key for key, item in INTEGRATIONS.items() if item.get("default"))]


def validate(names):
    unknown = set(names) - COMPONENTS.keys()
    if unknown:
        raise ValueError("Unknown component(s): " + ", ".join(sorted(unknown)))
    if not AGENTS.keys() & set(names):
        raise ValueError("Select at least one agent")
    return [name for name in COMPONENTS if name in names]


def restore_components(names):
    """Discard retired integrations without enabling new defaults on existing hosts."""
    return validate([name for name in names if name != "openaiDeveloperDocs"])


def parse_components(value, *, saved=False):
    if value == "all":
        return list(COMPONENTS)
    names = [item.strip() for item in value.split(",")]
    return restore_components(names) if saved else validate(names)


def choose(initial):
    """A terminal checklist with a numbered fallback for basic terminals."""
    import os
    import sys
    selected = set(initial)
    if os.environ.get("TERM", "dumb") != "dumb" and sys.stdout.isatty():
        try:
            import curses
        except ImportError:
            pass
        else:
            try:
                result = curses.wrapper(checklist, selected, curses)
                if result is not None:
                    return result
            except curses.error:
                pass
    numbers = {str(i): key for i, key in enumerate(COMPONENTS, 1)}
    while True:
        print("\nFen installation  (gateway and firewall included)")
        for i, (name, label) in enumerate(COMPONENTS.items(), 1):
            if i in (1, len(AGENTS) + 1):
                print("\nAgents" if i == 1 else "\nIntegrations")
            print(f"  {i:2}  [{'x' if name in selected else ' '}] {label}")
        try:
            command = input("\nNumbers to toggle, Enter to install, q to cancel > ").strip()
        except EOFError:
            raise KeyboardInterrupt from None
        if command.lower() == "q":
            raise KeyboardInterrupt
        if not command and selected & AGENTS.keys():
            return validate(selected)
        toggles = command.replace(",", " ").split()
        if not toggles or any(n not in numbers for n in toggles):
            print("Choose valid numbers and keep at least one agent selected.")
            continue
        selected.symmetric_difference_update({numbers[n] for n in toggles})


def checklist(screen, selected, curses):
    names = list(COMPONENTS)
    cursor = 0
    screen.keypad(True)
    curses.curs_set(0)
    while True:
        height, width = screen.getmaxyx()
        if height < len(names) + 8 or width < 56:
            return None
        screen.erase()

        def line(row, text, style=0):
            screen.addnstr(row, 2, text, width - 4, style)

        line(0, "Fen  /  Install components", curses.A_BOLD)
        line(1, "Gateway and firewall included. Connect accounts later.")
        line(3, "Agents", curses.A_BOLD)
        line(5 + len(AGENTS), "Integrations", curses.A_BOLD)
        for i, name in enumerate(names):
            row = i + (4 if name in AGENTS else 6)
            line(row, f" [{'x' if name in selected else ' '}] {COMPONENTS[name]} ",
                 curses.A_REVERSE if i == cursor else 0)
        line(len(names) + 7, "Up/down  Space toggles  Enter installs  Q cancels"
             if selected & AGENTS.keys() else "Select at least one agent to continue.", curses.A_BOLD)
        key = screen.getch()
        if key in (ord("q"), ord("Q"), 27):
            raise KeyboardInterrupt
        if key in (curses.KEY_UP, ord("k")):
            cursor = (cursor - 1) % len(names)
        elif key in (curses.KEY_DOWN, ord("j"), 9):
            cursor = (cursor + 1) % len(names)
        elif key == ord(" "):
            selected.symmetric_difference_update([names[cursor]])
        elif key in (10, 13, curses.KEY_ENTER) and selected & AGENTS.keys():
            return validate(selected)
