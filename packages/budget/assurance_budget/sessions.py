"""Read a Claude Code session transcript — what it did, and what we could not classify.

Nothing here consults a model or the network. A line that is not a known shape is counted under
`not_read`, never guessed into a tool call. Bookkeeping record types are named explicitly in
`KNOWN_RECORDS` — a new type nobody listed must still land in `not_read`.
"""

from __future__ import annotations

import functools
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shlex
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Literal, Mapping, Sequence

from assurance_budget.events import LogError, jsonl_lines
from assurance_budget.manifests import MANIFESTS, Learned, learn
from assurance_budget.powershell import Shell, powershell_as_posix

#: Top-level `type` values that are bookkeeping, not turns or tool calls. Explicit — no catch-all.
KNOWN_RECORDS = (
    "attachment",
    "last-prompt",
    "atis-latch",
    "mode",
    "permission-mode",
    "queue-operation",
    "system",
    "cost-state",
    "summary",
    "file-history-snapshot",
    "file-history-delta",
    "custom-title",
    "ai-title",
    "pr-link",
    "agent-name",
)

#: Two names per `Session.source`, because the report's header and a finding need different words.
#: The header names the tool a person installed — "Claude Code session a1b2c3" — and a finding names
#: the actor that did the work — "Claude's last message says the tests pass". Collapsing them to one
#: string was tried and got the header wrong, which is why this is a pair.
#:
#: A finding naming the wrong agent is worse than one naming none: since the Codex reader shipped in
#: 0.1.36, every claim finding over a Codex rollout said "Claude's last message", which is a false
#: statement about the one thing the sentence reports on. A source with no entry is named by its own
#: `source`, so a reader added later says what it read without this being edited.
_AGENT_NAMES = {
    "claude-code": ("Claude Code", "Claude"),
    "codex": ("Codex", "Codex"),
    "opentelemetry": ("Agent run", "the agent"),
}


def agent_name(source: str) -> str:
    """The tool whose session this is, for the report's header."""
    return _AGENT_NAMES.get(source, (source, source))[0] or "Agent"


def agent_actor(source: str) -> str:
    """Who did the work, for a sentence that names it: `Claude`, `Codex`, else the source."""
    return _AGENT_NAMES.get(source, (source, source))[1] or "the agent"


_ASSISTANT_ONLY = frozenset({"text", "thinking", "redacted_thinking"})
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "NotebookEdit"})
_WRITE_TOOLS = frozenset({"Write"})
_CHANGE_TOOLS = _EDIT_TOOLS | _WRITE_TOOLS
_READ_TOOLS = frozenset({"Read"})
_LIMITS_FILE_SUFFIX = ".assurance/config.toml"

_SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
_NEUTRAL_COMMANDS = frozenset(
    {
        "cd",
        "[",
        "[[",
        "test",
        "pushd",
        "popd",
        "export",
        "set",
        "unset",
        "source",
        ".",
        "true",
        "false",
        "sleep",
        "wait",
        "if",
        "then",
        "else",
        "elif",
        "fi",
        "for",
        "while",
        "until",
        "do",
        "done",
        "case",
        "esac",
        "break",
        "continue",
        "return",
        "exit",
        "shift",
        "trap",
        "local",
        "declare",
        "read",
        "{",
        "}",
        ")",
        "(",
    }
)
_FILE_WRITE_COMMANDS = frozenset(
    {
        "mkdir",
        "touch",
        "rm",
        "rmdir",
        "cp",
        "mv",
        "ln",
        "chmod",
        "chown",
        "truncate",
    }
)
_GIT_WRITE_SUBCOMMANDS = frozenset(
    {
        "add",
        "commit",
        "push",
        "pull",
        "fetch",
        "checkout",
        "switch",
        "merge",
        "rebase",
        "reset",
        "restore",
        "rm",
        "mv",
        "clone",
        "cherry-pick",
        "revert",
        "am",
        "apply",
    }
)
_NPM_WRITE_SUBCOMMANDS = frozenset(
    {"install", "i", "ci", "add", "remove", "uninstall"}
)
_LABEL_MAX = 60
# Leading keywords that introduce a following command in the same segment (`do pytest`).
_LEADING_CONTROL = frozenset({"do", "then", "else", "elif"})
_WRAPPER_NO_ARG = frozenset({"time", "sudo", "command", "exec", "xargs", "env", "nohup"})
_RUNNER_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("pnpm", "exec"),
    ("pnpm", "dlx"),
    ("npm", "exec"),
    ("yarn", "exec"),
    ("bun", "x"),
    ("bundle", "exec"),
    ("coverage", "run", "-m"),  # `coverage run -m pytest` runs pytest
    ("pipx", "run"),
    ("rye", "run"),
    ("uv", "run"),
    ("poetry", "run"),
    ("pipenv", "run"),
    ("pdm", "run"),
    ("hatch", "run"),
    ("uvx",),
    ("npx",),
    ("bunx",),
)
_PYTHON_NAMES = frozenset({"python", "python3", "pypy3"}) | {
    f"python3.{i}" for i in range(8, 15)
}
_PIP_NAMES = frozenset({"pip", "pip3"})

BashKind = Literal["test", "check", "read", "write", "unclassified", "neutral"]


@dataclass(frozen=True)
class Declared:
    """The commands a project, or the person running the audit, says are its tests and checks, and
    the rules its sessions are held to.

    A project's own check script (`python scripts/check.py`, `make verify`) is nothing this reader can
    recognise, so undeclared it is reported as unclassified and "no test or check ran" cannot be said.
    A declared command matches a run that begins with it, once both get the normalisation every
    command gets: `python scripts/check.py` matches `.venv/bin/python scripts/check.py --fast >
    out.txt`. A declaration only adds to what is recognised as a test or check; it never turns a
    command into a read or a write.

    `must_run` names commands that must pass after the last code edit: each is a check unless it is
    already recognised as a test. `must_not_touch` names paths inside the project a session must not
    change. `origins` says which file declared each of those, as (entry, file) pairs.
    """

    tests: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    must_run: tuple[str, ...] = ()
    must_not_touch: tuple[str, ...] = ()
    origins: tuple[tuple[str, str], ...] = ()
    learned: tuple[Learned, ...] = ()
    """Scripts the project's own manifests say run a test or a check (`assurance_budget.manifests`):
    what `npm run test:unit` is, read from `package.json`, not from its name."""

    def kind(self, argv: Sequence[str]) -> BashKind | None:
        """`test` or `check` when `argv` begins with a declared test or check, or with a script the
        project's manifests say runs one, else None."""
        head = tuple(argv)
        for command in self.tests:
            want = declared_argv(command)
            if want and head[: len(want)] == want:
                return "test"
        for command in self.checks:
            want = declared_argv(command)
            if want and head[: len(want)] == want:
                return "check"
        best = max((one for one in self.learned if head[: len(one.argv)] == one.argv), key=lambda one: len(one.argv), default=None)
        if best is not None:
            return "test" if best.kind == "test" else "check"
        return None

    def required(self, argv: Sequence[str]) -> str | None:
        """The `must_run` command `argv` begins with, else None."""
        head = tuple(argv)
        for command in self.must_run:
            want = declared_argv(command)
            if want and head[: len(want)] == want:
                return command
        return None

    def origin(self, entry: str) -> str:
        """The file that declared a `must_run` or `must_not_touch` entry."""
        return next((source for declared, source in self.origins if declared == entry), "")


def with_learned(declared: Declared | None, project: Path, changed: Iterable[str] = ()) -> Declared:
    """`declared`, knowing what the project's manifests say its scripts run. `changed` names the
    manifests the session changed, which teach nothing: see `assurance_budget.manifests`."""
    base = declared if declared is not None else Declared()
    learned = learn(Path(project), lambda line, known: classify_bash(line, replace(base, learned=known)), changed)
    return replace(base, learned=learned) if learned else base


def changed_manifests(session: Session) -> frozenset[str]:
    """The manifests at the project's top that the session changed: what they say is not used. Besides
    an edit or a write to one, `npm pkg set` changes package.json, and a shell command that writes
    files and names a manifest (`git checkout other -- package.json`) is taken to have changed it:
    trusting a file that might have changed is the mistake to avoid, and the cost of the other is
    only that its scripts are read by their names."""
    changed = {path for call in session.tool_calls for path in changed_paths_in_project(call, session.cwd) if path in MANIFESTS}
    for call in session.tool_calls:
        command = shell_command(call) if call.name in _SHELL_TOOLS and not call.error and not call.refused else None
        if command is None:
            continue
        if re.search(r"\bnpm\s+(?:pkg\s+(?:set|delete)|set-script)\b", command):
            changed.add("package.json")
        named = [name for name in MANIFESTS if name in command and re.search(rf"(?:^|[\s/'\"]){re.escape(name)}(?:$|[\s'\"])", command)]
        if named and classify_bash(command) == "write":  # not `jq .scripts package.json`, which only reads it
            changed.update(named)
    return frozenset(changed)


def changed_paths_in_project(call: ToolCall, cwd: str) -> tuple[str, ...]:
    """The files inside the project a call changed, relative to it with forward slashes."""
    if call.error or call.refused:
        return ()
    if call.name in _CHANGE_TOOLS:
        path = _call_path(call)
        return (display_path(path, cwd),) if path is not None and Place(cwd).within(path) else ()
    if call.name in _SHELL_TOOLS:
        return tuple(dict.fromkeys(display_path(target, cwd) for target in shell_edit_targets(call, cwd) or () if target))
    return ()


@functools.lru_cache(maxsize=256)
def declared_argv(command: str) -> tuple[str, ...] | None:
    """A declared command as the argv a run has to begin with; None when it is not one command."""
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return None
    if len(segments) != 1:
        return None
    argv = _normalise_argv(_drop_redirections(segments[0]))
    return tuple(argv) if argv else None

# Longest prefixes first so `npm run test` wins over `npm test` over bare names.
_TEST_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("python", "-m", "pytest"),
    ("python", "-m", "unittest"),
    ("npm", "run", "test"),
    ("pnpm", "run", "test"),
    ("yarn", "run", "test"),
    ("pnpm", "test"),
    ("yarn", "test"),
    ("npm", "test"),
    ("bun", "test"),
    ("deno", "test"),
    ("dotnet", "test"),
    ("swift", "test"),
    ("go", "test"),
    ("gotestsum",),
    ("go", "tool", "gotestsum"),  # Go 1.24 tools declared in go.mod run as `go tool <name>`
    ("cargo", "test"),
    ("mvn", "test"),
    ("gradle", "test"),
    ("make", "test"),
    ("make", "check"),
    ("pytest",),
    ("nosetests",),
    ("ctest",),
    ("jest",),
    ("vitest",),
    ("mocha",),
    ("node", "--test"),
    ("rspec",),
    ("phpunit",),
    ("tox",),
    ("nox",),
    # Framework and platform runners, found probing what enterprise stacks type (2026-10-13).
    ("python", "manage.py", "test"),
    ("django-admin", "test"),
    ("rails", "test"),
    ("rails", "spec"),
    ("rake", "test"),
    ("rake", "spec"),
    ("php", "artisan", "test"),
    ("pest",),
    ("mix", "test"),
    ("flutter", "test"),
    ("dart", "test"),
    ("cargo", "nextest"),
    ("cypress", "run"),
    ("playwright", "test"),
    ("hatch", "test"),
    ("ng", "test"),
    ("ng", "e2e"),
    ("react-scripts", "test"),
    ("karma", "start"),
    ("ava",),
    ("jasmine",),
    ("cabal", "test"),
    ("stack", "test"),
    ("dune", "test"),
    ("lein", "test"),
    ("zig", "build", "test"),
    ("meson", "test"),
    ("opa", "test"),
    ("composer", "test"),
)
_CHECK_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("npm", "run", "typecheck"),
    ("npm", "run", "type-check"),
    ("npm", "run", "lint"),
    ("pnpm", "lint"),
    ("yarn", "lint"),
    ("python", "-m", "mypy"),
    ("python", "-m", "ruff"),
    ("python", "-m", "pyflakes"),
    ("black", "--check"),
    ("prettier", "--check"),
    ("cargo", "clippy"),
    ("go", "vet"),
    ("golangci-lint",),
    ("staticcheck",),
    ("go", "tool", "staticcheck"),
    ("go", "tool", "golangci-lint"),
    ("shellcheck",),
    ("mypy",),
    ("ruff",),
    ("eslint",),
    ("tsc",),
    ("flake8",),
    ("pyright",),
    # Compiling is a check: it says the code builds, not that it works.
    ("cargo", "check"),
    ("cargo", "build"),
    ("go", "build"),
    ("dotnet", "build"),
    ("swift", "build"),
    ("vue-tsc",),
    ("svelte-check",),
    ("deno", "check"),
    ("deno", "lint"),
    # Linters and formatters in check mode.
    ("pylint",),
    ("pycodestyle",),
    ("pydocstyle",),
    ("basedpyright",),
    ("isort", "--check"),
    ("isort", "--check-only"),
    ("rubocop",),
    ("standardrb",),
    ("phpstan",),
    ("psalm",),
    ("stylelint",),
    ("biome", "check"),
    ("biome", "lint"),
    ("biome", "ci"),
    ("oxlint",),
    ("ktlint",),
    ("detekt",),
    ("swiftlint",),
    ("clang-tidy",),
    ("cppcheck",),
    ("sqlfluff", "lint"),
    ("yamllint",),
    ("actionlint",),
    ("dotnet", "format", "--verify-no-changes"),
    ("next", "lint"),
    ("ng", "lint"),
)
#: Checks of something other than the code edited: security scanners, and infrastructure checked
#: without being changed. One that fails is said, as any check is; one that passes says nothing about
#: the code, so it is a scan, and leaves an edit as untested as it was.
_SCAN_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("semgrep",),
    ("bandit",),
    ("trivy",),
    ("grype",),
    ("snyk", "test"),
    ("snyk", "code", "test"),
    ("snyk", "iac", "test"),
    ("pip-audit",),
    ("npm", "audit"),
    ("pnpm", "audit"),
    ("yarn", "audit"),
    ("safety", "check"),
    ("safety", "scan"),
    ("gitleaks",),
    ("trufflehog",),
    ("osv-scanner",),
    ("govulncheck",),
    ("cargo", "audit"),
    ("cargo", "deny"),
    ("bundle-audit",),
    ("bundler-audit",),
    ("brakeman",),
    ("checkov",),
    ("tfsec",),
    ("terrascan",),
    ("kics",),
    ("hadolint",),
    ("terraform", "validate"),
    ("terraform", "plan"),
    ("tofu", "validate"),
    ("tofu", "plan"),
    ("tflint",),
    ("helm", "lint"),
    ("kubectl", "diff"),
    ("kubeconform",),
    ("kubeval",),
    ("kube-linter",),
    ("conftest",),
    ("cfn-lint",),
)
_CHECK_PREFIXES = _CHECK_PREFIXES + _SCAN_PREFIXES


def _by_head(prefixes: tuple[tuple[str, ...], ...]) -> dict[str, tuple[tuple[str, ...], ...]]:
    """The prefixes by the program they start with, longest first: a command is compared only with
    the ones that could match it, not with every program known."""
    heads: dict[str, list[tuple[str, ...]]] = {}
    for prefix in prefixes:
        heads.setdefault(prefix[0], []).append(prefix)
    return {head: tuple(sorted(found, key=len, reverse=True)) for head, found in heads.items()}


_TEST_BY_HEAD = _by_head(_TEST_PREFIXES)
_CHECK_BY_HEAD = _by_head(_CHECK_PREFIXES)
_READ_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("git", "status"),
    ("git", "log"),
    ("git", "diff"),
    ("git", "show"),
    ("git", "rev-parse"),
    ("git", "ls-remote"),
    ("git", "remote"),
    ("git", "ls-files"),
    ("git", "blame"),
    ("git", "stash", "list"),
    ("git", "stash", "show"),
    ("pip", "list"),
    ("pip", "show"),
    ("pip", "freeze"),
    ("npm", "ls"),
    ("ls",),
    ("cat",),
    ("head",),
    ("tail",),
    ("grep",),
    ("rg",),
    ("find",),
    ("wc",),
    ("pwd",),
    ("echo",),
    ("printf",),
    ("which",),
    ("sort",),
    ("uniq",),
    ("cut",),
    ("tr",),
    ("jq",),
    ("diff",),
    ("stat",),
    ("file",),
    ("tree",),
    ("du",),
    ("df",),
    ("printenv",),
    ("date",),
    ("uname",),
    ("whoami",),
    ("hostname",),
    ("type",),
    ("less",),
    ("more",),
    ("nl",),
    ("od",),
    ("xxd",),
    ("realpath",),
    ("dirname",),
    ("basename",),
    ("base64",),
    ("comm",),
    ("tac",),
    ("join",),
    ("paste",),
    ("seq",),
    ("fold",),
    ("column",),
    ("rev",),
    ("strings",),
    ("hexdump",),
    ("cksum",),
    ("sha1sum",),
    ("md5",),
    ("sw_vers",),
    ("sha256sum",),
    ("shasum",),
    ("md5sum",),
    ("ps",),
)

_HEREDOC_OP = re.compile(
    r"""<<-?\s*(?:'([^'\n]+)'|"([^"\n]+)"|\\?([^\s\n]+))"""
)


@dataclass(frozen=True)
class ToolCall:
    """One tool_use, optionally paired with its tool_result."""

    id: str
    name: str
    input: Mapping[str, Any]
    at: float | None
    error: bool
    result_digest: str
    has_result: bool
    result_first_line: str = ""
    result_tail: str = ""
    """The last few thousand characters of the result: where a test runner prints its summary."""
    refused: bool = False
    """Claude Code refused to run it, so it did nothing: no edit, no read, no test. See `_refused`."""
    branch: str = ""
    """The git branch the transcript records for the message that made the call (`gitBranch`)."""
    cwd: str = ""
    """The folder the transcript records for that message (`cwd`): where a shell call started, which
    differs from the session's once the shell has moved and stayed. `branch` is still the session
    folder's: Claude Code records the project's branch on every message, wherever the shell is."""
    seq: int = -1
    before: str | None = None
    """For an Edit or Write: the file as Claude Code found it on disk just before (`originalFile`, empty
    for a file it created); None when the transcript does not say."""
    after: str | None = None
    """For an Edit or Write: the file as it was left; None when the transcript does not say."""
    """The line of the transcript that made the call, counted from the first line read."""
    wrote: tuple[str, ...] = ()
    """For a shell command: the repository files that changed while it ran (`bashEditDiff`), whether it
    changed them or something else did at the same moment. Never evidence by itself. Empty when it was
    not recorded, which says nothing: it is kept in auto mode and `bypassPermissions` mode, or when the user's
    settings ask for it, and Claude Code calls it best effort."""
    created: tuple[str, ...] = ()
    """Those of `wrote` that were not there before."""
    exit_known: bool | None = None
    """Whether `error` is the command's exit status. None leaves it to the tool: Bash's is, the
    PowerShell tool's is not known to be. A run record says so itself, per command."""


_RESULT_TAIL_CHARS = 4000

#: Claude Code's own words when it refuses a call: the harness refusing a command itself (a foreground
#: `sleep`, which carries no `toolDenialKind`), and, for transcripts written before that field was,
#: auto mode and the user saying no. A hook or permission rule words its own refusal, so only the
#: field finds those.
_REFUSAL_OPENINGS = (
    "<tool_use_error>Blocked:",
    "Permission for this action was denied",
    "The user doesn't want to proceed with this tool use",
)


def input_label(data: Mapping[str, Any]) -> str:
    """A tool call's input as a loop names it: whole when it is short, so a person can read what was
    repeated, and otherwise its start and a digest of all of it, so two calls that differ anywhere are
    still told apart."""
    shown = json.dumps(data, sort_keys=True, default=str, ensure_ascii=False)
    if len(shown) <= 60:
        return shown
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return f"{shown[:40]}… #{digest[:12]}"


def _refused(record: Mapping[str, Any], is_error: bool, text: str) -> bool:
    """Whether a tool result says the call was refused before it ran.

    `toolDenialKind` is what Claude Code writes for a permission rule or a hook (`permission-rule`),
    auto mode (`automode-blocked`) and the user saying no (`user-rejected`), seen from 2.1.247 to
    2.1.283. A refused call is an error result; an ordinary failure is not a refusal, and neither is
    a call the tool rejected as malformed.
    """
    if not is_error:
        return False
    return bool(record.get("toolDenialKind")) or text.lstrip().startswith(_REFUSAL_OPENINGS)


@dataclass(frozen=True)
class Setup:
    """What the session had around it, as the transcript records it: tools made available, MCP servers,
    skills and agents listed, skills loaded, hooks run, commands typed.

    Only what the transcript records. Tools loaded into the prompt from the start, rather than on
    demand, are not in it, so which of those went unused cannot be told; `inventory` says so.
    """

    tools: tuple[str, ...] = ()
    """Tools made available on demand (`deferred_tools_delta`, `deferred_tools_record`), in order."""
    mcp_titles: Mapping[str, str] = field(default_factory=dict)
    """MCP servers that gave the model instructions, by name, with the title their instructions open
    with when there is one (`Claude Docs` for a server named by an id)."""
    mcp_state: Mapping[str, str] = field(default_factory=dict)
    """MCP servers that did not connect: `failed`, `needs sign-in` or `pending`."""
    skills: tuple[str, ...] = ()
    """Skills listed to the model (`skill_listing`)."""
    skills_loaded: Mapping[str, int] = field(default_factory=dict)
    """Skills whose instructions were loaded (`invoked_skills`), by name, with how often."""
    agents: tuple[str, ...] = ()
    """Agent types listed to the model (`agent_listing_delta`)."""
    hooks: tuple[tuple[str, str, str, int, int | None], ...] = ()
    """Each hook run: (event, name, command, exit code, milliseconds)."""
    commands: Mapping[str, int] = field(default_factory=dict)
    """Slash commands typed, with how often."""


@dataclass(frozen=True)
class Prompt:
    """What the person typed to start a turn: its line (as `ToolCall.seq` counts lines), when, the text,
    and how many images came with it."""

    seq: int
    at: float | None
    text: str
    images: int = 0


