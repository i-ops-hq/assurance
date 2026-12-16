"""Operator-set ceilings. The agent (the caller) can never raise them.

Core stays pure: this module is the only place files and environment variables are read for budget
limits. `Budget.allowing(..., ceilings=…)` is what enforces them.

The user file and environment variables set limits; the project file, which sits in the repo an
agent can write, can only lower them. The same two files can declare a project's own tests and checks
under `[audit]`, the commands that must pass after the last code edit (`must_run`) and the paths a
session must not change (`must_not_touch`); the project file's declarations are set aside for any
session that changed it.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, Mapping

from assurance_core.run_budget import Ceilings, built_in_ceilings

from assurance_budget import toml_subset
from assurance_budget.sessions import Declared, EarlierSettings, declared_argv

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover — 3.10 has no tomllib, so `toml_subset` reads the file; tests stub this too
    tomllib = None

#: Said with anything the 3.10 reader refuses, so a file that 3.11 reads is not taken for a bad one.
_SUBSET_NOTE = (
    "Python 3.10 reads this file with assurance's own reader, which takes tables, numbers, true and "
    "false, strings and arrays of them; Python 3.11 and later read any TOML."
)

_ENV_KEYS = {
    "ASSURANCE_MAX_ITERATIONS": "iterations",
    "ASSURANCE_MAX_TOOL_CALLS": "tool_calls",
    "ASSURANCE_MAX_FRONTIER_CALLS": "frontier_calls",
    "ASSURANCE_MAX_SECONDS": "seconds",
    "ASSURANCE_MAX_RETRIES": "retries",
}

_BUDGET_KEYS = frozenset(_ENV_KEYS.values())
_AUDIT_KEYS = ("tests", "checks", "must_run", "must_not_touch")
_COMMAND_KEYS = frozenset({"tests", "checks", "must_run"})
_EXAMPLES = {"tests": "make test", "checks": "make lint", "must_run": "make lint", "must_not_touch": "migrations/"}
_KEY_ORDER = ("iterations", "tool_calls", "frontier_calls", "seconds", "retries")

#: The `[declined]` table's one reserved key: the date after which every decline in it stops
#: applying. One date for the table rather than one per decline, because the file format forced the
#: simpler shape and the simpler shape is better -- `[[declined]]` would have let each decline carry
#: its own date, and `toml_subset` refuses an array of tables while `tomllib` accepts one, which is a
#: split a test in this package exists to prevent. A single review date is also the thing a team
#: actually looks at, where a wall of per-finding dates is a thing nobody curates.
_REVIEW_BY = "review_by"

#: A decline matches a finding by substring, so the key has to be long enough not to match
#: everything. `"no"` would decline every finding in the report and look like a working config.
_SHORTEST_DECLINE = 8


class ConfigError(ValueError):
    """A config file or environment variable could not be applied."""


def load_ceilings(cwd: Path, env: Mapping[str, str]) -> Ceilings:
    """Load ceilings.

    Precedence: built-in defaults → user file → environment variables (each may raise or lower) →
    project file as ``min(current, project_value)`` only. A project value above the current ceiling
    is ignored for that key and recorded on ``Ceilings.project_asked_more``.

    Unknown keys and non-positive or non-numeric values refuse with the file and key named — never
    ignored. On Python 3.10, which has no `tomllib`, the file is read by `toml_subset`, and what that
    cannot read is refused with the line named.
    """
    base = built_in_ceilings()
    values: dict[str, float] = {
        "iterations": float(base.iterations),
        "tool_calls": float(base.tool_calls),
        "frontier_calls": float(base.frontier_calls),
        "seconds": float(base.seconds),
        "retries": float(base.retries),
    }
    origins: dict[str, str] = {}
    project_asked_more: list[tuple[str, float, float]] = []

    user_path = _user_config_path()
    if user_path.is_file():
        label = _display_path(user_path, cwd)
        for key, number in _read_budget_table(user_path).items():
            values[key] = number
            origins[key] = label

    for name, key in _ENV_KEYS.items():
        raw = env.get(name)
        if raw is None or raw.strip() == "":
            continue
        values[key] = _positive_number(name, key, raw.strip())
        origins[key] = name

    project_path = Path(cwd).expanduser() / ".assurance" / "config.toml"
    if project_path.is_file():
        label = _display_path(project_path, cwd)
        for key, asked in _read_budget_table(project_path).items():
            current = values[key]
            if asked < current:
                values[key] = asked
                origins[key] = label
            elif asked > current:
                project_asked_more.append((key, asked, current))

    source = _source_summary(origins)
    return Ceilings(
        iterations=int(values["iterations"]),
        tool_calls=int(values["tool_calls"]),
        frontier_calls=int(values["frontier_calls"]),
        seconds=float(values["seconds"]),
        retries=int(values["retries"]),
        source=source,
        origins=tuple((key, origins[key]) for key in _KEY_ORDER if key in origins),
        project_asked_more=tuple(project_asked_more),
    )


def load_declines(
    project: Path, *, trust_project: bool = True, earlier: EarlierSettings | None = None
) -> tuple[dict[str, str], str, list[str]]:
    """Declines for `project`: {finding substring: reason}, the `review_by` date, and notes.

    **`trust_project` has no default worth relying on and the caller must think about it.** The same
    set-aside as `load_declared`: a project `.assurance/config.toml` the session changed does not get
    to say what that session's findings mean. An agent that could write its own decline would be
    deciding whether the check judging it counts, which is the one thing this product refuses.

    **And the set-aside is per session, not per file, which is narrower than it sounds.** A session
    that writes a decline is caught in that session, with a note. In a later session the file is
    pre-existing and is trusted, and no note fires — so the code bounds "a session may not act on a
    decline it just wrote" and nothing more. What bounds a decline nobody reviewed is `review_by`,
    and after it there is only somebody reading a diff. That is a human control and is written here
    as one rather than left for a reader to discover.

    The user-level file is outside any repository an agent works in, so its declines always apply.
    """
    declines: dict[str, str] = {}
    review_by = ""
    notes: list[str] = []
    project_path = Path(project).expanduser() / ".assurance" / "config.toml"
    for path, is_project in ((_user_config_path(), False), (project_path, True)):
        if not path.is_file():
            continue
        label = _display_path(path, project)
        if is_project and not trust_project:
            try:
                now = _read_declined_table(path)
            except ConfigError:
                now = None  # changed and now unreadable: say so rather than guess, as [audit] does
            held = _declined_before(path, earlier)
            if held is None or not held[0]:
                if now is None or now[0]:
                    notes.append(
                        f"This session changed {label}, so the declines it holds were not applied to "
                        "this session's findings."
                    )
                continue
            if now != held:
                notes.append(
                    f"This session changed the declines in {label}: those it held before that were applied, "
                    "and the change was not."
                )
            found, file_review_by = held
        else:
            found, file_review_by = _read_declined_table(path)
        declines.update(found)
        if file_review_by:
            review_by = file_review_by if not review_by else min(review_by, file_review_by)
    return declines, review_by, notes


def load_declared(
    project: Path, *, trust_project: bool = True, earlier: EarlierSettings | None = None
) -> tuple[Declared, list[str], list[str]]:
    """What is declared under `[audit]`, the files it came from, and notes.

    The user file's declarations always apply. The project's `.assurance/config.toml` sits in the
    repository the agent works in, so when a session changed it, its change is not used for that
    session: an agent able to declare `echo ok` a check could pass its own audit, and one able to take a
    path off `must_not_touch` could change it unremarked. What the file declared before the session
    changed it (`earlier`) was not the session's to decide, and still holds, a rule it removed included.
    When the record does not say what that was, nothing the file declares is used. The notes say when
    either happened, so the report never goes quiet about it.
    """
    found: dict[str, list[str]] = {key: [] for key in _AUDIT_KEYS}
    origins: list[tuple[str, str]] = []
    sources: list[str] = []
    notes: list[str] = []
    project_path = Path(project).expanduser() / ".assurance" / "config.toml"
    for path, is_project in ((_user_config_path(), False), (project_path, True)):
        label = _display_path(path, project)
        if is_project and not trust_project:
            held = _audit_before(path, earlier)
            try:
                now = _read_audit_table(path) if path.is_file() else {}
            except ConfigError:
                now = None  # changed by the session and now unreadable: say so, do not guess
            if not held:
                if now is None or now:
                    notes.append(f"This session changed {label}, so what it declares under [audit] was not used.")
                continue
            if now != held:
                notes.append(
                    f"This session changed what {label} declares under [audit]: what it declared before that was used, "
                    "and the change was not."
                )
            table = held
        elif not path.is_file():
            continue
        else:
            table = _read_audit_table(path)
        if table:
            for key, entries in table.items():
                for entry in entries:
                    if entry not in found[key]:
                        found[key].append(entry)
                        if key in ("must_run", "must_not_touch"):
                            origins.append((entry, label))
            sources.append(label)
    declared = Declared(
        tuple(found["tests"]),
        tuple(found["checks"]),
        tuple(found["must_run"]),
        tuple(found["must_not_touch"]),
        tuple(origins),
    )
    return declared, sources, notes


def _audit_before(path: Path, earlier: EarlierSettings | None) -> dict[str, list[str]] | None:
    """The `[audit]` table the project's file held before the session changed it; None when not known."""
    if earlier is None or not earlier.known:
        return None
    try:
        if earlier.before is not None:
            table = _audit_table(path, _parse_toml(path, earlier.before))
        elif path.is_file():
            table = _read_audit_table(path)
        else:
            return None
    except ConfigError:
        return None
    kept = {key: [entry for entry in entries if key not in ("tests", "checks") or entry not in earlier.learned]
            for key, entries in table.items()}
    return {key: entries for key, entries in kept.items() if entries}


