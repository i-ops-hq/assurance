"""Every `assurance` command this README tells a reader to run must exist.

The sibling packages test that their ```python blocks execute. This README has none: it is the
front door and its blocks are shell, which is what a reader types. Copying the sibling test here
would have asserted "at least one python example" against a README that correctly has none, and
failed for being in the wrong shape rather than for anything being wrong.

So this checks the property that actually matters at the front door. A README naming a command
that no longer exists is the worst documentation defect this repository can ship, because it is
the first thing anybody runs and it fails in front of someone who has not decided to trust us yet.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

README = Path(__file__).resolve().parent.parent / "README.md"

#: ```bash / ```console / ```sh fences, and the bare ``` ones, which this README also uses.
_FENCE_RE = re.compile(r"```(?:bash|console|sh)?\s*\n(.*?)```", re.DOTALL)

#: `uvx assurance audit`, `uvx assurance@latest hook install`, `assurance notices` — the word
#: after `assurance`, with any `@version` on the package name stripped.
# `[ \t]+` and not `\s+`: with \s this matched across a line ending, so a line finishing
#: `i-ops-hq/assurance` captured the first word of the NEXT line and reported `claude` as a
#: missing subcommand. The pattern reached past its subject, which is the defect this file exists
#: to catch, committed inside the file that catches it.
_COMMAND_RE = re.compile(r"\bassurance(?:@[\w.]+)?[ \t]+([a-z][a-z-]*)")

#: Words that follow `assurance` without being subcommands.
_NOT_SUBCOMMANDS = frozenset({"and", "or", "is", "to", "in", "on", "the", "as", "at"})


def _subcommands_the_readme_names() -> set[str]:
    text = README.read_text(encoding="utf-8")
    found: set[str] = set()
    for block in _FENCE_RE.findall(text):
        for word in _COMMAND_RE.findall(block):
            if word not in _NOT_SUBCOMMANDS:
                found.add(word)
    return found


def test_the_readme_names_commands_to_run() -> None:
    """A front-door README with no command in it is a defect of its own."""
    named = _subcommands_the_readme_names()
    assert named, "the README names no `assurance <command>` for a reader to run"


def test_every_command_the_readme_names_exists() -> None:
    """Checked against `--help`, not against a list kept here, which would be a second home."""
    named = _subcommands_the_readme_names()
    help_text = subprocess.run(
        [sys.executable, "-m", "assurance_cli", "--help"],
        capture_output=True, text=True,
    )
    assert help_text.returncode == 0, help_text.stdout + help_text.stderr
    available = set(re.findall(r"^\s{2,}([a-z][a-z-]*)", help_text.stdout, re.M))
    assert available, "could not read any subcommand out of --help, so this test proves nothing"

    missing = sorted(c for c in named if c not in available)
    assert not missing, (
        f"the README tells a reader to run {missing}, and the installed CLI has no such "
        f"command. Either the README is stale or the command was renamed; the available ones "
        f"are {sorted(available)}"
    )