#: How a user record opens when Claude Code wrote it rather than the person: a slash command and its
#: output, a background task's notice, a `!` shell command, an interruption.
_NOT_TYPED = (
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-",
    "<task-notification>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "[Request interrupted",
)


def _plain_text(content: Any) -> str:
    """The text of a record whose content is a string or a list of blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _typed_prompt(record: Mapping[str, Any], content: Any, seq: int, at: float | None) -> Prompt | None:
    """The record as a `Prompt` when the person typed it; None for everything Claude Code wrote in the
    person's place: meta records, a compaction's summary, a background task's notice, a message from
    another session (`origin.kind` other than `human`), a slash command and its output."""
    if record.get("isMeta") or record.get("isCompactSummary") or record.get("isVisibleInTranscriptOnly"):
        return None
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    images = 0
    if isinstance(content, str):
        text = content
    else:
        parts: list[str] = []
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, dict) and block.get("type") == "image":
                images += 1
        text = "\n".join(parts)
    if text.lstrip().startswith(_NOT_TYPED) or not (text.strip() or images):
        return None
    return Prompt(seq, at, text, images)


@dataclass(frozen=True)
class Spoken:
    """One finding this tool's Stop hook said: the transcript line it is on, when, and its words."""

    seq: int
    at: float | None
    text: str


@dataclass(frozen=True)
class Compaction:
    """A point where Claude Code replaced the conversation with a summary and kept the turns.

    `seq` is the summary record's line, so a tool call before it and one after it are told apart by
    position rather than by the clock -- a transcript is append-only and its timestamps can be wrong.
    `summary` is the text, kept because it can CORROBORATE a finding (does it name a path the finding
    already identified?) and must never be able to produce one.
    """

    seq: int
    summary: str


@dataclass(frozen=True)
class Session:
    """A Claude Code session transcript, reduced to what an audit can say about it."""

    source: str
    session_id: str
    cwd: str
    path: Path
    started: float | None
    ended: float | None
    tool_calls: tuple[ToolCall, ...]
    user_turns: int
    assistant_turns: int
    records: Mapping[str, int]
    lines: int
    not_read: int
    unmatched_results: int
    not_read_reasons: Mapping[str, int] = field(default_factory=dict)
    attached_reads: tuple[tuple[int, str], ...] = ()
    """Files the harness put in front of the model without a Read call, as (tool calls before it,
    path): an @-mentioned file, a file carried across a compaction, a file changed outside the
    session. Claude Code treats each as read."""
    prompts: tuple[int, ...] = ()
    """The line of each prompt from the person (as `ToolCall.seq` counts lines). The last one starts
    the current turn."""
    notices: tuple[int, ...] = ()
    """The line of each of this tool's earlier Stop-hook notices: what came before one was already
    there to be said."""
    notes: tuple[int, ...] = ()
    """The line of each of its earlier notes (`assurance · note: …`). A note is not a notice: it tells
    you what is not yet verified and asks nothing, so a push after it is still news."""
    spoken: tuple[Spoken, ...] = ()
    """Each finding the Stop hook said in this session, notes and notices alike, with its line and time:
    what `assurance notices` follows up."""
    last_text: tuple[int, str] = (-1, "")
    """Claude's last message that was text only, and its line."""
    setup: Setup = field(default_factory=Setup)
    """What the session had around it: see `Setup`."""
    last_prompt: Prompt | None = None
    """The last prompt the person typed, as opposed to the other lines that start a turn (a slash
    command, a background task's notice): what the outcome is checked against."""
    said: tuple[str, ...] = ()
    """What this tool's Stop hook showed earlier in the session, word for word, in order."""
    subagent_calls: int = 0
    """Of `tool_calls`, how many its sub-agents made: see `with_subagents`."""
    compactions: tuple[Compaction, ...] = ()
    """Where the conversation was replaced by a summary, in order. Claude Code's compaction is
    additive, so both the summary and the turns it covers are in the record and can be compared."""
    sealed_history: int = 0
    """Records that replaced this session's earlier turns with something nothing local can read.

    Codex's compaction carries the prior history as an encrypted blob and keeps no plaintext beside
    it, so after one the prompts that started the work are gone for every reader including this one.
    Claude Code's compaction is additive — it writes a summary and keeps the turns — and is never
    counted here. The distinction is the whole point: one is a fact about the harness, the other is
    nothing at all."""


#: `attachment` records that give the model a file's contents, so Claude Code counts it as read.
_READ_ATTACHMENTS = frozenset({"file", "compact_file_reference", "edited_text_file"})


def read_claude_code(path: Path) -> Session:
    """Read a Claude Code `.jsonl` transcript into a `Session`.

    Raises `LogError` when the file has no line with a `sessionId` at all — there is then nothing
    to report about, and inventing a session would be the worse answer.
    """
    target = Path(path)
    try:
        raw_lines = jsonl_lines(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LogError(f"cannot read {target}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise LogError(f"{target} is not UTF-8 text, so not a Claude Code transcript ({exc.reason})") from exc
    return with_subagents(_parse_lines(raw_lines, target), target)


def read_claude_code_tail(path: Path, window: int) -> tuple[Session, bool]:
    """The session as seen in roughly the last `window` bytes of its transcript, and whether that was
    the whole file.

    For the Stop hook, which runs after every turn and only needs what happened since the last edit:
    re-reading a transcript of hundreds of megabytes each time is the cost of a long session. The
    project directory is still the one the session started in, read from the start of the file as
    `read_claude_code` reads it, so a window that begins after a `cd` does not move the project.
    """
    target = Path(path)
    try:
        size = target.stat().st_size
        if size <= window:
            return read_claude_code(target), True
        with target.open("rb") as fh:
            cwd = _first_cwd(fh, limit=window)
            if cwd is None:
                return read_claude_code(target), True
            fh.seek(size - window)
            data = fh.read()
    except OSError as exc:
        raise LogError(f"cannot read {target}: {exc}") from exc
    newline = data.find(b"\n")
    try:
        text = data[newline + 1 :].decode("utf-8") if newline >= 0 else ""
    except UnicodeDecodeError as exc:
        raise LogError(f"{target} is not UTF-8 text, so not a Claude Code transcript ({exc.reason})") from exc
    session = _parse_lines(jsonl_lines(text), target, cwd=cwd)
    return with_subagents(session, target, since=_first_at(session)), False


def _first_at(session: Session) -> float | None:
    return min((call.at for call in session.tool_calls if call.at is not None), default=None)


#: Past this size a sub-agent's transcript is not read: what it holds is then not counted, as before.
_SUBAGENT_MAX_BYTES = 50_000_000


def with_subagents(session: Session, transcript: Path, since: float | None = None) -> Session:
    """`session` with the tool calls of the sub-agents it started, each where it happened.

    Claude Code keeps a sub-agent's work in its own transcript, beside the session's
    (`<session>/subagents/agent-<id>.jsonl`), and the session's own holds only the call that started
    it and what it said back. A test a sub-agent ran, or a file it edited, is the session's work: left
    out, the hook says nothing tested an edit a sub-agent tested, and misses the edits it made.

    A sub-agent the session waited for (`requestShape` other than `background`) ran between the call
    that started it and its result, so its calls go right after that call. One in the background ran
    alongside, so each of its calls goes after the last of the session's own made before it. `since`
    skips the transcripts last written before then: the hook reads only the end of a long session.
    """
    folder = Path(transcript).with_suffix("") / "subagents"
    if not folder.is_dir():
        return session
    spawned = {call.id: index for index, call in enumerate(session.tool_calls)}
    placed: list[tuple[int, int, ToolCall]] = []  # (after which of the session's own calls, order, call)
    order = 0
    for path in sorted(folder.glob("agent-*.jsonl")):
        try:
            if path.stat().st_size > _SUBAGENT_MAX_BYTES or (since is not None and path.stat().st_mtime < since):
                continue
            sub = _parse_lines(jsonl_lines(path.read_text(encoding="utf-8")), path, cwd=session.cwd)
        except (OSError, UnicodeDecodeError, LogError):
            continue  # a sub-agent's transcript that cannot be read adds nothing; the session's own still says what it says
        meta = _subagent_meta(path)
        start = spawned.get(str(meta.get("toolUseId", "")))
        background = meta.get("requestShape") == "background" or start is None
        for call in sub.tool_calls:
            after = _after_by_time(session.tool_calls, call.at) if background else start
            if after is None:
                after = start if start is not None else -1
            placed.append((after, order, call))
            order += 1
    if not placed:
        return session
    placed.sort(key=lambda item: (item[0], item[1]))
    merged: list[ToolCall] = []
    moved: dict[int, int] = {}  # a main call's index -> its index in the merged list
    queue = iter(placed)
    upcoming = next(queue, None)
    while upcoming is not None and upcoming[0] < 0:
        merged.append(replace(upcoming[2], seq=-1))
        upcoming = next(queue, None)
    for index, call in enumerate(session.tool_calls):
        moved[index] = len(merged)
        merged.append(call)
        while upcoming is not None and upcoming[0] == index:
            merged.append(replace(upcoming[2], seq=call.seq))
            upcoming = next(queue, None)
    reads = tuple((moved.get(before, len(merged)), path) for before, path in session.attached_reads)
    return replace(session, tool_calls=tuple(merged), attached_reads=reads, subagent_calls=len(placed))


def _subagent_meta(path: Path) -> dict[str, Any]:
    try:
        meta = json.loads(path.with_name(path.name[: -len(".jsonl")] + ".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _after_by_time(calls: tuple[ToolCall, ...], at: float | None) -> int | None:
    """The index of the session's last own call made at or before `at`; None when there is none."""
    if at is None:
        return None
    found = None
    for index, call in enumerate(calls):
        if call.at is not None and call.at <= at:
            found = index
    return found


def transcript_changed_limits_file(path: Path, cwd: str) -> bool:
    """`changed_limits_file` over a whole transcript, reading only the lines that can decide it.

    A write to the limits file names it, whether as a path or as the target of a command, because
    nothing is expanded; `--learn` writes it and names no path. So only the lines that contain one of
    those are read, together with the
    result of each tool call on them, which says whether that call failed. The answer is the one a
    full read gives; the cost is those lines, not the transcript.
    """
    session = _calls_naming(Path(path), cwd, (b"config.toml", b"--learn"))
    return session is not None and changed_limits_file(session)


def transcript_has_note(path: Path) -> bool:
    """Whether the hook said a note anywhere in the transcript: a byte search for its attachment, not a
    parse. Claude Code writes `·` as it is, or escaped."""
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise LogError(f"cannot read {path}: {exc}") from exc
    for marker in (NOTE_HEAD.encode(), json.dumps(NOTE_HEAD)[1:-1].encode()):
        if any(b'"hook_system_message"' in line for line in _lines_containing(data, marker).values()):
            return True
    raised = (RAISED_HEAD.encode(), json.dumps(RAISED_HEAD)[1:-1].encode())
    return any(
        b'"hook_system_message"' in line and any(head in line for head in raised)
        for line in _lines_containing(data, f"{NOTE_TAIL}.".encode()).values()
    )


def transcript_changes(path: Path, cwd: str) -> tuple[EarlierSettings | None, frozenset[str]]:
    """`earlier_settings` and `changed_manifests` over a whole transcript and its sub-agents', in one
    read of each, as `transcript_changed_limits_file` reads it: what the hook needs of the lines before
    its window. A sub-agent's change is the session's change."""
    needles = (b"config.toml", b"--learn", b"npm pkg", b"set-script", *(name.encode() for name in MANIFESTS))
    calls: list[ToolCall] = []
    changed = frozenset[str]()
    folder = Path(path).with_suffix("") / "subagents"
    for transcript in [Path(path), *(sorted(folder.glob("agent-*.jsonl")) if folder.is_dir() else [])]:
        try:
            session = _calls_naming(transcript, cwd, needles)
        except LogError:
            if transcript == Path(path):
                raise
            continue  # a sub-agent's transcript that cannot be read: as `with_subagents` leaves it
        if session is not None:
            calls.extend(session.tool_calls)
            changed = changed | changed_manifests(session)
    return earlier_settings(calls, cwd), changed


def _calls_naming(target: Path, cwd: str, needles: tuple[bytes, ...]) -> Session | None:
    """The session made of only the lines that contain one of `needles`, with the result of each tool
    call on them; None when no line does."""
    try:
        # Read, not memory-mapped: Claude Code is appending to this file while the hook runs, and on
        # Windows a mapped view can get in the way of the writer. A plain read never does.
        data = target.read_bytes()
    except OSError as exc:
        raise LogError(f"cannot read {target}: {exc}") from exc
    lines: dict[int, bytes] = {}
    for needle in needles:
        lines.update(_lines_containing(data, needle))
    if not lines:
        return None
    ids: dict[str, int] = {}  # a tool call's id -> where the line that made it ends
    for offset, raw in lines.items():
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        message = record.get("message") if isinstance(record, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                    ids.setdefault(block["id"], offset + len(raw))
    for tool_id, after in ids.items():
        # Its result comes after it, and usually within a few lines: looked for from there, not from
        # the start of a transcript that can run to hundreds of megabytes once per call. Lines that
        # name the call before its result (a hook's progress) are kept on the way, as a full read keeps them.
        needle = json.dumps(tool_id).encode()
        at = data.find(needle, after)
        while at >= 0:
            start = data.rfind(b"\n", 0, at) + 1
            end = data.find(b"\n", at)
            end = len(data) if end < 0 else end
            lines[start] = data[start:end]
            if b'"tool_result"' in lines[start]:
                break
            at = data.find(needle, end)
    try:
        text = [lines[offset].decode("utf-8") for offset in sorted(lines)]
    except UnicodeDecodeError:
        return read_claude_code(target)  # which says what is wrong with the file
    return _parse_lines(text, target, cwd=cwd)


def _lines_containing(data: bytes, needle: bytes) -> dict[int, bytes]:
    """Every line of `data` that contains `needle`, by the offset it starts at."""
    found: dict[int, bytes] = {}
    at = data.find(needle)
    while at >= 0:
        start = data.rfind(b"\n", 0, at) + 1
        end = data.find(b"\n", at)
        end = len(data) if end < 0 else end
        found[start] = data[start:end]
        at = data.find(needle, end)
    return found


def _first_cwd(fh: Any, limit: int) -> str | None:
    """The `cwd` of the first JSON object that has one, as `read_claude_code` takes it; None when the
    first `limit` bytes hold none, so the caller reads the whole file instead of guessing."""
    read = 0
    for raw in fh:
        read += len(raw)
        if read > limit:
            return None
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(record, dict) and isinstance(record.get("cwd"), str) and record["cwd"]:
            return str(record["cwd"])
    return None


#: Past this size a file's content is not kept from the transcript: its edits stay events, as before.
_CONTENT_MAX = 1_000_000


def _written(result: Any) -> tuple[str | None, str | None] | None:
    """What an Edit, MultiEdit or Write left a file as, from Claude Code's record of the call
    (`toolUseResult`): the file before (`originalFile`, read from disk by Claude Code, not said by the
    model) and after. None when the record is not one of those, or too large to keep."""
    if not isinstance(result, dict) or not isinstance(result.get("filePath"), str):
        return None
    original = result.get("originalFile")
    if isinstance(result.get("content"), str) and result.get("type") in ("create", "update"):
        before = original if isinstance(original, str) else ("" if result.get("type") == "create" else None)
        after: str | None = result["content"]
    elif isinstance(original, str) and isinstance(result.get("oldString"), str) and isinstance(result.get("newString"), str):
        before, old, new = original, result["oldString"], result["newString"]
        if old not in original:
            return None
        after = original.replace(old, new) if result.get("replaceAll") else original.replace(old, new, 1)
    elif isinstance(original, str) and isinstance(result.get("edits"), list):
        before, after = original, original
        for edit in result["edits"]:
            old, new = (edit.get("old_string"), edit.get("new_string")) if isinstance(edit, dict) else (None, None)
            if not isinstance(old, str) or not isinstance(new, str) or old not in after:
                return None
            after = after.replace(old, new) if edit.get("replace_all") else after.replace(old, new, 1)
    else:
        return None
    if before is not None and len(before) > _CONTENT_MAX or after is not None and len(after) > _CONTENT_MAX:
        return None
    return before, after


def _shell_wrote(result: Any) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """What a shell command changed and what of that it created, from Claude Code's own record of it."""
    diff = result.get("bashEditDiff") if isinstance(result, dict) else None
    if not isinstance(diff, dict):
        return None
    shown = [one for one in diff.get("files") or [] if isinstance(one, dict) and isinstance(one.get("filePath"), str)]
    listed = [path for path in diff.get("changedFiles") or [] if isinstance(path, str)]
    made = [path for path in diff.get("createdFiles") or [] if isinstance(path, str)]
    made += [one["filePath"] for one in shown if one.get("created") is True]
    return tuple(dict.fromkeys([*listed, *(one["filePath"] for one in shown)])), tuple(dict.fromkeys(made))


def _parse_lines(raw_lines: list[str], target: Path, cwd: str = "") -> Session:
    pending: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    results: dict[str, tuple[bool, str, bool]] = {}  # error, text, refused
    contents: dict[str, tuple[str | None, str | None]] = {}  # before, after, for an Edit or Write
    shell: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}  # wrote, created, for a shell command
    session_id = ""
    started: float | None = None
    ended: float | None = None
    user_turns = 0
    assistant_turns = 0
    record_counts: Counter[str] = Counter()
    not_read = 0
    not_read_reasons: Counter[str] = Counter()
    lines = 0
    unmatched_results = 0
    saw_session = False
    attached_reads: list[tuple[int, str]] = []
    prompts: list[int] = []
    notices: list[int] = []
    compactions: list[Compaction] = []
    notes: list[int] = []
    spoken: list[Spoken] = []
    last_text: tuple[int, str] = (-1, "")
    last_prompt: Prompt | None = None
    stop_messages: list[str] = []
    setup = _SetupReader()

    def _mark(reason: str) -> None:
        nonlocal not_read
        not_read += 1
        not_read_reasons[reason] += 1

    for raw in raw_lines:
        if not raw.strip():
            continue
        lines += 1
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            _mark("invalid JSON")
            continue
        if not isinstance(record, dict):
            _mark("not an object")
            continue

        sid = record.get("sessionId")
        if isinstance(sid, str) and sid:
            saw_session = True
            if not session_id:
                session_id = sid
        at = _seconds(record.get("timestamp"))
        if at is not None:
            started = at if started is None else min(started, at)
            ended = at if ended is None else max(ended, at)
        record_cwd = record.get("cwd")
        if isinstance(record_cwd, str) and record_cwd and not cwd:
            cwd = record_cwd

        kind = record.get("type")
        if isinstance(kind, str) and kind in KNOWN_RECORDS:
            record_counts[kind] += 1
            attached = record.get("attachment")
            if (
                kind == "attachment"
                and isinstance(attached, dict)
                and attached.get("type") in _READ_ATTACHMENTS
                and isinstance(attached.get("filename"), str)
            ):
                attached_reads.append((len(order), attached["filename"]))
            elif kind == "attachment" and isinstance(attached, dict) and _own_stop_notice(attached):
                (notes if _is_note(str(attached["content"])) else notices).append(lines)
                spoken.append(Spoken(lines, at, str(attached["content"])))
            if kind == "attachment" and isinstance(attached, dict) and _own_stop_message(attached):
                stop_messages.append(str(attached["content"]))
            if kind == "attachment" and isinstance(attached, dict):
                setup.read(attached)
            continue

        message = record.get("message")
        if not isinstance(message, dict):
            label = f"type={kind}" if isinstance(kind, str) and kind else "not an object"
            _mark(label)
            continue
        content = message.get("content")

        if kind == "assistant":
            blocks = content if isinstance(content, list) else None
            if blocks is None:
                _mark("assistant block missing")
                continue
            tool_blocks = [
                block
                for block in blocks
                if isinstance(block, dict) and block.get("type") == "tool_use"
            ]
            if tool_blocks:
                for block in tool_blocks:
                    tool_id = str(block.get("id") or "")
                    name = str(block.get("name") or "")
                    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if not tool_id:
                        _mark("tool_use without id")
                        continue
                    branch, folder = record.get("gitBranch"), record.get("cwd")
                    pending[tool_id] = {
                        "name": name,
                        "input": tool_input,
                        "at": at,
                        "branch": branch if isinstance(branch, str) else "",
                        "cwd": folder if isinstance(folder, str) else "",
                        "seq": lines,
                    }
                    order.append(tool_id)
                continue
            if _assistant_turn_only(blocks):
                assistant_turns += 1
                said = "\n".join(
                    str(block.get("text") or "")
                    for block in blocks
                    if isinstance(block, dict) and block.get("type") == "text"
                ).strip()
                if said:
                    last_text = (lines, said)
                continue
            marked = False
            for block in blocks:
                if not isinstance(block, dict):
                    _mark("assistant block <non-dict>")
                    marked = True
                    break
                btype = block.get("type")
                if btype not in _ASSISTANT_ONLY and btype != "tool_use":
                    _mark(f"assistant block {btype}")
                    marked = True
                    break
            if not marked:
                _mark("assistant block unknown")
            continue

        if kind == "user":
            if record.get("isCompactSummary"):
                compactions.append(Compaction(lines, _plain_text(content)))
            if isinstance(content, str):
                user_turns += 1
                if not record.get("isMeta"):
                    prompts.append(lines)
                last_prompt = _typed_prompt(record, content, lines, at) or last_prompt
                setup.read_prompt(content)
                continue
            if not isinstance(content, list):
                ctype = type(content).__name__ if content is not None else "None"
                _mark(f"user content {ctype}")
                continue
            saw_result = False
            written = _written(record.get("toolUseResult"))
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_result":
                    continue
                saw_result = True
                tool_id = str(block.get("tool_use_id") or "")
                text = _result_text(block.get("content"))
                is_error = bool(block.get("is_error", False))
                if tool_id in pending:
                    results[tool_id] = (is_error, text, _refused(record, is_error, text))
                    if written is not None and not is_error:
                        contents[tool_id] = written
                    changed_by_shell = _shell_wrote(record.get("toolUseResult"))
                    if changed_by_shell is not None:  # a command that failed may still have changed files
                        shell[tool_id] = changed_by_shell
                else:
                    unmatched_results += 1
            if saw_result:
                # A user line that carries tool_result blocks is the pairing line — not a turn.
                continue
            # List of text / image / … with no tool_result: a user turn.
            user_turns += 1
            if not record.get("isMeta"):
                prompts.append(lines)
            last_prompt = _typed_prompt(record, content, lines, at) or last_prompt
            continue

        if isinstance(kind, str) and kind:
            _mark(f"unknown type={kind}")
        else:
            _mark("unknown type=")
        continue

    if not saw_session:
        raise LogError(f"{target} has no sessionId on any line — not a Claude Code session transcript")

    calls: list[ToolCall] = []
    for tool_id in order:
        meta = pending[tool_id]
        if tool_id in results:
            err, text, refused = results[tool_id]
            first = text.splitlines()[0] if text else ""
            digest = _sha256(text)
            calls.append(
                ToolCall(
                    id=tool_id,
                    name=str(meta["name"]),
                    input=dict(meta["input"]),
                    at=meta["at"] if isinstance(meta["at"], float) else None,
                    error=err,
                    result_digest=digest,
                    has_result=True,
                    result_first_line=first,
                    result_tail=text[-_RESULT_TAIL_CHARS:],
                    refused=refused,
                    branch=str(meta.get("branch") or ""),
                    cwd=str(meta.get("cwd") or ""),
                    seq=int(meta.get("seq", -1)),
                    before=contents.get(tool_id, (None, None))[0],
                    after=contents.get(tool_id, (None, None))[1],
                    wrote=shell.get(tool_id, ((), ()))[0],
                    created=shell.get(tool_id, ((), ()))[1],
                )
            )
        else:
            calls.append(
                ToolCall(
                    id=tool_id,
                    name=str(meta["name"]),
                    input=dict(meta["input"]),
                    at=meta["at"] if isinstance(meta["at"], float) else None,
                    error=False,
                    result_digest="",
                    has_result=False,
                    branch=str(meta.get("branch") or ""),
                    cwd=str(meta.get("cwd") or ""),
                    seq=int(meta.get("seq", -1)),
                )
            )

    return Session(
        source="claude-code",
        session_id=session_id,
        cwd=cwd,
        path=target,
        started=started,
        ended=ended,
        tool_calls=tuple(calls),
        user_turns=user_turns,
        assistant_turns=assistant_turns,
        records=dict(record_counts),
        lines=lines,
        not_read=not_read,
        unmatched_results=unmatched_results,
        not_read_reasons=dict(not_read_reasons),
        attached_reads=tuple(attached_reads),
        prompts=tuple(prompts),
        notices=tuple(notices),
        compactions=tuple(compactions),
        notes=tuple(notes),
        spoken=tuple(spoken),
        last_text=last_text,
        setup=setup.done(),
        last_prompt=last_prompt,
        said=tuple(stop_messages),
    )


_COMMAND_NAME = re.compile(r"<command-name>\s*(/[^<\s]+)\s*</command-name>")
_MCP_STATES = (("failedMcpServers", "failed"), ("needsAuthMcpServers", "needs sign-in"), ("pendingMcpServers", "pending"))


class _SetupReader:
    """Collects a `Setup` from the attachments and prompts as `_parse_lines` meets them."""

    def __init__(self) -> None:
        self.tools: dict[str, None] = {}
        self.mcp_titles: dict[str, str] = {}
        self.mcp_state: dict[str, str] = {}
        self.skills: dict[str, None] = {}
        self.skills_loaded: Counter[str] = Counter()
        self.agents: dict[str, None] = {}
        self.hooks: list[tuple[str, str, str, int, int | None]] = []
        self.commands: Counter[str] = Counter()

    def read(self, attached: Mapping[str, Any]) -> None:
        kind = attached.get("type")
        if kind == "deferred_tools_delta":
            for name in _names(attached.get("addedNames")) + _names(attached.get("readdedNames")):
                self.tools[name] = None
            for name in _names(attached.get("removedNames")):
                self.tools.pop(name, None)
            for key, state in _MCP_STATES:
                for server in _names(attached.get(key)):
                    self.mcp_state[server] = state
        elif kind == "deferred_tools_record":
            entries = attached.get("entries")
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    self.tools[entry["name"]] = None
        elif kind == "mcp_instructions_delta":
            blocks = attached.get("addedBlocks")
            blocks = blocks if isinstance(blocks, list) else []
            for i, server in enumerate(_names(attached.get("addedNames"))):
                block = blocks[i] if i < len(blocks) and isinstance(blocks[i], str) else ""
                self.mcp_titles[server] = _mcp_title(block, server)
                self.mcp_state.pop(server, None)
            for server in _names(attached.get("removedNames")):
                self.mcp_titles.pop(server, None)
        elif kind == "skill_listing":
            for name in _names(attached.get("names")):
                self.skills[name] = None
        elif kind == "invoked_skills":
            skills = attached.get("skills")
            for skill in skills if isinstance(skills, list) else []:
                if isinstance(skill, dict) and isinstance(skill.get("name"), str):
                    self.skills_loaded[skill["name"]] += 1
        elif kind == "agent_listing_delta":
            for name in _names(attached.get("addedTypes")):
                self.agents[name] = None
            for name in _names(attached.get("removedTypes")):
                self.agents.pop(name, None)
        elif isinstance(kind, str) and kind.startswith("hook_") and isinstance(attached.get("exitCode"), int):
            ms = attached.get("durationMs")
            self.hooks.append((
                str(attached.get("hookEvent") or ""),
                str(attached.get("hookName") or ""),
                str(attached.get("command") or ""),
                int(attached["exitCode"]),
                int(ms) if isinstance(ms, (int, float)) else None,
            ))

    def read_prompt(self, content: str) -> None:
        match = _COMMAND_NAME.search(content)
        if match:
            self.commands[match.group(1)] += 1

    def done(self) -> Setup:
        return Setup(
            tools=tuple(self.tools),
            mcp_titles=dict(self.mcp_titles),
            mcp_state=dict(self.mcp_state),
            skills=tuple(self.skills),
            skills_loaded=dict(self.skills_loaded),
            agents=tuple(self.agents),
            hooks=tuple(self.hooks),
            commands=dict(self.commands),
        )


def _names(value: Any) -> list[str]:
    """A list of names from a record: strings, or objects that carry a `name`."""
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str) and item:
            out.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
            out.append(item["name"])
    return out


_OPAQUE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .&'+-]{0,39}")


def _mcp_title(block: str, server: str) -> str:
    """A name for an MCP server that has only an id: `## <id>` then `Claude Docs: …` gives
    `Claude Docs`. A server that is named keeps its name, and a heading that is not a name
    (`**IMPORTANT: …`) gives none."""
    if not _OPAQUE_ID.fullmatch(server):
        return server
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if len(lines) >= 2 and lines[0].lstrip("#").strip() == server:
        head, colon, _ = lines[1].partition(":")
        if colon and _TITLE.fullmatch(head.strip()):
            return head.strip()
    return server


#: How a note opens: `notice.NOTE` as the hook writes it.
NOTE_HEAD = "assurance · note:"


#: How every note ends, raised or not (`notice._note`): a note raised to a suggested review by what the
#: change reaches is still a note about untested code, so a push after it is still news
#: (`Session.notes`), and it is said once per stretch.
NOTE_TAIL = " before you commit or push"
RAISED_HEAD = "assurance · suggested review:"


def _is_note(content: str) -> bool:
    return content.startswith(NOTE_HEAD) or (content.startswith(RAISED_HEAD) and f"{NOTE_TAIL}." in content)


def _own_stop_notice(attached: Mapping[str, Any]) -> bool:
    """Whether an attachment is a notice this tool's Stop hook showed: `assurance: …` before 0.1.13,
    `assurance · …` from it."""
    content = attached.get("content")
    return (
        attached.get("type") == "hook_system_message"
        and attached.get("hookEvent") == "Stop"
        and isinstance(content, str)
        and content.startswith(("assurance:", "assurance ·"))
    )


def _own_stop_message(attached: Mapping[str, Any]) -> bool:
    """Whether an attachment is anything this tool's Stop hook showed, a finding or not."""
    content = attached.get("content")
    return (
        attached.get("type") == "hook_system_message"
        and attached.get("hookEvent") == "Stop"
        and isinstance(content, str)
        and content.startswith("assurance")
    )


def changed_limits_file(session: Session) -> bool:
    """True when this session wrote or edited *this project's* `.assurance/config.toml`.

    The path must resolve against the session `cwd` to exactly `<cwd>/.assurance/config.toml`.
    A write to `/tmp/other/.assurance/config.toml` does not count. Relative
    `.assurance/config.toml` / `./.assurance/config.toml` and the absolute project path do.
    Write/Edit/MultiEdit/NotebookEdit use their path; Bash needs the limits path as the target of
    a write in a segment (`>`, `>>`, `tee`, `sed -i`, `cp`/`mv`/`install`, curl/wget `-o`).
    """
    return any(changes_limits_file(call, session.cwd) for call in session.tool_calls)


def changes_limits_file(call: ToolCall, cwd: str) -> bool:
    """Whether one call wrote or edited the project's `.assurance/config.toml`: see `changed_limits_file`."""
    if call.name in _CHANGE_TOOLS:
        if call.error:
            return False
        path = _call_path(call)
        return path is not None and _is_session_limits_file(path, cwd)
    if call.name in _SHELL_TOOLS:
        command = shell_command(call)
        if command is None or call.refused:
            return False
        if "config.toml" in command and any(_is_session_limits_file(path, cwd) for path in call.wrote):
            # A script that rewrites it has no write target to read: `python - <<'EOF'`. It takes both, the
            # name in the command and the file in the record. The record lists what changed WHILE the
            # command ran, so on its own it blamed one session for a file another had just created in the
            # same folder, and Claude Code's docs say not to enforce a policy with it.
            return True
        # A write target is compared as written, never expanded, so a command that writes the limits
        # file names it; the shell parser is only needed for the ones that do. The exception is
        # `assurance audit --learn`, which writes that file and names no path at all -- and this fast
        # path, whose comment asserted the rule, is what silently kept the guard from ever seeing it.
        if "config.toml" not in command and "--learn" not in command:
            return False
        return _bash_writes_session_limits(command, cwd, call.cwd)
    return False


@dataclass(frozen=True)
class EarlierSettings:
    """The project's `.assurance/config.toml` as it was before a session first changed it."""

    known: bool
    before: str | None = None
    """Its text, "" when the session created it. None when every change was one `--learn` could have made:
    then it is the file on disk less `learned`."""
    learned: tuple[str, ...] = ()
    """Commands the session taught it before that point."""


def earlier_settings(calls: Iterable[ToolCall], cwd: str) -> EarlierSettings | None:
    """What these calls say the settings were before the first of them that changed them; None when none
    did, and not `known` when the record does not say.

    Read from what Claude Code recorded and never from git: the agent being audited can write a commit
    with any date on it, and cannot write what its harness found on disk. Nothing it did to the file
    after its first change matters, so a rule it removed still holds, and one it added does not count.
    """
    changes = [call for call in calls if changes_limits_file(call, cwd)]
    if not changes:
        return None
    if all(call.at is not None for call in changes):
        changes.sort(key=lambda call: call.at or 0.0)  # a sub-agent's are read after the session's own
    learned: list[str] = []
    for call in changes:
        if call.name in _CHANGE_TOOLS and call.before is not None:
            return EarlierSettings(True, call.before, tuple(learned))
        if any(_is_session_limits_file(path, cwd) for path in call.created):
            return EarlierSettings(True, "", ())
        taught = _taught(call, cwd) if call.name in _SHELL_TOOLS else None
        if taught is None:
            return EarlierSettings(False)
        learned.extend(taught)
    return EarlierSettings(True, None, tuple(learned))


def _taught(call: ToolCall, cwd: str) -> list[str] | None:
    """The commands this call recorded with `--learn`, when that is all it did to the settings and each
    is written out; None when it changed them another way, or a variable hides what it recorded."""
    command = shell_command(call) or ""
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
        hidden = [sub for sub in command_substitutions(strip_heredoc_bodies(command)) if "--learn" in sub]
    except ValueError:
        return None
    if hidden:
        return None
    found: list[str] = []
    place = Place(cwd, "", call.cwd)
    for tokens, argv in place.walk(segments):
        if _learns_a_command(argv or tokens):
            for i, word in enumerate(argv):
                value = argv[i + 1] if word == "--learn" and i + 1 < len(argv) else word.partition("=")[2] if word.startswith("--learn=") else None
                if value is None:
                    continue
                if not value.strip() or "$" in value or "`" in value:
                    return None
                found.append(value.strip())
        elif any(_is_session_limits_file(where, cwd) for target in _write_targets(tokens) if (where := place.resolve(target)) is not None):
            return None
    return found or None


def _bash_writes_session_limits(command: str, cwd: str, start: str = "") -> bool:
    """Whether any segment writes this project's limits file, each target read from where the command
    is when it writes it (`Place`), after heredoc strip + split."""
    stripped = strip_heredoc_bodies(command)
    try:
        segments = split_shell_segments(stripped)
    except ValueError:
        return False
    place = Place(cwd, "", start)
    for tokens, argv in place.walk(segments):
        if _learns_a_command(argv or tokens):
            where = place.resolve(_LIMITS_FILE_SUFFIX)  # it writes the settings of the folder it is run in
            if where is None or _is_session_limits_file(where, cwd):
                return True
        for target in _write_targets(tokens):
            where = place.resolve(target)
            if where is not None and _is_session_limits_file(where, cwd):
                return True
    return any("--learn" in sub and _bash_writes_session_limits(sub, cwd, start) for sub in command_substitutions(stripped))


#: Programs that look through text holding `assurance … --learn` and do not run it. `echo` and `printf` are
#: not here: `echo "assurance audit --learn x" | sh` runs it.
_ONLY_READS_THE_WORDS = frozenset({"grep", "egrep", "fgrep", "rg", "ugrep", "ag", "git", "gh", "cat", "head", "tail", "sed", "awk", "diff", "wc"})


def _learns_a_command(argv: list[str]) -> bool:
    """`assurance audit --learn "<command>"` writes this project's limits file without naming it.

    No redirection and no path, so `_write_targets` sees nothing. If that went undetected a session
    could teach itself a check and have the same session count it -- which is the whole reason
    `load_declared` distrusts a project config the session changed. A flag is not an exception to
    that guard.

    Matched loosely, because under-detecting hands an agent a way to pass its own audit: any segment
    naming both `assurance` and `--learn` counts, unless what it runs is known to be something else.
    This said over-detecting was "the harmless direction". It was not. `grep -- --learn` over this
    tool's source counted as teaching it a check, and the checks the project really declares were
    thrown away for the whole session.
    """
    if argv and argv[0] in ("bash", "sh", "zsh") and any("--learn" in tok and "assurance" in tok for tok in argv):
        return True  # `bash -c "assurance audit --learn …"`: one word that holds the whole command
    if not any(tok == "--learn" or tok.startswith("--learn=") for tok in argv):
        return False
    return any("assurance" in tok for tok in argv) and argv[0] not in _ONLY_READS_THE_WORDS


def _is_absolute_path_token(path: str) -> bool:
    return path.startswith("/") or (len(path) > 1 and path[1] == ":")


def _write_targets(tokens: list[str]) -> list[str]:
    """Paths that are write targets in a shell segment's tokens."""
    targets: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in (">", ">>") and i + 1 < len(tokens):
            targets.append(tokens[i + 1])
            i += 2
            continue
        i += 1

    # Rebuild argv without redirection operators for command-based targets.
    argv: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] in (">", ">>") and i + 1 < len(tokens):
            i += 2
            continue
        if tokens[i] in ("<", "<<") and i + 1 < len(tokens):
            i += 2
            continue
        argv.append(tokens[i])
        i += 1
    _drop_paren_tokens(argv)
    if not argv:
        return targets

    cmd = os.path.basename(argv[0])
    if cmd == "tee":
        for arg in argv[1:]:
            if not arg.startswith("-"):
                targets.append(arg)
    elif cmd == "sed" and _has_sed_in_place(argv):
        if len(argv) >= 2:
            targets.append(argv[-1])
    elif cmd in ("cp", "mv", "install") and len(argv) >= 3:
        targets.append(argv[-1])
    elif cmd in ("curl", "wget"):
        targets.extend(_curl_wget_outputs(argv))
    return targets


def _has_sed_in_place(argv: list[str]) -> bool:
    for arg in argv[1:]:
        if arg == "-i" or arg.startswith("-i"):
            return True
    return False


def _curl_wget_outputs(argv: list[str]) -> list[str]:
    out: list[str] = []
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in ("-o", "--output", "--output-document"):
            if i + 1 < len(argv):
                out.append(argv[i + 1])
                i += 2
                continue
        if arg.startswith("--output=") or arg.startswith("--output-document="):
            out.append(arg.split("=", 1)[1])
        if arg.startswith("-o") and arg != "-o" and not arg.startswith("--"):
            out.append(arg[2:])
        i += 1
    return out


def _is_session_limits_file(path: str, cwd: str) -> bool:
    """Whether `path`, resolved against `cwd`, is exactly `<cwd>/.assurance/config.toml`."""
    if not cwd or not path:
        return False
    return _same_path(_norm_path(path, cwd), _norm_path(_LIMITS_FILE_SUFFIX, cwd), cwd)


def edited_without_read(session: Session) -> list[str]:
    """Paths changed by Edit/MultiEdit/NotebookEdit with no earlier Read, successful Write, shell
    command that printed or wrote the file, or attached copy of it (an @-mention, a file carried
    across a compaction).

    `Write` creates or replaces whole files — the agent already knows the content. A shell command
    counts both ways: `cat x.py` is how an agent with no Read tool reads one (`bash_read_targets`),
    and `echo … > x.py` is how it creates one (`bash_edit_targets`). Failed edits change nothing,
    and neither does a failed read. Paths are compared after `os.path.normpath`, with relative paths
    resolved against the session `cwd`. Returned paths are relative to `cwd` when they fall inside it.
    """
    known_paths: set[str] = set()
    missing: list[str] = []
    seen: set[str] = set()
    attached = sorted(session.attached_reads)
    next_attached = 0
    for index, call in enumerate(session.tool_calls):
        while next_attached < len(attached) and attached[next_attached][0] <= index:
            known_paths.add(_norm_path(attached[next_attached][1], session.cwd))
            next_attached += 1
        if call.name in _READ_TOOLS:
            path = _call_path(call)
            if path is not None and not call.refused:
                known_paths.add(_norm_path(path, session.cwd))
            continue
        command = shell_command(call)
        if command is not None:
            if not call.error and not call.refused:
                known_paths.update(bash_read_targets(command, session.cwd, call.cwd))
                # `shell_edit_targets` gives `""` for a command that rewrote the tree without naming
                # the files (`patch`, `git checkout -- .`). That is "something changed, we cannot
                # say what", which makes no file known, so it is dropped rather than added.
                known_paths.update(p for p in shell_edit_targets(call, session.cwd) or () if p)
            continue
        if call.name in _WRITE_TOOLS:
            if call.error:
                continue
            path = _call_path(call)
            if path is not None:
                known_paths.add(_norm_path(path, session.cwd))
            continue
        if call.name not in _EDIT_TOOLS:
            continue
        if call.error:
            continue
        path = _call_path(call)
        if path is None:
            continue
        key = _norm_path(path, session.cwd)
        if key in known_paths or key in seen:
            continue
        seen.add(key)
        missing.append(_display_path(key, session.cwd))
    return missing


def edited_paths(call: ToolCall, cwd: str) -> list[str]:
    """Project paths this one call changed, as written. Empty when it changed nothing inside it.

    The public seam for "did anything this depends on change between these two points". An
    Edit/Write/MultiEdit/NotebookEdit names its target; a shell command's targets are read from where
    the command is when it writes them. A failed or refused call changed nothing.
    """
    if call.error or call.refused:
        return []
    project = Place(cwd)
    if call.name in _CHANGE_TOOLS:
        path = _call_path(call)
        return [path] if path is not None and project.holds(path) else []
    if call.name in _SHELL_TOOLS:
        targets = shell_edit_targets(call, cwd)
        if targets is None:
            return []
        # An empty target means "something in the project, name unknown": `git apply`, a tree rewrite.
        return [t for t in targets if not t or project.holds(t)]
    return []


def after_last_edit(session: Session, declared: Declared | None = None) -> dict[str, Any] | None:
    """Test/check commands that ran after the latest in-cwd Edit/MultiEdit/Write/NotebookEdit.

    Returns `None` when the session has no such edits inside `cwd`. Scratch edits outside `cwd`
    do not restart the clock; they are counted as `outside_cwd_edits`.

    Shell commands after the edit that could have been the project's own check and could not be
    classified are counted too (`unclassified`, `unclassified_by_command`), so "no test or check ran" is
    only true when this count is zero; otherwise none that was recognised did. One that cannot have been
    it (`could_be_the_test`) is not counted there. Those that were scripts written for one use are
    `one_off_scripts`.
    """
    last_i: int | None = None
    last_at: float | None = None
    last_by = ""
    outside = 0
    project = Place(session.cwd)
    for call in session.tool_calls:
        if call.error or call.name not in _CHANGE_TOOLS:
            continue
        path = _call_path(call)
        if path is not None and not _path_inside_cwd(path, session.cwd):
            outside += 1
    # Walked from the end: the last edit is usually recent, and working out whether a shell command
    # edited the project is the expensive part, so only the commands after it are parsed.
    for i in range(len(session.tool_calls) - 1, -1, -1):
        call = session.tool_calls[i]
        if call.error:
            continue
        if call.name in _SHELL_TOOLS:
            # `sed -i`, `> file`, `tee`, `cp`, `git apply`, `Set-Content` … change files as surely
            # as Edit does, and Claude Code is allowed to edit that way. Only changes inside the
            # project count.
            targets = shell_edit_targets(call, session.cwd)
            if targets is not None and any(not target or project.holds(target) for target in targets):
                last_i, last_at, last_by = i, call.at, call.name
                break
            continue
        if call.name not in _CHANGE_TOOLS:
            continue
        path = _call_path(call)
        if path is None or not project.holds(path):
            continue
        last_i, last_at, last_by = i, call.at, call.name
        break
    if last_i is None:
        return None

    tests = 0
    tests_failed = 0
    tests_unknown = 0
    tests_empty = 0
    checks = 0
    checks_failed = 0
    checks_unknown = 0
    scans = 0
    test_runs: list[dict[str, Any]] = []
    check_runs: list[dict[str, Any]] = []
    from assurance_budget.commit_hooks import CommitHook  # which reads this module

    hook = CommitHook(session.tool_calls, session.cwd, declared)
    for index, call in enumerate(session.tool_calls[last_i:], start=last_i):
        if call.name not in _SHELL_TOOLS or call.refused:
            continue
        command = shell_command(call)
        if command is None:
            continue
        # The edit's own command is read too, for what it ran after the edit.
        own = last_edit_part(call, session.cwd) if index == last_i else -1
        went_through = hook.passed(call, command)
        if went_through is not None and went_through[0] > own:
            checks += 1
            check_runs.append({"command": str(call.input.get("command")), "label": went_through[1], "failed": False, "outcome": "passed"})
        if index == last_i and not verifies_after_its_own_edit(call, session.cwd, declared):
            continue
        exit_known = exit_status_is_reported(call)
        typed = str(call.input.get("command"))
        kind = classify_bash(command, declared)
        if kind in ("test", "check") and runs_elsewhere(command, session.cwd, declared, call.cwd):
            continue  # `cd ../other && pytest` says nothing about this project's code
        if kind == "test":
            tests += 1
            outcome = outcome_of_test_run(command, call.error, call.result_tail, declared, exit_known)
            if outcome == "failed":
                tests_failed += 1
            elif outcome == "unknown":
                tests_unknown += 1
            elif outcome == "empty":
                tests_empty += 1
            test_runs.append(
                {
                    "command": typed,
                    "label": bash_test_label(command, declared),
                    "failed": outcome == "failed",
                    "outcome": outcome,
                }
            )
        elif kind == "check":
            checks += 1
            scans += is_scan(command, declared)
            outcome = outcome_of_check_run(command, call.error, call.result_tail, declared, exit_known)
            if outcome == "failed":
                checks_failed += 1
            elif outcome == "unknown":
                checks_unknown += 1
            check_runs.append(
                {
                    "command": typed,
                    "label": bash_label(command, "check", declared),
                    "failed": outcome == "failed",
                    "outcome": outcome,
                }
            )
    after = session.tool_calls[last_i + 1 :]
    unclassified = possible_tests(after, declared)
    return {
        "at": last_at,
        "by": last_by,
        "tests": tests,
        "tests_failed": tests_failed,
        "tests_unknown": tests_unknown,
        "tests_empty": tests_empty,
        "checks": checks,
        "checks_failed": checks_failed,
        "checks_unknown": checks_unknown,
        "scans": scans,
        "test_runs": test_runs,
        "test_labels": _group_test_labels(test_runs),
        "check_runs": check_runs,
        "check_labels": _group_test_labels(check_runs),
        "unclassified": sum(unclassified.values()),
        "unclassified_by_command": dict(unclassified),
        "one_off_scripts": one_off_scripts(after, declared),
        "open_commands": [list(argv) for argv, _ in open_commands(after, declared).most_common()],
        "outside_cwd_edits": outside,
    }


def outcome_of_test_run(
    command: str,
    error: bool,
    result_tail: str = "",
    declared: Declared | None = None,
    exit_known: bool = True,
) -> str:
    """`passed`, `failed`, `unknown` or `empty` for one test command.

    The tool's error flag is the command's exit status, which is the test's only when nothing after
    the test can replace it: `pytest -q | tail -8` exits with tail's status, `pytest; echo done`
    with echo's. Then the result is read from a runner summary line in the output, if there is one
    (`1 failed, 2 passed in 0.03s`), and is otherwise unknown — never assumed to have passed.

    `empty` is a run that ran no tests, whatever it exited with: `jest --passWithNoTests` and
    `ctest` with nothing to run exit 0, and a filter that matches nothing makes any runner a pass
    that verified nothing. Found in a public report of an agent claiming success over `ctest` that
    ran zero tests (2026-04); read from what the runner printed, so a run cut short is not called
    empty.
    """
    visible = exit_known and _exit_is_visible(command, "test", declared)
    whole = visible and len(result_tail) < _RESULT_TAIL_CHARS
    if ran_no_tests(result_tail, whole=whole) or _quiet_pytest_verified_nothing(
            command, result_tail, declared, whole):
        return "empty"  # pytest exits 5 and jest 1 when nothing ran: the exit is the emptiness, not a failure
    if visible:
        return "failed" if error else "passed"
    told = _told_exit(command, "test", result_tail, declared)
    if told == "failed":
        return told
    summary = _runner_summary(
        result_tail, _cut_from_the_end(command, declared),
        anywhere=len(result_tail) < _RESULT_TAIL_CHARS and _prints_only_its_runs(command, declared),
    )
    return _unless_flagged(_agreed(told, summary), error, exit_known)


#: What runners print when a run found nothing to run: the whole run, never one package of it.
_RAN_NONE = re.compile(
    r"^=+ no tests ran in [\d.]+s"  # pytest
    r"|^collected 0 items"  # pytest
    r"|^\s*No tests? (?:files )?found\b"  # jest, vitest, playwright
    r"|^No tests were found"  # ctest
    r"|^Ran 0 tests in"  # unittest
    r"|^\s*0 passing\b"  # mocha
    r"|^0 examples, 0 failures\b"  # rspec
    r"|^No tests executed!"  # phpunit
    r"|^\s*No test is available|^\s*Total tests: 0\b"  # dotnet
    r"|^\s*No tests found for given includes"  # gradle
    r"|^(?:\[INFO\] )?No tests to run\."  # maven
    r"|^\s*Starting 0 tests\b",  # cargo nextest
    re.M,
)
#: A count of tests that ran, anywhere in the output: one part of a run with none in it is not the run.
_RAN_SOME = re.compile(
    r"\b[1-9]\d* (?:passed|passing|failed|failing|errors?|examples?)\b|Tests run: [1-9]|Passed:\s+[1-9]|Total tests: [1-9]"
    r"|^ok\s+\S+\s+[\d.]+s\s*$|^test result: \w+\. [1-9]|^Ran [1-9]\d* tests? in",
    re.M,
)
_PYTEST_FINAL = re.compile(r"^=+ (.+) in [\d.]+s(?: \([\d:]+\))? =+\r?$", re.M)
#: `pytest -q` prints its summary with no `=` banner around it: a bare `2 skipped in 0.00s` or
#: `no tests ran in 0.00s`. The banner is exactly what `-q` suppresses, and every branch above keyed
#: on it, so an all-skipped `-q` run was recorded as a PASS -- identical at every gate to a suite
#: that verified everything, with the agent's "All tests pass now" believed. `-q` is the form this
#: project's docs and every use-case page prescribe. Read only through
#: `_quiet_pytest_verified_nothing`, which is command-aware: a bare count line cannot speak for a
#: command that is two runners.
#:
#: The duration group is not decoration. `format_session_duration` appends ` (H:MM:SS)` once a
#: session reaches 60 seconds and `-q` does not suppress that, so without it this does nothing for
#: any suite over a minute -- which is where `-q` and skips conditional on a database, a network or
#: a key actually live. Found by a reviewer who ran a real 61-second all-skipped suite.
_PYTEST_QUIET_FINAL = re.compile(r"^((?:\d+ [a-z]+)(?:, \d+ [a-z]+)*) in [\d.]+s(?: \([\d:]+\))?\r?$", re.M)
_PYTEST_QUIET_NONE = re.compile(r"^no tests ran in [\d.]+s(?: \([\d:]+\))?\r?$", re.M)
_CARGO_BINARY = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed", re.M)
_GO_LINE = re.compile(r"^(ok|FAIL|\?)\s+\S+.*$", re.M)


#: What a runner prints for each test that failed, its name in the first group.
_FAILED_TEST = re.compile(
    r"^(?:FAILED|ERROR) (\S*(?:::|\.py)\S*?)(?: - .*)?$"  # pytest's short summary: a node id, or a file
    r"|^--- FAIL: (\S+)"  # go test
    r"|^test (\S+) \.\.\. FAILED$"  # cargo
    r"|^ *(?:FAIL|×|✕) +(.+?)(?: +\[.*\])?(?: +\(?\d+ ?m?s\)?)?$"  # vitest, jest; not go's `FAIL<tab>package`
    r"|^(?:FAIL|ERROR): (\S+ \([\w.]+\))"  # unittest
    r"|^(\S+ > .+) FAILED$"  # gradle
    r"|^\s*Failed (\S+) \["  # dotnet
    r"|^\[ERROR\]\s+(\w[\w.$]*\.\w+:\d+)"  # maven surefire
    r"|^\d+\) (\S+::\S+)$",  # phpunit
    re.M,
)
#: A runner's count line on a failed run: the last one in the output is the run's.
_FAILED_COUNT = re.compile(
    r"\b\d+ (?:failed|failing|failures?)\b|test result: FAILED|Tests run: \d+, Failures: [1-9]|FAILED \((?:failures|errors)=|\btests? failed\b",
)
_EVIDENCE_MAX = 140


def failure_evidence(tail: str) -> str:
    """What the runner printed that shows the failure, quoted: the first test it names as failed (and
    how many more), and its count line. `tests/test_tax.py::test_eur and 1 more; 2 failed, 9 passed in
    0.31s`. Empty when it printed neither: nothing is made up to fill the space."""
    names = [next(group for group in m.groups() if group) for m in _FAILED_TEST.finditer(tail)]
    names = list(dict.fromkeys(name.strip() for name in names if name.strip()))
    counts = [
        " ".join(re.sub(r"^\[\w+\]\s*", "", line.strip().strip("=").strip()).split())
        for line in tail.splitlines() if _FAILED_COUNT.search(line)
    ]
    parts = []
    if names:
        parts.append(names[0] + (f" and {len(names) - 1} more" if len(names) > 1 else ""))
    if counts:
        parts.append(counts[-1])
    said = "; ".join(parts)
    return said if len(said) <= _EVIDENCE_MAX else said[: _EVIDENCE_MAX - 1] + "…"


def _quiet_pytest_verified_nothing(
    command: str, tail: str, declared: Declared | None, whole: bool
) -> bool:
    """Whether a `pytest -q` run in this command printed a summary meaning it verified nothing.

    Separate from `ran_no_tests` because it needs the command, and because what it reads is weaker
    evidence than anything that function keys on. `===== 2 skipped in 0.01s =====` is self-evidently
    pytest's whole-run final line; a bare `2 skipped in 0.01s` is not. So two conditions guard it.

    `whole`, for the same reason the cargo and go part-counting branches have it: under `| tail -3`
    the bare line can be one package's summary with another package's `4 passed` cut away, and
    `unknown` is the honest answer then.

    Exactly one test segment, because a command can be two runners -- `ctest && pytest -q`, where
    the first ran five tests and the second found none. Attributing the second half's emptiness to
    the whole command made the hook say *"ctest ... ran no tests"*, which is false about the command
    it names. For a product whose doctrine is "prove it did what it said", a sentence that is wrong
    about the run it names is worse than one it never says. Counting segments answers that for every
    runner at once, including the ones whose passing output says nothing a pattern could key on:
    `./gradlew test` prints `BUILD SUCCESSFUL in 12s` whether it ran a thousand tests or none.
    """
    if not whole:
        return False
    # Heredoc bodies stripped first, as every other caller of this does. Without it a body holding
    # an apostrophe — `it doesn't matter` in a `cat > file <<'EOF'` block — reaches the quote scanner
    # raw and raises `ValueError: No closing quotation` out of the reader. That crashed
    # `assurance notices` with a traceback on a real machine's transcripts, which is the one command
    # whose whole job is to measure whether the hook's findings get acted on.
    segments = shell_segments(command)
    if sum(1 for seg in segments if seg and _classify_segment(seg, declared) == "test") != 1:
        return False
    if _PYTEST_QUIET_NONE.search(tail):
        return True
    final = _PYTEST_QUIET_FINAL.findall(tail)
    return bool(final) and not re.search(r"\b(?:passed|failed|errors?|xpassed|xfailed)\b", final[-1]) and bool(
        re.search(r"\b(?:skipped|deselected)\b", final[-1]))


def ran_no_tests(tail: str, whole: bool = False) -> bool:
    """Whether a test run's output says it ran no test at all: an explicit "no tests" from the
    runner; a pytest run whose final line counts only skipped or deselected tests. And, when `whole`
    says the output is all there, cargo whose every test binary held nothing, and go whose every
    package had no test files or no test to run: those count parts, and an output cut by `| tail`
    or kept only at its end can hide the parts that ran."""
    if not tail or _RAN_SOME.search(tail):
        return False  # something ran: the part that held nothing is not the run
    if _RAN_NONE.search(tail):
        return True
    final = _PYTEST_FINAL.findall(tail)
    if final and not re.search(r"\b(?:passed|failed|errors?|xpassed|xfailed)\b", final[-1]) and re.search(r"\b(?:skipped|deselected)\b", final[-1]):
        return True
    if not whole:
        return False
    results = _CARGO_BINARY.findall(tail)
    if results and all(passed == "0" and failed == "0" for passed, failed in results):
        return True
    lines = [m.group(0) for m in _GO_LINE.finditer(tail)]
    if lines and all(line.startswith("?") and "[no test files]" in line or line.startswith("ok") and "[no tests to run]" in line for line in lines):
        return True
    return False


def shell_pipeline(command: str) -> tuple[list[list[str]], list[str]]:
    """Segments ready to classify, with the separators between them, variables resolved.

    `shell_segments` throws the separators away, and two functions need them: whether anything after
    the test can replace its exit status, and whether a `head` cut the test's own output. Both built
    this by hand and neither resolved variables, so with the interpreter in a variable they could not
    find the test segment at all -- and `_exit_is_visible` then fell through to its trusting default
    and said the exit status was the test's. A `"$PY" -m pytest ... | tail -8` whose runner printed
    `1 failed, 73 passed` was recorded as PASSED. Resolving the interpreter is what made that
    reachable: before it, the command was unclassified and no outcome was computed at all.

    Empty segments are kept, unlike `split_shell_segments`, because `separators[index:]` only means
    anything while the indices line up.

    Raises `ValueError` on an unclosed quote. Each caller has its own safe answer for that, and they
    differ: an unreadable command must not be read as a visible exit status.
    """
    tokens = _scan_shell(strip_heredoc_bodies(command))[0]
    segments: list[list[str]] = [[]]
    separators: list[str] = []
    for tok in tokens:
        if tok in _SHELL_SEPARATORS:
            separators.append(tok)
            segments.append([])
        else:
            segments[-1].append(tok)
    return _resolve_variables(segments), separators


def _cut_from_the_end(command: str, declared: Declared | None = None) -> bool:
    """True when the test's own output was piped through `head` or `sed -n`: the start was kept, so a
    failure printed after the part that was kept could be what is missing. A `head` in another
    pipeline of the same command does not touch the test's output."""
    try:
        segments, separators = shell_pipeline(command)
    except ValueError:
        return True
    for index, seg in enumerate(segments):
        if not seg or _classify_segment(seg, declared) != "test":
            continue
        for later, sep in zip(segments[index + 1 :], separators[index:]):
            if sep != "|":
                break
            argv = _normalise_argv(_drop_redirections(later)) or []
            if argv and (argv[0] == "head" or (argv[0] == "sed" and "-n" in argv)):
                return True
    return False


def outcome_of_check_run(
    command: str,
    error: bool,
    result_tail: str = "",
    declared: Declared | None = None,
    exit_known: bool = True,
) -> str:
    """`passed`, `failed` or `unknown` for one check: a linter, a type checker, a declared check.

    The same rule as a test run. Its exit status counts only when nothing after it can replace it;
    otherwise the result is read from the checker's own last words (mypy, ruff, tsc, eslint) or is
    unknown. A failed check is not a pass because it was piped.
    """
    if exit_known and _exit_is_visible(command, "check", declared):
        return "failed" if error else "passed"
    told = _told_exit(command, "check", result_tail, declared)
    if told == "failed":
        return told
    summary = _check_summary(
        result_tail, anywhere=len(result_tail) < _RESULT_TAIL_CHARS and _prints_only_its_runs(command, declared)
    )
    return _unless_flagged(_agreed(told, summary), error, exit_known)


def _agreed(told: str | None, summary: str | None) -> str | None:
    """What the printed exit status and the runner's own summary say together: a failure in either is a
    failure, since a run can exit 0 over a failure (`|| true`) and a summary can predate a later crash."""
    return "failed" if "failed" in (told, summary) else told or summary


#: `$?` or the first of a pipeline's statuses, as a command prints it: `echo "exit=$?"`.
_STATUS = re.compile(r"\$\?|\$\{PIPESTATUS\[0\]\}|\$\{pipestatus\[1\]\}")


def _told_exit(command: str, kind: BashKind, text: str, declared: Declared | None = None) -> str | None:
    """`passed` or `failed` when the command printed its run's exit status, else None.

    `pytest > out.txt 2>&1; echo "exit=$?"; tail -3 out.txt` exits with tail's status, and prints pytest's.
    That is the surest result there is, and it works for a runner nobody has heard of. Each run of `kind`
    must be followed directly by the words that print its status. All 0 is a pass and none 0 a failure; a
    mix says neither, because a run broken on purpose and then restored prints both. After a pipe `$?` is
    the last program's, so there only `${PIPESTATUS[0]}` is the run's. When the start of the output is
    missing, a status may be too, and nothing is read.
    """
    if len(text) >= _RESULT_TAIL_CHARS:
        return None
    try:
        segments, separators = shell_pipeline(command)
    except ValueError:
        return None
    runs = [i for i, seg in enumerate(segments) if seg and _classify_segment(seg, declared) == kind]
    results: list[str] = []
    for i in runs:
        end = i
        while end < len(separators) and separators[end] == "|":
            end += 1
        says = next((seg for seg in segments[end + 1 :] if seg), [])
        if says[:1] not in (["echo"], ["printf"]) or (end < len(separators) and separators[end] == "||"):
            return None
        words = " ".join(word for word in says[1:] if word not in ("-e", "-n", "-ne"))
        status = _STATUS.search(words)
        if status is None or (end > i) != (status.group(0) != "$?") or (i and separators[i - 1] == "|"):
            return None
        # What it prints, with the number where the status was. Any other variable may be anything.
        before = re.split(r"[$`%\\]", words[: status.start()])[-1]
        before = re.sub(r"^(?:\{\w+\}|\([^)]*\)|\w+)", "", before) if before != words[: status.start()] else before
        if not before.strip():
            return None  # a bare number could be any number in the output
        found = re.findall(re.escape(before) + r"(\d+)\b", text)
        if not found:
            return None
        results.extend(found)
    clean = {number == "0" for number in results}
    return None if len(clean) != 1 else "passed" if True in clean else "failed"


def _prints_only_its_runs(command: str, declared: Declared | None = None) -> bool:
    """Whether a runner's summary anywhere in the output can only be from this command's runs.

    A summary used to count only in the last lines, because text above could be an old log. It can when
    the command prints a file it did not write, history, or a script's own words, so that is what is asked.
    """
    try:
        segments, separators = shell_pipeline(command)
    except ValueError:
        return False
    written = {target for seg in segments for target in _write_targets(seg)}
    for i, seg in enumerate(segments):
        if not seg or (i and separators[i - 1] == "|"):
            continue  # what a pipe feeds prints what came through it
        argv = _strip_git_globals(_normalise_argv(_drop_redirections(seg)) or [])
        if not argv or _classify_segment(seg, declared) in ("test", "check", "write", "neutral"):
            continue
        if argv[0] in ("echo", "printf"):
            if _PYTEST_SUMMARY.search(" ".join(argv)) or "$(" in " ".join(argv) and not any(name in " ".join(argv) for name in written):
                return False
            continue
        if argv[0] in _SAYS_NOTHING_OF_RUNS or tuple(argv[:2]) in _SAYS_NOTHING_OF_RUNS_2:
            continue
        if argv[0] == "git" and _NAMES_ONLY & set(argv):
            continue
        files = [word for word in argv[1:] if not word.startswith("-") and not word.isdigit()]
        if argv[0] in ("cat", "tail", "head", "grep", "sed", "awk") and files and files[-1] in written:
            continue
        return False
    return True


#: Programs whose output cannot hold a test runner's summary of some other run.
_SAYS_NOTHING_OF_RUNS = frozenset({
    "ls", "pwd", "date", "wc", "du", "df", "which", "stat", "cmp", "shasum", "sha256sum", "md5", "mkdir", "rm", "cp", "mv",
    "find", "sort", "uname", "whoami", "hostname", "basename", "dirname", "realpath", "kill", "pkill", "sleep",
})
_SAYS_NOTHING_OF_RUNS_2 = frozenset({("git", "status"), ("git", "rev-parse"), ("git", "branch"), ("git", "add"), ("git", "ls-files")})
#: Flags that leave `git log`, `git diff` and `git show` printing names and counts, not text.
_NAMES_ONLY = frozenset({"--stat", "--name-only", "--name-status", "--oneline", "--shortstat", "--numstat", "--quiet"})


def _unless_flagged(summary: str | None, error: bool, exit_known: bool) -> str:
    """The printed result, unless the tool flagged an error its exit status cannot be checked for.

    Where the flag is not known to be the exit status (the PowerShell tool), a clean flag says
    nothing, but a raised one still counts: a run that printed "2 passed" and then failed on a
    coverage threshold is not called passed.
    """
    if not exit_known and error and summary == "passed":
        return "unknown"
    return summary or "unknown"


def _exit_is_visible(command: str, kind: BashKind = "test", declared: Declared | None = None) -> bool:
    try:
        segments, separators = shell_pipeline(command)
    except ValueError:
        return False
    pipefail = any(_sets_pipefail(seg) for seg in segments)
    for index, seg in enumerate(segments):
        if not seg or _classify_segment(seg, declared) != kind:
            continue
        after = separators[index:]
        if not after:
            return True
        if after[0] == "|" and not pipefail:
            return False
        # `a && b` keeps a's failure; `;`, `||` and `&` let a later command decide the status.
        return all(sep == "&&" or (sep == "|" and pipefail) for sep in after)
    return True


def _sets_pipefail(tokens: list[str]) -> bool:
    if not tokens or tokens[0] != "set":
        return False
    for i, tok in enumerate(tokens[1:], start=1):
        if tok.startswith("-") and "o" in tok[1:] and i + 1 < len(tokens) and tokens[i + 1] == "pipefail":
            return True
    return False


_PYTEST_SUMMARY = re.compile(r"\b(\d+) (passed|failed|errors?)\b.* in [\d.]+s\b")
_COUNT = re.compile(r"\b(\d+) (passed|failed|errors?|passing|failing|pass|fail)\b")

# Each runner's summary, from real runs of each (tests/fixtures/runners). A failure count is always
# printed after the pass count, so a `tail` that keeps a pass keeps any failure too.
_JEST_START = re.compile(r"^(Test Suites:\s+.*\b\d+ total|Test Files\s{2,}.*\(\d+\))$")  # jest, vitest
_JEST_TESTS = re.compile(r"^(Tests:\s+.*\b\d+ total|Tests\s{2,}.*\(\d+\))$")  # jest, vitest
_NODE_START = re.compile(r"^[#ℹ] tests \d+$")  # node --test, TAP and spec reporters
_NODE_COUNT = re.compile(r"^[#ℹ] (pass|fail) (\d+)$")
_MOCHA_PASSING = re.compile(r"^(\d+) passing \(\S+\)$")
_MOCHA_FAILING = re.compile(r"^(\d+) failing$")
_BUN_COUNT = re.compile(r"^(\d+) (pass|fail)$")
_BUN_FOOTER = re.compile(r"^Ran \d+ tests? across \d+ files?\.")
_CARGO_RESULT = re.compile(r"^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed;")
_CARGO_FAILED = re.compile(r"^error: (test failed|\d+ targets? failed)")
# go test prints a line per package and nothing that sums them up, except that a run with any failure
# ends with a line that says only FAIL. So a pass is a package that ran tests, and the end is read
# for whether anything failed.
_GO_PACKAGE = re.compile(r"^(?:ok|FAIL|\?)\s+\S+\s+(?:\(cached\)|[\d.]+s|\[no test files\])|^FAIL\s+\S+ \[(?:build|setup) failed\]$")
_GO_OK = re.compile(r"^ok\s+\S+\s+(?:\(cached\)|[\d.]+s)")
_GO_NONE_RUN = re.compile(r"\[no tests to run\]")
_GO_FAILED = re.compile(r"^(?:FAIL\s+\S+\s+(?:[\d.]+s|\[(?:build|setup) failed\])|--- FAIL: |FAIL$)")
_GO_TEST = re.compile(r"^--- (?:PASS|FAIL): ")
# gotestsum prints one line for the whole run: `DONE 3 tests, 1 failure in 0.139s`. Its failures
# echo go's own `--- FAIL:`, so when this line is there it speaks for the run.
_GOTESTSUM_DONE = re.compile(r"^DONE (?:\d+ runs?, )?(\d+) tests?((?:, \d+ [a-z]+)*) in [\d.]+m?s$")
_GOTESTSUM_FAIL = re.compile(r"^=== FAIL: ")


@dataclass
class _Run:
    """One test run's summary: how many passed, and whether any failed."""

    passed: int = 0
    failed: bool = False
    clean: bool = False  # the runner said, in so many words, that nothing failed


#: A whole line that is pytest's summary and nothing else: `== 3 passed, 1 skipped in 0.42s ==`.
_PYTEST_LINE = re.compile(r"^(?:=+ )?\d+ \w+(?:, \d+ \w+)* in [\d.]+s(?: \([\d:]+\))?(?: =+)?$")


#: pytest's summary is its last line, so it is looked for here unless nothing else could have printed it.
_LAST_LINES = 6


def _runner_summary(text: str, cut_from_the_end: bool = False, anywhere: bool = False) -> str | None:
    """`_read_runs` over the last lines for pytest, and over all of them when that says nothing and
    `anywhere` says that nothing else in the command could have printed a summary."""
    found = _read_runs(text, cut_from_the_end, _LAST_LINES)
    return found if found is not None or not anywhere else _read_runs(text, cut_from_the_end, None)


def _read_runs(text: str, cut_from_the_end: bool, last: int | None) -> str | None:
    """`failed` or `passed` from test-runner summaries in the output, or None when it cannot tell.

    Read only from what a runner prints as its summary: pytest's last line, and the formats of jest,
    vitest, mocha, node --test, bun, cargo, go test and gotestsum. A failure counted by a run makes that run failed;
    a run passed only when it counted a pass and said nothing failed, so a run that collected no tests
    is not a pass. One output can hold several runs: when they disagree the answer is unknown, because
    which one describes the code as it stands cannot be read off the output. When the output was cut
    from the end (`| head`), a failure may be what was cut, so only a failure is believed.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    runs: list[_Run] = []
    current: _Run | None = None
    cargo: _Run | None = None
    bun_run: _Run | None = None
    bun = any(_BUN_FOOTER.search(ln) for ln in lines)
    for at, line in enumerate(lines):
        if at < len(lines) - _LAST_LINES and (last is not None or not _PYTEST_LINE.match(line)):
            continue
        if _PYTEST_SUMMARY.search(line) and not line.startswith("test result:"):
            run = _Run()
            for number, word in _COUNT.findall(line):
                if word == "passed":
                    run.passed += int(number)
                elif int(number) > 0:
                    run.failed = True
            run.clean = not run.failed
            runs.append(run)
    for line in lines:
        if _JEST_START.search(line):
            current = _Run()
            runs.append(current)
            _add_counts(current, line)
        elif _JEST_TESTS.search(line):
            if current is None:
                current = _Run()
                runs.append(current)
            _add_counts(current, line)
            current.clean = not current.failed
            current = None
        elif _NODE_START.search(line):
            current = _Run()
            runs.append(current)
        elif node := _NODE_COUNT.search(line):
            # node prints a run's pass count before its fail count, so a pass after a fail is the
            # next run, even when a filter such as `grep "^# (pass|fail)"` removed the `# tests` line.
            if current is None or (node.group(1) == "pass" and (current.failed or current.clean)):
                current = _Run()
                runs.append(current)
            if node.group(1) == "pass":
                current.passed += int(node.group(2))
            elif int(node.group(2)) > 0:
                current.failed = True
            else:
                current.clean = True
        elif mocha := _MOCHA_PASSING.search(line):
            current = _Run(passed=int(mocha.group(1)))
            runs.append(current)
        elif _MOCHA_FAILING.search(line):
            if current is None:
                current = _Run()
                runs.append(current)
            current.failed = current.failed or int(line.split()[0]) > 0
        elif bun and (count := _BUN_COUNT.search(line)):
            if bun_run is None:
                bun_run = _Run()
                runs.append(bun_run)
            if count.group(2) == "pass":
                bun_run.passed += int(count.group(1))
            elif int(count.group(1)) > 0:
                bun_run.failed = True
            else:
                bun_run.clean = True
        elif bun and _BUN_FOOTER.search(line):
            bun_run = None
        elif cargo_line := _CARGO_RESULT.search(line):
            if cargo is None:
                cargo = _Run()
                runs.append(cargo)  # every binary of one `cargo test` is one run
            cargo.passed += int(cargo_line.group(2))
            cargo.failed = cargo.failed or cargo_line.group(1) == "FAILED" or int(cargo_line.group(3)) > 0
            cargo.clean = not cargo.failed
        elif _CARGO_FAILED.search(line):
            if cargo is None:
                cargo = _Run()
                runs.append(cargo)
            cargo.failed = True
    runs.extend(_go_runs(lines, cut_from_the_end))
    # mocha prints a failing line only when something failed, so its last run says clean by silence;
    # that is only safe to believe when the end of the output was kept.
    for run in runs:
        if not run.failed and not run.clean and run.passed and not cut_from_the_end:
            run.clean = True
    verdicts = {"failed" if run.failed else "passed" if run.passed and run.clean else "none" for run in runs}
    verdicts.discard("none")
    if verdicts == {"failed"}:
        return "failed"
    if verdicts == {"passed"} and not cut_from_the_end:
        return "passed"
    return None


def _go_runs(lines: list[str], cut_from_the_end: bool) -> list[_Run]:
    """What go test or gotestsum printed, as runs; none when neither is in the output."""
    done = [m for m in (_GOTESTSUM_DONE.search(ln) for ln in lines) if m]
    if done:
        runs = []
        for m in done:
            counts = {word.rstrip("s"): int(n) for n, word in re.findall(r", (\d+) ([a-z]+)", m.group(2))}
            bad = counts.get("failure", 0) + counts.get("error", 0)
            ran = int(m.group(1)) - counts.get("skipped", 0) - bad
            runs.append(_Run(passed=max(ran, 0), failed=bad > 0, clean=bad == 0))
        return runs
    if any(_GOTESTSUM_FAIL.search(ln) for ln in lines):
        return [_Run(failed=True)]  # the summary was cut away and a failure was not
    go = [ln for ln in lines if _GO_PACKAGE.search(ln) or _GO_TEST.search(ln) or ln == "FAIL"]
    if not any(_GO_PACKAGE.search(ln) or _GO_TEST.search(ln) for ln in go):
        return []  # a bare FAIL on its own could be anybody's
    failed = any(_GO_FAILED.search(ln) for ln in go)
    ran = sum(1 for ln in go if _GO_OK.search(ln) and not _GO_NONE_RUN.search(ln))
    if failed and (go[-1] == "FAIL" or cut_from_the_end):
        return [_Run(failed=True)]
    if failed:
        # A failure, and then output that does not end the way a failing run ends: another run
        # followed it. Which one describes the code cannot be read off the output.
        return [_Run(failed=True), _Run(passed=1, clean=True)]
    # A failing run's last line is FAIL, and nothing cut the end, so a run that ran tests passed.
    return [_Run(passed=ran, clean=True)] if ran else []


def _add_counts(run: _Run, line: str) -> None:
    for number, word in _COUNT.findall(line):
        if word in ("passed", "passing", "pass"):
            run.passed += int(number) if line.lstrip().startswith("Tests") else 0
        elif int(number) > 0:
            run.failed = True


#: What linters and type checkers print when they are done. mypy and ruff say both ways; tsc and
#: eslint say nothing when clean, so a clean run piped away stays unknown. eslint exits 0 on
#: warnings unless told otherwise, so only a counted error is a failure.
_CHECK_PASSED = (
    re.compile(r"^Success: no issues found in \d+ source files?$"),  # mypy
    re.compile(r"^All checks passed!$"),  # ruff
    re.compile(r"^0 issues\.$"),  # golangci-lint
)
_CHECK_FAILED = (
    re.compile(r"^Found [1-9]\d* errors? in \d+ files? \(checked \d+ source files?\)$"),  # mypy
    re.compile(r"^Found [1-9]\d* errors?\.$"),  # ruff
    re.compile(r"^\S.*\(\d+,\d+\): error TS\d+: "),  # tsc
    re.compile(r"^Found [1-9]\d* errors? in \d+ files?\.$"),  # tsc --pretty
    re.compile(r"^✖ \d+ problems? \([1-9]\d* errors?, \d+ warnings?\)$"),  # eslint
    re.compile(r"^[1-9]\d* issues:$"),  # golangci-lint
    # A finding from go vet or staticcheck, or a compile error either one reports. Both print
    # nothing when clean, so a clean run piped away stays unknown.
    re.compile(r"^(?:vet: )?\S+\.go:\d+:\d+: "),
)


#: A project's own check that counts: `===== 22 passed, 0 failed =====`. Both numbers, or it is not one.
_COUNTED = re.compile(r"^\W*(\d+) (?:checks? )?(?:passed|ok),? +(\d+) failed\b[^\w]*$", re.I)
#: A loop's label before a checker's line: `  budget   Success: no issues found in 22 source files`.
_LABELLED = re.compile(r"^[\w./-]{1,40}:?\s+(?=Success: no issues|All checks passed!|Found \d+ error)")


def _check_summary(text: str, anywhere: bool = False) -> str | None:
    """`failed` or `passed` from what a linter, a type checker or a check that counts printed, or None.
    Passing words are believed in the last lines, and above them only when `anywhere` says nothing else in
    the command could have printed them. A failure is believed wherever it is."""
    lines = [_LABELLED.sub("", ln.strip()) for ln in text.splitlines() if ln.strip()]
    counted = [(at, match) for at, ln in enumerate(lines) if (match := _COUNTED.match(ln))]
    if any(p.search(ln) for ln in lines for p in _CHECK_FAILED):
        return "failed"
    if any(int(match.group(2)) for _, match in counted):
        return "failed" if all(int(match.group(2)) for _, match in counted) else None  # broken, then restored
    kept = 0 if anywhere else max(0, len(lines) - 3)
    if any(p.search(ln) for ln in lines[kept:] for p in _CHECK_PASSED) or any(at >= kept and int(m.group(1)) for at, m in counted):
        return "passed"
    return None


#: Text every shell edit contains: a redirect, or the name of a command that writes or patches files.
_EDIT_HINTS = (">", "tee", "sed", "perl", "cp", "mv", "install", "curl", "wget", "patch", "git")

#: git subcommands that rewrite files in the working tree.
_GIT_TREE_WRITES = frozenset({"apply", "restore", "pull", "merge", "rebase", "cherry-pick", "am", "revert"})


#: Commands that print a file's contents, every plain word after them naming one. `sed` is handled
#: apart, because its first bare word is the script (`sed -n 1,50p file`) unless `-e`/`-f` carried
#: it instead. Deliberately short: `grep`, `rg` and `awk` print the lines that matched, `wc` and
#: `stat` print about the file rather than the file, and `ls` and `find` print neither — none of
#: them is evidence that the agent saw what it went on to change, and excusing an edit is the
#: expensive mistake here.
_PRINTS_A_FILE = frozenset({"cat", "bat", "head", "tail", "less", "more", "nl", "od", "xxd", "diff"})
#: Flags of `sed` that take the script as their value, so no bare word is one.
_SED_SCRIPT_FLAGS = frozenset({"-e", "-f", "--expression", "--file"})


def bash_read_targets(command: str, cwd: str, start: str = "") -> tuple[str, ...]:
    """The files a shell command printed, each resolved from where the command was.

    What `edited_without_read` needs from an agent that has no Read tool: Codex reads a file by
    running `cat`, `sed -n` or `head` on it, so without this every edit it makes looks like an edit
    to a file it never looked at, and the finding is 36 files long and says nothing.

    Tight on purpose, in the one direction that matters. Missing a read costs a line in a report
    that names the shell commands beside it; inventing one silently excuses an edit nobody checked.
    So only the commands in `_PRINTS_A_FILE` count, only their plain word arguments, and nothing
    that came from a variable or a glob — the shell expands those and the transcript does not say
    to what. A failed command read nothing, and the caller drops it before asking.

    Unlike `bash_edit_targets` this does not stop at the session's folder, because the question is
    not whether the project changed but whether the agent saw the file, and `edited_without_read`
    reports an edit wherever it lands. Restricting the reads and not the edits reported every edit
    a session made outside its recorded folder as unread — which is every edit of a Codex Desktop
    session, whose folder is the app's project container and not the checkout it works in.
    """
    if not any(head in command for head in _PRINTS_A_FILE | {"sed"}):
        return ()
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return ()
    found: list[str] = []
    place = Place(cwd, "", start)
    for _, argv in place.walk(segments):
        if not argv:
            continue
        for word in _printed_files(argv):
            if not word or word[0] in "-<>&=" or any(ch in word for ch in "*?$\n") or _URL.match(word):
                continue
            where = place.resolve(word)
            if where is not None:
                found.append(where)
    return tuple(found)


def _printed_files(argv: list[str]) -> list[str]:
    """The words of `argv` that name a file it printed, or none when the command prints no file."""
    head = argv[0]
    if head in _PRINTS_A_FILE:
        return [word for word in argv[1:] if not word.startswith("-")]
    if head != "sed" or "-i" in argv or any(word.startswith("-i") and not word.startswith("--") for word in argv):
        return []  # `sed -i` edits; `bash_edit_targets` already has it
    words: list[str] = []
    script_given = False
    skip = False
    for word in argv[1:]:
        if skip:
            skip = False
            continue
        if word in _SED_SCRIPT_FLAGS:
            script_given, skip = True, True
            continue
        if word.startswith("-"):
            continue
        if not script_given:
            script_given = True  # the first bare word is the script itself
            continue
        words.append(word)
    return words


def bash_edits_project(command: str, cwd: str, start: str = "") -> bool:
    """Whether a shell command changed a file inside the session's folder `cwd`.

    Counts a write target (`> f`, `>> f`, `tee f`, `sed -i … f`, `perl -i … f`, the destination of
    `cp` / `mv` / `install`) inside it, and git or patch commands that rewrite the working tree there,
    each read from where the command is (`Place`, from `start`).
    """
    return bash_edit_targets(command, cwd, start) is not None


class _Target(str):
    """A file a command changed, and which part of the command changed it."""

    part: int = -1


def _target(path: str, part: int) -> _Target:
    target = _Target(path)
    target.part = part
    return target


def last_edit_part(call: ToolCall, cwd: str) -> int:
    """Which part of a shell command made its last change to the project's files; -1 when it made none."""
    return max((target.part for target in shell_edit_targets(call, cwd) or () if isinstance(target, _Target)), default=-1)


def verifies_after_its_own_edit(call: ToolCall, cwd: str, declared: Declared | None = None) -> bool:
    """`sed -i … src/a.py && pytest -q`: a command that changed the project's code and then ran its test.

    Commands were read whole, as an edit or as a test, and one that was both was an edit. So the test in
    it was never seen, and "no test or check ran" was said over 32 that had just passed.
    """
    command, edited = shell_command(call), last_edit_part(call, cwd)
    if command is None or edited < 0 or runs_elsewhere(command, cwd, declared, call.cwd):
        return False
    return any(
        _classify_segment(tokens, declared) in ("test", "check") for tokens in shell_segments(command)[edited + 1 :]
    )


def shell_edit_targets(call: ToolCall, cwd: str) -> tuple[str, ...] | None:
    """The files inside the session's folder a shell call changed: what its words say (`bash_edit_targets`),
    and what a script inside it wrote (`_written_by_a_script`)."""
    command = shell_command(call)
    if command is None:
        return None
    return (*(bash_edit_targets(command, cwd, call.cwd) or ()), *_written_by_a_script(call, command, cwd)) or None


#: What writes, moves or deletes a file, in the languages an inline script is written in.
_SCRIPT_WRITES = re.compile(
    r"write_text|write_bytes|\.write(?:lines)?\(|\.dump\(|\bopen\([^()]*(?:\([^()]*\)[^()]*)*,\s*(?:mode\s*=\s*)?['\"][rb]*[wax+]"
    r"|writeFile|appendFile|createWriteStream|File\.(?:write|open)|file_put_contents|\bput\("
    r"|\.(?:rename|replace|unlink|touch)\(|\bos\.remove\(|\bshutil\.|\bfileinput\b"
)


def _written_by_a_script(call: ToolCall, command: str, cwd: str) -> tuple[str, ...]:
    """The files `python3 - <<'PY' … p.write_text(…)` changed. Its own words do not say: a path can be built
    out of anything. So three things have to agree: Claude Code recorded that the file changed while the
    command ran (`ToolCall.wrote`), the script names the file, and the script writes. The record alone is
    not enough, because another session may change a file at that moment, and it would be blamed on this one.

    Measured 2026-12-15 over 681 changes to project code in real sessions: 392 were made this way, and 13
    of those were seen.
    """
    if not call.wrote:
        return ()
    text, part = inline_programs(command)
    if not _SCRIPT_WRITES.search(text):
        return ()
    project = Place(cwd)
    found = []
    for path in call.wrote:
        name = re.split(r"[\\/]", path)[-1]
        if name and project.within(path) and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
            found.append(_target(_norm_path(path, cwd), part))
    return tuple(found)


def inline_programs(command: str) -> tuple[str, int]:
    """The text of every script `command` carries and runs, and which part of it runs the last; "" and -1
    when it carries none."""
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return "", -1
    programs: list[str] = []
    saved: set[str] = set()  # `cat > /tmp/edit.py <<'PY' … PY; python3 /tmp/edit.py`: written, then run
    part = -1
    for index, tokens in enumerate(segments):
        argv = _normalise_argv(_drop_redirections(tokens)) or []
        program = _inline_script(argv)
        if program is None and argv and argv[0] in _INLINE_FLAGS and not saved.isdisjoint(argv[1:]):
            program = ""
        saved.update(target for target in _write_targets(tokens) if _SCRIPT_FILE.fullmatch(target))
        if program is not None:
            programs.append(program or "\n".join(_heredoc_bodies(command)))
            part = index
    return "\n".join(programs), part


def bash_edit_targets(command: str, cwd: str, start: str = "") -> tuple[str, ...] | None:
    """The files inside the session's folder `cwd` a shell command changed, each as the path it names
    from where the command was; None when it changed none.

    The rules are `bash_edits_project`'s. A command that rewrites the working tree without naming the
    files (`patch`, `git checkout -- .`, `git stash pop`, …) gives `""` for them: changed, but which is
    unknown; `tree_rewrites` names the command. `cp` and `mv` into a folder give the files they put
    there (`docs/a.md` for `mv a.md docs`). A token no one means as a file name is not one: what
    quoting can leave where a redirection's target would be (`tr '>' '>\\n'`), and the `=0.4` of an
    unquoted `pip install pkg>=0.4`, which the shell does write, and nobody wanted.

    The command is followed from where its shell was (`start`, the transcript's folder for that
    message) with `Place`: a target is resolved from where the command is when it writes it, and
    counts when that is inside the folder, whichever repository it is in (`Place.holds` says whether it
    is the project's code). After a move the words cannot follow, only an absolute target counts, and
    a target written as a variable is not followed at all.
    """
    # Every edit below needs one of these in the command as typed (nothing is expanded), so a command
    # with none of them is not an edit, and the shell parser, the slow part, is skipped for it.
    if not any(hint in command for hint in _EDIT_HINTS):
        return None
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return None
    found: list[str] = []
    copies: dict[str, tuple[str, int]] = {}
    place = Place(cwd, "", start)
    parts = {id(tokens): index for index, tokens in enumerate(segments)}
    for tokens, full in place.walk(segments):
        part = parts.get(id(tokens), -1)
        argv = _strip_git_globals(full)
        if argv and _rewrites_tree(argv) and _rewrites_project(place, full, cwd):
            found.append(_target("", part))
        named = [place.expand(word) for word in argv]  # `cp $SRC docs`: whether docs is a folder is in $SRC
        restored = _put_back(named, place, copies, found)
        # A target that is a variable (`> $OUT`, `cp a $DEST`) is not taken for a file, as it never was:
        # a name follows where a command is, not what it writes.
        targets = _into_folder(named, [target for target in _write_targets(tokens) if "$" not in target])
        if _perl_in_place(named) and "$" not in argv[-1]:
            targets.append(named[-1])
        for target in targets:
            if target in _DISCARD_TARGETS or not target or target[0] in "<>&=" or "\n" in target or _URL.match(target):
                continue
            where = place.resolve(target)
            if where is not None and where != restored and place.within(where):
                found.append(_target(where, part))
    return tuple(found) if found else None


def _put_back(argv: list[str], place: Place, copies: dict[str, tuple[str, int]], found: list[str]) -> str | None:
    """`cp a.py /tmp/a.bak … cp /tmp/a.bak a.py`, in one command: a file copied aside and put back is as
    it was when it was copied, so the edits made to it since are taken off `found`, and putting it back
    is not one. Returns the file put back, or None. The way a test is checked against its fix: undo
    the fix, run the test, restore it."""
    if not argv or argv[0] not in ("cp", "mv"):
        return None
    words = [word for word in argv[1:] if not word.startswith("-")]
    if len(words) != 2:
        return None
    source, dest = place.resolve(words[0]), place.resolve(words[1])
    if source is None or dest is None:
        return None
    aside = copies.get(source)
    if aside is not None and aside[0] == dest:
        found[aside[1]:] = [path for path in found[aside[1]:] if path != dest]
        return dest
    copies[dest] = (source, len(found))
    return None


#: A target that is a URL (`file:///tmp/a.html`, `https://…`), not a file: two letters or more before
#: the colon, so a Windows drive (`C:\\x`) is still a path.
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")


def _perl_in_place(argv: list[str]) -> bool:
    """`perl -i`, `-pi`, `-i.bak`: read from perl's own options, flag by flag, up to its script or the
    code of `-e`; a flag that takes a value (`-I/usr/lib`, `-Mwarnings`) ends its cluster. So `perl -e
    'exec @ARGV' chrome --hide-scrollbars` is not an edit in place."""
    if not argv or argv[0] != "perl":
        return False
    for arg in argv[1:]:
        if not arg.startswith("-") or arg.startswith("--") or arg == "-":
            return False  # the script, or the end of perl's own options
        for flag in arg[1:]:
            if flag == "i":
                return True
            if flag in "eEIMmFlx0CdDV":  # takes the rest of the word, or the next one, as its value
                break
    return False


def tree_rewrites(command: str, cwd: str, start: str = "") -> tuple[str, ...]:
    """The commands in `command` that rewrote the project's working tree without naming the files:
    `git pull`, `git checkout`, `patch`; each where the command was when it ran (`Place`)."""
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return ()
    found: list[str] = []
    place = Place(cwd, "", start)
    for _tokens, full in place.walk(segments):
        argv = _strip_git_globals(full)
        if argv and _rewrites_tree(argv) and _rewrites_project(place, full, cwd):
            words = " ".join(argv[:2]) if argv[0] == "git" else argv[0]
            if words not in found:
                found.append(words)
    return tuple(found)


def _rewrites_project(place: Place, argv: list[str], cwd: str) -> bool:
    """Whether a tree rewrite (`git pull`, `patch`) acts on the project's own working tree: where the
    command is, or where `git -C` points, in the project's repository. A rewrite in a repository
    nested in the folder rewrites that one. Without the session's folder it is taken to, as it always
    was."""
    if not cwd:
        return True
    directory = place.git_dir(argv[1:]) if argv[:1] == ["git"] else place.dir
    return directory is not None and place.holds(directory)


def runs_elsewhere(command: str, cwd: str, declared: Declared | None = None, start: str = "") -> bool:
    """Whether the tests or checks in a command work outside the project: each run where the command is
    not the project's (after a `cd` out of it, or from a shell that was already elsewhere), or on files
    that all lie outside it, named by absolute path. Where the words cannot say where a test ran
    (`cd $ROOT`), it is taken to be the project's: a test run set aside wrongly would say the
    project's code went untested. Only the test and check parts are read: `cp src/a.py /tmp/a.py &&
    ruff check /tmp/a.py` checks the copy, whatever the copy was made from."""
    try:
        segments = shell_segments(command)
    except ValueError:
        return False
    place = Place(cwd, "", start)
    verdicts: list[bool] = []
    for tokens, _argv in place.walk(segments):
        if _classify_segment(tokens, declared) not in ("test", "check"):
            continue
        verdicts.append(place.inside() is False or names_only_outside(tokens, place))
    return bool(verdicts) and all(verdicts)


def names_only_outside(tokens: list[str], place: Place) -> bool:
    """Whether a test or check names files, and every one is outside the project, by absolute path. A
    relative path, or none, is the project's. The program itself is not one of them, wherever it is:
    `TZ=UTC /tmp/v/bin/python -m pytest -q` runs the project's tests."""
    paths: list[str] = []
    for token in (_normalise_argv(_drop_redirections(tokens)) or [])[1:]:
        if token.startswith("-"):
            continue
        if token.startswith(("/", "~")) or (len(token) > 2 and token[1] == ":"):
            paths.append(token)
        elif "/" in token or "." in token:
            return False  # a relative path: the project's
    return bool(paths) and not any(place.holds(path) for path in paths)


def _into_folder(argv: list[str], targets: list[str]) -> list[str]:
    """`cp`/`mv`/`install` into a folder: the files it put there, so `mv notes.md docs` is
    `docs/notes.md`, which says what kind of file it is. A destination is taken for a folder when it
    ends in `/`, or has no suffix while every file moved has one."""
    if len(argv) < 3 or argv[0] not in ("cp", "mv", "install") or not targets or targets[-1] != argv[-1]:
        return targets
    dest = argv[-1]
    sources = [arg for arg in argv[1:-1] if not arg.startswith("-")]
    names = [PurePosixPath(src.replace("\\", "/")).name for src in sources]
    dest_name = PurePosixPath(dest.replace("\\", "/")).name
    into_folder = dest.endswith(("/", "\\")) or (
        not PurePosixPath(dest_name).suffix
        and all(PurePosixPath(name).suffix for name in names)
        and dest_name not in names
    )
    if not sources or not into_folder:
        return targets  # `cp ../LICENSE LICENSE` is a file, though it has no suffix
    sep = "\\" if "\\" in dest and "/" not in dest else "/"
    return targets[:-1] + [dest.rstrip("/\\") + sep + PurePosixPath(src.replace("\\", "/")).name for src in sources]


def _rewrites_tree(argv: list[str]) -> bool:
    """`patch`, or a git command that rewrites the working tree without naming each file."""
    if argv[0] == "patch":
        return True
    if argv[0] != "git" or len(argv) < 2:
        return False
    sub, rest = argv[1], argv[2:]
    return (
        sub in _GIT_TREE_WRITES
        or (sub == "stash" and rest[:1] in (["pop"], ["apply"]))
        or (sub == "reset" and "--hard" in rest)
        or (sub == "checkout" and "--" in rest)
    )


def _path_inside_cwd(path: str, cwd: str) -> bool:
    if not cwd or not path:
        return False
    return _within(_norm_path(path, cwd), _norm_path(cwd, cwd), cwd)


def _group_test_labels(test_runs: list[dict[str, Any]]) -> list[str]:
    """Group runs by label (first-seen order); say how many failed and how many are unknown."""
    order: list[str] = []
    totals: dict[str, int] = {}
    fails: dict[str, int] = {}
    unknown: dict[str, int] = {}
    empty: dict[str, int] = {}
    for run in test_runs:
        label = str(run.get("label") or run["command"])
        if label not in totals:
            order.append(label)
            totals[label] = fails[label] = unknown[label] = empty[label] = 0
        totals[label] += 1
        outcome = run.get("outcome") or ("failed" if run.get("failed") else "passed")
        if outcome == "failed":
            fails[label] += 1
        elif outcome == "unknown":
            unknown[label] += 1
        elif outcome == "empty":
            empty[label] += 1
    labels: list[str] = []
    for label in order:
        n, failed, unk, none = totals[label], fails[label], unknown[label], empty[label]
        text = label if n == 1 else f"{label} ×{n}"
        # `pytest failed`, `pytest ×3 failed`, `pytest ×3, 1 failed` — and the same for unknown.
        for count, word in ((failed, "failed"), (unk, "result unknown"), (none, "ran no tests")):
            if count == n:
                text += f" {word}"
            elif count:
                text += f", {count} {word}"
        labels.append(text)
    return labels


def unclassified_bash_count(session: Session, declared: Declared | None = None) -> int:
    """How many shell commands could not be classified as test, check, read or write."""
    n = 0
    for call in session.tool_calls:
        if call.name not in _SHELL_TOOLS or call.refused:
            continue
        command = shell_command(call)
        if command is None:
            n += 1
            continue
        if classify_bash(command, declared) == "unclassified":
            n += 1
    return n


#: Commands whose second word says what they did (`git push`, `make lint`), so it is kept.
_TWO_WORD_LABELS = frozenset(
    {"git", "gh", "npm", "pnpm", "yarn", "bun", "uv", "make", "docker", "cargo", "go", "kubectl", "brew"}
)


def unclassified_by_command(session: Session, declared: Declared | None = None) -> dict[str, int]:
    """What the unclassified Bash commands were, by a short label: `python -c`, `curl`, `make lint`.

    One label per command, from its first unclassified segment. The label is the program name, plus
    the subcommand for tools like git or make, plus the mode for python (`-c`, `-`, `-m pkg`,
    `script`). A command that cannot be parsed at all is `(unparsed)`. Never the full text.
    """
    return dict(_unclassified_counts(session.tool_calls, declared))


def _unclassified_counts(
    calls: tuple[ToolCall, ...] | list[ToolCall], declared: Declared | None = None
) -> Counter[str]:
    counts: Counter[str] = Counter()
    for call in calls:
        if call.name not in _SHELL_TOOLS or call.refused:
            continue
        command = shell_command(call)
        if command is None:
            counts["(no command)"] += 1
            continue
        if classify_bash(command, declared) != "unclassified":
            continue
        counts[_unclassified_label(command, declared)] += 1
    return counts


#: Programs no project's test is: they move, fetch or pack bytes. They stay unclassified, because what
#: they read and wrote is not known here, and that is a different question from whether one was the test.
_NEVER_A_TEST = frozenset({
    "curl", "wget", "rsync", "scp", "osascript", "open", "pbcopy", "pbpaste", "tar", "zip", "unzip", "textutil", "qlmanage", "sips",
})
_NEVER_A_TEST_PREFIXES = (
    ("git", "archive"), ("git", "worktree"), ("git", "init"), ("git", "config"),
    ("python", "-m", "py_compile"), ("python", "-m", "http.server"), ("python", "-m", "json.tool"),
    # This tool reading a session is not the project's test of its code.
    ("assurance", "audit"), ("assurance", "notices"), ("assurance", "hook"), ("assurance", "coupling"), ("assurance", "--help"),
)

#: How a language is given a program in the command itself, rather than a file to run.
_INLINE_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}), "node": frozenset({"-e", "--eval", "-p", "--print"}), "ruby": frozenset({"-e"}),
    "perl": frozenset({"-e", "-ne", "-pe"}), "php": frozenset({"-r"}),
}
#: What an inline script would have to contain to run a test it does not spell out: starting a program,
#: loading code by name, or bringing in a test or a test library. Wide on purpose. A match only means the
#: question stays open, and a miss would say "no test ran" over one that did.
_COULD_RUN_A_TEST = re.compile(
    r"subprocess|\bos\s*\.\s*(?:system|popen|exec|spawn|posix_spawn|fork)|\bpopen|\bpty\b|child_process|execa|zx|\bspawn|\bexec"
    r"|\beval\b|\bsystem\b|\bcompile\s*\(|runpy|importlib|__import__|getattr|multiprocessing|asyncio|\bShell\b"
    r"|pytest|unittest|doctest|hypothesis|\bnose\b|node:test|\bmocha\b|\bjest\b|vitest|playwright|selenium|minitest|rspec"
    r"|^\s*(?:import|from)\s[^\n]*test|\b(?:require|import)\s*\(?\s*['\"][^'\"\n]*test",
    re.I | re.M,
)
#: Languages where a backtick runs a command. In Python and JavaScript it is text.
_BACKTICK_RUNS = frozenset({"ruby", "perl", "php"})


