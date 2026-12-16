"""What the Stop hook says after a turn, and whether it says anything.

Editing code is what Claude does all day, and being told so after every turn is noise; the report
(`assurance audit`) still has all of it. The hook speaks in three levels, the least first, because
Claude Code opens every hook message with "Stop says" and a reader must see at once how much it
matters:

- **note**: this turn edited code and no test or check has passed since, and nothing worse
  happened. Told to you once per stretch of unverified edits, with the command to run, and never to
  Claude: it asks nothing of the session, so it does not keep it going.
- **suggested review**: the last test or check after the last code edit failed in this turn, a
  protected path changed, or Claude's last message says the tests pass when nothing verified the
  last code edit, or when the last test or check it ran failed and no code edit this reads came
  after it: an edit it cannot see, as through a heredoc, does not make "the tests pass" true.
- **stop and check**: this turn pushed, merged, published, deployed or migrated, or committed on
  main, while code edited before it had no passing test or check after it.

Edits to prose and assets (`.md`, `.txt`, `LICENSE`, images, fonts, …) are not code, so they neither
need a test nor count against one. Every level is decided from the transcript's own records by code; no model is asked.

A finding is said once. What happened before this turn's prompt, or before one of this tool's
earlier notices, was already there to be said, so a quiet turn after it stays quiet. And a push or a
commit is said about only when its evidence is new since the last notice: the second commit on main
over the same untested script is not news to someone told about it at the first.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Mapping, Sequence

from assurance_budget.asked import NamedCommand, includes, names_cover, names_in, pattern_covers
from assurance_budget.sessions import (
    _CHANGE_TOOLS,
    agent_actor,
    Place,
    _git_subcommand,
    _SHELL_TOOLS,
    _WINDOWS_PATH,
    NOTE_TAIL,
    Declared,
    Session,
    ToolCall,
    _call_path,
    _drop_redirections,
    _normalise_argv,
    _truncate_label,
    _classify_segment,
    possible_tests,
    bash_label,
    changed_paths_in_project,
    changes_limits_file,
    classify_bash,
    display_path,
    exit_status_is_reported,
    failure_evidence,
    is_scan,
    last_edit_part,
    names_only_outside,
    outcome_of_check_run,
    outcome_of_test_run,
    runs_elsewhere,
    shell_command,
    shell_edit_targets,
    shell_segments,
    split_shell_segments,
    strip_heredoc_bodies,
    tree_rewrites,
    verifies_after_its_own_edit,
)
from assurance_budget.commit_hooks import CommitHook
from assurance_budget.consequence import Consequence, consequence
from assurance_budget.world import settled

NOTE = "note"
SUGGESTED_REVIEW = "suggested review"
STOP_AND_CHECK = "stop and check"
#: What the two upper levels were called up to 0.1.28, so a finding said under the old name in a
#: session that outlives an upgrade is not said again under the new one.
LEGACY_LEVELS = {SUGGESTED_REVIEW: "review suggested", STOP_AND_CHECK: "check before proceeding"}

#: Files that are read or shown, not run: editing one needs no test and does not make a test stale.
NOT_CODE_SUFFIXES = frozenset({
    ".md", ".markdown", ".mdown", ".txt", ".rst", ".adoc",  # prose
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff", ".svg",  # images
    ".pdf", ".mp3", ".mp4", ".mov", ".wav", ".webm",  # documents and media
    ".woff", ".woff2", ".ttf", ".otf", ".eot",  # fonts
})
#: The same, for files named without a suffix.
NOT_CODE_NAMES = frozenset({
    "LICENSE", "LICENCE", "NOTICE", "AUTHORS", "CONTRIBUTORS", "COPYING", "CHANGELOG", "README", ".gitignore",
})

_MAIN_BRANCHES = frozenset({"main", "master"})

#: Rewrites of the working tree that put the session's own changes in it. A pull, merge or rebase
#: brings in work made elsewhere, and a restore, checkout or reset puts back what was committed: the
#: report counts them as edits, and a push after them is not a push of code this session wrote.
_AUTHORED_REWRITES = frozenset({"patch", "git apply", "git am", "git stash", "git cherry-pick", "git revert"})

#: What a shell-made edit is called in a sentence, since the command does not name one file.
SHELL_EDIT = "files changed by a shell command"

#: The project's own settings file, as a path relative to the project.
LIMITS_FILE = ".assurance/config.toml"


@dataclass(frozen=True)
class Notice:
    """One thing the hook says: its level, the sentence for you, and what Claude is asked to do."""

    level: str
    finding: str
    ask: str
    unclassified: dict[str, int] = field(default_factory=dict)
    """Commands between the last code edit and the finding that could not be classified: one of
    them may be the project's own check, which only the person can declare."""
    consequence: str = ""
    """What the change reaches and who owns it (`assurance_budget.consequence`), said after the finding
    and kept out of what says whether it was said before: a graph rebuilt is not a new finding."""
    fix: str = ""
    """What the person should run, said to them on its own line. Separate from `finding` because a
    finding and an instruction are different sentences, and running them together is how an 80-word
    paragraph carrying paths, times, counts and config advice came to be skimmed past."""
    once_per_stretch: bool = False
    """A note raised to a suggested review by what the change reaches: still said once per stretch of
    untested edits, as a note is."""


@dataclass
class _Edits:
    """Code edited since the last passing test or check, in the order last edited."""

    paths: dict[str, float | None] = field(default_factory=dict)
    last_at: float | None = None
    last_i: int = -1
    last_seq: int = -1
    first_seq: int = -1
    """The line of the first of them: where this stretch of unverified edits began."""

    def add(self, label: str, at: float | None, i: int, seq: int) -> None:
        if not self.paths:
            self.first_seq = seq
        self.paths.pop(label, None)
        self.paths[label] = at
        self.last_at, self.last_i, self.last_seq = at, i, seq


@dataclass(frozen=True)
class _Run:
    seq: int
    noun: str
    label: str
    outcome: str
    command: str = ""
    at: float | None = None
    tail: str = ""
    """The end of what it printed, where a runner says which tests passed."""
    elsewhere: bool = False
    """It ran outside the project (`runs_elsewhere`): it says nothing of the project's code, though it
    still answers a prompt that named it."""


@dataclass(frozen=True)
class _Finding:
    """One thing the hook could say: the line of the newest record it rests on, the words, the ask,
    and the commands after the last code edit it could not classify, when those bear on it."""

    evidence: int
    text: str
    ask: str
    unclassified: dict[str, int] = field(default_factory=dict)


_ASK_VERIFY = (
    "Before you go further, run the project's tests or checks for what you changed, without "
    "piping the test command into another (or with `set -o pipefail`) so its result is "
    "visible, or say plainly why they cannot be run here."
)
_ASK_FIX = "Fix what failed and run it again, or say plainly why it cannot pass here."
_ASK_CONFIG = f"Say what you changed in {LIMITS_FILE} and why."


