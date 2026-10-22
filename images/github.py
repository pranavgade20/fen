#!/usr/bin/env python3
"""Read the current run's optional credential for each gh or Git helper call."""
import os
from pathlib import Path
import sys


def main():
    env = dict(os.environ)
    try:
        env['GH_TOKEN'] = Path('/run/fen/github-token').read_text().strip()
    except FileNotFoundError:
        pass
    os.execve('/usr/bin/gh', ['gh', *sys.argv[1:]], env)


if __name__ == '__main__':
    main()