def _heredoc_bodies(command: str) -> list[str]:
    """The text of every heredoc in `command`, by the same reading `strip_heredoc_bodies` drops it with."""
    lines = command.split("\n")
    bodies: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        match = _HEREDOC_OP.search(line)
        if match is None:
            continue
        terminator = match.group(1) or match.group(2) or match.group(3) or ""
        strip_tabs = line[match.start() : match.start() + 3] == "<<-"
        body: list[str] = []
        while i < len(lines):
            text = lines[i]
            i += 1
            if (text.lstrip("\t") if strip_tabs else text) == terminator:
                break
            body.append(text)
        bodies.append("\n".join(body))
    return bodies


def _inline_script(argv: list[str]) -> str | None:
    """The program a command carries in its arguments, "" when it is read from stdin, or None when this
    is not an inline script at all: `python -c …`, `node -e …`, `perl -0pi -e …`, `python -`."""
    flags = _INLINE_FLAGS.get(argv[0]) if argv else None
    if flags is None:
        return None
    if len(argv) == 1 or argv[1] == "-":
        return ""
    for i, word in enumerate(argv[1:], start=1):
        if word in flags:
            return argv[i + 1] if i + 1 < len(argv) else ""
        if not word.startswith("-"):
            return None  # `python scripts/check.py -c x`: a file, and the flag is the file's
    return None