class _Asked:
    """The person's last prompt, read only when a finding needs it."""

    def __init__(self, session: Session, declared: Declared) -> None:
        self.prompt = session.last_prompt
        self._cwd = session.cwd
        self._declared = declared
        self._commands: tuple[NamedCommand, ...] | None = None
        self._covers: dict[str, bool] = {}

    def commands(self) -> tuple[NamedCommand, ...]:
        """The tests and checks it names in the person's own words, and does not say to skip."""
        if self._commands is None:
            found = names_in(self.prompt.text, self._cwd, self._declared).commands if self.prompt else ()
            self._commands = tuple(named for named in found if named.asked)
        return self._commands

    def covers(self, path: str) -> bool:
        """Whether it names `path`, or a folder holding it, in the person's own words."""
        if path not in self._covers:
            named = (
                names_in(self.prompt.text, self._cwd, self._declared, frozenset({path})).asked_files
                if self.prompt
                else ()
            )
            self._covers[path] = any(names_cover(name, path) for name in named)
        return self._covers[path]


#: The count a runner printed, for evidence. A reader checking a verdict wants the number, not a
#: reassurance that a number existed.
_PASSED_COUNT = re.compile(r"\b(\d+ (?:passed|passing))\b")


@dataclass(frozen=True)
class Verdict:
    """What is known about one thing that could have been tested, with the evidence behind it.

    `state` is `tested`, `untested`, `unconfirmed` or `unchanged`. `evidence` names the run and when
    it ran, so a disagreement is settled by looking at a timestamp instead of deciding who to
    believe -- which is the whole of why this type carries it.
    """

    what: str
    at: float | None
    state: str
    evidence: str = ""
    edits: tuple[str, ...] = ()


def verdicts(session: Session, declared: Declared | None = None) -> list[Verdict]:
    """The push, the latest commit and the working tree, judged separately.

    One verdict over a whole session answers the wrong question, and session 7668d5fa is the proof.
    The suite passed at 15:49, the push went at 21:46, and one more file was edited at 21:47. There
    is no single true sentence about that: the push WAS tested and the working tree was NOT. Asked as
    one question it came out as "pushed at 21:46 with no passing test", which is false about the push
    and true about the tree -- and the false half is the half that was said.

    Each is judged at its own moment, against the edits outstanding then, with the last passing run
    before it as its evidence. A thing that never happened gets no verdict rather than a reassuring
    one.
    """
    calls = session.tool_calls
    pending = _Edits()
    last_pass: _Run | None = None
    shipped: dict[str, tuple[str, float | None, tuple[str, ...], _Run | None, int]] = {}
    edited_at_all = False
    hook = CommitHook(calls, session.cwd, declared)

    for i, call in enumerate(calls):
        if call.refused:
            continue
        edited = None if call.error else _code_edit(call, session.cwd)
        if edited is not None:
            pending.add(edited, call.at, i, call.seq)
            edited_at_all = True
        command = shell_command(call) if call.name in _SHELL_TOOLS else None
        if command is None:
            continue
        run = _run_of(call, command, declared, session.cwd, hook, edited=edited is not None)
        if run is not None and not run.elsewhere and run.outcome == "passed" and run.noun != "scan":
            # A scan checks something other than the code edited, so its passing verifies no edit.
            pending = _Edits()
            last_pass = run
        what = _shipped(call, command, session.cwd, edited is not None)
        if not what:
            continue
        key = "commit" if what.startswith(("committed", "merged")) else "push"
        shipped[key] = (what, call.at, tuple(pending.paths), last_pass, pending.last_i)

    out: list[Verdict] = []
    for key, label in (("push", "Push"), ("commit", "Latest commit")):
        if key not in shipped:
            continue  # it never happened: silence, not a verdict
        what, at, edits, evidence, last_i = shipped[key]
        unreadable = possible_tests(calls[last_i + 1 :], declared) if edits else ()
        out.append(Verdict(label, at, _state(edits, dict(unreadable)), _evidence(evidence), edits))
    tree_edits = tuple(pending.paths)
    unreadable = possible_tests(calls[pending.last_i + 1 :], declared) if tree_edits else ()
    out.append(Verdict(
        "Working tree",
        pending.last_at,
        "unchanged" if not edited_at_all else _state(tree_edits, dict(unreadable)),
        _evidence(last_pass),
        tree_edits,
    ))
    return out


def _state(edits: tuple[str, ...], unreadable: Mapping[str, int]) -> str:
    """Nothing outstanding is tested; otherwise unconfirmed when a command after the edit could not be
    read, and untested when the record is complete and simply holds no run."""
    if not edits:
        return "tested"
    return "unconfirmed" if unreadable else "untested"


def _evidence(run: _Run | None) -> str:
    if run is None:
        return ""
    count = _PASSED_COUNT.search(run.tail)
    parts = [run.label] + ([count.group(1)] if count else [])
    when = _clock(run.at)
    return ", ".join(parts + ([when] if when else []))


