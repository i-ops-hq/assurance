"""`assurance hook install | remove | status` — put the Stop hook into Claude Code, and take it out.

Adding the hook used to mean merging a JSON block into `~/.claude/settings.json` by hand, and nothing
said how to take it out again. Both are one command now, and both take the same steps: show the
change, ask, write it, keep a copy of the file as it was.

Only hook entries that run `assurance audit --hook` are touched. Every other setting and every other
hook stays exactly as it was, and a file this cannot parse is refused rather than rewritten.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from assurance_budget.console import survive_narrow_consoles
from assurance_budget.config import ConfigError, state_dir
from assurance_budget.project_checks import propose
from assurance_budget.project_checks import write as write_proposal

EXIT_OK = 0
EXIT_GATE = 1
EXIT_UNREADABLE = 2

SCOPES = ("user", "project", "local")

_SCOPE_HELP = {
    "user": "every project on this machine (~/.claude/settings.json)",
    "project": "everyone who works in this repository (.claude/settings.json, which you commit)",
    "local": "you, in this repository only (.claude/settings.local.json)",
}

#: A hook command that runs the audit as a hook, however it was installed: `uvx assurance@0.1.4 audit
#: --hook`, `/opt/homebrew/bin/uvx assurance@0.1.4 audit --hook --nudge`, `/venv/bin/assurance audit
#: --hook`, or plain `assurance audit --hook`.
_OURS = re.compile(r"(?:^|[\s/\\\"'])assurance(?:\.exe)?(?:@[\w.+!-]+)?[\"']?\s+audit\b.*\s--hook\b", re.I)
_PINNED = re.compile(r"\bassurance@([\w.+!-]+)")

#: Runs a command with no input and nothing shown, and returns its exit status (-1 if it could not
#: start). `install` and `status` use it to ask uv whether it has the pinned copy.
Run = Callable[[Sequence[str]], int]


#: The Claude Code plugin that runs the same hook: `claude plugin install assurance@i-ops-hq`.
PLUGIN_ID = "assurance@i-ops-hq"


class SetupError(Exception):
    """The settings file could not be changed safely; nothing was written."""


@dataclass(frozen=True)
class Found:
    """One assurance hook entry in one settings file."""

    scope: str
    path: Path
    command: str


def settings_path(scope: str, cwd: Path, env: Mapping[str, str]) -> Path:
    """Where Claude Code keeps the settings for `scope`. The user file follows `CLAUDE_CONFIG_DIR`."""
    if scope == "user":
        base = env.get("CLAUDE_CONFIG_DIR", "").strip()
        root = Path(base).expanduser() if base else Path.home() / ".claude"
        return root / "settings.json"
    if scope == "project":
        return cwd / ".claude" / "settings.json"
    if scope == "local":
        return cwd / ".claude" / "settings.local.json"
    raise ValueError(f"unknown scope {scope!r}")


def is_ours(entry: Mapping[str, Any]) -> bool:
    """True for a hook entry whose command runs `assurance audit --hook`, in shell or exec form."""
    if not isinstance(entry.get("command"), str):
        return False
    return bool(_OURS.search(" " + _entry_command(entry)))


def pinned_version(command: str) -> str | None:
    """The version in `assurance@X`, or None when the command is not pinned."""
    match = _PINNED.search(command)
    return match.group(1) if match else None


def hook_command(
    scope: str,
    *,
    nudge: bool,
    version: str | None,
    which: Callable[[str], str | None] = shutil.which,
    platform: str | None = None,
) -> str:
    """The command the hook should run.

    With uv installed, `uvx assurance@<this version>`: pinned, because a hook runs after every turn in
    every project and should run a version somebody chose. Without uv, the `assurance` command this
    was run from.

    It runs with `--offline`, so the copy uv already has, which `install` makes sure it has. The
    version is pinned, so that copy is the right one, and without the flag uv asks PyPI again every
    few minutes: when PyPI cannot be reached (a proxy, a private mirror, an outage) uv exits 2, and a
    Stop hook that exits 2 tells Claude to keep going instead of letting the session end.

    On macOS and Linux, a file that stays on this machine gets the full path, quoted when it has a
    space, because the desktop app starts hooks with only `/usr/bin:/bin:/usr/sbin:/sbin` on PATH. A
    project file is shared, so it says `uvx` and lets each machine find it. On Windows the bare name
    is written for every scope: apps there get the user's full PATH, and Claude Code runs a hook in
    Git Bash or in PowerShell depending on what is installed, which quote paths in ways that break
    each other. A bare name means the same thing in both.
    """
    flags = "audit --hook --nudge" if nudge else "audit --hook"
    windows = (platform or sys.platform) == "win32"
    uvx = which("uvx")
    if version and uvx:
        runner = "uvx" if scope == "project" or windows else shlex.quote(uvx)
        return f"{runner} --offline assurance@{version} {flags}"
    exe = which("assurance")
    if exe and scope != "project" and not windows:
        return f"{shlex.quote(exe)} {flags}"
    return f"assurance {flags}"


def plugin_enabled(cwd: Path, env: Mapping[str, str]) -> str | None:
    """The scope whose settings turn the assurance plugin on, or None when it is off or absent.

    Decided as Claude Code decides it: the most specific settings file that mentions the plugin wins,
    local over project over user, so a plugin a teammate disabled for themselves is not counted.
    """
    for scope in ("local", "project", "user"):
        try:
            settings = load_settings(settings_path(scope, cwd, env))
        except SetupError:
            continue
        enabled = (settings or {}).get("enabledPlugins")
        if isinstance(enabled, dict) and PLUGIN_ID in enabled:
            return scope if enabled[PLUGIN_ID] is True else None
    return None


def with_hook(settings: Mapping[str, Any], command: str) -> dict[str, Any]:
    """`settings` with exactly one assurance Stop hook, running `command`.

    An existing assurance entry is updated in place, so re-running `install` after an upgrade moves
    the pin instead of adding a second hook. Anything else in the file is left as it was.
    """
    new = copy.deepcopy(dict(settings))
    stop = _ensure_stop(new)
    found = _our_positions(stop)
    if not found:
        stop.append({"hooks": [{"type": "command", "command": command}]})
        return new
    first_group, first_hook = found[0]
    entry = stop[first_group]["hooks"][first_hook]
    entry["type"] = "command"
    entry["command"] = command
    entry.pop("args", None)  # ours is written in shell form; a leftover args list would be appended
    _drop(stop, found[1:])
    return new


def without_hook(settings: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """`settings` with every assurance Stop hook taken out, and how many were removed.

    A group, the `Stop` list or the `hooks` table is removed only when this emptied it.
    """
    new = copy.deepcopy(dict(settings))
    stop = _find_stop(new)
    if stop is None:
        return new, 0
    found = _our_positions(stop)
    if not found:
        return new, 0
    _drop(stop, found)
    if not stop:
        hooks = new["hooks"]
        del hooks["Stop"]
        if not hooks:
            del new["hooks"]
    return new, len(found)


def _find_stop(settings: Mapping[str, Any]) -> list[Any] | None:
    """The `hooks.Stop` list, `None` when there is none, or `SetupError` when it is not a list."""
    hooks = settings.get("hooks")
    if hooks is None:
        return None
    if not isinstance(hooks, dict):
        raise SetupError('"hooks" is not an object')
    stop = hooks.get("Stop")
    if stop is None:
        return None
    if not isinstance(stop, list):
        raise SetupError('"hooks.Stop" is not a list')
    return stop


def _ensure_stop(settings: dict[str, Any]) -> list[Any]:
    """The `hooks.Stop` list, created when absent."""
    stop = _find_stop(settings)
    if stop is None:
        hooks = settings.setdefault("hooks", {})
        stop = hooks["Stop"] = []
    return stop


def _our_positions(stop: list[Any]) -> list[tuple[int, int]]:
    found = []
    for gi, group in enumerate(stop):
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            continue
        for hi, entry in enumerate(group["hooks"]):
            if isinstance(entry, dict) and is_ours(entry):
                found.append((gi, hi))
    return found


def _drop(stop: list[Any], positions: Sequence[tuple[int, int]]) -> None:
    """Remove the given entries; remove a group only when that left it empty."""
    by_group: dict[int, list[int]] = {}
    for gi, hi in positions:
        by_group.setdefault(gi, []).append(hi)
    for gi in sorted(by_group, reverse=True):
        entries = stop[gi]["hooks"]
        for hi in sorted(by_group[gi], reverse=True):
            del entries[hi]
        if not entries:
            del stop[gi]


# --- files -----------------------------------------------------------------------------------------


def load_settings(path: Path) -> dict[str, Any] | None:
    """The settings object, `None` when the file does not exist, or `SetupError` when it is not one."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SetupError(f"cannot read {path} ({exc})") from exc
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SetupError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise SetupError(f"{path} does not hold a JSON object")
    return data