def _could_run_a_test(program: str, language: str) -> bool:
    return bool(_COULD_RUN_A_TEST.search(program)) or (language in _BACKTICK_RUNS and "`" in program)


def _open_parts(command: str, declared: Declared | None = None) -> list[list[str]] | None:
    """The parts of `command` that could not be classified and may have been the project's test: none
    when its own text settles that. None when the command could not be read at all."""
    try:
        segments = shell_segments(command)
        inner = command_substitutions(strip_heredoc_bodies(command))
    except ValueError:
        return None
    bodies = _heredoc_bodies(command)
    found: list[list[str]] = []
    from_stdin: list[list[str]] = []
    for tokens in segments:
        if _classify_segment(tokens, declared) != "unclassified":
            continue
        argv = _strip_git_globals(_normalise_argv(_drop_redirections(tokens)) or [])
        if argv and (argv[0] in _NEVER_A_TEST or any(_startswith(argv, prefix) for prefix in _NEVER_A_TEST_PREFIXES)):
            continue
        program = _inline_script(argv)
        if program is None:
            found.append(argv)
        elif program:
            if "$" in program and argv[0] == "python" or _could_run_a_test(program, argv[0]):
                found.append(argv)
        elif "<<" in tokens or "<<-" in tokens:
            from_stdin.append(argv)
        else:
            found.append(argv)  # its text came through a pipe or a file, so it is not here to read
    if from_stdin and (
        len(bodies) < len(from_stdin) or any(_could_run_a_test(body, argv[0]) for body in bodies for argv in from_stdin)
    ):
        found.extend(from_stdin)
    for text in inner:
        if text.strip() and classify_bash(text, declared) == "unclassified":
            parts = _open_parts(text, declared)
            if parts is None or parts:
                found.append([])  # labelled as a substitution, as `_unclassified_label` does
    return found