def _declined_before(path: Path, earlier: EarlierSettings | None) -> tuple[dict[str, str], str] | None:
    """The `[declined]` table the project's file held before the session changed it; None when not known."""
    if earlier is None or not earlier.known:
        return None
    try:
        # `--learn` writes [audit] only, so when that was every change the file on disk still holds it.
        return _read_declined_table(path) if earlier.before is None else _declined_table(path, _parse_toml(path, earlier.before))
    except ConfigError:
        return None


def limits_for_json(ceilings: Ceilings) -> dict[str, dict[str, Any]]:
    """Per-key value and origin for every limit that is not a built-in default."""
    base = built_in_ceilings()
    by_origin = dict(ceilings.origins)
    out: dict[str, dict[str, Any]] = {}
    for key in _KEY_ORDER:
        value: float | int = getattr(ceilings, key)
        if value == getattr(base, key):
            continue
        if key != "seconds":
            value = int(value)
        out[key] = {"value": value, "from": by_origin.get(key, ceilings.source)}
    return out


def project_overreach_notes(ceilings: Ceilings) -> list[str]:
    """Human lines when the project file asked for more than it may set."""
    notes: list[str] = []
    for key, asked, applied in ceilings.project_asked_more:
        notes.append(
            f".assurance/config.toml asked for {key} = {_fmt(key, asked)}; "
            f"the project file can only lower a limit, so {_fmt(key, applied)} applies."
        )
    return notes