def render(settings: Mapping[str, Any], like: str | None) -> str:
    """JSON in the indentation the file already uses, so a diff shows the change and nothing else."""
    return json.dumps(settings, indent=_indent_of(like), ensure_ascii=False) + "\n"


def _indent_of(text: str | None) -> int | str:
    if text:
        for line in text.splitlines():
            match = re.match(r"^([ \t]+)\S", line)
            if match:
                lead = match.group(1)
                return "\t" if lead.startswith("\t") else len(lead)
    return 2


def _backup_dir(env: Mapping[str, str]) -> Path:
    return state_dir(env, "backups")


def _write(path: Path, text: str, *, scope: str, env: Mapping[str, str]) -> Path | None:
    """Write atomically. The file as it was is copied outside the repository first, so a backup
    never shows up in `git status`; returns where that copy is.

    A settings file that is a link is written where the link points, and the file keeps its mode.
    Reported as #130: `~/.claude/settings.json` linked into a dotfiles repository was replaced by a
    plain 644 file beside the link, so the repository never saw the hook and a 600 file was widened.
    """
    path = _target(path)
    backup = None
    crlf = False
    if path.exists():
        crlf = b"\r\n" in path.read_bytes()
        folder = _backup_dir(env)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = folder / f"{stamp}-{scope}-{path.name}"
        shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.assurance-tmp")
    # The file keeps the line endings it had. Written in text mode on Windows, every `\n` would
    # become `\r\n`, and a committed `.claude/settings.json` would change on every line.
    tmp.write_text(text.replace("\n", "\r\n") if crlf else text, encoding="utf-8", newline="")
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)
    return backup