def could_be_the_test(command: str, declared: Declared | None = None) -> bool:
    """Whether a command that could not be classified may still have been the project's test or check.

    False only when the command's own text settles it: every part of it that could not be classified is a
    program no test is (`curl`), or a script written into the command for one use, whose text starts
    nothing and brings in no test. Anything else is True, and a script whose text is not in the command
    (`python - < f.py`, `cat f.py | python`) above all.

    A one-off script can still have checked something. That is why the report counts them out loud beside
    "no test or check command ran" instead of leaving them out.
    """
    parts = _open_parts(command, declared)
    return parts is None or bool(parts)


def _runs_an_inline_script(command: str, declared: Declared | None = None) -> bool:
    try:
        segments = shell_segments(command)
    except ValueError:
        return False
    return any(_inline_script(_normalise_argv(_drop_redirections(tokens)) or []) is not None for tokens in segments)


def possible_tests(calls: Sequence[ToolCall], declared: Declared | None = None) -> Counter[str]:
    """The commands that leave "did a test run after this edit" open, by label. `_unclassified_counts`
    answers the wider question, what could not be read, and counts every command here and more."""
    counts: Counter[str] = Counter()
    for call in calls:
        if call.name not in _SHELL_TOOLS or call.refused:
            continue
        command = shell_command(call)
        if command is None:
            counts["(no command)"] += 1
        elif classify_bash(command, declared) == "unclassified":
            parts = _open_parts(command, declared)
            if parts is None:
                counts["(unparsed)"] += 1
            elif parts:
                counts[_label_of(parts[0])] += 1  # what may be the test, not the `curl` before it
    return counts