def _fmt(key: str, number: float) -> str:
    if key == "seconds":
        return str(int(number)) if number == int(number) else str(number)
    return str(int(number))


def _source_summary(origins: Mapping[str, str]) -> str:
    if not origins:
        return "built-in defaults"
    grouped: dict[str, list[str]] = {}
    for key in _KEY_ORDER:
        label = origins.get(key)
        if label is None:
            continue
        grouped.setdefault(label, []).append(key)
    return "; ".join(f"{label} ({', '.join(keys)})" for label, keys in grouped.items())



def learn_command(project: Path, command: str, kind: str) -> tuple[Path, str, bool]:
    """Record `command` under `[audit]` in the project's config, and verify it took.

    Returns the file written, the key it went under, and whether it was already there. Raises
    `ConfigError` if the file cannot be read, or if reading it back does not show the command
    declared -- a writer that reports success without checking is the thing this project exists to
    object to, so this one checks and restores the original rather than leaving a file it cannot
    confirm.

    The text is edited rather than re-serialised, because the file is the person's: re-emitting a
    parsed table would silently delete their comments and reorder their keys.
    """
    path = Path(project).expanduser() / ".assurance" / "config.toml"
    before = path.read_text(encoding="utf-8") if path.is_file() else ""

    existing = _read_audit_table(path).get(kind, ()) if path.is_file() else ()
    if command in existing:
        return path, kind, True

    text = with_audit_entry(before, command, kind)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        written = _read_audit_table(path).get(kind, ())
    except ConfigError:
        written = ()
    if command not in written:
        # Put it back. A half-written config is worse than no change, and saying it worked would be
        # the exact failure this tool reports in other people's work.
        if before:
            path.write_text(before, encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
        raise ConfigError(
            f"could not record {command!r} under [audit] {kind} in {path}: the file was left as it was"
        )
    return path, kind, False


def with_audit_entry(before: str, command: str, kind: str) -> str:
    """The config text `before` with `command` added to `[audit] kind`, first in the list.

    The text is edited rather than re-serialised, so the person's comments, key order and other
    tables stay exactly as they were; `learn_command` writes it, and `assurance hook install` shows
    it before asking."""
    import json as _json
    import re as _re

    entry = _json.dumps(command)  # a TOML basic string, quoting and escapes included
    if not _re.search(r"^\s*\[audit\]\s*$", before, _re.M):
        return before + ("\n" if before and not before.endswith("\n") else "") + f"\n[audit]\n{kind} = [{entry}]\n"
    start = _re.search(r"^\s*\[audit\]\s*$", before, _re.M)
    assert start is not None
    rest = before[start.end() :]
    nxt = _re.search(r"^\s*\[", rest, _re.M)
    section = rest[: nxt.start()] if nxt else rest
    key_at = _re.search(rf"^\s*{kind}\s*=\s*\[", section, _re.M)
    if key_at is None:
        return before[: start.end()] + f"\n{kind} = [{entry}]" + rest
    tail = section[key_at.end():]  # the list, from just past its `[`
    # A list already written one entry to a line gets the new one on a line of its own, in the
    # indentation the file is already using. Appending after the `[` instead was valid TOML and lost
    # nothing, and left a person's own file with a long first line ending in a space and the rest
    # still one to a line: found by running `hook install` on a real repository, 2026-12-02.
    gap = _re.match(r"[ \t]*(\r?\n)([ \t]*)", tail)
    if gap is not None:
        cut = start.end() + key_at.end() + gap.start(1)
        return before[:cut] + gap.group(1) + (gap.group(2) or "  ") + entry + "," + before[cut:]
    cut = start.end() + key_at.end()
    return before[:cut] + entry + (", " if tail.lstrip()[:1] != "]" else "") + before[cut:]


def _user_config_path() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "assurance" / "config.toml"
        return Path.home() / "AppData" / "Roaming" / "assurance" / "config.toml"
    return Path.home() / ".config" / "assurance" / "config.toml"


def state_dir(env: Mapping[str, str], name: str) -> Path:
    """Where assurance keeps what it writes for itself, outside any repository: `name` under
    `$XDG_STATE_HOME/assurance` (`~/.local/state/assurance`), or `%LOCALAPPDATA%\\assurance` on Windows."""
    if sys.platform == "win32":
        base = env.get("LOCALAPPDATA", "").strip()
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "assurance" / name
    state = env.get("XDG_STATE_HOME", "").strip()
    root = Path(state).expanduser() if state else Path.home() / ".local" / "state"
    return root / "assurance" / name


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read ({exc})") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path}: not UTF-8 text ({exc.reason})") from exc
    return _parse_toml(path, text)