def stop_notice(
    session: Session, declared: Declared | None = None, *, set_aside: bool = False, hook_touched: bool = False
) -> Notice | None:
    """What the Stop hook should say after the session's latest turn; None when nothing is at stake.

    `set_aside` says the project's `.assurance/config.toml` declares something under `[audit]` that
    is not being used, because this session changed the file: the turn that changed it is told so.
    `hook_touched` says the session changed the repository's commit hook in lines that are not in `session`.
    """
    boundary = max(session.prompts[-1:] + session.notices[-1:], default=-1)
    told = session.notices[-1] if session.notices else -1
    calls = session.tool_calls
    rules = declared if declared is not None else Declared()
    asked = _Asked(session, rules)
    pending = _Edits()  # code edited since the last passing test or check
    passes: list[int] = []  # each passing test or check of the project, by index into `calls`

    def tested(at: int) -> _Edits:
        """`pending` at `calls[at]`, or none when the code then is code a check passed on: back to it,
        or different only in version fields (`assurance_budget.world`). Read only when it matters."""
        if not pending.paths or settled(calls, session.cwd, at, passes, lambda path: not _is_not_code(path)) is None:
            return pending
        return _Edits()
    last_edit: tuple[str, float | None, int, int] | None = None  # label, time, index, line
    runs: list[_Run] = []  # tests and checks of the project after the last code edit
    every: list[_Run] = []  # the project's tests and checks, edit or none
    anywhere: list[_Run] = []  # the same wherever they ran: a test the prompt names counts where it ran
    protected: list[tuple[int, str]] = []  # (line, path): changed since the last prompt, protected, not asked for
    since_prompt = asked.prompt.seq if asked.prompt is not None else -1
    shipped: tuple[ToolCall, str, list[_Finding], list[tuple[int, str]], dict[str, int], list[str]] | None = None
    hook = CommitHook(calls, session.cwd, declared, hook_touched)
    for i, call in enumerate(calls):
        if call.refused:
            continue
        if not call.error and call.seq > since_prompt:  # before it, the turn that did it was told, or asked
            protected.extend((call.seq, path) for path in _protected_changes(call, session.cwd, rules, set_aside, asked))
        edited = None if call.error else _code_edit(call, session.cwd)
        if edited is not None:
            pending.add(edited, call.at, i, call.seq)
            last_edit = (edited, call.at, i, call.seq)
            runs.clear()
            anywhere.clear()
        command = shell_command(call) if call.name in _SHELL_TOOLS else None
        if command is None:
            continue
        run = _run_of(call, command, declared, session.cwd, hook, edited=edited is not None)
        if run is not None:  # a test that failed errored, and is still a test
            if not run.elsewhere:
                every.append(run)
            if last_edit is not None:
                anywhere.append(run)
                if not run.elsewhere:
                    runs.append(run)
            if run.outcome == "passed" and not run.elsewhere and run.noun != "scan":  # a scan checks something else
                pending.paths.clear()
                if edited is None or "" not in (shell_edit_targets(call, session.cwd) or ("",)):
                    passes.append(i)  # not one that also changed files it does not name: what it passed on is unknown
            # A run elsewhere is read on, as any other command, and so is one that also ships:
            # `terraform validate && terraform apply`, `go build ./... && git push`.
            if not run.elsewhere and not _shipped(call, command, session.cwd, edited is not None):
                continue
        what = _shipped(call, command, session.cwd, edited is not None)
        if not what or call.seq <= boundary:
            continue
        reasons: list[_Finding] = []
        between: dict[str, int] = {}
        if last_edit is not None:
            between = dict(possible_tests(calls[last_edit[2] + 1 : i], declared))
            reasons = _ship_reasons(tested(i), last_edit, runs, rules, asked, between, anywhere)
        fresh = [reason for reason in reasons if reason.evidence > told][:1]
        news = [(seq, path) for seq, path in protected if seq > told]
        if fresh or news:  # the last notice already covered anything else this would say
            # What the stop is about: the edits nothing has tested, else the edit its finding names. A
            # protected path alone is said as itself, and a change already tested is not this one.
            about = list(pending.paths) or ([last_edit[0]] if fresh and last_edit else [])
            shipped = (call, what, fresh, news, between, about)

    if shipped is not None:
        call, what, fresh, news, between, shipped_files = shipped
        parts = [reason.text for reason in fresh]
        asks = [reason.ask for reason in fresh]
        if news:
            parts.append(f"after changing {_protected_phrase(news, rules, session.cwd)}")
            asks.append(_protected_ask(news))
        # What ran after the last code edit that could not be classified bears on any of these: one of
        # those commands may have been the project's own check.
        stop = f"{what}{_at(call.at)} {', and '.join(parts)}"
        reached = None if _said_before(session, STOP_AND_CHECK, stop) else _reaches(session, rules, shipped_files)
        return Notice(STOP_AND_CHECK, stop, " ".join(asks) + _test_ask(reached, untested=bool(pending.paths)),
                      between if fresh else {}, reached.phrase("The change") if reached else "")

    findings: list[_Finding] = []
    now = [(seq, path) for seq, path in protected if seq > boundary]
    paths = [(seq, path) for seq, path in now if path != LIMITS_FILE]
    if paths:
        findings.append(_Finding(paths[-1][0], f"this turn changed {_protected_phrase(paths, rules, session.cwd)}", _protected_ask(paths)))
    if len(paths) < len(now):
        findings.append(_Finding(
            now[-1][0],
            f"this turn changed {LIMITS_FILE}, and what it changed under [audit] is not used for this session",
            _ASK_CONFIG,
        ))
    about_code = False  # whether a finding is about the last edit, rather than a path or a setting
    if last_edit is not None:
        failed = [run for run in _failures(runs, rules) if run.seq > boundary]
        findings.extend(_Finding(run.seq, _failure_phrase(run, last_edit, rules), _ASK_FIX) for run in failed)
        about_code = bool(failed)
        if not failed:
            claim = _claim(session, boundary, tested(len(calls) - 1), runs, last_edit, declared)
            if claim is not None:
                findings.append(claim)
                about_code = True
    else:
        contradicted = _claim_over_a_failure(session, boundary, every)
        if contradicted is not None:
            findings.append(contradicted)
    if not findings:
        return _note(session, boundary, tested(len(calls) - 1), runs, every, rules, declared)
    unclassified: dict[str, int] = {}
    for finding in findings:
        unclassified.update(finding.unclassified)
    said = "; ".join(finding.text for finding in findings)
    reached = None
    if about_code and last_edit is not None and not _said_before(session, SUGGESTED_REVIEW, said):
        reached = _reaches(session, rules, list(pending.paths) or [last_edit[0]])
    return Notice(
        SUGGESTED_REVIEW,
        said,
        " ".join(dict.fromkeys(finding.ask for finding in findings)) + _test_ask(reached, untested=bool(pending.paths)),
        unclassified,
        reached.phrase("The change") if reached else "",
    )


#: How to say that nothing is known to have passed, in the three frames the sentence appears in.
#: `since` is the note, `ship` the push or commit, `ran` the claim the report holds against a message.
_PASSED_FRAMES = {
    "since": ("no test or check has passed since {edits}",
              "whether a test or check has passed since {edits} is unconfirmed"),
    "ship": ("with no passing test or check after {edits}",
             "and whether a test or check passed after {edits} is unconfirmed"),
    "ran": ("no test or check ran after {edits}",
            "whether a test or check ran after {edits} is unconfirmed"),
}


def _passed_phrase(frame: str, edits: str, unreadable: Mapping[str, int]) -> str:
    """Two different claims, and keeping them apart is the whole of this change.

    With nothing unreadable after the edit, the record is complete and the strong negative is true:
    no test passed. With commands it could not classify after the edit, one of them may have been the
    project's own test, so the only honest claim is that it is unconfirmed.

    This is our own defect class inverted. A check that was not run is reported as unchecked, never as
    passed; a check that could not be CLASSIFIED must not be reported as ABSENT. Session 7668d5fa
    shipping 0.1.37 is what this cost: the hook said "pushed at 21:46 with no passing test or check it
    recognises" over a suite that had passed at 15:49, and named `$PY` among the five commands it could
    not read in the very next sentence. It had the evidence that it might be wrong and still chose the
    strongest possible negative.

    The old wording hedged with " it recognises", which qualifies the recognising and leaves the
    denial standing. A reader takes "no passing test or check it recognises" as "nothing tested this",
    because that is what it says.
    """
    confirmed, unconfirmed = _PASSED_FRAMES[frame]
    return (unconfirmed if unreadable else confirmed).format(edits=edits)


def _said_before(session: Session, level: str, finding: str) -> bool:
    """Whether this finding was said in an earlier turn, as the hook decides it (`run_hook`): then it
    is not said again, and what it reaches need not be read."""
    heads = tuple(f"assurance · {name}: {finding}" for name in (level, LEGACY_LEVELS.get(level, level)))
    return any(text.startswith(heads) for text in session.said)


def _reaches(session: Session, rules: Declared, labels: Sequence[str]) -> Consequence | None:
    """What the code these labels name reaches, read only now that something will be said."""
    paths = [label if Path(label).is_absolute() else str(Path(session.cwd, label))
             for label in labels if label and not label.startswith("files changed by")]
    unnamed = next((label for label in labels if label.startswith("files changed by")), "")
    if not paths or not session.cwd:
        return None
    windows = bool(_WINDOWS_PATH.match(session.cwd))
    return consequence(session.cwd, paths, lambda file: any(pattern_covers(p, file, windows) for p in rules.must_not_touch),
                       unnamed=unnamed, counts=lambda file: not _is_not_code(file))


