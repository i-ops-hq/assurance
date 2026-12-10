"""The redirected case, end to end, through the installed console scripts.

Everything else about this area is checked with fakes: `test_windows.py` substitutes a platform and
a console mode, because the only honest way to exercise the Windows branch from a Mac is to replace
the one call that is Windows. That leaves the case the guards actually exist for untested by
anything that runs a process -- stdout redirected to a file or a pipe, where it is not a terminal
and the encoding is the locale's code page rather than UTF-8.

The laptop pass written for 2026-12-09 was meant to cover it by hand and did not: the command used
`&&`, Windows PowerShell 5.1 rejects that as a parse error, and the run never happened. A thing that
has to be remembered by a person once a release is not a check. These spawn real processes, with
`PYTHONIOENCODING` naming a narrow code page, and read the bytes that came back.

They are not skipped off Windows. `cp437` exists in every Python, a pipe is not a terminal on any
platform, and the two properties being asserted -- no escape into a file, no truncated report -- are
the properties on all of them. The Windows matrix runs the same file and adds the real console.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

# Everything that prints text for a person. `assurance-mcp` is deliberately absent: its stdout
# carries JSON-RPC, so it guards stderr only, and a replacement byte inside a message would corrupt
# it silently -- which is the one case where crashing is the better answer.
ENTRY_POINTS = (
    "assurance",
    "assurance-authority",
    "assurance-budget",
    "assurance-deps",
    "assurance-reach",
)

NARROW = "cp437"  # what `chcp` reports on a US Windows install, and it has no byte for an em dash


def _script(name: str) -> Path:
    """The console script beside the interpreter running these tests, which is the one just built."""
    folder = Path(sys.executable).parent
    for candidate in (folder / name, folder / f"{name}.exe"):
        if candidate.exists():
            return candidate
    pytest.skip(f"{name} is not installed beside {sys.executable}")


def _run(name: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    # capture_output makes both streams pipes, so `isatty()` is false and the encoding is the one
    # PYTHONIOENCODING names. That is the redirected case, reproduced without needing a console.
    return subprocess.run(
        [str(_script(name)), *args],
        capture_output=True,
        env={**_environ(), "PYTHONIOENCODING": NARROW},
        timeout=120,
    )


def _environ() -> dict[str, str]:
    import os

    return dict(os.environ)


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_a_redirected_entry_point_sends_no_escape_and_does_not_crash(name: str) -> None:
    """Redirected to a pipe under a code page with no em dash, every entry point still answers.

    A `UnicodeEncodeError` here is the original bug: the write dies partway and the file holds half
    a report. An escape here is the bug the console guard was added for: `\\x1b[` encodes in every
    code page, so nothing upstream stops it, and a file is not a console that can act on it.
    """
    done = _run(name, "--help")
    assert done.returncode == 0, done.stderr.decode(NARROW, "replace")
    assert b"Traceback" not in done.stderr, done.stderr.decode(NARROW, "replace")
    assert b"UnicodeEncodeError" not in done.stderr
    assert b"\x1b[" not in done.stdout, f"{name} wrote an escape into a pipe"
    assert done.stdout.startswith(b"usage:"), repr(done.stdout[:60])


def test_a_bare_invocation_into_a_pipe_is_the_help_text_and_not_the_wizard() -> None:
    """A pipe gets the help text, and this does NOT hold the new veto. Measured, not assumed.

    Removing `escapes_are_interpreted` from `wants_a_wizard` and running this file leaves 8 passing,
    because `at_a_terminal` already vetoes a pipe and did so before any of this. What fires it is
    removing both. So read this as a regression guard on the non-terminal behaviour as a whole; the
    new veto's own contribution -- a real console that refuses the virtual-terminal mode -- cannot
    be reached from a pipe on any platform, and is held by the faked tests in `test_windows.py`.

    Written down because the opposite belief is the easy one to hold: the test passes, the new code
    is in the function it tests, and nothing says the pass was not caused by it.
    """
    done = _run("assurance")
    assert done.returncode == 0, done.stderr.decode(NARROW, "replace")
    assert b"\x1b[" not in done.stdout, "the wizard drew itself into a pipe"
    assert b"\xe2\x86\x91/\xe2\x86\x93 choose" not in done.stdout  # the wizard's key hint, in UTF-8
    assert b"--help for more" in done.stdout, repr(done.stdout[-80:])


def test_the_one_character_a_narrow_code_page_cannot_take_is_replaced_not_dropped() -> None:
    """`assurance` with no arguments is 1837 bytes and exactly one of them is not ASCII.

    The em dash in the first line is the whole encoding surface of that screen. Under cp437 it has
    no byte, so `survive_narrow_consoles` replaces it and the line survives. Two failures are being
    excluded at once: the report stopping where the dash was, and the dash arriving as the three
    UTF-8 bytes drawn as `a~`-mojibake, which is what reconfiguring the stream to UTF-8 would do.
    """
    done = _run("assurance")
    first = done.stdout.split(b"\n", 1)[0]
    assert first == b"assurance ? your AI agent says it's done. This tells you what it didn't check.", repr(first)
    assert b"\xe2\x80\x94" not in done.stdout, "an em dash was written as UTF-8 at a cp437 stream"
    assert done.stdout.endswith(b"assurance <command> --help for more.\n"), repr(done.stdout[-60:])


def test_a_report_redirected_under_a_narrow_code_page_arrives_whole() -> None:
    """The demo audit, which prints paths and commands and the `-` separators, into a pipe.

    `--demo` carries its own packaged transcript, so this needs no repository and no session file:
    the same reason it is the first command in the Windows pass.
    """
    done = _run("assurance", "audit", "--demo")
    assert b"Traceback" not in done.stderr, done.stderr.decode(NARROW, "replace")
    assert b"\x1b[" not in done.stdout
    assert done.stdout.rstrip().endswith(b"to audit your own.)"), repr(done.stdout[-80:])