def _parse_toml(path: Path, text: str) -> dict[str, Any]:
    try:
        data = tomllib.loads(text) if tomllib is not None else toml_subset.loads(text)
    except toml_subset.TomlSubsetError as exc:
        # The note is for TOML this reader leaves to 3.11, not for a file that is simply broken.
        raise ConfigError(f"{path}: {exc}. {_SUBSET_NOTE}" if exc.refused else f"{path}: {exc}") from exc
    except Exception as exc:  # tomllib.TOMLDecodeError
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: root must be a table")
    return data


def _read_budget_table(path: Path) -> dict[str, float]:
    data = _read_toml(path)
    budget = data.get("budget")
    if budget is None:
        return {}
    if not isinstance(budget, dict):
        raise ConfigError(f"{path}: [budget] must be a table")
    out: dict[str, float] = {}
    for key, raw in budget.items():
        if key not in _BUDGET_KEYS:
            raise ConfigError(f"{path}: unknown key {key!r} under [budget]")
        out[key] = _positive_number(path, key, raw)
    return out


def _read_declined_table(path: Path) -> tuple[dict[str, str], str]:
    return _declined_table(path, _read_toml(path))


def _declined_table(path: Path, data: Mapping[str, Any]) -> tuple[dict[str, str], str]:
    """The `[declined]` table as {finding substring: reason}, and its `review_by` date or "".

    Keys are substrings of a finding's text, quoted, because that is what a person can copy out of
    the report. Values are the reason, which is the whole point: a finding that disappears teaches
    nobody anything, and one that says *declined: this package's tests need a device* is a sentence
    the next person can argue with.
    """
    table = data.get("declined")
    if table is None:
        return {}, ""
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: [declined] must be a table of \"finding\" = \"reason\" pairs")
    review_by = ""
    found: dict[str, str] = {}
    for key, value in table.items():
        if key == _REVIEW_BY:
            if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
                raise ConfigError(f"{path}: [declined] {_REVIEW_BY} must be a date, as \"2026-12-31\"")
            review_by = value
            continue
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: [declined] \"{key}\" needs a reason, as \"why this is declined\"")
        if len(key.strip()) < _SHORTEST_DECLINE:
            raise ConfigError(
                f"{path}: [declined] \"{key}\" is too short to name one finding. A decline matches by "
                f"substring, so a key under {_SHORTEST_DECLINE} characters would decline findings it "
                "was never meant to."
            )
        found[key.strip()] = value.strip()
    return found, review_by