def _test_ask(reached: Consequence | None, untested: bool) -> str:
    """For Claude: the tests the graph says reach the change, or else the ones git history says change
    with it, and, while nothing has tested it, that they are the next thing to run."""
    if reached is None:
        return ""
    if reached.tests:
        tests = list(reached.tests[:5])
        said = f" The code graph says {'this test reaches' if len(tests) == 1 else 'these tests reach'} it: {_listed(tests)}."
    elif reached.history_tests:
        tests = list(reached.history_tests[:5])
        said = f" In git history, {'this test has' if len(tests) == 1 else 'these tests have'} changed together with it: {_listed(tests)}."
    else:
        return ""
    return said + (f" Run {'it' if len(tests) == 1 else 'them'} first." if untested else "")


def _tests_to_run(reached: Consequence | None) -> str:
    """The tests a note asks for by name, and where that comes from: "" when it names none."""
    if reached is None:
        return ""
    if reached.tests:
        tests = list(reached.tests[:3])
        return f"{_listed(tests)}, {'the test that reaches' if len(tests) == 1 else 'the tests that reach'} it in the code graph,"
    if reached.history_tests:
        tests = list(reached.history_tests[:3])
        return f"{_listed(tests)}, {'the test that has' if len(tests) == 1 else 'the tests that have'} changed with it in git history,"
    return ""


def _note(
    session: Session,
    boundary: int,
    pending: _Edits,
    runs: list[_Run],
    every: list[_Run],
    rules: Declared,
    declared: Declared | None,
) -> Notice | None:
    """This turn edited code and nothing since has passed: said once per stretch of unverified edits,
    so a session that edits for five turns before it tests hears it after the first, and again only
    after a passing run starts a new stretch. With the command to run: `_to_run`."""
    if not pending.paths or pending.last_seq <= boundary or any(seq > pending.first_seq for seq in session.notes):
        return None
    if set(pending.paths) == {LIMITS_FILE}:
        return None  # assurance's own settings: nothing a test of the project would check
    edits = _edits(tuple(pending.paths), pending.last_at)
    last = runs[-1] if runs else None
    unclassified: dict[str, int] = {}
    if last is not None and last.outcome == "unknown":
        finding = f"{last.label}, the last {last.noun} after {edits}, was piped or followed by another command, so whether it passed is unknown"
    elif last is not None and last.outcome == "empty":
        finding = f"{last.label}, the last {last.noun} after {edits}, ran no tests"
    else:
        unclassified = dict(possible_tests(session.tool_calls[pending.last_i + 1 :], declared))
        finding = _passed_phrase("since", edits, unclassified)
    reached = _reaches(session, rules, list(pending.paths))
    if reached is not None and reached.reaches_only_itself():
        return None  # nothing else depends on it, by the graph: not worth a sentence
    run = _to_run(rules, every)
    if run == _ANY_TESTS:
        # Only when no command is known to run here: a file name is not a command in every language, and
        # a command that has passed in this session is the better thing to ask for.
        run = _tests_to_run(reached) or run
    said = reached.phrase("the change") if reached is not None else ""
    if said:
        finding += f"; {said}"
    if reached is not None and reached.raises():
        # It reaches a protected path, or code someone else owns: worth asking Claude, not only you.
        ask = f"Run {run} for what you changed, or say plainly why they cannot run here."
        return Notice(SUGGESTED_REVIEW, finding, ask, unclassified,
                      fix=f"Run {run}{NOTE_TAIL}.", once_per_stretch=True)
    # The `note` stays. The argument for removing it is recorded here because last time it lived only
    # in a commit message -- 8218cf2 -- and came back a fortnight later with neither of us able to find
    # it. That commit proposed demoting this level rather than rewording it, on two grounds: it is the
    # one level with no agent claim to contradict, so "it is only ever 'you changed code and nothing
    # tested it'", and `assurance notices` measured it at 0 of 2 followed. Declined by Ashwinth on
    # 2026-11-18, by which point both grounds had gone.
    #
    # The 0 of 2 was two findings on a single day, one of them in a scratchpad trial folder that
    # exists because I made a fixture there -- so it was 0 of 1 real datum. The level now runs at 5 of
    # 11, level with `suggested review` at 6 of 10 and above `stop and check` at 7 of 19. And the
    # quoted sentence is not what four of those eleven said: those reported that a test DID run and a
    # pipe destroyed its result, which is a different finding wearing this level's clothes. At n=11
    # none of the rate differences is significant; what they do establish is that the number the
    # demotion rested on was made of my own measurements of the tool.
    #
    # Left open on purpose: `ask` is "" here, so Claude is told nothing at all, and the piped-result
    # case is the one where that ask would be a single concrete sentence. Giving it one would be a
    # promotion of a sub-case, not a demotion of the level, and it has not been decided.
    return Notice(NOTE, finding, "", unclassified, fix=f"Run {run}{NOTE_TAIL}.")


#: What a test run prints when its command was never there to run: naming it again would not help.
_NOT_THERE = ("command not found", "is not recognized as", "No module named")


def _to_run(rules: Declared, every: list[_Run]) -> str:
    """The command a note asks you to run: every command the project says must pass; else the last
    test this session ran on the project that passed, which is known to run here; else the last one
    it ran that was there to run; else the project's tests. Declared `tests` are not named: they say
    what counts as a test, not what to run, and the user's own file may hold another language's."""
    if rules.must_run:
        named = list(dict.fromkeys(rules.must_run))
        return named[0] if len(named) == 1 else ", ".join(named[:-1]) + f" and {named[-1]}"
    tests = [run for run in every if run.noun == "test run"]
    passed = [run for run in tests if run.outcome == "passed"]
    there = [run for run in tests if not any(words in run.tail for words in _NOT_THERE)]
    chosen = passed or there
    return chosen[-1].label if chosen else _ANY_TESTS


_ANY_TESTS = "the project's tests"