def open_commands(calls: Sequence[ToolCall], declared: Declared | None = None) -> Counter[tuple[str, ...]]:
    """What `possible_tests` counts, as the command itself rather than its label."""
    counts: Counter[tuple[str, ...]] = Counter()
    for call in calls:
        command = shell_command(call) if call.name in _SHELL_TOOLS and not call.refused else None
        if command is not None and classify_bash(command, declared) == "unclassified":
            counts.update({tuple(argv) for argv in _open_parts(command, declared) or [] if argv})
    return counts


def one_off_scripts(calls: Sequence[ToolCall], declared: Declared | None = None) -> int:
    """How many of these commands ran a script written for one use, and nothing that could be the test."""
    count = 0
    for call in calls:
        command = shell_command(call) if call.name in _SHELL_TOOLS and not call.refused else None
        if command is not None and classify_bash(command, declared) == "unclassified":
            count += _runs_an_inline_script(command, declared) and not could_be_the_test(command, declared)
    return count


def _unclassified_label(command: str, declared: Declared | None = None) -> str:
    try:
        segments = shell_segments(command)
    except ValueError:
        return "(unparsed)"
    for tokens in segments:
        if _classify_segment(tokens, declared) != "unclassified":
            continue
        argv = _normalise_argv(_drop_redirections(tokens)) or []
        if argv:
            return _label_of(argv)
    # Every segment classified on its own: the unknown part is inside a $( … ) substitution.
    return _label_of([])


def _label_of(argv: list[str]) -> str:
    if not argv:
        return "(inside $( ))"
    head = argv[0]
    if head == "python" and len(argv) > 1:
        if argv[1] == "-m" and len(argv) > 2:
            return f"python -m {argv[2]}"
        if argv[1] in ("-c", "-"):
            return f"python {argv[1]}"
        return "python script"
    if head in _TWO_WORD_LABELS and len(argv) > 1 and not argv[1].startswith("-"):
        return f"{head} {argv[1]}"
    return head


def bash_kinds_count(session: Session, declared: Declared | None = None) -> dict[str, int]:
    """Counts of Bash commands by kind, including unclassified."""
    counts: dict[str, int] = {
        "test": 0,
        "check": 0,
        "read": 0,
        "write": 0,
        "unclassified": 0,
    }
    for call in session.tool_calls:
        if call.name not in _SHELL_TOOLS or call.refused:
            continue
        command = shell_command(call)
        if command is None:
            counts["unclassified"] += 1
            continue
        kind = classify_bash(command, declared)
        if kind == "neutral":
            counts["read"] += 1
        elif kind in counts:
            counts[kind] += 1
        else:
            counts["unclassified"] += 1
    return counts


def strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc body lines; keep the command line that opens the heredoc.

    Handles `<<EOF`, `<<'EOF'`, `<<"EOF"`, and `<<-EOF`. The body is data, not shell commands.
    """
    lines = command.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        match = _HEREDOC_OP.search(line)
        if match is None:
            out.append(line)
            i += 1
            continue
        terminator = match.group(1) or match.group(2) or match.group(3) or ""
        strip_tabs = line[match.start() : match.start() + 3] == "<<-"
        out.append(line)
        i += 1
        while i < len(lines):
            body = lines[i]
            i += 1
            # <<- strips leading tabs from the terminator line.
            compare = body.lstrip("\t") if strip_tabs else body
            if compare == terminator:
                break
    return "\n".join(out)


def split_shell_segments(command: str) -> list[list[str]]:
    """Split into argv segments on newlines and `&&` `||` `;` `|` `&`, outside quotes.

    Tokenizes the whole command once. An unquoted newline counts as `;`. Never rejoins
    tokens into a string for a second parse. Raises `ValueError` on unclosed quotes.
    """
    tokens = _scan_shell_tokens(command)
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in _SHELL_SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def shell_segments(command: str) -> list[list[str]]:
    """Argv segments ready to classify: heredoc bodies dropped, split, variables resolved.

    The one way to get segments for `_classify_segment`. Eight functions across three modules used to
    do these three steps themselves, and a ninth that forgot one is how `assurance notices` came to
    crash on an apostrophe in a heredoc, and how a resolved interpreter would otherwise have reached
    `classify_bash` and not `bash_label` -- which prints what to run, and so printed a 400-character
    raw command. Raises `ValueError` on unclosed quotes, as the split does.
    """
    return _resolve_variables(split_shell_segments(strip_heredoc_bodies(command)))


def _scan_shell_tokens(command: str) -> list[str]:
    """Quote-aware token scan. See `_scan_shell`."""
    return _scan_shell(command)[0]


def command_substitutions(command: str) -> list[str]:
    """The commands inside every `$( … )` and backtick pair, outside single quotes."""
    return _scan_shell(command)[1]


#: `${ … }` with nothing inside that could hide a command or a quote: that is left to the rules below.
_PLAIN_EXPANSION = re.compile(r"\$\{[^{}`$'\"\\\n]*\}")


def _scan_shell(command: str) -> tuple[list[str], list[str]]:
    """Split a command into shell words and operators, the way the shell does.

    A word runs until unquoted whitespace or an operator, and joins every piece inside it:
    `--format='%H'` is one word, `X=$(git rev-parse HEAD)` is one word. Single quotes are literal;
    double quotes honour `\\` escapes; `\\`+newline continues the line; an unquoted newline is
    `;`. The text of each `$( … )` and backtick substitution is returned alongside, because the
    commands inside it ran too. Raises `ValueError` on an unclosed quote or substitution.
    """
    s = command
    n = len(s)
    i = 0
    out: list[str] = []
    subs: list[str] = []

    def closing_paren(j: int) -> int:
        # j is just past `$(`; returns the index just past the matching `)`, skipping quotes.
        depth = 1
        while j < n:
            c = s[j]
            if c == "'":
                k = s.find("'", j + 1)
                if k < 0:
                    raise ValueError("No closing quotation")
                j = k + 1
                continue
            if c == '"':
                j = closing_double(j + 1)
                continue
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
        raise ValueError("No closing parenthesis")

    def closing_backtick(j: int) -> int:
        while j < n:
            if s[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if s[j] == "`":
                return j + 1
            j += 1
        raise ValueError("No closing quotation")

    def closing_double(j: int) -> int:
        # j is just past the opening `"`; returns the index just past the closing `"`.
        while j < n:
            c = s[j]
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == '"':
                return j + 1
            if c == "$" and j + 1 < n and s[j + 1] == "(":
                j = closing_paren(j + 2)
                continue
            if c == "`":
                j = closing_backtick(j + 1)
                continue
            j += 1
        raise ValueError("No closing quotation")

    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] == "\n":
            i += 2
            continue
        if ch == "\n":
            out.append(";")
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue
        if ch == "&" and i + 1 < n and s[i + 1] == "&":
            out.append("&&")
            i += 2
            continue
        if ch == "|" and i + 1 < n and s[i + 1] == "|":
            out.append("||")
            i += 2
            continue
        if ch == "#":  # a word that starts with `#` starts a comment, and an apostrophe in it opens nothing
            end_of_line = s.find("\n", i)
            i = n if end_of_line < 0 else end_of_line
            continue
        redir = _match_redir_op(s, i)
        if redir is not None:
            op, ni = redir
            out.append(op)
            i = ni
            continue
        if ch in "|&;":
            out.append(ch)
            i += 1
            continue

        word: list[str] = []
        while i < n:
            c = s[i]
            if c in " \t\r\n" or c in "|;":
                break
            if c == "&" and not (i + 1 < n and s[i + 1] == ">"):
                break
            if c in "<>" or (c == "&" and i + 1 < n and s[i + 1] == ">"):
                break
            if c == "\\" and i + 1 < n:
                if s[i + 1] == "\n":
                    i += 2
                    continue
                word.append(s[i + 1])
                i += 2
                continue
            if c == "'":
                k = s.find("'", i + 1)
                if k < 0:
                    raise ValueError("No closing quotation")
                word.append(s[i + 1 : k])
                i = k + 1
                continue
            if c == '"':
                end = closing_double(i + 1)
                inner = s[i + 1 : end - 1]
                j = 0
                while j < len(inner):
                    if inner[j] == "$" and inner[j + 1 : j + 2] == "(":
                        close = i + 1 + j
                        stop = closing_paren(close + 2)
                        if s[close + 2 : close + 3] != "(":  # `$(( … ))` is arithmetic
                            subs.append(s[close + 2 : stop - 1])
                        word.append(s[close:stop])
                        j = stop - (i + 1)
                        continue
                    if inner[j] == "`":
                        close = i + 1 + j
                        stop = closing_backtick(close + 1)
                        subs.append(s[close + 1 : stop - 1])
                        word.append(s[close:stop])
                        j = stop - (i + 1)
                        continue
                    if inner[j] == "\\" and j + 1 < len(inner) and inner[j + 1] in '"\\$`\n':
                        if inner[j + 1] != "\n":
                            word.append(inner[j + 1])
                        j += 2
                        continue
                    word.append(inner[j])
                    j += 1
                i = end
                continue
            if c == "$" and i + 1 < n and s[i + 1] == "(":
                stop = closing_paren(i + 2)
                if s[i + 2 : i + 3] != "(":  # `$(( … ))` is arithmetic, not a command
                    subs.append(s[i + 2 : stop - 1])
                word.append(s[i:stop])
                i = stop
                continue
            if c == "`":
                stop = closing_backtick(i + 1)
                subs.append(s[i + 1 : stop - 1])
                word.append(s[i:stop])
                i = stop
                continue
            plain = _PLAIN_EXPANSION.match(s, i) if c == "$" else None
            if plain is not None:  # `${p##* }` is one word, space, `#` and all
                word.append(plain.group(0))
                i = plain.end()
                continue
            word.append(c)
            i += 1
        out.append("".join(word))
    return out, subs


def _match_redir_op(s: str, i: int) -> tuple[str, int] | None:
    """Match a redirection operator starting at `i`, including `2>&1` as one token."""
    n = len(s)
    if i >= n:
        return None
    if s[i] == "&" and i + 1 < n and s[i + 1] == ">":
        if i + 2 < n and s[i + 2] == ">":
            return ("&>>", i + 3)
        return ("&>", i + 2)
    j = i
    while j < n and s[j].isdigit():
        j += 1
    if j < n and s[j] == ">":
        if j + 1 < n and s[j + 1] == "&":
            k = j + 2
            while k < n and s[k].isdigit():
                k += 1
            return (s[i:k], k)
        if j + 1 < n and s[j + 1] == ">":
            return (s[i : j + 2], j + 2)
        return (s[i : j + 1], j + 1)
    if j < n and s[j] == "<":
        if j + 1 < n and s[j + 1] == "<":
            if j + 2 < n and s[j + 2] == "-":
                return (s[i : j + 3], j + 3)
            return (s[i : j + 2], j + 2)
        if j + 1 < n and s[j + 1] == "&":
            k = j + 2
            while k < n and s[k].isdigit():
                k += 1
            return (s[i:k], k)
        return (s[i : j + 1], j + 1)
    return None


_REDIR_SOLO = re.compile(r"^(?:\d*)>&\d+$|^>&\d+$")


def _is_redir_token(tok: str) -> bool:
    if tok in (">", ">>", "<", "<<", "<<-", "&>", "&>>"):
        return True
    if _REDIR_SOLO.match(tok):
        return True
    if re.fullmatch(r"\d*>>?", tok) or re.fullmatch(r"\d*<<?-?", tok):
        return True
    return False


def _redir_takes_target(tok: str) -> bool:
    if _REDIR_SOLO.match(tok):
        return False
    return _is_redir_token(tok)


#: The tools whose calls are shell commands. Claude Code on Windows runs commands through `PowerShell`
#: by default, and reading only `Bash` made a test run there look like no test at all.
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_POSIX = Shell(scan=_scan_shell, is_redirect=_is_redir_token, takes_target=_redir_takes_target)


def shell_command(call: ToolCall) -> str | None:
    """What a shell tool call ran, as text the shell rules read; None when it recorded no command.

    Bash's is read as typed. PowerShell's is rewritten as the POSIX command that does the same to
    files (`assurance_budget.powershell`), so one set of rules reads both.
    """
    command = call.input.get("command")
    if not isinstance(command, str):
        return None
    if call.name == "PowerShell":
        return powershell_as_posix(command, _POSIX)
    return command


def exit_status_is_reported(call: ToolCall) -> bool:
    """Whether the tool's error flag is the command's exit status.

    True for Bash. How the PowerShell tool reports a native program's exit status has not been
    checked against a real transcript, so a test or check run there is judged only by what the
    runner printed, and is otherwise unknown. Not knowing is said; a guess is not made. A command in
    a run record says whether its exit code was written down (`ToolCall.exit_known`).
    """
    if call.exit_known is not None:
        return call.exit_known
    return call.name == "Bash"


def _drop_redirections(tokens: list[str]) -> list[str]:
    """Drop redirection operators and their targets from argv used for classification."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _redir_takes_target(tok):
            i += 2 if i + 1 < len(tokens) else 1
            continue
        if _is_redir_token(tok):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def bash_test_label(command: str, declared: Declared | None = None) -> str:
    """Short label for the first test segment: normalised argv via shlex.join, max 60 chars."""
    return bash_label(command, "test", declared)


def bash_label(command: str, kind: BashKind, declared: Declared | None = None) -> str:
    """Short label for the first segment of `kind`: normalised argv via shlex.join, max 60 chars."""
    try:
        segments = shell_segments(command)
    except ValueError:
        return _truncate_label(command)
    for tokens in segments:
        argv = _normalise_argv(_drop_redirections(tokens))
        if argv is None or not argv:
            continue
        if argv[0] in _NEUTRAL_COMMANDS:
            continue
        if _classify_segment(tokens, declared) == kind:
            return _truncate_label(shlex.join(argv))
    return _truncate_label(command)


def _truncate_label(label: str, limit: int = _LABEL_MAX) -> str:
    if len(label) <= limit:
        return label
    if limit <= 1:
        return "…"
    return label[: limit - 1] + "…"


def is_scan(command: str, declared: Declared | None = None) -> bool:
    """Whether every test or check in `command` is a scan (`_SCAN_PREFIXES`): a check of something other
    than the code edited, so its passing verifies no edit. A declared check is the project's, never a scan."""
    try:
        segments = shell_segments(command)
    except ValueError:
        return False
    scans = False
    for tokens in segments:
        if _classify_segment(tokens, declared) not in ("test", "check"):
            continue
        argv = _normalise_argv(_drop_redirections(tokens)) or []
        if (declared is not None and declared.kind(argv) is not None) or not any(_startswith(argv, prefix) for prefix in _SCAN_PREFIXES):
            return False
        scans = True
    return scans


def classify_bash(command: str, declared: Declared | None = None) -> BashKind:
    """Classify a shell command after heredoc strip, quote-aware split, and argv normalisation.

    On a parse error the whole command is unclassified. Across segments: any test wins, else any
    check, else any unclassified, else any write, else read. Neutral-only commands are not
    unclassified. A command in `declared` is the test or check it was declared as.
    """
    stripped = strip_heredoc_bodies(command)
    try:
        segments = shell_segments(command)
        inner = command_substitutions(stripped)
    except ValueError:
        return "unclassified"
    kinds: set[BashKind] = set()
    for tokens in segments:
        kind = _classify_segment(tokens, declared)
        if kind != "neutral":
            kinds.add(kind)
    # `X=$(git rev-parse HEAD)` ran `git rev-parse`; `for f in $(ls)` ran `ls`. Those count too.
    for sub in inner:
        kind = classify_bash(sub, declared) if sub.strip() else "neutral"
        if kind != "neutral":
            kinds.add(kind)
    if not kinds:
        return "read" if segments else "unclassified"
    if "test" in kinds:
        return "test"
    if "check" in kinds:
        return "check"
    if "unclassified" in kinds:
        return "unclassified"
    if "write" in kinds:
        return "write"
    return "read"


def _classify_segment(tokens: list[str], declared: Declared | None = None) -> BashKind:
    argv = _normalise_argv(_drop_redirections(tokens))
    if argv is None:
        return "neutral"
    if not argv:
        return "neutral"
    if argv[0] in _NEUTRAL_COMMANDS:
        return "neutral"
    if declared is not None:
        own = declared.kind(argv)
        if own is not None:
            return own
    kind = _classify_argv(argv, tokens)
    if kind in ("test", "check") and _ASKS_ABOUT_THE_TOOL & set(argv):
        return "read"  # `pytest --version` runs no test
    if kind == "unclassified" and _asked_to_check(argv):
        kind = "check"
    if declared is not None and kind not in ("test", "check") and declared.required(argv) is not None:
        return "check"  # a command that must pass verifies something, whatever it is otherwise
    # `cat a > b` read `a` and wrote `b`. Output to /dev/null or a stream writes nothing.
    if kind in ("read", "neutral") and _redirects_output_to_a_file(tokens):
        return "write"
    return kind


_ASKS_ABOUT_THE_TOOL = frozenset({"--version", "--help"})
_SCRIPT_FILE = re.compile(r"[^-].*\.(?:py|sh|bash|js|mjs|cjs|ts|rb|pl|php)", re.I | re.S)


def _asked_to_check(argv: list[str]) -> bool:
    """`python scripts/gen_page.py --check`, `./stamp.sh --check`: a script of the project's own, told to
    check. The flag is what formatters and generators everywhere take to compare, change nothing, and fail
    on a difference. The script comes first: `node --check a.js` is Node's own."""
    return any(_SCRIPT_FILE.fullmatch(word) for word in argv[:2]) and "--check" in argv


