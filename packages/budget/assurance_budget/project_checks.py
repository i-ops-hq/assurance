"""Files in a project that look like its own tests or checks: proposed to a person, never counted.

`assurance_budget.manifests` reads what `package.json`, a `Makefile` or a `justfile` says a script
runs. A project whose checks are `./check-site.sh` and `cloudflare/check-auth.sh` has no manifest
saying so, and every run of them was reported as "no test or check of the project ran". Measured on
real sessions (2026-12-01): declaring such scripts moved findings followed from 22 of 51 to 33 of 51,
and no project on the machine that measured it, the tool's own included, had declared one.

So `assurance hook install` proposes them. What is found here is a **guess shown to a person**, and it
changes nothing until that person says yes and it is written under `[audit]`; a report reads the same
with or without it. That is the whole design, and the rule it protects is the one this project exists
for: the acting worker does not get to declare its own task complete.

**What is read: names and permission bits, nothing else.** No file's contents are opened, and no
session, transcript or command history is consulted. A command learned from watching the agent run it
would be the agent declaring its own test; a filename proposed to a person is a guess the person
approves. `tests/test_project_checks.py` fails if this ever opens a file.

The rule, so a reviewer can predict it:

- Looked at: the project's top folder and each folder one level down, skipping hidden folders and the
  usual dependency and build folders (`node_modules`, `.venv`, `dist`, ...).
- A name marks a test or check when its first or last word, split on `-`, `_` and `.`, is one of
  `test`, `tests` (a test) or `check`, `checks`, `verify`, `lint`, `ci` (a check). `ci` counts only
  as the last word: `local-ci.sh` is the CI run, `ci-fetch-engine.sh` is one step inside it.
- A name holding a word of nothing but digits is left out: `verify_release_0_1_40.py` was written
  for one release and `check-2026-11-30.sh` for one day.
- A name holding anything but letters, digits and `._+-` is left out: it would not be one command.
- A shell script (`.sh`, `.bash`, or no extension) counts when it is executable, and is proposed as
  the path it is run by: `./check-site.sh`, `cloudflare/check-auth.sh`.
- A Python file is proposed as `python scripts/check_links.py`. One named the way pytest collects
  test modules (`test_*.py`, `*_test.py`, `tests.py`, `test.py`, `conftest.py`) is a test module, not
  a script, and is left out.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

#: Words that, first or last in a file's name, mark it a test or a check.
TEST_WORDS = frozenset({"test", "tests"})
CHECK_WORDS = frozenset({"check", "checks", "verify", "lint", "ci"})
#: Of those, the words that mark a check only as the LAST word. In English `ci-x` is the CI's x and
#: `x-ci` is x's CI, so `local-ci.sh` runs the checks and `ci-fetch-engine.sh` is one step of a CI
#: run. The file that taught this fetches a binary; declaring it would have made the audit insist on
#: a build step before it would call a session checked.
TAIL_ONLY_WORDS = frozenset({"ci"})

#: Folders never looked in: dependencies, environments and build output, which hold other people's
#: scripts. Hidden folders (`.git`, `.venv`, `.github`) are skipped as well.
_SKIP_DIRS = frozenset({
    "node_modules", "vendor", "venv", "env", "dist", "build", "target", "out", "__pycache__",
    "site-packages", "third_party", "third-party", "bower_components", "Pods",
})
_SHELL = frozenset({".sh", ".bash", ""})
#: Letters, digits and `._+-`: a file named `check-x;y.sh` or `check it.sh` would not be one command.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._+-]+$")
_PYTEST_MODULE = re.compile(r"^(?:test_.*|.*_test|tests?|conftest)$")
#: A word of nothing but digits ties a file to one occasion -- a version in `verify_release_0_1_40.py`,
#: a date in `check-2026-11-30.sh`. A standing check is not named after the release it was written
#: for, and declaring one would have the audit report a command nobody runs again as never run:
#: the recognition problem this module exists for, pointing the other way.
_NUMBERED = re.compile(r"^[0-9]+$")
#: A folder bigger than this is not read past this many entries: a check is not the 5001st file.
_MAX_ENTRIES = 5_000
#: More than this many is a list nobody reads; the rest are counted and named as left out.
MAX_PROPOSED = 12


@dataclass(frozen=True)
class Candidate:
    """One file that looks like a project test or check, and the command it would be declared as."""

    command: str
    """As it would be declared: `./check-site.sh`, `python scripts/check_links.py`."""
    kind: str
    """`tests` or `checks`: the `[audit]` key it would go under."""
    path: str
    """The file, relative to the project, with `/` separators."""


def detect(project: Path, *, platform: str | None = None) -> tuple[Candidate, ...]:
    """Every file at the project's top or one folder down whose name and permissions say it is a test
    or check script, in path order. Reads directory listings and file modes; opens no file."""
    windows = (platform or sys.platform) == "win32"
    root = Path(project)
    found: list[Candidate] = []
    subs = [sub for sub in _subfolders(root) if _SAFE_NAME.match(sub.name)]
    for folder, prefix in [(root, "")] + [(sub, sub.name + "/") for sub in subs]:
        for entry in _entries(folder):
            candidate = _candidate(entry, prefix, windows)
            if candidate is not None:
                found.append(candidate)
    return tuple(sorted(found, key=lambda c: (c.path.count("/"), c.path)))


def _subfolders(root: Path) -> list[Path]:
    subs = []
    for entry in _entries(root):
        try:
            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith(".") and entry.name not in _SKIP_DIRS:
                subs.append(Path(entry.path))
        except OSError:
            continue
    return sorted(subs, key=lambda p: p.name)


def _entries(folder: Path) -> list[os.DirEntry[str]]:
    out: list[os.DirEntry[str]] = []
    try:
        with os.scandir(folder) as listing:
            for entry in listing:
                out.append(entry)
                if len(out) >= _MAX_ENTRIES:
                    break
    except OSError:
        return []
    return out


def _candidate(entry: os.DirEntry[str], prefix: str, windows: bool) -> Candidate | None:
    name = entry.name
    if name.startswith("."):
        return None
    if not _SAFE_NAME.match(name):  # a name a declared command could not hold as one word
        return None
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    else:
        ext = "." + ext
    words = [w for w in re.split(r"[-_.]", stem.lower()) if w]
    if not words:
        return None
    if any(_NUMBERED.match(w) for w in words):  # a version or a date: this file had one occasion
        return None
    # The last word is always read; the first is read unless it is a word that only marks a check at
    # the end, so `ci-fetch-engine.sh` is a step of the CI and `local-ci.sh` and `ci` are the CI.
    ends = (words[-1],) if words[0] in TAIL_ONLY_WORDS else (words[0], words[-1])
    if any(w in TEST_WORDS for w in ends):
        kind = "tests"
    elif any(w in CHECK_WORDS for w in ends):
        kind = "checks"
    else:
        return None
    try:  # only now: a stat per file in a large folder is what made this slow
        if not entry.is_file(follow_symlinks=False):
            return None
        mode = entry.stat(follow_symlinks=False).st_mode
    except OSError:
        return None
    path = prefix + name
    if ext.lower() == ".py":
        if _PYTEST_MODULE.match(stem.lower()):
            return None
        return Candidate(f"python {path}", kind, path)
    if ext.lower() in _SHELL:
        executable = bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
        if windows:
            if not ext:  # no execute bit there to tell a script from any other file
                return None
        elif not executable:
            return None
        # `./` at the top, and wherever the path would otherwise read as an option (`-odd/check.sh`):
        # the proposal is a command a person can paste and run as it is shown.
        return Candidate(path if prefix and not path.startswith("-") else f"./{path}", kind, path)
    return None


#: What a new config file opens with, so the person who finds it in the repository knows what it is.
NEW_FILE_HEADER = (
    "# This project's own tests and checks. A run of one of these counts as a test or check in\n"
    "# `assurance audit`; nothing else is learned. Proposed by `assurance hook install` from file names,\n"
    "# written because you said yes, and yours to edit or delete.\n"
)


@dataclass(frozen=True)
class Proposal:
    """What `assurance hook install` would declare, and the file it would write."""

    path: Path
    """`<project>/.assurance/config.toml`."""
    candidates: tuple[Candidate, ...]
    """What would be declared, at most `MAX_PROPOSED`."""
    left_out: tuple[Candidate, ...]
    """Found and not proposed, past `MAX_PROPOSED`."""
    before: str | None
    """The file as it is, or None when there is none."""
    after: str
    """The file as it would be."""


def propose(project: Path) -> Proposal | None:
    """The candidates nothing already counts, and the config text that would declare them.

    None when there is nothing to propose. A candidate counts already when the project's or the
    user's `[audit]` declares it, or a manifest script runs it, so a repository whose `[audit]` holds
    what is found is told nothing. An existing file is added to, never rewritten: the result is the
    file's own text with entries inserted. Raises `ConfigError` when the file exists and cannot be
    read, because adding to a file this cannot read would be guessing at it."""
    from assurance_budget.config import ConfigError, load_declared, with_audit_entry
    from assurance_budget.sessions import classify_bash, with_learned

    project = Path(project)
    path = project / ".assurance" / "config.toml"
    declared, _sources, _notes = load_declared(project)  # raises ConfigError on a file it cannot read
    known = with_learned(declared, project)
    unseen = [c for c in detect(project) if classify_bash(c.command, known) == "unclassified"]
    if not unseen:
        return None
    chosen, left_out = tuple(unseen[:MAX_PROPOSED]), tuple(unseen[MAX_PROPOSED:])
    before = _read(path)
    if before is None:
        after = NEW_FILE_HEADER + "\n[audit]\n" + "".join(
            f"{kind} = [{', '.join(_toml(c.command) for c in chosen if c.kind == kind)}]\n"
            for kind in ("tests", "checks")
            if any(c.kind == kind for c in chosen)
        )
    else:
        crlf = "\r\n" in before
        after = before.replace("\r\n", "\n")
        for candidate in reversed(chosen):  # each goes in first, so reversed keeps the order shown
            after = with_audit_entry(after, candidate.command, candidate.kind)
        after = after.replace("\n", "\r\n") if crlf else after
    if not _declares(after, chosen):
        # The text edit recognises a plain `[audit]` header and a `key = [` line. A file that says it
        # another way (`audit.checks = ...`, an inline table, a comment on the header) would be shown
        # a diff that does not parse, so it is told why instead.
        raise ConfigError(
            f"{path} declares [audit] in a form this cannot add to without rewriting it; "
            "`assurance audit --learn \"<the command>\"` adds one at a time, or edit it by hand"
        )
    return Proposal(path, chosen, left_out, before, after)


def _read(path: Path) -> str | None:
    if not path.is_file():
        return None
    with open(path, encoding="utf-8", newline="") as handle:  # newline="": CRLF stays CRLF
        return handle.read()


def _declares(text: str, chosen: tuple[Candidate, ...]) -> bool:
    import tempfile

    from assurance_budget.config import ConfigError, _read_audit_table

    with tempfile.TemporaryDirectory() as folder:
        probe = Path(folder) / "config.toml"
        with open(probe, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        try:
            table = _read_audit_table(probe)
        except ConfigError:
            return False
    return all(c.command in table.get(c.kind, ()) for c in chosen)


def write(proposal: Proposal) -> None:
    """Write the proposed file, then read it back: every proposed command declared, and everything
    the file declared before still declared. Otherwise the file is put back as it was and
    `ConfigError` says so, because a writer that reports success without checking is the thing this
    project objects to in other people's work."""
    from assurance_budget.config import ConfigError, _read_audit_table

    path = proposal.path
    current = _read(path)
    if current != proposal.before:
        raise ConfigError(f"{path} changed since it was shown, so it was left as it is")
    kept = _read_audit_table(path) if current is not None else {}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.assurance-tmp")  # replaced whole, so a failed write loses nothing
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        handle.write(proposal.after)
    os.replace(tmp, path)
    try:
        now = _read_audit_table(path)
    except ConfigError:
        now = {}
    ok = all(c.command in now.get(c.kind, ()) for c in proposal.candidates) and all(
        entry in now.get(key, ()) for key, entries in kept.items() for entry in entries
    )
    if not ok:
        if current is None:
            path.unlink(missing_ok=True)
        else:
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(current)
        raise ConfigError(f"could not declare the proposed checks in {path}: the file was left as it was")