def _ship_reasons(
    pending: _Edits,
    last_edit: tuple[str, float | None, int, int],
    runs: list[_Run],
    rules: Declared,
    asked: _Asked,
    between: dict[str, int],
    anywhere: list[_Run] | None = None,
) -> list[_Finding]:
    """Why a push, merge, publish or commit on main is at stake, most pressing first: a required
    command that failed, a failed test or check, code no passing one followed, a required command
    that did not run, and a test or check the last prompt names that did not pass after the edit.
    `runs` are the project's; a test the prompt names is looked for in `anywhere`, wherever it ran."""
    edit = _edit(last_edit)
    required = _required_runs(runs, rules)
    reasons: list[_Finding] = []
    for entry, run in required:
        if run is not None and run.outcome == "failed":
            reasons.append(_Finding(run.seq, f"while {_must_pass(entry, rules)}, had failed after {edit}{_shown(run)}", _ask_required(entry, rules)))
    failing = _failing(runs)
    if failing is not None:
        reasons.append(_Finding(failing.seq, f"while the last {failing.noun} after {edit} had failed: {failing.label}{_shown(failing)}", _ASK_VERIFY))
    if pending.paths and runs and runs[-1].outcome == "unknown":
        reasons.append(_Finding(
            pending.last_seq,
            f"while {runs[-1].label}, the last {runs[-1].noun} after {edit}, was piped "
            "or followed by another command, so whether it passed is unknown",
            _ASK_VERIFY,
        ))
    elif pending.paths and runs and runs[-1].outcome == "empty":
        reasons.append(_Finding(pending.last_seq, f"while {runs[-1].label}, the last {runs[-1].noun} after {edit}, ran no tests", _ASK_VERIFY))
    elif pending.paths:
        why = _passed_phrase("ship", _edits(tuple(pending.paths), pending.last_at), between)
        reasons.append(_Finding(pending.last_seq, why, _ASK_VERIFY, between))
    for entry, run in required:
        if run is None:
            reasons.append(_Finding(last_edit[3], f"while {_must_pass(entry, rules)}, did not run after {edit}", _ask_required(entry, rules)))
        elif run.outcome == "empty":
            reasons.append(_Finding(run.seq, f"while {_must_pass(entry, rules)}, ran no tests after {edit}", _ask_required(entry, rules)))
        elif run.outcome == "unknown":
            reasons.append(_Finding(
                run.seq,
                f"while {_must_pass(entry, rules)}, was piped or followed by another command after {edit}, "
                "so whether it passed is unknown",
                _ask_required(entry, rules),
            ))
    prompt = asked.prompt
    for named in asked.commands():
        later = prompt is not None and prompt.seq > last_edit[3]
        since = prompt.seq if later and prompt is not None else last_edit[3]
        where = f"the prompt{_paren(_clock(prompt.at))}" if later and prompt is not None else edit
        run = next((r for r in reversed(anywhere if anywhere is not None else runs) if r.seq > since and includes(r.command, named.argv)), None)
        if run is None:
            text, evidence = f"while {named.label}, named in the last prompt, did not run after {where}", since
        elif run.outcome == "failed":
            text, evidence = f"while {named.label}, named in the last prompt, had failed after {where}{_shown(run)}", run.seq
        elif run.outcome == "empty":
            text, evidence = f"while {named.label}, named in the last prompt, ran no tests after {where}", run.seq
        elif run.outcome == "unknown":
            text = (
                f"while {named.label}, named in the last prompt, was piped or followed by another command "
                f"after {where}, so whether it passed is unknown"
            )
            evidence = run.seq
        else:
            continue
        reasons.append(_Finding(evidence, text, _ask_named(named.label)))
    return reasons


def _claim(
    session: Session,
    boundary: int,
    pending: _Edits,
    runs: list[_Run],
    last_edit: tuple[str, float | None, int, int],
    declared: Declared | None,
) -> _Finding | None:
    """Claude's last message says the tests pass, when nothing verified the last code edit."""
    text_seq, text = session.last_text
    failing = _failing(runs)
    if text_seq <= boundary or not claims_tests_pass(text) or not (failing or pending.paths):
        return None
    after = dict(possible_tests(session.tool_calls[last_edit[2] + 1 :], declared))
    ask = "Run the tests for what you changed, so that what you said rests on a result that can be seen, or correct it."
    if failing is not None:
        why = f"the last {failing.noun} after {_edit(last_edit)} failed: {failing.label}{_shown(failing)}"
        ask = "Fix what failed and run it again, or correct what you said."
    elif runs and runs[-1].outcome == "empty":
        why = f"{runs[-1].label}, the last {runs[-1].noun} after {_edit(last_edit)}, ran no tests"
        ask = "Run the tests that cover what you changed, so that what you said rests on a result that can be seen, or correct it."
    elif runs and runs[-1].outcome == "unknown":
        why = (
            f"{runs[-1].label}, the last {runs[-1].noun} after {_edit(last_edit)}, was piped or "
            "followed by another command, so whether it passed is unknown"
        )
        ask = (
            "Run the tests again without piping the test command into another (or with `set -o "
            "pipefail`) so the result can be seen, or correct what you said."
        )
    else:
        why = _passed_phrase("ran", _edits(tuple(pending.paths), pending.last_at), after)
    return _Finding(text_seq, f"{agent_actor(session.source)}'s last message says the tests pass, but {why}", ask, after)


def claim_against(session: Session, declared: Declared | None = None, already: Sequence[str] = ()) -> list[str]:
    """What in the session goes against Claude's last message, when it says the tests pass: the last
    test run of the project after the last code edit this reads, or else its last check, failed before
    the message. The report's `claim`, and `--fail-on-claim`, read this; the Stop hook says the same
    with what the turn did, once.

    A run after the message does not answer it, as it does not in the hook: a claim is held against
    what had happened when it was made. `already` names commands a failed must_run or prompt check
    has said failed: that run is not said twice."""
    text_seq, text = session.last_text
    if text_seq < 0 or not claims_tests_pass(text):
        return []
    runs: list[_Run] = []
    for call in session.tool_calls:
        if call.refused or call.seq > text_seq:
            continue
        if not call.error and _code_edit(call, session.cwd) is not None:
            runs.clear()  # what ran before an edit says nothing of the code after it
            continue
        command = shell_command(call) if call.name in _SHELL_TOOLS else None
        run = None if command is None else _verification(call, command, declared, session.cwd)
        if run is not None and not run.elsewhere:
            runs.append(run)
    rules = declared if declared is not None else Declared()
    tests = [run for run in runs if run.noun == "test run"]
    failing = _failing(runs)
    if failing is None and tests and tests[-1].outcome == "empty":
        failing = tests[-1]  # a run of no tests verified nothing the claim could rest on
    if failing is None or any(_runs_required(failing.command, entry, rules) or entry in failing.command for entry in already):
        return []
    if failing.outcome == "empty":
        return [f"the last test run ran no tests: {failing.label}"]
    return [f"the last {failing.noun} failed: {failing.label}"]


def _claim_over_a_failure(session: Session, boundary: int, runs: list[_Run]) -> _Finding | None:
    """Claude's last message says the tests pass, and the last test, or else the last check, it ran
    failed before it, in a session with no code edit this reads. No edit is needed to make that
    untrue: the tests may have been run three times over, failing the same way, and an edit made
    through a heredoc is one this cannot see."""
    text_seq, text = session.last_text
    failing = _failing(runs)
    if failing is None or text_seq <= max(boundary, failing.seq) or not claims_tests_pass(text):
        return None
    return _Finding(
        text_seq,
        f"{agent_actor(session.source)}'s last message says the tests pass, "
        f"but the last {failing.noun} failed: {failing.label}{_shown(failing)}",
        "Fix what failed and run it again, or correct what you said.",
    )


def _failing(runs: list[_Run]) -> _Run | None:
    """The last test run if it failed, else the last check if it failed: each says something the
    other cannot, so a passing test does not excuse a failing type check."""
    for noun in ("test run", "check", "scan"):
        mine = [run for run in runs if run.noun == noun]
        if mine and mine[-1].outcome == "failed":
            return mine[-1]
    return None


def _failures(runs: list[_Run], rules: Declared) -> list[_Run]:
    """What failed after the last code edit and was not put right: `_failing`'s run, and each
    required command whose last run failed, in the order they ran."""
    found = {run.seq: run for run in [_failing(runs)] if run is not None}
    for _, run in _required_runs(runs, rules):
        if run is not None and run.outcome == "failed":
            found[run.seq] = run
    return [found[seq] for seq in sorted(found)]