def _read_audit_table(path: Path) -> dict[str, list[str]]:
    return _audit_table(path, _read_toml(path))


def _audit_table(path: Path, data: Mapping[str, Any]) -> dict[str, list[str]]:
    """`[audit]` tests, checks and must_run, each a single command, and must_not_touch, each a path in
    the project. Anything else is refused with the file named."""
    audit = data.get("audit")
    if audit is None:
        return {}
    if not isinstance(audit, dict):
        raise ConfigError(f"{path}: [audit] must be a table")
    out: dict[str, list[str]] = {}
    for key, raw in audit.items():
        if key not in _AUDIT_KEYS:
            raise ConfigError(
                f"{path}: unknown key {key!r} under [audit]; it takes tests, checks, must_run and must_not_touch"
            )
        what = "commands" if key in _COMMAND_KEYS else "paths"
        if not isinstance(raw, list) or not all(isinstance(c, str) and c.strip() for c in raw):
            raise ConfigError(f'{path}: [audit] {key} must be a list of {what}, like {key} = ["{_EXAMPLES[key]}"]')
        if key not in _COMMAND_KEYS:
            out[key] = [_project_pattern(path, entry) for entry in raw]
            continue
        for command in raw:
            if declared_argv(command) is None:
                raise ConfigError(
                    f"{path}: [audit] {key} entry {command!r} is not one command; "
                    "declare the command itself, without &&, | or ;"
                )
        out[key] = [c.strip() for c in raw]
    return out


#: `review_by`, as a plain date. Not parsed with `datetime.date` at read time so an unreadable
#: value is refused with the file named rather than raising from inside a formatter later.
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

_OUTSIDE = re.compile(r"^(?:/|~|[A-Za-z]:|\\\\)")


def _project_pattern(path: Path, entry: str) -> str:
    """A `must_not_touch` entry as it is matched: `/` between parts, no leading `./`. It must name a
    place inside the project, since that is all a session's edits are compared with."""
    pattern = entry.strip().replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    if not pattern or _OUTSIDE.match(entry.strip()) or ".." in pattern.split("/"):
        raise ConfigError(
            f'{path}: [audit] must_not_touch entry {entry!r} is not a path inside the project; '
            'write it from the project folder, like "migrations/" or "src/**/*.sql"'
        )
    return pattern


def _positive_number(origin: Path | str, key: str, raw: Any) -> float:
    if isinstance(raw, bool) or raw is None:
        raise ConfigError(f"{origin}: {key} must be a positive number, got {raw!r}")
    if isinstance(raw, (int, float)):
        number = float(raw)
    elif isinstance(raw, str):
        try:
            number = float(raw)
        except ValueError as exc:
            raise ConfigError(f"{origin}: {key} must be a positive number, got {raw!r}") from exc
    else:
        raise ConfigError(f"{origin}: {key} must be a positive number, got {raw!r}")
    if number <= 0:
        raise ConfigError(f"{origin}: {key} must be a positive number, got {raw!r}")
    return number


def _display_path(path: Path, cwd: Path) -> str:
    try:  # `.assurance/config.toml` on every platform, as the README and the notes spell it
        return path.resolve().relative_to(Path(cwd).expanduser().resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)