def _target(path: Path) -> Path:
    """The file a settings path names: itself, or where its links lead. A link whose file is gone
    still names that file, so writing through it puts the file back where the link expects it."""
    return path.resolve() if path.is_symlink() else path


# --- the command -----------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """`assurance hook install | remove | status`."""
    parser = argparse.ArgumentParser(
        prog="assurance hook",
        description=(
            "Run `assurance audit` after every Claude Code turn, or stop running it. install and "
            "remove show the change and ask before writing; nothing but the assurance hook is touched."
        ),
    )
    sub = parser.add_subparsers(dest="action", required=True)
    for action, text in (
        ("install", "Add the Stop hook (or move an existing one to this version)"),
        ("remove", "Take the Stop hook out again"),
    ):
        p = sub.add_parser(action, help=text)
        p.add_argument(
            "--scope",
            choices=SCOPES,
            default="user" if action == "install" else None,
            help=(
                "user: " + _SCOPE_HELP["user"] + "; project: " + _SCOPE_HELP["project"]
                + "; local: " + _SCOPE_HELP["local"]
                + (" (default: user)" if action == "install" else " (default: wherever it is installed)")
            ),
        )
        p.add_argument("--yes", action="store_true", help="Write without asking")
        p.add_argument("--dry-run", action="store_true", help="Show the change and write nothing")
        if action == "install":
            p.add_argument(
                "--no-nudge",
                action="store_true",
                help="Tell you only; do not also ask Claude to run the tests before it stops",
            )
            p.add_argument("--command", help="Run this command instead of the one chosen for you")
    sub.add_parser("status", help="Where the hook is installed, which version, and whether it can run")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    interactive: Callable[[], bool] | None = None,
    ask: Callable[[str], str] = input,
    platform: str | None = None,
    run: Run | None = None,
) -> int:
    """Run `assurance hook`. 0 done (or nothing to do), 1 not written or not installed, 2 refused."""
    survive_narrow_consoles()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    here = (cwd or Path.cwd()).resolve()
    environ = os.environ if env is None else env
    tty = interactive if interactive is not None else _is_tty
    quietly = run if run is not None else _run_quietly
    if args.action == "status":
        return _status(here, environ, which, quietly)
    code = _change(args, here, environ, which, tty, ask, platform, quietly)
    if args.action == "install" and code != EXIT_UNREADABLE:
        _offer_checks(here, args, environ, tty, ask)
    return code