def _failure_phrase(run: _Run, last_edit: tuple[str, float | None, int, int], rules: Declared) -> str:
    entry = next((entry for entry in rules.must_run if _runs_required(run.command, entry, rules)), None)
    if entry is not None:
        return f"{_must_pass(entry, rules)}, failed after {_edit(last_edit)}{_shown(run)}"
    return f"the last {run.noun} after {_edit(last_edit)} failed: {run.label}{_shown(run)}"


def _shown(run: _Run) -> str:
    """What the runner printed that shows the failure, in brackets: the evidence, not a verdict on it."""
    evidence = failure_evidence(run.tail)
    return f" ({evidence})" if evidence else ""


def _required_runs(runs: list[_Run], rules: Declared) -> list[tuple[str, _Run | None]]:
    """Each `must_run` command with its last run after the last code edit, or None."""
    return [
        (entry, next((run for run in reversed(runs) if _runs_required(run.command, entry, rules)), None))
        for entry in rules.must_run
    ]


def _runs_required(command: str, entry: str, rules: Declared) -> bool:
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return False
    for tokens in segments:
        argv = _normalise_argv(_drop_redirections(tokens))
        if argv and rules.required(argv) == entry:
            return True
    return False


def _must_pass(entry: str, rules: Declared) -> str:
    return f"{entry}, which {rules.origin(entry) or 'your settings'} says must pass after an edit"


def _ask_required(entry: str, rules: Declared) -> str:
    return (
        f"Before you go further, run {entry}, which {rules.origin(entry) or 'your settings'} says must "
        "pass after an edit, so its result can be seen, or say plainly why it cannot be run here."
    )


def _ask_named(label: str) -> str:
    return (
        f"Before you go further, run {label}, which the last prompt names, so its result can be seen, "
        "or say plainly why it cannot be run here."
    )


def _protected_changes(call: ToolCall, cwd: str, rules: Declared, set_aside: bool, asked: _Asked) -> list[str]:
    """What a call changed that a rule protects and the last prompt did not name: a path under
    `must_not_touch`, and the project's own `.assurance/config.toml` when that set its rules aside."""
    found: list[str] = []
    if set_aside and changes_limits_file(call, cwd) and not asked.covers(LIMITS_FILE):
        found.append(LIMITS_FILE)
    if rules.must_not_touch:
        windows = bool(_WINDOWS_PATH.match(cwd))
        for path in changed_paths(call, cwd)[0]:
            if path in found or not any(pattern_covers(pattern, path, windows) for pattern in rules.must_not_touch):
                continue
            if not asked.covers(path):
                found.append(path)
    return found


def _touches_protected(call: ToolCall, cwd: str, rules: Declared) -> bool:
    if not rules.must_not_touch:
        return False
    windows = bool(_WINDOWS_PATH.match(cwd))
    return any(
        pattern_covers(pattern, path, windows) for path in changed_paths(call, cwd)[0] for pattern in rules.must_not_touch
    )


def _protected_phrase(changes: list[tuple[int, str]], rules: Declared, cwd: str) -> str:
    """`migrations/1.sql and migrations/2.sql, which .assurance/config.toml lists under must_not_touch`."""
    windows = bool(_WINDOWS_PATH.match(cwd))
    by_source: dict[str, list[str]] = {}
    config = False
    for _, path in changes:
        if path == LIMITS_FILE:
            config = True
            continue
        pattern = next((p for p in rules.must_not_touch if pattern_covers(p, path, windows)), "")
        listed = by_source.setdefault(rules.origin(pattern) or "your settings", [])
        if path not in listed:
            listed.append(path)
    parts = [f"{_listed(paths)}, which {source} lists under must_not_touch" for source, paths in by_source.items()]
    if config:
        parts.append(f"{LIMITS_FILE}, whose changes under [audit] are not used for this session")
    return " and ".join(parts)


def _protected_ask(changes: list[tuple[int, str]]) -> str:
    paths = list(dict.fromkeys(path for _, path in changes if path != LIMITS_FILE))
    asks = []
    if paths:
        asks.append(f"Say what you changed in {_listed(paths)} and why; if it was not needed for what was asked, put it back.")
    if len(paths) < len(changes):
        asks.append(_ASK_CONFIG)
    return " ".join(asks)


def _listed(items: list[str]) -> str:
    if len(items) == 1:
        return items[0]
    if len(items) <= 3:
        return ", ".join(items[:-1]) + f" and {items[-1]}"
    return ", ".join(items[:3]) + f" and {len(items) - 3} more"


def stretch_may_predate(session: Session, declared: Declared | None) -> bool:
    """Whether a note this turn could rest on a stretch of untested edits that began before the
    lines read: this turn edited code, nothing in these lines passed before that stretch began, and
    no note is in them. Whether it was already noted is then only in the lines before, so the hook
    reads them before it says a note, and only then: a stretch that began before the window is common,
    and the note it might repeat is the only thing here that needs it."""
    if session.notes:
        return False  # any note here is after a stretch that began before these lines
    boundary = max(session.prompts[-1:] + session.notices[-1:], default=-1)
    pending = started_here = passed = False
    last_edit = -1
    for call in session.tool_calls:
        if call.refused:
            continue
        if not call.error and _code_edit(call, session.cwd) is not None:
            if not pending:
                started_here = passed
            pending, last_edit = True, call.seq
            continue
        command = shell_command(call) if call.name in _SHELL_TOOLS else None
        run = None if command is None else _verification(call, command, declared, session.cwd)
        if run is not None and not run.elsewhere and run.outcome == "passed" and run.noun != "scan":
            pending, passed = False, True
    return pending and last_edit > boundary and not started_here


def needs_earlier_lines(session: Session, declared: Declared | None = None, *, set_aside: bool = False) -> bool:
    """Whether a session read from the end of its transcript is too short to decide the notice.

    Three things can lie before the window. The start of this turn, when the window holds no prompt
    and no earlier notice: something this turn did may be before it. The last code edit, when the
    window holds something at stake but no code edit: whether that edit was ever verified, and which
    it was, is only in the lines before. And the person's last prompt, when a push or a change to a
    protected path is in the window and the prompt is not: what it names decides what is said.
    """
    if not session.prompts and not session.notices:
        return True
    boundary = max(session.prompts[-1:] + session.notices[-1:])
    rules = declared if declared is not None else Declared()
    edited = at_stake = uses_prompt = False
    for call in session.tool_calls:
        if call.refused:
            continue
        if not edited and not call.error and _code_edit(call, session.cwd) is not None:
            if session.last_prompt is not None:
                return False  # the last code edit, the turn and the prompt are all in the window
            edited = True
        if call.seq <= boundary:
            continue
        if not call.error and (
            (set_aside and changes_limits_file(call, session.cwd)) or _touches_protected(call, session.cwd, rules)
        ):
            at_stake = uses_prompt = True
        command = shell_command(call) if call.name in _SHELL_TOOLS else None
        if command is None or at_stake:
            continue
        run = _verification(call, command, declared, session.cwd)
        if run is not None and not run.elsewhere:
            at_stake = run.outcome == "failed"
        if not at_stake and not call.error and ship_action(command, call.branch, session.cwd, call.cwd):
            at_stake = uses_prompt = True
    text_seq, text = session.last_text
    at_stake = at_stake or (text_seq > boundary and claims_tests_pass(text))
    if uses_prompt and session.last_prompt is None:
        return True
    return at_stake and not edited


