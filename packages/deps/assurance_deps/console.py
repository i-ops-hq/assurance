"""What a console can take: the bytes it can encode, and the escapes it will act on.

On Windows, output sent to a pipe is encoded in the locale's code page rather than UTF-8, so a
report that is fine in a terminal can stop halfway when it is redirected. The text these commands
print is not under their control: a file path out of someone's repository, a command out of a
transcript, a key out of a settings file. `·`, which several reports use as a separator, has no
byte at all in some code pages.

The answer is to replace what cannot be encoded rather than to raise, which keeps the rest of the
report. It is deliberately not a reconfigure to UTF-8: a console that announced a code page is
telling the truth about what it can render, and writing UTF-8 at it produces mojibake instead of an
error, which is worse than a replacement character in the one place it was needed.

This lived twice, privately, in `session_cli` and `hook_setup`, and `coupling` shipped in 0.2.26
without it while printing paths read straight out of a git log.

WHY THIS FILE IS VENDORED INTO EVERY PACKAGE RATHER THAN IMPORTED FROM ONE. It first lived in
`assurance_budget`, which `assurance-cli` does not depend on -- so `assurance batch`, which prints an
em dash in its own `--help`, could not import it even in principle. `assurance-deps` and
`assurance-reach` declare no dependencies at all, deliberately: `deps` is the dependency gate, and
giving it a dependency to fix a console bug is a product statement rather than a refactor. There is
no module all of these packages can already import, so the choice was a new dependency on two
packages that advertise having none, or a copy per package with a gate that fails if the copies
diverge. The gate is what makes the copy different from the "lived twice, privately" above:
`test_the_vendored_console_copies_are_identical` compares them byte for byte.
"""

from __future__ import annotations

import sys
from collections.abc import Callable


def survive_narrow_consoles(*, stdout: bool = True) -> None:
    """Replace, rather than crash on, a character the console's encoding has no byte for.

    `stdout=False` for a process whose stdout carries a protocol rather than text for a person.
    Replacing a byte inside a JSON-RPC message corrupts it silently, where the error it replaced
    would at least have been visible; the MCP server is that case and says so where it writes its
    own messages to stderr instead.
    """
    streams = (sys.stdout, sys.stderr) if stdout else (sys.stderr,)
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if reconfigure is not None and encoding != "utf8":
            reconfigure(errors="replace")


# --- an escape the console will act on, rather than print -----------------------------------------

_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


def _windows_grants_virtual_terminal(stream: object) -> bool:
    """Ask conhost to interpret escapes on this stream's handle, and report whether it agreed.

    Every failure here is the same answer. A console from before Windows 10 1511 has no such mode,
    a redirected handle is not a console at all, and a stream that wraps something without a real
    file descriptor cannot be asked -- none of those is exceptional and all of them mean False, so
    the breadth of the `except` is the point rather than an oversight.

    It is asked rather than deduced. A Windows build number does not answer it: the mode is per
    handle, and a parent process that cleared it leaves a new build with escapes off.
    """
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & _ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | _ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def escapes_are_interpreted(
    stream: object,
    *,
    platform: str | None = None,
    enable: Callable[[object], bool] | None = None,
) -> bool:
    """Whether an ANSI escape written to `stream` will be acted on instead of printed.

    This is a different question from the one above, and getting them confused is how the bug this
    answers survived. `\x1b[K` is seven ASCII characters: every code page has a byte for all of
    them, so an encodability check -- which is what the rest of this module does -- correctly says
    the stream can carry it. A console that does not interpret it then renders it, and the reader
    sees the escape itself at the end of every redrawn line.

    On Windows that is the default and not an edge case: conhost ships with virtual-terminal
    processing off, Python does not turn it on, and Windows Terminal turning it on by default says
    nothing about the `cmd.exe` someone opened from the Start menu.

    `platform` and `enable` are injected by the tests, because the only honest way to check the
    Windows branch from a machine that is not Windows is to substitute the one call that is.
    """
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty) or not isatty():
        return False  # not a terminal: whatever reads this wants the text, not the cursor moved
    if (platform or sys.platform) != "win32":
        return True
    return (enable or _windows_grants_virtual_terminal)(stream)


__all__ = ["escapes_are_interpreted", "survive_narrow_consoles"]