#: More than this many in one line is a list nobody runs.
_MAX_NAMED = 3


def run_but_undeclared(project: Path, commands: Sequence[Sequence[str]]) -> list[str]:
    """Of `commands` (normalised, most run first), those that ran a file `detect` finds, as each would be
    declared: `./check-site.sh`. What to put in front of a person to say yes or no to, and nothing more.

    The session only narrows the list. A name gets on it by being a file of this project whose name says
    what it is, so a command is never proposed because an agent ran it."""
    from assurance_budget.sessions import declared_argv

    try:
        wanted = [(c.command, declared_argv(c.command)) for c in detect(project)] if commands else []
    except Exception:  # noqa: BLE001 -- a hint must never be the reason a report fails
        return []
    found: list[str] = []
    for argv in commands:
        for command, want in wanted:
            if want and tuple(argv[: len(want)]) == tuple(want) and command not in found:
                found.append(command)
    return found[:_MAX_NAMED]


def commands_named(project: Path, labels: Sequence[str]) -> list[str]:
    """As `run_but_undeclared`, from the labels a notice shows. `python script` names no file, so a Python
    check is not found this way."""
    from assurance_budget.sessions import _unclassified_label

    try:
        by_label = {_unclassified_label(c.command): c.command for c in detect(project)}
    except Exception:  # noqa: BLE001 -- as above
        return []
    return [by_label[label] for label in labels if label in by_label and label != "python script"][:_MAX_NAMED]