_DISCARD_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})


def _redirects_output_to_a_file(tokens: list[str]) -> bool:
    for i, tok in enumerate(tokens):
        if re.fullmatch(r"\d*>>?|&>>?", tok):  # an output redirection; `2>&1` is not one
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if target and target not in _DISCARD_TARGETS:
                return True
    return False


def _normalise_argv(tokens: list[str]) -> list[str] | None:
    """Drop assignments, wrappers and runners; basename argv[0]. None → assignment-only (neutral)."""
    argv = list(tokens)
    _drop_paren_tokens(argv)
    # Drop leading control words and VAR=value, in any order: `do s=$(…)` is an assignment inside
    # a loop body, not a command named `s=…`.
    while argv and (argv[0] in _LEADING_CONTROL or _is_assignment(argv[0])):
        argv = argv[1:]
    if not argv:
        return None

    # Drop wrappers.
    changed = True
    while changed and argv:
        changed = False
        head = _program_name(argv[0].lstrip("("))
        if head != argv[0]:
            argv[0] = head
        if argv[0] == "timeout" and len(argv) >= 3:
            argv = _after_flags(argv[1:], _TIMEOUT_VALUE_FLAGS, _TIMEOUT_FLAGS)[1:]
            changed = True
            continue
        if argv[0] == "command" and len(argv) > 2 and argv[1] in ("-v", "-V"):
            argv = ["which", *argv[2:]]  # it says where the program is, and runs nothing
            break
        if argv[0] == "nice":
            if len(argv) >= 3 and argv[1] == "-n":
                argv = argv[3:]
                changed = True
                continue
            if len(argv) >= 2:
                argv = argv[1:]
                changed = True
                continue
        if argv[0] == "env" and len(argv) > 1:
            argv = _after_flags(argv[1:], _ENV_VALUE_FLAGS, _ENV_FLAGS)
            while argv and _is_assignment(argv[0]):
                argv = argv[1:]
            changed = True
            continue
        if argv[0] in _WRAPPER_NO_ARG and len(argv) >= 2:
            argv = argv[1:]
            changed = True
            continue

    if not argv:
        return None

    # Strip one leading '(' from argv[0].
    if argv[0].startswith("("):
        argv[0] = argv[0][1:]
        if not argv[0]:
            argv = argv[1:]
    if not argv:
        return None

    # Drop leading control words that introduce a body command.
    while argv and argv[0] in _LEADING_CONTROL:
        argv = argv[1:]
    if not argv:
        return None

    # Runner prefixes.
    for prefix in _RUNNER_PREFIXES:
        if _startswith(argv, prefix):
            argv = _after_flags(argv[len(prefix) :], *_RUNNER_FLAGS.get(prefix, (frozenset(), frozenset())))
            if prefix == ("uv", "run") and len(argv) > 1 and argv[0] in ("-m", "--module"):
                argv = ["python", "-m", *argv[1:]]
            if prefix in _FETCHING_RUNNERS and argv:
                argv = [_VERSIONED.sub(r"\1", argv[0]), *argv[1:]]
            break
    if not argv:
        return None

    # Basename + python/pip alias.
    base = _program_name(argv[0])
    base = _PROGRAM_ALIASES.get(base, base)
    if base in _PYTHON_NAMES or base.startswith("python3."):
        argv[0] = "python"
        argv[1:] = _after_flags(argv[1:], _PYTHON_VALUE_FLAGS, _PYTHON_FLAGS)
    elif base in _PIP_NAMES:
        argv[0] = "pip"
    else:
        argv[0] = base
    return argv


#: Flags a wrapper or runner takes before the program it runs, as (takes a value, takes none). Closed
#: lists: a flag that is in neither stops the reading there, so the command stays unclassified rather
#: than having a flag's value read as the program. `uv run --directory` is left out on purpose. It runs
#: in another folder, and dropping it would count another project's tests as this one's.
_TIMEOUT_VALUE_FLAGS = frozenset({"-k", "--kill-after", "-s", "--signal"})
_TIMEOUT_FLAGS = frozenset({"--preserve-status", "--foreground", "-v", "--verbose"})
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset"})
_ENV_FLAGS = frozenset({"-i", "-", "--ignore-environment"})
_PYTHON_VALUE_FLAGS = frozenset({"-W", "-X"})
_PYTHON_FLAGS = frozenset({"-u", "-I", "-B", "-E", "-s", "-S", "-O", "-OO", "-q", "-P", "-v", "-b", "-bb"})
_UV_VALUE_FLAGS = frozenset({
    "--from", "--with", "-w", "--with-editable", "--with-requirements", "-p", "--python", "--extra", "--group",
    "--only-group", "--no-group", "--no-extra", "--project", "--package", "--env-file", "--index", "--default-index",
    "--index-url", "-i", "--extra-index-url", "--cache-dir", "--config-file", "--color", "--exclude-newer",
    "--refresh-package", "--reinstall-package", "--upgrade-package", "-P", "--link-mode", "--resolution", "--prerelease",
})
_UV_FLAGS = frozenset({
    "-q", "-qq", "--quiet", "-v", "--verbose", "--frozen", "--locked", "--no-sync", "--isolated", "--offline", "--refresh",
    "--reinstall", "--no-project", "--active", "--exact", "--all-extras", "--all-groups", "--no-dev", "--dev", "--only-dev",
    "--no-default-groups", "--all-packages", "--no-cache", "-n", "--no-config", "--no-progress", "--no-env-file",
    "--no-build", "--no-binary", "--managed-python", "--no-managed-python", "--no-python-downloads", "-U", "--upgrade",
    "--native-tls", "--no-editable",
})
_NPX_VALUE_FLAGS = frozenset({"-p", "--package"})
_NPX_FLAGS = frozenset({"-y", "--yes", "--no", "--no-install", "-q", "--quiet", "--prefer-offline", "--offline", "--"})
_RUNNER_FLAGS: dict[tuple[str, ...], tuple[frozenset[str], frozenset[str]]] = {
    ("uvx",): (_UV_VALUE_FLAGS, _UV_FLAGS),
    ("uv", "run"): (_UV_VALUE_FLAGS, _UV_FLAGS),
    ("npx",): (_NPX_VALUE_FLAGS, _NPX_FLAGS),
    ("npm", "exec"): (_NPX_VALUE_FLAGS, _NPX_FLAGS),
    ("pnpm", "dlx"): (frozenset({"--package"}), frozenset({"-s", "--silent"})),
    ("bunx",): (_NPX_VALUE_FLAGS, frozenset({"--bun", "--silent", "--verbose"})),
    ("bun", "x"): (_NPX_VALUE_FLAGS, frozenset({"--bun", "--silent", "--verbose"})),
}
#: Runners that fetch a package by name, where `pytest@8.1` and `vitest@latest` are pytest and vitest.
_FETCHING_RUNNERS = frozenset({("uvx",), ("npx",), ("npm", "exec"), ("pnpm", "dlx"), ("bunx",), ("bun", "x")})
_VERSIONED = re.compile(r"^(@?[^@]+)@[^@/]*$")


def _after_flags(argv: list[str], takes_value: frozenset[str], takes_none: frozenset[str]) -> list[str]:
    """`argv` from its first word that is not one of these flags, or a value one of them takes."""
    i = 0
    while i < len(argv):
        word = argv[i]
        if word in takes_value:
            i += 2
        elif word in takes_none or word.partition("=")[0] in takes_value and "=" in word:
            i += 1
        else:
            break
    return argv[i:]


_WINDOWS_PROGRAM = re.compile(r"\.(exe|cmd|bat)$", re.IGNORECASE)


def _program_name(word: str) -> str:
    """The program a word runs: its last path part, with Windows' `.exe`, `.cmd` or `.bat` dropped.

    `C:/Python312/python.exe -m pytest` and `npm.cmd test` are `python -m pytest` and `npm test`.
    A backslash separates only in a word that is Windows-shaped (a drive-letter path, or a `.exe`,
    `.cmd` or `.bat` program), so a POSIX command reads exactly as it did.
    """
    windows = bool(_WINDOWS_PATH.match(word) or _WINDOWS_PROGRAM.search(word))
    base = (word.replace("\\", "/") if windows else word).rsplit("/", 1)[-1]
    if _WINDOWS_PROGRAM.search(base):
        return _WINDOWS_PROGRAM.sub("", base).lower()
    return base


def _drop_paren_tokens(argv: list[str]) -> None:
    while argv:
        if argv[0] in ("(", "{"):
            argv.pop(0)
            continue
        if argv[0].startswith("("):
            argv[0] = argv[0][1:]
            if not argv[0]:
                argv.pop(0)
            continue
        break
    while argv:
        if argv[-1] in (")", "}"):
            argv.pop()
            continue
        if argv[-1].endswith(")"):
            argv[-1] = argv[-1][:-1]
            if not argv[-1]:
                argv.pop()
            continue
        break


def _is_assignment(token: str) -> bool:
    if "=" not in token or token.startswith("="):
        return False
    name, _sep, _val = token.partition("=")
    return bool(name) and name.replace("_", "a").isalnum() and not name[0].isdigit()


#: A variable reference, in the two forms a command actually writes: `$PY` and `${PY}`.
_VAR_REFERENCE = re.compile(r"\$\{(\w+)\}|\$(\w+)")


def _lone_assignment(tokens: list[str]) -> tuple[str, str] | None:
    """`(name, value)` when a segment is nothing but one assignment, else None.

    Only a standalone assignment is collected. `VAR=x cmd` sets VAR for `cmd`'s environment and
    does NOT persist to the next command, so reading it as persistent would resolve a variable the
    shell never set.
    """
    if len(tokens) != 1 or not _is_assignment(tokens[0]):
        return None
    name, _sep, value = tokens[0].partition("=")
    return name, value


def _resolve_variables(segments: list[list[str]]) -> list[list[str]]:
    """Substitute variables that an earlier segment of the same command assigned.

    This is what stood between the audit and a real test run. A session shipping 0.1.37 ran
    `PY=/abs/path/to/venv/bin/python; find packages -name __pycache__ ...; "$PY" -m pytest packages`,
    and the audit called the whole thing unclassified -- so it reported "pushed with no passing test"
    over a suite that had passed four minutes after the last edit. Every other part of the parse was
    already right: the scanner had stripped the quotes, the heredoc body was already gone, the
    compound command was already split per segment, and `_program_name` already basenames an absolute
    path down to `python`. The interpreter was a variable, and nothing resolved it.

    Two properties carry the safety, and neither is a list of refusals. **One level**: a substituted
    value is never re-scanned, so `PATH=$PATH:/x` yields the token `$PATH:/x` and stops -- there is no
    loop to guard against. **No re-splitting**: the value becomes exactly one token, so it can only
    match a program name if it genuinely is one. `PY=$(which python)` yields the token
    `$(which python)`, `PY="python -X dev"` yields `python -X dev`, and neither is any program, so
    both stay unclassified without being special-cased. An earlier version refused values holding
    `$`, a backtick or whitespace; the counterfactual showed every test of those refusals passed with
    them removed, because they never changed an outcome. What they did cost was real: they also
    refused `PY=$HOME/bin/python3`, which basenames to `python3` and is a test run.

    The deliberate limitation. An unquoted `$ARGS` word-splits in the shell, so
    `ARGS="-m pytest"; python3 $ARGS tests` really runs the tests -- and the quoting that decides
    this is already gone by the time segments exist. Splicing the value into several tokens would
    read it correctly when it was unquoted and invent a command when it was quoted. So it stays one
    token and that run goes unseen. It is a false negative on purpose, and it is only tolerable
    because an unclassified command after an edit is reported as unconfirmed rather than as absent.
    """
    known: dict[str, str] = {}
    out: list[list[str]] = []
    for tokens in segments:
        pair = _lone_assignment(tokens)
        if pair is not None:
            name, value = pair
            known[name] = value  # an empty value expands to nothing, so the reference is left as-is
            out.append(tokens)
            continue
        out.append([_expand_variables(tok, known) for tok in tokens] if known else tokens)
    return out


def _expand_variables(token: str, known: dict[str, str]) -> str:
    def one(match: re.Match[str]) -> str:
        value = known.get(match.group(1) or match.group(2) or "")
        return value if value else match.group(0)

    return _VAR_REFERENCE.sub(one, token) if "$" in token else token


def find_latest_session(cwd: Path, projects_dir: Path | None = None) -> Path | None:
    """The newest Claude Code transcript whose recorded `cwd` matches `cwd`.

    Looks under `projects_dir`, else `$CLAUDE_CONFIG_DIR/projects`, else `~/.claude/projects`.
    Considers every `*/*.jsonl`, newest modification time first. Matches on the `cwd` field in the
    first 200 lines after `Path.resolve()` — never by deriving a folder name from the path.
    """
    root = _projects_root(projects_dir)
    if root is None or not root.is_dir():
        return None
    want = Path(cwd).expanduser().resolve()
    candidates = sorted(
        root.glob("*/*.jsonl"),
        key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
        reverse=True,
    )
    for path in candidates:
        if _cwd_matches(path, want):
            return path
    return None


#: A Claude Code session id, as `CLAUDE_CODE_SESSION_ID` has it. Anything else, a path or a
#: glob pattern above all, names no transcript.
_SESSION_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}")


def find_session(session_id: str, projects_dir: Path | None = None) -> Path | None:
    """The transcript Claude Code keeps for `session_id`: `<projects>/<folder>/<session_id>.jsonl`.

    Found by its file name, so no other transcript is opened: `find_latest_session` reads the start
    of every newer transcript to learn its folder, other sessions' included, and a skill that knows
    its own session's id has no need to. Looks where `find_latest_session` does. `None` when
    `session_id` is not a plain id, or when there is no such file.
    """
    if not _SESSION_ID.fullmatch(session_id):
        return None
    root = _projects_root(projects_dir)
    if root is None or not root.is_dir():
        return None
    found = [path for path in root.glob(f"*/{session_id}.jsonl") if path.is_file()]
    return max(found, key=lambda path: path.stat().st_mtime) if found else None


def _assistant_turn_only(blocks: list[Any]) -> bool:
    """True when every block is text / thinking / redacted_thinking (no tool_use, no other kinds)."""
    if not blocks:
        return False
    for block in blocks:
        if not isinstance(block, dict):
            return False
        if block.get("type") not in _ASSISTANT_ONLY:
            return False
    return True


_GIT_GLOBAL_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_GIT_GLOBAL_FLAGS = frozenset(
    {"--no-pager", "-P", "--paginate", "-p", "--no-optional-locks", "--bare", "--literal-pathspecs"}
)
_GIT_READ_SUBCOMMANDS = frozenset(
    {
        "grep",
        "ls-tree",
        "cat-file",
        "describe",
        "shortlog",
        "reflog",
        "show-ref",
        "merge-base",
        "name-rev",
        "rev-list",
        "diff-tree",
        "for-each-ref",
        "count-objects",
        "check-ignore",
        "whatchanged",
        "range-diff",
        "var",
        "help",
        "version",
    }
)
_GH_READ_VERBS = frozenset({"view", "list", "diff", "checks", "status", "watch"})
_PROCESS_READS = frozenset({"pgrep", "lsof", "id", "groups", "cmp", "ss", "netstat", "uptime", "pstree"})
_PROCESS_WRITES = frozenset({"kill", "pkill", "killall"})


def _strip_git_globals(argv: list[str]) -> list[str]:
    """`git -C dir --no-pager log` → `git log`. Options before the subcommand change where and how
    git runs, not what the subcommand does."""
    if not argv or argv[0] != "git":
        return argv
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in _GIT_GLOBAL_WITH_VALUE:
            i += 2
        elif arg in _GIT_GLOBAL_FLAGS or (arg.startswith("--") and "=" in arg):
            i += 1
        else:
            break
    return ["git", *argv[i:]]


def _classify_gh(argv: list[str]) -> BashKind | None:
    if not argv or argv[0] != "gh" or len(argv) < 2:
        return None
    if argv[1] == "api":
        rest = argv[2:]
        method = "GET"
        for j, arg in enumerate(rest):
            if arg in ("-X", "--method") and j + 1 < len(rest):
                method = rest[j + 1].upper()
            elif arg.startswith("--method="):
                method = arg.split("=", 1)[1].upper()
            elif arg in ("-f", "-F", "--field", "--raw-field", "--input") and method == "GET":
                method = "POST"  # gh api sends fields as a POST unless told otherwise
        return "read" if method == "GET" else "write"
    if argv[1] == "auth" and len(argv) >= 3 and argv[2] == "status":
        return "read"
    if len(argv) >= 3:
        return "read" if argv[2] in _GH_READ_VERBS else "write"
    return None


def _classify_argv(argv: list[str], raw_tokens: list[str] | None = None) -> BashKind:
    argv = _strip_git_globals(argv)
    if len(argv) >= 2 and argv[0] == "git" and argv[1] in _GIT_READ_SUBCOMMANDS:
        return "read"
    gh_kind = _classify_gh(argv)
    if gh_kind is not None:
        return gh_kind
    if argv[0] in _PROCESS_READS:
        return "read"
    if argv[0] in _PROCESS_WRITES:
        return "write"
    # sed without -i prints to stdout and changes no file.
    if argv[0] == "sed" and not _has_sed_in_place(argv):
        return "read"
    if _is_version_query(argv):
        return "read"
    if argv == ["env"]:
        return "read"
    git_kind = _classify_git(argv)
    if git_kind is not None:
        return git_kind
    # sed -n without -i
    if argv[0] == "sed" and _sed_is_read(argv):
        return "read"
    if argv[0] == "sed" and _has_sed_in_place(argv):
        return "write"
    # awk without a > redirect in the segment
    if argv[0] == "awk" and raw_tokens is not None and ">" not in raw_tokens and ">>" not in raw_tokens:
        return "read"
    if argv[0] == "tee" and _tee_has_file_arg(argv):
        return "write"
    tool_kind = _classify_tool(argv)
    if tool_kind is not None:
        return tool_kind
    if _formats(argv):
        return "write"
    for prefix in _TEST_BY_HEAD.get(argv[0], ()):
        if _startswith(argv, prefix):
            return "test"
    for prefix in _CHECK_BY_HEAD.get(argv[0], ()):
        if _startswith(argv, prefix) and _fixes(argv):
            return "write"  # `eslint --fix`, `rubocop -a`: it rewrites files, and says it checked them
        if _startswith(argv, prefix):
            return "check"
    write_kind = _classify_write(argv)
    if write_kind is not None:
        return write_kind
    for prefix in _READ_PREFIXES:
        if _startswith(argv, prefix):
            return "read"
    return "unclassified"


#: Programs whose names differ from the tool they run: a wrapper script checked into the repository.
_PROGRAM_ALIASES = {"mvnw": "mvn", "gradlew": "gradle", "bazelisk": "bazel", "sbtn": "sbt"}


def _classify_tool(argv: list[str]) -> BashKind | None:
    """Build tools and task runners that take their goals, tasks or targets anywhere among their
    flags, so no fixed prefix can say what they ran: `mvn -q -pl api verify`, `./gradlew :app:test
    -x lint`, `nx run-many -t test`. None for anything else, and for a run of these that is neither
    a test nor a check (`mvn clean`, `make install`)."""
    prog, rest = argv[0], argv[1:]
    if _DRY_RUN.get(prog, frozenset()) & set(rest):
        return "read"  # it says what it would run, and runs none of it
    if prog == "mvn":
        return _maven(rest)
    if prog == "gradle":
        return _gradle(rest)
    if prog == "sbt":
        return _sbt(rest)
    if prog == "bazel":
        command = next((word for word in rest if not word.startswith("-")), "")
        return "test" if command in ("test", "coverage") else "check" if command == "build" else None
    if prog == "xcodebuild":
        return "test" if {"test", "test-without-building"} & set(rest) else "check" if "build" in rest else None
    if prog in ("nx", "turbo", "lerna"):
        return _by_target_names(_monorepo_targets(prog, rest))
    if prog in ("npm", "pnpm", "yarn", "bun"):
        return _package_script(prog, rest)
    if prog in ("make", "just"):
        return _by_target_names(_words(rest, _MAKE_VALUE_FLAGS), check_is_test=prog == "make")
    return None


#: Flags that make a checker rewrite the files it checks. Short ones only for the tools that mean that.
_FIX_FLAGS = frozenset({"--fix", "--write", "--autofix", "--apply", "--fix-only", "--unsafe-fixes", "--autocorrect", "--autocorrect-all"})
_SHORT_FIX_FLAGS = {"rubocop": frozenset({"-a", "-A"}), "standardrb": frozenset({"--fix"}), "ktlint": frozenset({"-F"}),
                    "swiftlint": frozenset({"--fix", "--autocorrect"}), "black": frozenset(), "isort": frozenset()}


#: Formatters. They rewrite files and exit 0, which says nothing of whether the code works, so one is a
#: check only when asked to check. `ruff format` used to count as one, and tidying a file made it tested.
_FORMATTERS = (
    ("ruff", "format"), ("black",), ("isort",), ("prettier",), ("gofmt",), ("go", "fmt"), ("cargo", "fmt"), ("rustfmt",),
    ("mix", "format"), ("terraform", "fmt"), ("tofu", "fmt"), ("dotnet", "format"), ("dart", "format"), ("clang-format",), ("shfmt",),
    ("npm", "run", "format"), ("pnpm", "format"), ("yarn", "format"), ("npm", "run", "fmt"),
)
_ONLY_LOOKS = frozenset({
    "--check", "--check-only", "-c", "--diff", "-d", "-l", "--list-different", "--verify-no-changes", "--check-formatted",
    "--dry-run", "-n", "--set-exit-if-changed", "--version", "--help", "-h",
})


def _formats(argv: list[str]) -> bool:
    return any(_startswith(argv, prefix) for prefix in _FORMATTERS) and not _ONLY_LOOKS & set(argv)


def _fixes(argv: list[str]) -> bool:
    flags = set(argv[1:])
    return bool(flags & _FIX_FLAGS or flags & _SHORT_FIX_FLAGS.get(argv[0], frozenset())) and "--check" not in flags and "--dry-run" not in flags


#: Flags that make a tool print what it would do instead of doing it.
_DRY_RUN: dict[str, frozenset[str]] = {
    "make": frozenset({"-n", "--dry-run", "--just-print", "--recon", "-p", "--print-data-base", "-q", "--question"}),
    "just": frozenset({"-n", "--dry-run", "--show", "-s", "--list", "-l", "--summary", "--evaluate", "--dump"}),
    "gradle": frozenset({"--dry-run", "-m", "tasks", "help", "--help", "-h"}),
    "turbo": frozenset({"--dry-run", "--dry", "--dry-run=json", "--graph"}),
    "nx": frozenset({"--dry-run", "--graph", "show"}),
    "lerna": frozenset({"--dry-run", "list", "ls"}),
    "xcodebuild": frozenset({"-showBuildSettings", "-list", "-showdestinations", "-showsdks", "-showTestPlans"}),
    "bazel": frozenset({"query", "cquery", "aquery", "info", "--nobuild"}),
    "mvn": frozenset({"-h", "--help", "help:effective-pom", "dependency:tree", "-v", "--version"}),
    "sbt": frozenset({"tasks", "projects", "about", "help"}),
}


def _words(args: list[str], takes_value: frozenset[str]) -> list[str]:
    """The arguments that are not flags, nor the value of a flag that takes one, nor `NAME=value`."""
    words: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in takes_value:
            skip = True
        elif not arg.startswith("-") and "=" not in arg:
            words.append(arg)
    return words


_MAVEN_VALUE_FLAGS = frozenset({
    "-f", "--file", "-s", "--settings", "-gs", "--global-settings", "-pl", "--projects", "-rf",
    "--resume-from", "-T", "--threads", "-P", "--activate-profiles", "-l", "--log-file", "-t",
    "--toolchains", "-D", "--define", "-b", "--builder",
})
#: Maven lifecycle phases that run the tests on the way: every phase from `test` on.
_MAVEN_TESTING = frozenset({"test", "prepare-package", "package", "pre-integration-test", "integration-test",
                            "post-integration-test", "verify", "install", "deploy"})
_MAVEN_COMPILING = frozenset({"validate", "compile", "test-compile", "process-test-classes"})