def _change(
    args: argparse.Namespace,
    here: Path,
    environ: Mapping[str, str],
    which: Callable[[str], str | None],
    tty: Callable[[], bool],
    ask: Callable[[str], str],
    platform: str | None,
    quietly: Run,
) -> int:
    """Install or remove the hook in the settings files: show, ask, write."""
    scopes = [args.scope] if args.scope else list(SCOPES)
    plans: list[tuple[str, Path, str | None, str, bool]] = []
    command = ""
    try:
        for scope in scopes:
            path = settings_path(scope, here, environ)
            current = load_settings(path)
            before_text = path.read_text(encoding="utf-8") if current is not None else None
            if args.action == "install":  # one scope: install always has one
                command = args.command or hook_command(
                    scope, nudge=not args.no_nudge, version=_this_version(), which=which, platform=platform
                )
                after = with_hook(current or {}, command)
                if current is not None and after == current:
                    print(f"Already installed in {_show(path)}: {command}")
                    if not args.dry_run:
                        _print_notes(_ready_offline(command, which, quietly))
                    return EXIT_OK
            else:
                if current is None:
                    continue
                after, removed = without_hook(current)
                if not removed:
                    continue
            after_text = render(after, before_text) if after else ""
            # Claude Code writes settings as 2-space JSON, and those files come back byte for byte. A
            # file laid out by hand does not, and saying so beats a diff that looks like more changed.
            relaid = before_text is not None and current is not None and render(current, before_text) != before_text
            plans.append((scope, path, before_text, after_text, relaid))
    except SetupError as exc:
        print(f"assurance hook: {exc}. Nothing was changed.", file=sys.stderr)
        return EXIT_UNREADABLE

    # Two scopes can name one file: run from your home directory and `project` is `.claude/settings.json`
    # under it, which is the `user` file. With one entry per scope, the second write copies aside what
    # the first already changed and prints that copy as "the file as it was" — a state it was never in.
    seen: set[Path] = set()
    one_plan_per_file: list[tuple[str, Path, str | None, str, bool]] = []
    for plan in plans:
        resolved = plan[1].resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        one_plan_per_file.append(plan)
    plans = one_plan_per_file

    if not plans:
        where = _show(settings_path(args.scope, here, environ)) if args.scope else "any Claude Code settings file"
        print(f"No assurance hook in {where}. Nothing to remove.")
        return EXIT_OK

    plugin = plugin_enabled(here, environ) if args.action == "install" else None
    if plugin:
        print(
            f"! The {PLUGIN_ID} plugin is on in your {plugin} settings and already runs the audit after "
            "every turn; adding the hook here as well runs it twice."
        )
    for scope, path, before_text, after_text, relaid in plans:
        print(f"{scope} settings: {_show(path)}")
        if path.is_symlink():
            print(f"  (a link: the file changed is {_show(_target(path))})")
        if relaid and after_text:
            print("  (this file is laid out by hand, so saving it re-indents lines whose settings do not change)")
        print(_diff(path, before_text, after_text), end="")
        if not after_text:
            print("  (the file held nothing else, so it would be deleted)")
    if args.dry_run:
        print("Dry run: nothing was written.")
        return EXIT_OK
    if not args.yes:
        if not tty():
            print("Not written. Rerun with --yes to write it (this is not an interactive terminal, so nothing was asked).")
            return EXIT_GATE
        answer = ask("Write this? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Not written.")
            return EXIT_GATE

    for scope, path, _before, after_text, _relaid in plans:
        if after_text:
            backup = _write(path, after_text, scope=scope, env=environ)
        else:
            backup = _backup_then_delete(path, scope=scope, env=environ)
        if backup is not None:
            print(f"The file as it was: {_show(backup)}")
    if args.action == "install":
        print("Installed. Claude Code runs it each time Claude finishes a turn; `/hooks` in a session shows it.")
        print("To take it out again: assurance hook remove")
        _print_notes(_ready_offline(command, which, quietly))
        uv = _uv_hook(command)
        if args.scope == "project" and uv and uv.offline:
            _print_notes([
                f"Everyone else on the project runs `uvx {uv.spec} --version` once, so uv has it for the "
                "hook; the plugin does that by itself (`claude plugin install assurance@i-ops-hq`)."
            ])
    else:
        print("Removed. No other setting in those files changed.")
    return EXIT_OK


