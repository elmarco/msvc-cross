"""Entry point for ``./gen rpm|meson`` (or ``python3 -m msvc``)."""

from __future__ import annotations

import sys

from msvc import meson, rpm

COMMANDS = {"rpm": rpm.main, "meson": meson.main}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(f"Usage: gen <{'|'.join(COMMANDS)}> [options]")
        print(f"\nRun `gen <command> --help` for command-specific options.")
        sys.exit(0)
    cmd = sys.argv[1]
    if cmd not in COMMANDS:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        print(f"Usage: gen <{'|'.join(COMMANDS)}> [options]", file=sys.stderr)
        sys.exit(1)
    sys.argv.pop(1)
    COMMANDS[cmd]()


if __name__ == "__main__":
    main()