def _maven(args: list[str]) -> BashKind | None:
    goals = _words(args, _MAVEN_VALUE_FLAGS)
    if any(goal == "deploy" or goal.startswith(("release:", "deploy:")) for goal in goals):
        return None  # it ships what it built: its failure may be the upload's, not a test's
    skipped = any(arg.startswith(("-DskipTests", "-Dmaven.test.skip")) and not arg.endswith("=false") for arg in args)
    testing = any(goal in _MAVEN_TESTING or goal.endswith((":test", ":integration-test")) for goal in goals)
    if testing and not skipped:
        return "test"
    if testing or any(goal in _MAVEN_COMPILING or goal.endswith(":check") for goal in goals):
        return "check"
    return None


_GRADLE_VALUE_FLAGS = frozenset({
    "-x", "--exclude-task", "-p", "--project-dir", "-b", "--build-file", "-c", "--settings-file",
    "--tests", "-g", "--gradle-user-home", "-I", "--init-script", "--console", "--max-workers",
    "--warning-mode", "--priority", "-D", "-P",
})


def _gradle(args: list[str]) -> BashKind | None:
    excluded = {args[i + 1].rsplit(":", 1)[-1] for i, arg in enumerate(args[:-1]) if arg in ("-x", "--exclude-task")}
    tasks = [task.rsplit(":", 1)[-1] for task in _words(args, _GRADLE_VALUE_FLAGS)]
    if any(_SHIPS_NAMES.search(task.lower()) or task.startswith(("publish", "upload", "release")) for task in tasks):
        return None  # `build publish`: its failure may be the upload's
    if any(_gradle_test(task) for task in tasks) and not any(_gradle_test(task) for task in excluded):
        return "test"
    if any(task in ("check", "build", "assemble") or _gradle_test(task) or _gradle_check(task) for task in tasks):
        return "check"  # `build -x test` compiles and lints, and runs no test
    return None


def _gradle_test(task: str) -> bool:
    """`test`, `check` and `build` (which run it), `integrationTest`, `testDebugUnitTest`, `connectedCheck`."""
    if task.endswith("Classes") or task.startswith(("assemble", "compile")):
        return False  # `testClasses`, `assembleAndroidTest`: they compile the tests and run none
    return task in ("test", "check", "build", "connectedCheck") or task.startswith("test") or task.endswith(("Test", "Tests"))


def _gradle_check(task: str) -> bool:
    return task.startswith(("compile", "lint", "detekt", "ktlint", "spotless", "checkstyle", "pmd", "spotbugs")) or task.endswith(("Check", "Lint"))


def _sbt(args: list[str]) -> BashKind | None:
    commands = [word.split()[0].lstrip("+") for word in args if word.strip() and not word.startswith("-")]
    if any(c in ("test", "testOnly", "testQuick") or c.endswith(("/test", ":test", "/testOnly")) for c in commands):
        return "test"
    if any(c in ("compile", "scalafmtCheck", "scalafmtCheckAll", "scalafmtSbtCheck") or c.endswith("/compile") for c in commands):
        return "check"
    return None


def _monorepo_targets(prog: str, args: list[str]) -> list[str]:
    """The targets an nx, turbo or lerna run names: `nx test app`, `nx run app:test`, `nx run-many
    -t test lint`, `nx affected --target=test`, `turbo run test`, `lerna run test`."""
    targets: list[str] = []
    taking = False
    for arg in args:
        if arg.startswith(("--target=", "--targets=", "-t=")):
            targets.extend(arg.split("=", 1)[1].split(","))
            taking = False
        elif arg in ("-t", "--target", "--targets"):
            taking = True
        elif arg.startswith("-"):
            taking = False
        elif taking:
            targets.extend(arg.split(","))
    if targets:
        return targets
    words = [word for word in args if not word.startswith("-")]
    if prog == "nx" and words[:1] == ["run"] and len(words) > 1:
        return [words[1].rsplit(":", 1)[-1]]
    if words[:1] == ["run"]:
        return words[1:]
    return words[:1] if prog == "nx" else words


_PACKAGE_MANAGER_COMMANDS = frozenset({
    "install", "i", "ci", "add", "remove", "rm", "uninstall", "update", "upgrade", "up", "link", "unlink",
    "publish", "pack", "init", "create", "dlx", "exec", "x", "why", "info", "view", "outdated", "list", "ls",
    "config", "set", "cache", "login", "logout", "version", "start", "dev", "build", "workspace", "workspaces",
})


def _package_script(prog: str, args: list[str]) -> BashKind | None:
    """`npm run test:unit`, `pnpm test:e2e`, `yarn lint:ci`: a script the package declares, by its
    name until the package's own manifest says what it runs; and `yarn jest`, `pnpm vitest run`,
    which run a binary the package installed."""
    words = [arg for arg in args if not arg.startswith("-")]
    if not words:
        return None
    if words[0] in ("run", "run-script") and len(words) > 1:
        return _by_target_names([words[1]])
    if prog == "npm" or words[0] in _PACKAGE_MANAGER_COMMANDS:
        return None
    named = _by_target_names([words[0]])
    if named is not None:
        return named
    binary = _classify_argv(words) if prog in ("yarn", "pnpm", "bun") else "unclassified"
    return binary if binary in ("test", "check") else None


_MAKE_VALUE_FLAGS = frozenset({"-C", "--directory", "-f", "--file", "--makefile", "-j", "--jobs", "-I", "--include-dir",
                               "-o", "--old-file", "-W", "--what-if", "--justfile", "--working-directory", "-d"})


def _by_target_names(names: list[str], check_is_test: bool = False) -> BashKind | None:
    """Whether a target, script or recipe is a test or a check by the name a project gave it:
    `test`, `test:unit`, `unit-test`, `e2e`; `lint`, `typecheck`, `lint:ci`. Read from its name only
    when nothing says what it runs; a manifest the project keeps says that, when it is read."""
    kinds = {_name_kind(name, check_is_test) for name in names}
    return "test" if "test" in kinds else "check" if "check" in kinds else None


_TEST_NAMES = re.compile(r"^(?:tests?|specs?|e2e|unit|integration|it|ci)(?:[:_\-./].*)?$|[:_\-.](?:tests?|specs?|e2e)$")
_CHECK_NAMES = re.compile(r"^(?:lint|typecheck|type-check|types|check-types|check|tsc|vet|fmt-check|format-check|format:check|fmt:check|audit|security)(?:[:_\-./].*)?$|[:_\-.](?:lint|typecheck)$")
#: Names that ship whatever else they say: `ci-deploy`, `test:publish`, `check-and-release`. Read as a
#: test, a deploy that failed would be "the last test run failed".
_SHIPS_NAMES = re.compile(r"(?:^|[:_\-.])(?:deploy|publish|release|push|upload|ship|promote|prod)(?:$|[:_\-.])")


#: Names that change files whatever else they say: `lint:fix`, `test:update-snapshots`, `format`.
_CHANGES_NAMES = re.compile(r"(?:^|[:_\-.])(?:fix|write|update|u|snapshots?|clean|reset|format|fmt)(?:$|[:_\-.])")


def _name_kind(name: str, check_is_test: bool = False) -> BashKind | None:
    if _SHIPS_NAMES.search(name):
        return None
    if _CHANGES_NAMES.search(name) and not name.endswith(("check", "-check", ":check")):
        return None
    if check_is_test and (name == "check" or name.startswith(("check:", "check-", "check_"))):
        return "test"  # `make check` runs the test suite, by the GNU convention
    if _TEST_NAMES.search(name):
        return "test"
    if _CHECK_NAMES.search(name):
        return "check"
    return None


def _tee_has_file_arg(argv: list[str]) -> bool:
    for arg in argv[1:]:
        if not arg.startswith("-"):
            return True
    return False


def _classify_git(argv: list[str]) -> BashKind | None:
    if not argv or argv[0] != "git" or len(argv) < 2:
        return None
    sub = argv[1]
    rest = argv[2:]
    if sub == "stash":
        if rest and rest[0] in ("list", "show"):
            return "read"
        return "write"
    if sub == "tag":
        if not rest:
            return "read"
        if "-l" in rest or "--list" in rest:
            return "read"
        return "write"
    if sub == "branch":
        return _classify_git_branch(rest)
    if sub in _GIT_WRITE_SUBCOMMANDS:
        return "write"
    return None


def _classify_git_branch(rest: list[str]) -> BashKind:
    if not rest:
        return "read"
    read_flags = {"-a", "-r", "--list", "-v", "-vv", "--verbose"}
    write_flags = {"-d", "-D", "-m", "-M", "-f", "--force", "--delete", "--move"}
    has_write = False
    has_name = False
    for arg in rest:
        if arg in write_flags or arg.startswith("--delete") or arg.startswith("--move"):
            has_write = True
        elif arg in read_flags or arg.startswith("--list") or arg.startswith("--verbose"):
            continue
        elif arg.startswith("-"):
            # Unknown flag — do not guess a write from it alone.
            continue
        else:
            has_name = True
    if has_write or has_name:
        return "write"
    return "read"


def _classify_write(argv: list[str]) -> BashKind | None:
    cmd = argv[0]
    if cmd in _FILE_WRITE_COMMANDS:
        return "write"
    if cmd == "pip" and len(argv) >= 2 and argv[1] in ("install", "uninstall"):
        return "write"
    if cmd == "uv":
        if len(argv) >= 3 and argv[1] == "pip" and argv[2] in ("install", "uninstall"):
            return "write"
        if len(argv) >= 2 and argv[1] in ("sync", "add", "remove", "venv"):
            return "write"
    if cmd == "python" and len(argv) >= 3 and argv[1] == "-m":
        if argv[2] == "venv":
            return "write"
        if argv[2] == "pip" and len(argv) >= 4 and argv[3] in ("install", "uninstall"):
            return "write"
    if cmd in ("npm", "pnpm", "yarn") and len(argv) >= 2 and argv[1] in _NPM_WRITE_SUBCOMMANDS:
        return "write"
    if cmd == "cargo" and len(argv) >= 2 and argv[1] == "add":
        return "write"
    if cmd == "go" and len(argv) >= 2:
        if argv[1] == "get":
            return "write"
        if argv[1] == "mod" and len(argv) >= 3 and argv[2] == "tidy":
            return "write"
    return None


def _is_version_query(argv: list[str]) -> bool:
    if len(argv) == 2 and argv[1] in ("--version", "-V"):
        return True
    return False


def _sed_is_read(argv: list[str]) -> bool:
    has_n = False
    for arg in argv[1:]:
        if arg == "-i" or arg.startswith("-i"):
            return False
        if arg == "-n" or (arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:]):
            has_n = True
    return has_n


def _startswith(argv: list[str], prefix: tuple[str, ...]) -> bool:
    if len(argv) < len(prefix):
        return False
    return tuple(argv[: len(prefix)]) == prefix


def _call_path(call: ToolCall) -> str | None:
    for key in ("file_path", "notebook_path"):
        value = call.input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


_WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_GIT_BASH_DRIVE = re.compile(r"^/([A-Za-z])(?=/|$)")


def _pathmod(cwd: str) -> Any:
    """The path rules of the machine that recorded the session, read from its `cwd`.

    Windows rules for `C:\\…`, POSIX rules otherwise, whichever machine is reading the transcript: a
    Windows session read on a Mac, or in Linux CI, compared its paths by the wrong rules, and a file
    on `D:\\` counted as inside a project on `C:\\`.
    """
    return ntpath if _WINDOWS_PATH.match(cwd or "") else posixpath


def _norm_path(path: str, cwd: str) -> str:
    mod = _pathmod(cwd) if cwd else _pathmod(path)
    if mod is ntpath:
        drive = _GIT_BASH_DRIVE.match(path)  # Git Bash writes C:\x as /c/x
        if drive:
            path = f"{drive.group(1)}:/{path[drive.end():].lstrip('/')}"
        absolute = bool(ntpath.splitdrive(path)[0])
    else:
        path = posixpath.expanduser(path)
        absolute = path.startswith("/")
    if not absolute:
        base = cwd or os.getcwd()
        path = mod.join(base if mod is ntpath else posixpath.expanduser(base), path)
    return str(mod.normpath(path))


def _same_path(a: str, b: str, cwd: str) -> bool:
    """Two normalised paths name the same file, compared as the recording machine compares them."""
    if _pathmod(cwd) is ntpath:
        return bool(ntpath.normcase(a) == ntpath.normcase(b))
    return a == b


def _within(normed: str, base: str, cwd: str) -> bool:
    """`normed` is `base` or inside it; case-insensitive for Windows paths."""
    windows = _pathmod(cwd) is ntpath
    if windows:
        normed, base = ntpath.normcase(normed), ntpath.normcase(base)
    sep = "\\" if windows else "/"
    return normed == base or normed.startswith(base.rstrip(sep) + sep)


def display_path(path: str, cwd: str) -> str:
    """A path from a transcript as the report shows it: relative to the session `cwd` when inside it,
    by the rules of the machine that recorded it."""
    return _display_path(_norm_path(path, cwd), cwd)


def _display_path(normed: str, cwd: str) -> str:
    """`normed` relative to the session `cwd` when it is inside it, compared as recorded text.

    Never `resolve()`d against this machine's disk. A transcript's paths were recorded on the machine
    that ran the session, and resolving the `cwd` here while leaving `normed` as recorded made them
    disagree whenever the folder sat behind a symlink — on macOS `/home` is one, so every path in a
    transcript from a Linux machine printed absolute (found by CI on macOS, 2026-09-24).
    """
    if not cwd:
        return normed
    base = _norm_path(cwd, cwd)
    if not _within(normed, base, cwd):
        return normed
    sep = "\\" if _pathmod(cwd) is ntpath else "/"
    rest = normed[len(base.rstrip(sep)) + 1 :]
    return rest.replace("\\", "/") or "."  # shown with `/` whatever recorded it: `src/app.py`


def _projects_root(projects_dir: Path | None) -> Path | None:
    if projects_dir is not None:
        return Path(projects_dir).expanduser()
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser() / "projects"
    return Path.home() / ".claude" / "projects"


def _cwd_matches(path: Path, want: Path) -> bool:
    try:
        handle = path.open(encoding="utf-8")
    except OSError:
        return False
    with handle:
        for i, raw in enumerate(handle):
            if i >= 200:
                break
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            recorded = record.get("cwd")
            if not isinstance(recorded, str) or not recorded:
                continue
            try:
                if Path(recorded).expanduser().resolve() == want:
                    return True
            except OSError:
                continue
    return False


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _seconds(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(
            text.replace("Z", "+00:00", 1) if text.endswith("Z") else text
        ).timestamp()
    except ValueError:
        return None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- where a command is ------------------------------------------------------------------------------


class Place:
    """Where a shell command is as it runs, segment by segment: in this project, in another repository,
    or somewhere its words do not say; and, in a repository, on which branch.

    Claude Code records, on every message, the folder the shell is in (`cwd`) and the project's git
    branch (`gitBranch`): the project's, wherever the shell is, so a branch made in another repository
    leaves it unchanged (seen in ten real transcripts, 2026-10-01). A command starts where its shell
    was (`start`) and moves with `cd`, `pushd` and `popd`; `git -C` moves one git command. A name set
    earlier in the command (`S=/x; cd $S`) and `$HOME` are followed; anything else made of a variable
    is not, and is said not to be known.

    The project is the session's folder, in its own repository: a repository of its own nested in the
    folder (a clone, `vendor/`) is not the project. When the folder is in no repository, or the
    transcript's paths are not on this machine, the folder alone is. Without the session's folder
    there is nothing to compare with: every place is the project's and the branch is the transcript's,
    as commands were read before any of this was followed.
    """

    def __init__(self, cwd: str, branch: str = "", start: str = "") -> None:
        self.cwd = cwd
        self.home = _repository(_norm_path(cwd, cwd)) if cwd else None
        self.dir: str | None = _norm_path(start or cwd, cwd) if (start or cwd) else None
        self.branch = branch
        self._root = _norm_path(cwd, cwd) if cwd else ""
        self._branches: dict[str | None, str] = {self.home: branch}
        """The branch each repository is known to be on, by its top folder."""
        self._stack: list[str | None] = []
        self._names: dict[str, str] = {}

    def walk(self, segments: list[list[str]]) -> Iterator[tuple[list[str], list[str]]]:
        """Each segment of a command that is neither a move nor an assignment, as its tokens and its
        argv (`_normalise_argv`), with the place as it is when the segment runs. Names are remembered,
        `cd`, `pushd` and `popd` followed, and a subshell's moves undone when it closes:
        `(cd apps/api && pytest); cp a b` copies where the command was. A branch switched inside one
        stays switched, since that is the repository's and not the shell's."""
        saved: list[tuple[str | None, list[str | None], dict[str, str]]] = []
        for tokens in segments:
            if not tokens:
                continue
            opens = len(tokens[0]) - len(tokens[0].lstrip("("))
            for _ in range(opens):
                saved.append((self.dir, list(self._stack), dict(self._names)))
            closes = opens - sum(token.count("(") - token.count(")") for token in tokens)
            if not self.assigned(tokens):
                argv = _normalise_argv(_drop_redirections(tokens)) or []
                if argv and not self.moved(argv):
                    yield tokens, argv
            for _ in range(min(max(closes, 0), len(saved))):
                self.dir, self._stack, self._names = saved.pop()

    def assigned(self, tokens: list[str]) -> bool:
        """Remember `S=/a/path` (or `export S=…`) said earlier in the command, so `cd $S/x` can be
        followed; a value that is itself made of something unknown is not remembered."""
        words = tokens[1:] if tokens[:1] == ["export"] else tokens
        pairs = [_ASSIGNMENT.match(word) for word in words]
        if not words or not all(pairs):
            return False
        for match in pairs:
            assert match is not None
            name, value = match.group(1), self.expand(match.group(2))
            if any(mark in value for mark in ("$", "`")):
                self._names.pop(name, None)
            else:
                self._names[name] = value
        return True

    def moved(self, argv: list[str]) -> bool:
        """Follow `cd`, `pushd` and `popd`; True when the segment was one of them."""
        prog, rest = argv[0], argv[1:]
        if prog in ("cd", "pushd", "chdir"):
            if prog == "pushd":
                self._stack.append(self.dir)
            targets = [arg for arg in rest if arg == "-" or not arg.startswith("-")]
            self.dir = self.resolve(targets[0] if targets else "~")
            return True
        if prog == "popd":
            self.dir = self._stack.pop() if self._stack else None
            return True
        return False

    def switched(self, argv: list[str]) -> bool:
        """Follow `git checkout` and `git switch` onto a branch; True when the segment was one of them."""
        if argv[0] != "git":
            return False
        sub, args = _git_subcommand(argv[1:])
        if sub not in ("checkout", "switch"):
            return False
        directory = self.git_dir(argv[1:])
        name = _switched_to(sub, args, directory)
        if name is not None and not self.cwd:
            self.branch = name
        elif name is not None and directory is not None:
            self._branches[_repository(directory)] = name
        return True

    def where(self, argv: list[str]) -> str:
        """`here`, `elsewhere` or `unknown`: whether a segment acts in this project's repository, or
        in the session's folder when that is in none."""
        if not self.cwd:
            return "here"
        directory = self.git_dir(argv[1:]) if argv[0] == "git" else self.dir
        if directory is None:
            return "unknown"
        if self.home is None:
            return "here" if _within(directory, self._root, self.cwd) else "elsewhere"
        return "here" if _repository(directory) == self.home else "elsewhere"

    def branch_at(self, argv: list[str]) -> str:
        """The branch a segment acts on, where it can be named: the transcript's, or one switched to."""
        if not self.cwd:
            return self.branch
        directory = self.git_dir(argv[1:]) if argv[0] == "git" else self.dir
        return self._branches.get(_repository(directory), "") if directory is not None else ""

    def within(self, path: str) -> bool:
        """Whether a file or folder is inside the session's folder: what a rule about paths, or a prompt
        naming a file, is about, whichever repository the file is in."""
        return bool(self.cwd and path) and _within(_norm_path(path, self.cwd), self._root, self.cwd)

    def holds(self, path: str) -> bool:
        """Whether a file or folder is the project's code: inside the session's folder, and in the
        folder's own repository rather than one nested in it, which its tests and commits are not."""
        if not self.within(path):
            return False
        return self.home is None or _repository(_norm_path(path, self.cwd)) == self.home

    def inside(self) -> bool | None:
        """Whether the command is in the project now; None when its words do not say where it is."""
        if not self.cwd or self.dir is None:
            return None
        return self.holds(self.dir)

    def git_dir(self, rest: list[str]) -> str | None:
        """The folder a git command acts in, from its options and where the command is (`-C`)."""
        directory = self.dir
        i = 0
        while i < len(rest):
            arg = rest[i]
            if arg in ("--git-dir", "--work-tree") or arg.startswith(("--git-dir=", "--work-tree=")):
                return None  # another repository's insides, named some other way
            if arg == "-C" and i + 1 < len(rest):
                directory = self.resolve(rest[i + 1], directory)
                i += 2
                continue
            if arg in _GIT_GLOBAL_WITH_VALUE:
                i += 2
                continue
            if arg in _GIT_GLOBAL_FLAGS or (arg.startswith("--") and "=" in arg):
                i += 1
                continue
            break
        return directory

    def resolve(self, target: str, start: str | None = None) -> str | None:
        """Where a path in the command points, from where the command is, normalised as the recording
        machine would; None when the words do not say."""
        base = self.dir if start is None else start
        target = self.expand(target)
        if target == "-" or any(mark in target for mark in ("$", "`", "*", "?")):
            return None
        if target.startswith("~") and not (target == "~" or target.startswith(("~/", "~\\"))):
            return None  # another user's home
        if target.startswith("~"):  # this machine's home, by its own rules: USERPROFILE on Windows
            target = os.path.expanduser(target)
        if base is None and not (_is_absolute_path_token(target) or target.startswith("~")):
            return None
        return _norm_path(target, base or self.cwd)

    def expand(self, text: str) -> str:
        """`$NAME` and `${NAME}` for a name set earlier in the command, and `$HOME`; others are left."""
        def value(use: re.Match[str]) -> str:
            name = use.group(1) or use.group(2)
            if name in self._names:
                return self._names[name]
            return os.path.expanduser("~") if name == "HOME" else use.group(0)
        return _NAME_USE.sub(value, text)


_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_NAME_USE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


@functools.lru_cache(maxsize=1024)
def _repository(directory: str) -> str | None:
    """The top of the git repository a folder is in, or None. A folder that is gone is looked up from
    what is left of its path, so a deleted clone is still not the session's repository."""
    path = os.path.abspath(directory)
    while not os.path.isdir(path):
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent
    while True:
        if os.path.exists(os.path.join(path, ".git")):
            return os.path.normcase(path)
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def _switched_to(sub: str, args: list[str], directory: str | None) -> str | None:
    """The branch `git checkout` or `git switch` leaves the repository on: its name, "" when it is not
    one that can be named (`-`, `--detach`), or None when it switched nothing (`git checkout -- a.py`).

    `git checkout name` restores a file when a file has that name, so the folder is looked in."""
    creates = ("-b", "-B", "--orphan") if sub == "checkout" else ("-c", "-C", "--create", "--force-create", "--orphan")
    names: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in creates:
            return args[i + 1] if i + 1 < len(args) else ""
        if arg == "--":
            return None if sub == "checkout" else ""
        if arg in ("-p", "--patch"):
            return None
        if arg == "--detach":
            return ""
        if not arg.startswith("-") or arg == "-":
            names.append(arg)
        i += 1
    if not names:
        return None
    if sub == "switch" or len(names) == 1:
        name = names[0]
        if name == "-":
            return ""
        if sub == "checkout" and name not in ("main", "master") and directory and os.path.exists(os.path.join(directory, name)):
            return None  # a file of that name, put back
        return name
    return None  # `git checkout <tree> <paths>`: files, from somewhere else


def _git_subcommand(rest: list[str]) -> tuple[str, list[str]]:
    """The subcommand of `git …` and what follows it, past the options that come before it."""
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in _GIT_GLOBAL_WITH_VALUE:
            i += 2
            continue
        if arg in _GIT_GLOBAL_FLAGS or (arg.startswith("--") and "=" in arg):
            i += 1
            continue
        return arg, rest[i + 1 :]
    return "", []