def _offer_checks(
    here: Path, args: argparse.Namespace, env: Mapping[str, str], tty: Callable[[], bool], ask: Callable[[str], str]
) -> None:
    """Propose this project's own test and check scripts for `[audit]`, show the file, and write it
    only on a yes typed at a terminal. Never with --yes, --dry-run, in CI or without a terminal: those
    print the proposal and change nothing. See `assurance_budget.project_checks` for what is found and
    why nothing found counts until a person declares it."""
    if not (here / ".git").exists():  # a project is where a session starts: a repository's top
        return
    try:
        proposal = propose(here)
    except ConfigError as exc:
        print(f"\nThis project's checks: not proposed, because {exc}.")
        return
    if proposal is None:
        return
    adding = proposal.before is not None
    print()
    print(
        "These look like this project's own tests or checks, and assurance does not count a run of them, "
        "because nothing declares them:"
    )
    width = max(len(c.command) for c in proposal.candidates)
    for c in proposal.candidates:
        print(f"  {c.command:<{width}}  {'test' if c.kind == 'tests' else 'check'}")
    if proposal.left_out:
        n = len(proposal.left_out)
        print(f"  ({n} more found and not listed; `assurance audit --learn \"<the command>\"` declares any one)")
    print(
        "This is a guess from file names. Nothing counts until it is declared, and the file is yours to "
        "edit or delete." if not adding else
        "This is a guess from file names. Nothing counts until it is declared; what the file declares now "
        "stays as it is."
    )
    print(f"{'Adding them changes' if adding else 'Declaring them writes'} {_show(proposal.path)}:")
    print(_diff(proposal.path, proposal.before, proposal.after), end="")
    why = (
        "Dry run" if args.dry_run
        else "This is CI" if env.get("CI", "").strip().lower() not in ("", "0", "false", "no")
        else "--yes answers for the hook only" if args.yes
        else "This is not an interactive terminal" if not tty()
        else ""
    )
    if why:
        again = "without --yes" if args.yes and not args.dry_run else "in a terminal"
        print(f"{why}, so {_show(proposal.path)} was not written. Run `assurance hook install` {again} to be asked.")
        return
    answer = ask(f"{'Add these to' if adding else 'Declare these in'} .assurance/config.toml? [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        print("Not written. Nothing about these changes.")
        return
    try:
        write_proposal(proposal)
    except (ConfigError, OSError) as exc:
        print(f"Not written: {exc}.")
        return
    print(f"Written: {_show(proposal.path)}. Later audits count a run of these as a test or check.")


def _is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _backup_then_delete(path: Path, *, scope: str, env: Mapping[str, str]) -> Path | None:
    # Through a link, the file it points at is the one that held the hook: unlinking the link would
    # leave the hook there for every machine that shares it. The link stays, for the next install.
    path = _target(path)
    folder = _backup_dir(env)
    folder.mkdir(parents=True, exist_ok=True)
    backup = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{scope}-{path.name}"
    shutil.copy2(path, backup)
    path.unlink()
    return backup


def _status(cwd: Path, env: Mapping[str, str], which: Callable[[str], str | None], run: Run) -> int:
    this = _this_version()
    found: list[Found] = []
    notes: list[str] = []
    for scope in SCOPES:
        path = settings_path(scope, cwd, env)
        label = f"  {scope:<8} {_show(path)}"
        try:
            settings = load_settings(path)
            stop = _find_stop(settings) if settings is not None else None
        except SetupError as exc:
            print(f"{label}: cannot tell ({exc})")
            notes.append(f"{_show(path)} could not be read, so whether the hook is there is unknown.")
            continue
        if settings is None:
            print(f"{label}: no file")
            continue
        if settings.get("disableAllHooks") is True:
            notes.append(f"{_show(path)} sets disableAllHooks, so no hook from these files runs.")
        groups = stop or []
        commands = [_entry_command(groups[gi]["hooks"][hi]) for gi, hi in _our_positions(groups)]
        if not commands:
            print(f"{label}: not installed")
        for command in commands:
            found.append(Found(scope, path, command))
            print(f"{label}: {command}")
            pin = pinned_version(command)
            if pin and this and pin != this:
                notes.append(f"The {scope} hook runs {pin}; this is {this}. `assurance hook install --scope {scope}` moves it.")
            elif pin is None and "assurance audit" in command:
                notes.append(f"The {scope} hook is not pinned, so it runs whichever version is found first.")
            runner = _runner_problem(command, which)
            if runner:
                notes.append(f"The {scope} hook {runner}")
            uv = _uv_hook(command)
            if uv and not uv.offline:
                notes.append(
                    f"The {scope} hook asks PyPI for {uv.spec} every few minutes, and when PyPI cannot be "
                    "reached uv exits 2, which tells Claude to keep going instead of letting the session "
                    f"end. `assurance hook install --scope {scope}` rewrites it to run without the network."
                )
            elif uv and not runner:
                notes.extend(_ready_offline(command, which, run, fetch=False, scope=scope))
    if len({f.command for f in found}) > 1:
        notes.append("It is installed with different commands, so it runs more than once per turn.")
    plugin = plugin_enabled(cwd, env)
    if plugin:
        print(f"  plugin   {PLUGIN_ID}: on, in your {plugin} settings")
        if found:
            notes.append(
                f"The {PLUGIN_ID} plugin runs it too, so it runs twice per turn. Keep one: "
                f"`assurance hook remove`, or `claude plugin uninstall {PLUGIN_ID}`."
            )
    for note in notes:
        print(f"  ! {note}")
    if not found and not plugin:
        print("Not installed. `assurance hook install` adds it, or `claude plugin install assurance@i-ops-hq`.")
        return EXIT_GATE
    return EXIT_GATE if notes else EXIT_OK


def _entry_command(entry: Mapping[str, Any]) -> str:
    command = str(entry.get("command", ""))
    args = entry.get("args")
    if isinstance(args, list):
        command = " ".join([command, *(str(a) for a in args)])
    return command


def _words(command: str) -> list[str]:
    try:  # Windows splitting keeps the `\` in C:\… paths; POSIX splitting reads it as an escape
        words = shlex.split(command, posix=sys.platform != "win32")
    except ValueError:
        words = command.split()
    return [word.strip("\"'") for word in words]


@dataclass(frozen=True)
class UvHook:
    """A hook command that runs the audit through uvx."""

    runner: str
    spec: str  # assurance@<version>
    offline: bool


def _uv_hook(command: str) -> UvHook | None:
    words = _words(command)
    if not words or re.split(r"[\\/]", words[0])[-1].lower() not in ("uvx", "uvx.exe"):
        return None
    for i, word in enumerate(words[1:], start=1):
        if word.startswith("assurance@"):
            return UvHook(words[0], word, "--offline" in words[1:i])
    return None


def _ready_offline(
    command: str, which: Callable[[str], str | None], run: Run, *, fetch: bool = True, scope: str = ""
) -> list[str]:
    """Whether uv has the pinned copy an offline hook runs, fetching it once when `fetch` is set.

    Returns what to tell the user: nothing when the copy is there.
    """
    uv = _uv_hook(command)
    if uv is None or not uv.offline:
        return []
    uvx = uv.runner if ("/" in uv.runner or "\\" in uv.runner) else which(uv.runner)
    if uvx is None:  # `status` names a runner it cannot find; there is nothing to ask
        return []
    if run([uvx, "--offline", uv.spec, "--version"]) == 0:
        return []
    if fetch:
        print(f"Fetching {uv.spec} once, so the hook can run it without the network ...")
        run([uvx, uv.spec, "--version"])
        if run([uvx, "--offline", uv.spec, "--version"]) == 0:
            return []
    whose = f"The {scope} hook" if scope else "The hook"
    return [
        f"{whose} runs {uv.spec} without the network, and uv does not have it yet, so the hook cannot "
        f"run: `uvx {uv.spec} --version` fetches it once."
    ]


def _print_notes(notes: Sequence[str]) -> None:
    for note in notes:
        print(f"! {note}")


def _run_quietly(argv: Sequence[str]) -> int:
    try:
        return subprocess.run(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, timeout=600,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _runner_problem(command: str, which: Callable[[str], str | None]) -> str | None:
    words = _words(command)
    first = words[0] if words else ""
    if not first:
        return "has an empty command."
    if "/" in first or "\\" in first:  # a path, whichever machine wrote it
        if not (os.path.isfile(first) and os.access(first, os.X_OK)):
            return f"runs {first}, which does not exist or cannot run here."
        return None
    if which(first) is None:
        return f"runs `{first}`, which is not on PATH here, so Claude Code may not find it either."
    return None


def _this_version() -> str | None:
    try:
        return importlib.metadata.version("assurance")
    except importlib.metadata.PackageNotFoundError:
        return None


def _diff(path: Path, before: str | None, after: str) -> str:
    lines = difflib.unified_diff(
        (before or "").splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"{path.name} (now)" if before is not None else "(no file)",
        tofile=f"{path.name} (after)" if after else "(deleted)",
        n=2,
    )
    out = "".join(lines)
    return out if out.endswith("\n") or not out else out + "\n"


def _show(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