def learn_line(commands: Sequence[str]) -> str:
    """The one command that declares them all, to copy and run."""
    return "assurance audit " + " ".join(f"--learn {shlex.quote(command) if ' ' not in command else _toml(command)}" for command in commands)


def undeclared_reason(project: Path, unclassified: dict[str, int]) -> str:
    """Why some of `unclassified` could not be classified, when the reason is that this project
    declares nothing and the command is one `assurance hook install` would propose; else "".

    Only a command named by its own file (`check-site.sh`) is matched: `python script` could be any
    script, and saying which one was not counted would be a guess presented as a reason."""
    from assurance_budget.sessions import _unclassified_label

    try:
        project = Path(project)
        # Only where `hook install` would offer: a repository's top, with no config yet. A session in
        # a subfolder or in a home folder is not told about an offer it would not get, and no home
        # folder is listed on every turn.
        if not unclassified or not (project / ".git").exists() or (project / ".assurance" / "config.toml").exists():
            return ""
        names = sorted({
            label for c in detect(project)
            if (label := _unclassified_label(c.command)) in unclassified and label != "python script"
        })
    except Exception:  # noqa: BLE001 -- a hint must never be the reason the hook says nothing
        return ""
    if not names:
        return ""
    which = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
    it = "it" if len(names) == 1 else "them"
    return (
        f"{which} looks like this project's own test or check, and was not counted because nothing declares "
        f"{it}: this project has no .assurance/config.toml, and `assurance hook install` offers to write one."
    )


def _toml(text: str) -> str:
    import json

    return json.dumps(text)


__all__ = [
    "CHECK_WORDS", "Candidate", "MAX_PROPOSED", "NEW_FILE_HEADER", "Proposal", "TAIL_ONLY_WORDS",
    "TEST_WORDS", "commands_named", "detect", "learn_line", "propose", "run_but_undeclared", "undeclared_reason", "write",
]