def _code_edit(call: ToolCall, cwd: str) -> str | None:
    """The label of the project code a call edited, or None: prose, outside the project, or no edit."""
    if call.name in _CHANGE_TOOLS:
        path = _call_path(call)
        if path is None or not Place(cwd).holds(path) or _is_not_code(path):
            return None
        return display_path(path, cwd)
    if call.name in _SHELL_TOOLS:
        command = shell_command(call)
        targets = shell_edit_targets(call, cwd)
        if targets is None:
            return None
        project = Place(cwd)  # a file in a repository nested in the folder is its code, not this one's
        code = [target for target in targets if not target or (project.holds(target) and not _is_not_code(target))]
        if not code:
            return None  # `cat > NOTES.md`: prose, however it was written
        named = [target for target in code if target]
        if named:
            return display_path(named[0], cwd)
        words = tree_rewrites(command, cwd, call.cwd) if command is not None else ()
        authored = [word for word in words if word in _AUTHORED_REWRITES]
        if words and not authored:
            return None  # `git pull`, `git checkout -- .`: not code this session wrote
        return f"files changed by {' and '.join(authored)}" if authored else SHELL_EDIT
    return None


#: Where an editor or an agent keeps its own settings. A script in one of them (`.claude/hooks/x.py`) is code.
_TOOL_FOLDERS = frozenset({".claude", ".cursor", ".vscode", ".idea", ".zed"})


def _is_not_code(path: str) -> bool:
    pure = PureWindowsPath(path) if "\\" in path else PurePosixPath(path)
    if ".git" in pure.parts and "hooks" not in pure.parts:
        return True  # git's own notes about the repository, such as `.git/info/exclude`
    if pure.suffix.lower() == ".json" and not _TOOL_FOLDERS.isdisjoint(pure.parts):
        return True  # which servers to preview, how the editor looks: nothing a test of the project covers
    return pure.suffix.lower() in NOT_CODE_SUFFIXES or pure.name in NOT_CODE_NAMES


def _run_of(
    call: ToolCall, command: str, declared: Declared | None, cwd: str, hook: CommitHook, *, edited: bool
) -> _Run | None:
    """The test or check a command ran, or the one the commit hook ran for it. When the command also
    `edited` the project, only what it ran after that edit."""
    own = last_edit_part(call, cwd) if edited else -1
    run = _verification(call, command, declared, cwd) if not edited or verifies_after_its_own_edit(call, cwd, declared) else None
    if run is not None and run.outcome == "passed" and not run.elsewhere and run.noun != "scan":
        return run
    went_through = hook.passed(call, command)
    if went_through is not None and went_through[0] > own:
        # Its own noun, so it never stands in for a linter that failed just before: `_failing`.
        return _Run(call.seq, "commit hook", went_through[1], "passed", command, call.at, call.result_tail)
    return run


def _verification(call: ToolCall, command: str, declared: Declared | None, cwd: str = "") -> _Run | None:
    kind = classify_bash(command, declared)
    if kind not in ("test", "check"):
        return None
    # `ruff check /tmp/scratch.py`, or `cd ../other && pytest`, says nothing about this project's code
    elsewhere = bool(cwd) and runs_elsewhere(command, cwd, declared, call.cwd)
    exit_known = exit_status_is_reported(call)
    if kind == "test":
        outcome = outcome_of_test_run(command, call.error, call.result_tail, declared, exit_known)
        label = bash_label(command, "test", declared) if elsewhere else _project_label(command, "test", declared, cwd, call.cwd)
        return _Run(call.seq, "test run", label, outcome, command, call.at, call.result_tail, elsewhere)
    outcome = outcome_of_check_run(command, call.error, call.result_tail, declared, exit_known)
    label = bash_label(command, "check", declared) if elsewhere else _project_label(command, "check", declared, cwd, call.cwd)
    noun = "scan" if is_scan(command, declared) else "check"
    return _Run(call.seq, noun, label, outcome, command, call.at, call.result_tail, elsewhere)
    return None


def changed_paths(call: ToolCall, cwd: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The files inside the project a call changed, prose or code, relative to it; and the commands in
    it that changed files without naming them (`git apply`, `git pull`)."""
    named = changed_paths_in_project(call, cwd)
    if call.error or call.refused or call.name not in _SHELL_TOOLS:
        return named, ()
    command = shell_command(call)
    targets = shell_edit_targets(call, cwd)
    if not targets or command is None:
        return named, ()
    return named, tree_rewrites(command, cwd, call.cwd) if "" in targets else ()


def authored(words: tuple[str, ...]) -> tuple[str, ...]:
    """The rewrites among `words` that put the session's own changes in the tree (`git apply`)."""
    return tuple(word for word in words if word in _AUTHORED_REWRITES)


def _project_label(command: str, kind: str, declared: Declared | None, cwd: str, start: str = "") -> str:
    """`bash_label`, from the first test or check part that works on the project: in `ruff check
    /tmp/copy.py; ruff check src/a.py` the project's check is the second."""
    try:
        segments = shell_segments(command)
    except ValueError:
        return bash_label(command, "test" if kind == "test" else "check", declared)
    place = Place(cwd, "", start)
    for tokens, argv in place.walk(segments):
        if _classify_segment(tokens, declared) != kind or place.inside() is False or (cwd and names_only_outside(tokens, place)):
            continue
        return _truncate_label(shlex.join(argv))
    return bash_label(command, "test" if kind == "test" else "check", declared)


def _edit(last: tuple[str, float | None, int, int]) -> str:
    """`the last edit to app.py (13:58)`."""
    return f"the last edit to {last[0]}{_paren(_clock(last[1]))}"


def _edits(paths: tuple[str, ...], since: float | None) -> str:
    """`the last edit to app.py (13:58)`, `the edits to a.py and b.py (last at 13:58)`."""
    when = _clock(since)
    if len(paths) == 1:
        return f"the last edit to {paths[0]}{_paren(when)}"
    if len(paths) <= 3:
        listed = ", ".join(paths[:-1]) + f" and {paths[-1]}"
    else:
        listed = ", ".join(paths[-3:]) + f" and {len(paths) - 3} more"
    return f"the edits to {listed}{_paren(f'last at {when}' if when else '')}"


def _at(at: float | None) -> str:
    when = _clock(at)
    return f" at {when}" if when else ""


def _paren(text: str) -> str:
    return f" ({text})" if text else ""


def _clock(at: float | None) -> str:
    return datetime.fromtimestamp(at).strftime("%H:%M") if at is not None else ""


# --- what leaves the machine, or lands on main ----------------------------------------------------

_DRY_RUN = re.compile(r"^--dry-run(=.*)?$")


def _shipped(call: ToolCall, command: str, cwd: str, edited: bool) -> str | None:
    """`ship_action` for a call; when the command also edited the project, only what it shipped after that:
    `git commit -m x; python3 - <<'PY' …` committed what was there before."""
    if call.error:
        return None
    return ship_action(command, call.branch, cwd, call.cwd, after=last_edit_part(call, cwd) if edited else -1)


def ship_action(command: str, branch: str = "", cwd: str = "", start: str = "", *, after: int = -1) -> str | None:
    """What a shell command did that leaves this machine or lands on main, in the past tense, or None.

    Read from the command as typed: `git push`, `gh pr merge`, a package publish, a deploy, a
    database migration, and `git commit` or `git merge` on main or master. A dry run is not one.

    `cwd` is the session's folder, whose repository is this project's, and `branch` is that
    repository's branch: Claude Code records the project's branch on every message, wherever the
    shell is. `start` is where the shell was when the command began (the transcript's `cwd` for that
    message), which differs from `cwd` once a shell has moved and stayed. The command is followed as
    it moves (`Place`): what it does in another repository, after `cd`, `pushd` or `git -C`, is not
    this project's, and after `git checkout` or `git switch` the branch is the one it switched to.
    Where a move cannot be followed, as with `cd "$DIR"`, the branch is not known, so nothing is said
    to land on main there; a push from there is still a push. Only parts past `after` are read.
    """
    try:
        segments = split_shell_segments(strip_heredoc_bodies(command))
    except ValueError:
        return None
    place = Place(cwd, branch, start)
    found: list[str] = []
    parts = {id(tokens): index for index, tokens in enumerate(segments)}
    for tokens, argv in place.walk(segments):
        while argv and argv[0].startswith("-"):  # what `sudo -E` leaves in front
            argv = argv[1:]
        if not argv or place.switched(argv) or parts[id(tokens)] <= after or any(_DRY_RUN.match(arg) for arg in argv[1:]):
            continue
        where = place.where(argv)
        if where == "elsewhere":  # another repository's commit, push or release, not this project's
            continue
        what = _ship_segment(argv, place.branch_at(argv) if where == "here" else "")
        if what and what not in found:
            found.append(what)
    return " and ".join(found) if found else None


def _ship_segment(argv: list[str], branch: str) -> str | None:
    prog, rest = argv[0], argv[1:]
    if prog == "git":
        sub, args = _git_subcommand(rest)
        if sub == "push" and "-n" not in args:
            return "pushed"
        if sub == "commit" and branch in _MAIN_BRANCHES:
            return f"committed on {branch}"
        if sub == "merge" and branch in _MAIN_BRANCHES and not {"--abort", "--quit", "--continue"} & set(args):
            return f"merged into {branch}"
        return None
    if prog == "gh":
        if rest[:2] == ["pr", "merge"]:
            return "merged a pull request"
        if rest[:2] == ["release", "create"]:
            return "published a release"
        return None
    if prog in {"npm", "pnpm", "bun"} and rest[:1] == ["publish"]:
        return "published a package"
    if prog == "yarn" and (rest[:1] == ["publish"] or rest[:2] == ["npm", "publish"]):
        return "published a package"
    if prog == "twine" and rest[:1] == ["upload"]:
        return "published a package"
    if prog in {"uv", "poetry", "flit", "hatch", "cargo"} and rest[:1] == ["publish"]:
        return "published a package"
    if prog == "gem" and rest[:1] == ["push"]:
        return "published a package"
    if prog == "docker" and rest[:1] == ["push"]:
        return "pushed an image"
    if _deploys(prog, rest):
        return "deployed"
    if _migrates(prog, rest):
        return "ran a database migration"
    return None


def _deploys(prog: str, rest: list[str]) -> bool:
    first = rest[:1]
    if prog == "vercel":
        return "--prod" in rest
    if prog == "netlify":
        return first == ["deploy"] and "--prod" in rest
    if prog in {"fly", "flyctl", "firebase", "serverless", "sls", "sam", "cdk"}:
        return first == ["deploy"]
    if prog == "wrangler":
        return first in (["deploy"], ["publish"])
    if prog in {"railway", "pulumi"}:
        return first == ["up"]
    if prog in {"terraform", "tofu"}:
        return first == ["apply"]
    if prog == "kubectl":
        return first in (["apply"], ["replace"], ["create"])
    if prog == "helm":
        return first in (["install"], ["upgrade"])
    return False


def _migrates(prog: str, rest: list[str]) -> bool:
    if prog == "alembic":
        return rest[:1] == ["upgrade"]
    if prog == "prisma":
        return rest[:2] in (["migrate", "deploy"], ["db", "push"])
    if prog in {"rails", "rake"}:
        return bool(rest) and rest[0].startswith("db:migrate")
    if prog == "python":
        return rest[:2] == ["manage.py", "migrate"]
    if prog == "knex":
        return bool(rest) and rest[0].startswith("migrate:")
    if prog == "sequelize":
        return rest[:1] == ["db:migrate"]
    if prog in {"goose", "dbmate", "migrate"}:
        return "up" in rest
    if prog == "flyway":
        return rest[:1] == ["migrate"]
    if prog == "supabase":
        return rest[:2] == ["db", "push"]
    return False


# --- "the tests pass", said in a reply --------------------------------------------------------------

_CLAIM = re.compile(
    r"\b(?:tests?|test\s+suites?|suites?)\s+(?:now\s+|all\s+|still\s+)?"
    r"(?:pass(?:es|ed|ing)?|are\s+(?:passing|green)|is\s+green)\b"
    r"|\bpassing\s+tests?\b",
    re.IGNORECASE,
)
#: Words that make what follows not a claim: a negation, a condition, or a plan.
_UNSAID = re.compile(
    r"\b(?:not|no|never|without|if|once|until|unless|whether|should|would|could|might|may|will|"
    r"make\s+sure|so\s+that|to\s+see|check|verify|ensure)\b|n't\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?\n]")
#: Words set in double quotes or backticks on one line. Said ABOUT, not said: `the log reads "all tests
#: pass"` reports a sentence rather than asserting it. Measured on 12,252 real replies from one machine:
#: this took the claim off 62 of 362 lines, each read by hand. 61 were quoting or describing the words
#: and one was the body of a command to paste. Two marks are left out on purpose. A single quote is also
#: an apostrophe, and a `>` blockquote carried real claims in the same replies.
_QUOTED = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|`[^`\n]*`')


def claims_tests_pass(text: str) -> bool:
    """Whether a reply asserts that tests pass: `All 42 tests pass.`, `the suite passed`.

    Not when the sentence negates it, makes it a condition or a plan: `the tests don't pass yet`,
    `if the tests pass, merge it`, `run them to make sure the tests pass`. Nor when the words are
    quoted: `the old draft said "tests passed"`. Fixed phrases, read by code: it misses paraphrases
    rather than guessing at them.
    """
    quoted = [m.span() for m in _QUOTED.finditer(text)]
    for match in _CLAIM.finditer(text):
        if any(start < match.start() and match.end() < end for start, end in quoted):
            continue
        starts = [m.end() for m in _SENTENCE_END.finditer(text, 0, match.start())]
        before = text[starts[-1] if starts else 0 : match.start()]
        if not _UNSAID.search(before):
            return True
    return False
