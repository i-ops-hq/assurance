"""`assurance audit` — what a Claude Code session, or any agent's run, did, and what could not be classified."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from assurance_core.run_budget import Ceilings, Progress, ProgressWatch, Stalled

from assurance_budget.console import survive_narrow_consoles
from assurance_budget.config import (
    ConfigError,
    limits_for_json,
    load_ceilings,
    learn_command,
    load_declared,
    project_overreach_notes,
)
from assurance_budget.events import LogError
from assurance_budget.decisions import decision_lines, decisions
from assurance_budget.inventory import inventory
from assurance_budget.notice import (
    LEGACY_LEVELS,
    NOTE,
    Notice,
    claim_against,
    claims_tests_pass,
    needs_earlier_lines,
    stop_notice,
    stretch_may_predate,
    verdicts,
)
from assurance_budget.codex import find_latest_codex_session, is_codex, read_codex
from assurance_budget.compaction import repeated_across_compaction
from assurance_budget.otel import TRACE_SOURCE, is_trace, read_trace
from assurance_budget.outcome import outcome, outcome_lines
from assurance_budget.record import RunRecord, is_run_record, model_lines, model_summary, read_run_record
from assurance_budget.commit_hooks import transcript_touches_the_hook
from assurance_budget.project_checks import commands_named, learn_line, run_but_undeclared, undeclared_reason
from assurance_budget.sessions import (
    Declared,
    agent_actor,
    agent_name,
    Session,
    ToolCall,
    after_last_edit,
    bash_kinds_count,
    EarlierSettings,
    earlier_settings,
    changed_manifests,
    classify_bash,
    display_path,
    edited_without_read,
    find_latest_session,
    find_session,
    input_label,
    read_claude_code,
    read_claude_code_tail,
    transcript_changes,
    transcript_has_note,
    unclassified_bash_count,
    unclassified_by_command,
    with_learned,
)

EXIT_OK = 0
EXIT_GATE = 1
EXIT_UNREADABLE = 2

#: `--session current`, and the variable Claude Code sets for every command it runs. Read here rather
#: than written into the command as `$...`: the skill's version of that named a variable that does not
#: exist, a shell turned it into nothing, and every `/assurance:audit` failed. It also means one command
#: works in Bash and in PowerShell, which spell a variable differently.
CURRENT_SESSION = "current"
CURRENT_SESSION_VARIABLE = "CLAUDE_CODE_SESSION_ID"



#: Transcript sources whose harness refuses an edit to a file the model has not read.
_READ_BEFORE_EDIT_ENFORCED = frozenset({"claude-code"})
#: What to call the agent whose session this is, in the report's first line. A source with no entry
#: is named by its own `Session.source`, so a reader added later says what it read without this
#: having to be edited — and never says "Claude Code" over somebody else's transcript.
#: The report's header names the agent from `sessions.agent_name`, the same map the findings use, so
#: the header and the sentences under it can never disagree about whose session this is.


#: How a run record's edits and commands are named in the report, rather than the tool each is read as.
_RECORD_NAMES = {"Bash": "command", "Write": "edit", "Read": "read"}

#: The session `--demo` audits: the same file as examples/audit/sample-session.jsonl in the repo.
SAMPLE_SESSION = Path(__file__).resolve().parent / "data" / "sample-session.jsonl"


def run_hook(stdin_text: str, *, nudge: bool = False) -> int:
    """Claude Code Stop hook. Reads the hook input, audits the transcript, and always exits 0.

    Speaks in proportion to what the turn did (`assurance_budget.notice`), and says a finding once:
    not again in a later turn while the evidence under it is the same. Note: code was edited and no
    test or check has passed since, said once per stretch of such edits with the command to run.
    Suggested review: a test or check after the last code edit failed, a path under
    `must_not_touch` or the project's own settings file changed without the last prompt naming it, or
    Claude's last message says the tests pass when nothing verified the edit, or right after a test
    that failed. Stop and check: code was pushed, merged, published, deployed or committed on main
    while no passing test or check followed it, or while a command the project says must pass, or one
    the last prompt names, had not passed after it. The line you see names the level first; with
    `nudge` Claude is also asked to act on a suggested review or a stop (`additionalContext`), never
    on a note and never twice in one turn (`stop_hook_active`). A hook that cannot read its input says so and lets the session
    end; an audit tool must never be the reason a session breaks.
    """
    try:
        data = json.loads(stdin_text) if stdin_text.strip() else {}
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("transcript_path"), str):
        _hook_print({"systemMessage": "assurance: the Stop hook input had no transcript_path; nothing audited."})
        return EXIT_OK
    try:
        transcript = Path(data["transcript_path"]).expanduser()
        session, whole = read_claude_code_tail(transcript, HOOK_WINDOW)
        # The lines read, sub-agents' included; or every line that names the settings, when they are not all.
        limits, changed = earlier_settings(session.tool_calls, session.cwd), changed_manifests(session)
        if not whole:
            limits, before_changed = transcript_changes(transcript, session.cwd)
            changed = changed | before_changed
        declared, declared_note, set_aside, unread = _hook_declared(session, limits)
        declared = with_learned(declared, _project_dir(session), changed)
        if not whole and needs_earlier_lines(session, declared, set_aside=set_aside):
            session, whole = read_claude_code(transcript), True
        # Asked only when something would be said: a commit may have gone through a hook this session wrote.
        notice = stop_notice(session, declared, set_aside=set_aside)
        if notice is None and not whole and transcript_touches_the_hook(transcript, session.cwd):
            notice = stop_notice(session, declared, set_aside=set_aside, hook_touched=True)
        if notice is not None and (notice.level == NOTE or notice.once_per_stretch) and not whole and stretch_may_predate(session, declared):
            # A note is said once per stretch of untested edits, and this stretch began before the
            # lines read. Whether a note was said before them is looked for, not parsed for: reading a
            # long session whole on every turn costs seconds, and a note kept back is the cheaper
            # mistake than a note said twice.
            if transcript_has_note(transcript):
                notice = None
    except LogError as exc:
        _hook_print({"systemMessage": f"assurance: could not read this session ({exc}); nothing audited."})
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 — a bug in the audit must not become a broken session
        _hook_print({"systemMessage": f"assurance: the audit failed ({type(exc).__name__}: {exc}); nothing audited."})
        return EXIT_OK

    if notice is None:
        if unread and not _told_unreadable(session):
            # Said once, to you and not to Claude, and not as a finding: a settings file it cannot
            # read is not something the turn did, and it must not quiet what later turns say.
            _hook_print({"systemMessage": _end_sentence(f"{SETTINGS_UNREAD}, so what they declare is not used: {unread}")})
        return EXIT_OK
    heads = (_notice_head(notice), _notice_head(notice, LEGACY_LEVELS.get(notice.level, notice.level)))
    if any(text.startswith(heads) for text in session.said):
        # Said already, in an earlier turn. A finding carries its evidence (the edit, the command, the
        # time), so had anything under it changed, the sentence would have, and it would be said again.
        return EXIT_OK
    if "[audit]" in notice.finding:
        declared_note = ""  # the finding says it already
    out: dict[str, Any] = {"systemMessage": _notice_line(notice, declared_note, _project_dir(session))}
    if nudge and notice.ask and not data.get("stop_hook_active"):  # a note asks nothing of Claude
        finding = notice.finding.replace(f"{agent_actor(session.source)}'s last message says", "Your last message says")
        context = f"Assurance audit of this session ({notice.level}): {_end_sentence(finding)}"
        if notice.consequence:
            context += f" {_end_sentence(notice.consequence)}"
        if declared_note:
            context += f" {declared_note}"
        context += f" {notice.ask}"
        if notice.unclassified:
            context += (
                " If one of the commands it could not classify was the project's test or check, "
                "say which one and what it returned instead of running it again."
            )
        out["hookSpecificOutput"] = {"hookEventName": "Stop", "additionalContext": context}
    _hook_print(out)
    return EXIT_OK


def _notice_head(notice: Notice, level: str = "") -> str:
    """The level and the finding: what the line you see opens with, and what says whether it was said."""
    return f"assurance · {level or notice.level}: {_end_sentence(notice.finding)}"


#: Kinds of unclassified command no `[audit]` entry can name: a declaration matches any run that begins
#: with it, so `python -` would count every script fed to Python as a test, and a command inside
#: `$( … )`, or one that could not be read, has no beginning to match.
_UNDECLARABLE = frozenset({"python -", "python -c", "(inside $( ))", "(no command)", "(unparsed)"})


def _notice_line(notice: Notice, declared_note: str, project: Path | None = None) -> str:
    """What you see: the finding, then the evidence, then the fix -- one per line.

    It used to be a single sentence carrying the paths, the times, the unclassified counts and advice
    about editing a config file. The agent read it; a person skimming did not. Three short lines are
    read in the order they matter, and the fix goes last because that is where the eye stops.

    The evidence line is told to you and not to Claude on purpose: an agent should not be the one
    deciding what counts as its own check.
    """
    lines = [_notice_head(notice)]
    if notice.consequence:
        lines[0] += f" {_end_sentence(notice.consequence)}"
    if declared_note:
        lines[0] += f" {declared_note}"
        return "\n".join(lines)

    if notice.unclassified:
        n = sum(notice.unclassified.values())
        ran = _count_phrase(n, "command", "commands")
        said = f"{ran} after the last code edit could not be classified ({_unclassified_breakdown(notice.unclassified)})"
        declarable = sorted(
            (kind for kind in notice.unclassified if kind not in _UNDECLARABLE),
            key=lambda kind: (-notice.unclassified[kind], kind),
        )
        if declarable:
            # Only what a declaration could name: one that cannot match is advice that cannot work.
            which = declarable[0] if len(declarable) == 1 else f"{declarable[0]} or {declarable[1]}"
            # One command, not a file to open: the person reading this is mid-ship. The real one when a
            # file of this project is what ran, so there is nothing to fill in.
            named = commands_named(project, declarable) if project is not None else []
            learn = learn_line(named) if named else 'assurance audit --learn "<the command>"'
            which = " and ".join(named) if named else which
            own = "are this project's own tests or checks" if len(named) > 1 else "is this project's own test or check"
            said += f"; if {which} {own}, run `{learn}` and later audits will count it."
        else:
            said += "."
        # Why, when the reason is that the project declares nothing and the command is a script
        # `hook install` would propose. Said to you, never to Claude, and it counts nothing: a
        # proposal is not a declaration.
        reason = undeclared_reason(project, notice.unclassified) if project is not None else ""
        if reason:
            said += f" {reason}"
        lines.append(said)
    if notice.fix:
        lines.append(notice.fix)
    return "\n".join(lines)


#: How much of the end of a transcript the Stop hook reads first; `needs_earlier_lines` says when it
#: must read all of it.
HOOK_WINDOW = 2_000_000


#: How the hook opens when it cannot read the settings. Not `assurance:` or `assurance ·`, which mark a
#: finding: what came before a finding counts as said, and a settings problem says nothing of the turn.
SETTINGS_UNREAD = "assurance could not read your settings"


def _told_unreadable(session: Session) -> bool:
    """Whether the hook already said, in this session, that the settings could not be read."""
    return any(
        text.startswith(SETTINGS_UNREAD) or "What is declared under [audit] was not used:" in text
        for text in session.said
    )


def _hook_declared(session: Session, earlier: EarlierSettings | None) -> tuple[Declared | None, str, bool, str]:
    """What is declared under `[audit]` for the hook; a sentence when some of it could not be used;
    whether that is because this session changed the project's file; and, when a settings file could
    not be read at all, why.

    A config file that cannot be read must not break the session, so it becomes a sentence.
    """
    try:
        declared, _sources, notes = load_declared(_project_dir(session), trust_project=earlier is None, earlier=earlier)
    except ConfigError as exc:
        return None, _end_sentence(f"What is declared under [audit] was not used: {exc}"), False, str(exc)
    return declared, " ".join(notes), bool(notes), ""


def _project_dir(session: Session) -> Path:
    """The project the session worked in: its declarations are the ones that apply to it."""
    return Path(session.cwd).expanduser() if session.cwd else Path.cwd()


def _hook_print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload))

def build_parser() -> argparse.ArgumentParser:
    """The `assurance audit` command line: an optional transcript path or `--session`, `--json`, the
    two `--fail-on-*` gates, `--demo`, and `--hook` with `--nudge`."""
    parser = argparse.ArgumentParser(
        prog="assurance audit",
        description=(
            "Read a Claude Code transcript, a Codex rollout, a run record any agent's own code can "
            "write (assurance.run/1), or an OpenTelemetry trace of any agent, and say what it did — "
            "and, at the same weight, what could not be classified or checked."
        ),
    )
    parser.add_argument(
        "transcript",
        nargs="?",
        help=(
            "Path to a Claude Code transcript, a Codex rollout, a run record (assurance.run/1), or an "
            "OpenTelemetry trace (OTLP JSON, or what the Python SDK's console exporter prints) — which "
            "it is, is read from the file. Omit to use the newest session either agent recorded for cwd"
        ),
    )
    parser.add_argument(
        "--session",
        metavar="ID",
        help=(
            "Audit the Claude Code session with this id, or `current` for the one this command is run "
            "from: read that session's transcript, found by its file name, and no other"
        ),
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit the report as JSON")
    parser.add_argument(
        "--fail-on-loop",
        action="store_true",
        help=f"Exit {EXIT_GATE} when a loop was found",
    )
    parser.add_argument(
        "--fail-on-unverified",
        action="store_true",
        help=(
            f"Exit {EXIT_GATE} when there were edits and no test or check it recognises ran after "
            "the last one"
        ),
    )
    parser.add_argument(
        "--fail-on-outcome",
        action="store_true",
        help=(
            f"Exit {EXIT_GATE} when an outcome did not hold: a must_run command failed or did not run "
            "after the last edit, a must_not_touch path changed, an expected output was not written, a "
            "test or command the prompt named failed, a check the run recorded failed, or a step a gate "
            "allowed failed or one it blocked ran anyway"
        ),
    )
    parser.add_argument(
        "--fail-on-claim",
        action="store_true",
        help=(
            f"Exit {EXIT_GATE} when a run says it is done and the record goes against it: a check that did "
            "not hold, or a step whose last run failed. A run record's claim, or a trace's assurance.claim "
            "event, is what it says; a model's last reply counts when it says the tests pass. In a Claude "
            "Code session, Claude's last reply saying the tests pass is held against the last test or check "
            "that failed before it"
        ),
    )
    parser.add_argument(
        "--run",
        metavar="ID",
        help=(
            "With a run record (assurance.run/1) or a trace that holds several runs: the one to audit, by "
            "its id (a trace's run is its trace id, or the conversation its spans name). The last by default"
        ),
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Audit a sample session bundled with assurance, to see what a report looks like",
    )
    parser.add_argument(
        "--learn",
        metavar="COMMAND",
        action="append",
        help=(
            "Record COMMAND under [audit] in this project's .assurance/config.toml as its own test or "
            "check, so later audits count it; give it again for another. Run it yourself. It does NOT "
            "count for a session that runs it: a session that can declare its own check could pass its "
            "own audit, and a flag is not an exception to that"
        ),
    )
    parser.add_argument(
        "--hook",
        action="store_true",
        help=(
            "Run as a Claude Code Stop hook: read the hook's JSON on stdin and say what is at stake, "
            "at one of three levels. Note: code changed and nothing has tested it yet. Suggested "
            "review: a failed test or check, a change to a path your settings protect, or a claim "
            "that the tests pass with nothing behind it, or with a failure behind it. Stop and check: "
            "untested code pushed, merged, published, deployed, migrated or committed on main. Never "
            "fails the session"
        ),
    )
    parser.add_argument(
        "--nudge",
        action="store_true",
        help="With --hook: also ask Claude to act on a suggested review or a stop (once per turn; never on a note)",
    )
    return parser


def _learn(commands: Sequence[str]) -> int:
    """`assurance audit --learn "<command>"`, once or more: record each, say where, and whether it counts
    for the session this is run from."""
    code = EXIT_OK
    for command in commands:
        code = max(code, _learn_one(command))
    if code == EXIT_OK and os.environ.get(CURRENT_SESSION_VARIABLE):
        # Said plainly rather than left to be discovered: this session changed the file, so its own audit
        # does not use the change. That is the guard working, not a bug.
        print("This session made that change, so its own audit does not count it. The next session's will.")
    return code


def _learn_one(command: str) -> int:
    text = command.strip()
    if not text:
        print("assurance audit: --learn needs a command, such as --learn \"make verify\"", file=sys.stderr)
        return EXIT_UNREADABLE
    kind = "tests" if classify_bash(text) == "test" else "checks"
    try:
        path, key, already = learn_command(Path.cwd(), text, kind)
    except (ConfigError, OSError) as exc:
        print(f"assurance audit: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    where = display_path(str(path), str(Path.cwd()))
    if already:
        print(f"{text} is already declared under [audit] {key} in {where}.")
        return EXIT_OK
    print(f"Recorded {text} under [audit] {key} in {where}; later audits will count it.")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Run `assurance audit` and return its exit code.

    0 when the session was read. 1 when a `--fail-on-*` gate was given and the report fails it
    (`failed_gates`). 2 when there was nothing to read: no session recorded for this folder, no
    transcript for the `--session` id, a transcript that cannot be read, or a limits config that
    cannot be loaded. A usage error exits 2
    from argparse. `--hook` hands off to `run_hook`, which always returns 0.
    """
    survive_narrow_consoles()  # above the parser: --help and a usage error print before anything below
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.hook:
        # Having already run the guard is safe here: the hook's payload is `json.dumps` at its
        # default `ensure_ascii`, so it is pure ASCII and `errors="replace"` has nothing to stand in
        # for. This call used to sit below here to keep clear of that stream, which left `assurance
        # audit --help` crashing on exactly the console the guard was written for.
        return run_hook(sys.stdin.read(), nudge=args.nudge)
    if args.nudge:
        parser.error("--nudge only applies with --hook")
    if args.learn is not None:
        if args.demo or args.transcript or args.session:
            parser.error("--learn records a command for this project; leave out the transcript, --demo and --session")
        return _learn(args.learn)
    if args.demo and args.transcript:
        parser.error("--demo audits the bundled sample; leave out the transcript path")
    if args.session is not None and (args.demo or args.transcript):
        parser.error("--session names the transcript to read; leave out the path and --demo")
    try:
        ceilings = load_ceilings(Path.cwd(), os.environ)
    except ConfigError as exc:
        print(f"assurance audit: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE

    path: Path | None
    if args.demo:
        path = SAMPLE_SESSION
    elif args.transcript:
        path = Path(args.transcript).expanduser()
    elif args.session is not None:
        # Never a search by folder instead, which reads other sessions: an empty id is what an unset
        # shell variable passes, and it is said as such.
        if args.session == CURRENT_SESSION:
            args.session = os.environ.get(CURRENT_SESSION_VARIABLE, "")
            if not args.session:
                print(
                    f"assurance audit: --session current needs {CURRENT_SESSION_VARIABLE}, which Claude "
                    "Code sets for the commands it runs, and it is not set here. Outside a session, leave "
                    "out --session to audit this folder's newest one.",
                    file=sys.stderr,
                )
                return EXIT_UNREADABLE
        path = find_session(args.session)
        if path is None:
            print(
                f"assurance audit: no transcript for session {args.session!r} in {_looked_in()}."
                if args.session
                else "assurance audit: --session was given no id, so there is no transcript to read.",
                file=sys.stderr,
            )
            return EXIT_UNREADABLE
    else:
        cwd = Path.cwd()
        path = _newest_session(cwd)
        if path is None:
            print(
                f"assurance audit: no Claude Code or Codex session recorded for {cwd}."
                + _try_these_instead(cwd)
                + f" Looked in {_looked_in()} and {_codex_looked_in()}. Pass a transcript path, or "
                "see a sample report with: assurance audit --demo",
                file=sys.stderr,
            )
            return EXIT_UNREADABLE

    record: RunRecord | None = None
    try:
        if args.transcript and is_trace(path):
            record = read_trace(path, run=args.run, cwd=str(Path.cwd()))
            session = record.session
        elif args.transcript and is_run_record(path):
            record = read_run_record(path, run=args.run, cwd=str(Path.cwd()))
            session = record.session
        else:
            if args.run is not None:
                parser.error("--run picks a run in a run record (assurance.run/1) or a trace; this is neither")
            # Both agents write `.jsonl`, and the search below may have found either, so which reader
            # to use is decided from the file's first record and never from its name or its folder.
            session = read_codex(path) if is_codex(path) else read_claude_code(path)
    except LogError as exc:
        print(f"assurance audit: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    except OSError as exc:
        print(f"assurance audit: cannot read {path}: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE

    try:
        loops, report = audit(session, record, ceilings)
    except ConfigError as exc:
        print(f"assurance audit: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(session, loops, report))
        if args.demo:
            print(
                "\n(A sample session bundled with assurance. Run `assurance audit` inside a project "
                "where you have used Claude Code to audit your own.)"
            )

    asked = {gate for gate in GATES if getattr(args, f"fail_on_{gate}")}
    return EXIT_GATE if asked & set(failed_gates(report)) else EXIT_OK


def audit(session: Session, record: RunRecord | None, ceilings: Ceilings | None) -> tuple[list[Stalled], dict[str, Any]]:
    """The report on a session or a run, as `--json` prints it, and the loops in it: what `assurance
    audit` and `assurance serve` both answer with. Raises `ConfigError` when the project's settings
    cannot be read."""
    earlier = earlier_settings(session.tool_calls, session.cwd)
    limits_changed = earlier is not None
    declared, declared_from, declared_notes = load_declared(
        _project_dir(session), trust_project=not limits_changed, earlier=earlier
    )
    declared = with_learned(declared, _project_dir(session), changed_manifests(session))
    if record is not None and record.task is not None:
        declared = _with_task(declared, record.task.must_run, record.task.must_not_touch)
    loops = detect_loops(session.tool_calls)
    after = after_last_edit(session, declared)
    # Read here and not reported: a command can hold anything, and `--json` is a thing people share.
    opened = after.pop("open_commands") if after is not None else []
    report = build_report(
        session,
        loops,
        edited_without_read(session),
        after,
        unclassified_bash_count(session, declared),
        ceilings,
        limits_changed=limits_changed,
        bash_kinds=bash_kinds_count(session, declared),
        declared=declared,
        declared_from=declared_from,
        declared_notes=declared_notes,
        record=record,
    )
    # By name, and only files of this project whose name says what they are.
    report["looks_like_a_check"] = run_but_undeclared(_project_dir(session), opened) if record is None else []
    return loops, report


#: The gates a report can fail, each asked for by `--fail-on-<gate>`.
GATES = ("unverified", "loop", "outcome", "claim")


def failed_gates(report: dict[str, Any]) -> list[str]:
    """The gates a report fails, of `GATES`: edits with no test or check after the last one, a loop,
    an outcome that did not hold, and a run's claim the record goes against."""
    failed: list[str] = []
    after = report.get("after_last_edit")
    # A run of no tests verified nothing, and a scan checked something other than the code.
    if after is not None and after["tests"] - after.get("tests_empty", 0) == 0 and after["checks"] - after.get("scans", 0) == 0:
        failed.append("unverified")
    if report.get("loops"):
        failed.append("loop")
    if outcome_failures(report):
        failed.append("outcome")
    claim = _the_claim(report)
    if claim and claim["asserts"] and claim["against"]:
        failed.append("claim")
    return failed


def _the_claim(report: dict[str, Any]) -> dict[str, Any] | None:
    """What a report's run or session says at its end: a run record's or a trace's `run.claim`, or a
    Claude Code session's `claim`, Claude's last reply when it says the tests pass."""
    claim = report.get("claim") or (report.get("run") or {}).get("claim")
    return claim if isinstance(claim, dict) else None


def _with_task(declared: Declared, must_run: tuple[str, ...], must_not_touch: tuple[str, ...]) -> Declared:
    """The settings' declarations with the task's own rules added, each said to come from the task."""
    runs = tuple(entry for entry in must_run if entry not in declared.must_run)
    paths = tuple(entry for entry in must_not_touch if entry not in declared.must_not_touch)
    return Declared(
        declared.tests,
        declared.checks,
        declared.must_run + runs,
        declared.must_not_touch + paths,
        declared.origins + tuple((entry, "the task") for entry in runs + paths),
    )


def outcome_failures(report: dict[str, Any]) -> list[str]:
    """What did not hold, from the report's outcome and decisions, each said as a clause: the
    `--fail-on-outcome` gate, and what a run's last word is held against.

    Unknown is not a failure, and not a pass: the report says it, and the gate leaves it to the reader.
    """
    failed: list[str] = []
    for check in (report.get("outcome") or {}).get("checks") or []:
        answer, origin, subject = check["answer"], check["from"], check["subject"]
        if origin == "must_run" and answer in ("failed", "not run", "ran no tests"):
            said = {"failed": "failed", "not run": "did not run after the last one", "ran no tests": "ran no tests"}[answer]
            failed.append(f"{subject}, which must pass after an edit, {said}")
        elif origin == "must_not_touch" and answer == "changed":
            failed.append(f"{subject}, which must not be touched, was changed")
        elif origin == "task" and answer == "not written":
            failed.append(f"{subject}, an expected output, was not written")
        elif origin == "run" and answer == "failed":
            on = f" on {check['step']}" if check.get("step") else ""
            failed.append(f"its own check \"{check.get('name', subject)}\"{on} failed")
        elif origin == "prompt" and answer == "failed":
            failed.append(f"{subject} failed")
    checked = {
        check.get("step") for check in (report.get("outcome") or {}).get("checks") or []
        if check["from"] == "run" and check["answer"] == "failed"
    }
    for item in (report.get("decisions") or {}).get("items") or []:
        if item["result"] == "failed" and item["step"] not in checked:  # a failed check on it is said already
            failed.append(f"{item['step']} failed after {item['by']} allowed it")
        elif item["result"] == "ran anyway":
            failed.append(f"{item['step']} ran after {item['by']} blocked it")
    return failed


def failed_last(session: Session, report: dict[str, Any]) -> list[str]:
    """Each step whose last run failed, when nothing in `outcome_failures` names it already: the rest
    of what a run's last word is held against. `its last run of run_tests {"path": "tests/"} failed`.

    A step is what it ran: a command, a tool with its input, an edit or a read of one file. Run again
    and passing, it no longer counts; a step a gate allowed, or one its own check failed, is said
    there, and a command is left to a failed must_run or prompt check that names it.
    """
    checks = (report.get("outcome") or {}).get("checks") or []
    said = {check.get("step") for check in checks if check["from"] == "run" and check["answer"] == "failed"}
    said |= {item["step"] for item in (report.get("decisions") or {}).get("items") or [] if item["result"] == "failed"}
    subjects = [check["subject"] for check in checks if check["from"] in ("must_run", "prompt") and check["answer"] == "failed"]
    last: dict[str, ToolCall] = {}
    for call in session.tool_calls:
        if call.refused:
            continue
        key = f"{call.name}\0{_short_input(call)}"
        last.pop(key, None)  # keyed by the step, in the order of each one's last run
        last[key] = call
    found: list[str] = []
    for call in last.values():
        if not call.error or call.id in said:
            continue
        path = call.input.get("file_path")
        if call.name in ("Bash", "PowerShell"):
            command = str(call.input.get("command") or "")
            if not any(subject in command for subject in subjects):
                found.append(f"its last run of `{_excerpt(command, 60)}` failed")
        elif call.name in ("Write", "Read") and isinstance(path, str):
            found.append(f"its {'edit' if call.name == 'Write' else 'read'} of {display_path(path, session.cwd)} failed")
        else:
            shown = input_label(call.input) if call.input else ""
            found.append(f"its last run of {call.name}{' ' + shown if shown else ''} failed")
    return found


def _claim_line(report: dict[str, Any]) -> str | None:
    """A run's last word, next to what in the record does not bear it out. A model's reply that does
    not say the work is done is shown beside what failed, not set against it: it may say so itself."""
    claim = _the_claim(report)
    if not claim:
        return None
    words = claim["excerpt"]
    whose = f"{agent_actor(report.get('source') or '')}'s" if report.get("claim") else "The run's"
    said = f"{whose} last word: \"{words}\"" + ("" if words.endswith((".", "!", "?", "…")) else ".")
    against = list(claim["against"])
    if not against:
        where = "session" if report.get("claim") else "record"
        return f"{said} Nothing in the {where} goes against it, which is not the same as bearing it out."
    shown = "; ".join(against[:5]) + (f"; and {len(against) - 5} more" if len(against) > 5 else "")
    return f"{said} {'Against it' if claim.get('asserts', True) else 'At its end'}: {shown}."


def detect_loops(calls: tuple[ToolCall, ...] | list[ToolCall]) -> list[Stalled]:
    """Replay tool calls through ProgressWatch; reset after each stall so one loop is one report."""
    watch = ProgressWatch()
    found: list[Stalled] = []
    for call in calls:
        error = call.result_first_line if call.error else ""
        progress = Progress(
            action=f"{call.name} {_short_input(call)}",
            error=error,
            result=call.result_digest if call.has_result else "",
        )
        stalled = watch.observe(progress)
        if stalled is not None:
            found.append(stalled)
            watch = ProgressWatch()
    return found


def build_report(
    session: Session,
    loops: list[Stalled],
    unread_edits: list[str],
    after: dict[str, Any] | None,
    unclassified: int,
    ceilings: Ceilings | None = None,
    *,
    limits_changed: bool = False,
    bash_kinds: dict[str, int] | None = None,
    declared: Declared | None = None,
    declared_from: Sequence[str] = (),
    declared_notes: Sequence[str] = (),
    record: RunRecord | None = None,
) -> dict[str, Any]:
    """The report as a dict: what `--json` prints, and what `format_report` reads from.

    What the reader could not account for sits beside what it could — `not_read` with its reasons,
    `unmatched_results`, and `unclassified_commands` broken down by command — so no count appears
    without the part it could not count. `edits_with_no_recorded_read` is always here, with what it
    rests on; `edited_without_read` names an edit as unread only where the harness allows one.
    """
    names = _RECORD_NAMES if record is not None else {}
    by_tool = dict(Counter(names.get(call.name, call.name) for call in session.tool_calls))
    # A call Claude Code refused never ran, so it did not fail: it is counted apart and named.
    failed = sum(1 for call in session.tool_calls if call.error and not call.refused)
    refused = [_refused_label(call, session.cwd) for call in session.tool_calls if call.refused]
    duration = None
    if session.started is not None and session.ended is not None:
        duration = max(0.0, session.ended - session.started)
    over_limit = None
    caps = ceilings
    limits: dict[str, dict[str, Any]] = {}
    project_notes: list[str] = []
    if caps is not None:
        limits = limits_for_json(caps)
        project_notes = project_overreach_notes(caps)
        if caps.source != "built-in defaults":
            n = len(session.tool_calls)
            if n > caps.tool_calls:
                origin = dict(caps.origins).get("tool_calls", caps.source)
                over_limit = {
                    "tool_calls": n,
                    "limit": caps.tool_calls,
                    "source": origin,
                }
    kinds = bash_kinds if bash_kinds is not None else bash_kinds_count(session, declared)
    payload: dict[str, Any] = {
        "session_id": session.session_id,
        "source": session.source,
        "cwd": session.cwd,
        "duration_seconds": duration,
        "tool_calls": len(session.tool_calls),
        "subagent_calls": session.subagent_calls,
        "failed": failed,
        "refused": len(refused),
        "refused_calls": refused,
        "by_tool": by_tool,
        "loops": [
            {"rounds": loop.rounds, "action": _loop_action(loop.action), "error": loop.error}
            for loop in loops
        ],
        "assistant_turns": session.assistant_turns,
        "user_turns": session.user_turns,
        "records": dict(session.records),
        "not_read": session.not_read,
        "not_read_reasons": dict(session.not_read_reasons),
        "unmatched_results": session.unmatched_results,
        # Under a harness that refuses an unread edit, none can be listed as one: what this reader
        # found is its own blind spot, and it goes beside, under a key that says so.
        "edited_without_read": [] if session.source in _READ_BEFORE_EDIT_ENFORCED else list(unread_edits),
        "edits_with_no_recorded_read": no_recorded_read(unread_edits, session.source in _READ_BEFORE_EDIT_ENFORCED, unclassified),
        "after_last_edit": after,
        "repeated_after_compaction": _repeated_json(repeated_across_compaction(session, declared)),
        # Three verdicts rather than one, because one answers the wrong question: in session
        # 7668d5fa the push WAS tested and the working tree was NOT, and asked as a single
        # question it came out as the false half.
        "verdicts": [
            {"what": v.what, "at": v.at, "state": v.state, "evidence": v.evidence,
             "edits": list(v.edits)}
            for v in verdicts(session, declared)
        ],
        "unclassified_commands": unclassified,
        "unclassified_by_command": unclassified_by_command(session, declared),
        "bash_kinds": kinds,
        "over_configured_limit": over_limit,
        "ceilings_source": None if caps is None or caps.source == "built-in defaults" else caps.source,
        "changed_limits_file": limits_changed,
        "declared": (
            {
                "tests": list(declared.tests),
                "checks": list(declared.checks),
                "must_run": list(declared.must_run),
                "must_not_touch": list(declared.must_not_touch),
                "from": list(declared_from),
            }
            if declared is not None and (declared.tests or declared.checks or declared.must_run or declared.must_not_touch)
            else None
        ),
        "declared_notes": list(declared_notes),
        "outcome": _outcome(session, declared, record),
        "inventory": None if record is not None else inventory(session),
    }
    if record is None:
        # Claude's last reply, when it says the tests pass, held against the session as a run's claim
        # is against its record: what did not hold, and the last test or check that failed before it.
        seq, words = session.last_text
        payload["claim"] = None if seq < 0 or not claims_tests_pass(words) else {
            "excerpt": _excerpt(words),
            "from": "reply",
            "asserts": True,
            "against": outcome_failures(payload) + claim_against(session, declared, [
                check["subject"] for check in (payload["outcome"] or {}).get("checks") or []
                if check.get("from") in ("must_run", "prompt") and check.get("answer") in ("failed", "ran no tests")
            ]),
        }
    if record is not None:
        task = record.task
        payload["run"] = {
            "schema": record.schema,
            "id": session.session_id,
            "read_as": list(record.notes),
            "runs_in_file": list(record.runs),
            "latest": record.latest,
            "task": None if task is None else {
                "words_recorded": bool(task.text.strip()),
                "must_run": list(task.must_run),
                "must_not_touch": list(task.must_not_touch),
                "expect": list(task.expect),
            },
        }
        payload["model_calls"] = model_summary(record)
        payload["decisions"] = decisions(record)
        payload["not_recorded"] = list(record.not_recorded)
        seq, words = session.last_text
        payload["run"]["claim"] = None if seq < 0 else {
            "excerpt": _excerpt(words),
            "from": record.claim_from,
            # A reply can be an admission ("the tests still fail"), which what failed agrees with rather
            # than goes against: it asserts the work is done only when it says the tests pass.
            "asserts": record.claim_from == "claim" or claims_tests_pass(words),
            "against": outcome_failures(payload) + failed_last(session, payload),
        }
        if caps is not None and caps.source != "built-in defaults" and len(record.models) > caps.frontier_calls:
            payload["over_model_limit"] = {
                "model_calls": len(record.models),
                "limit": caps.frontier_calls,
                "source": dict(caps.origins).get("frontier_calls", caps.source),
            }
    if limits:
        payload["limits"] = limits
    if project_notes:
        payload["project_limit_notes"] = project_notes
    return payload


def no_recorded_read(files: Sequence[str], harness_refuses: bool, unclassified: int) -> dict[str, Any]:
    """Edits with no read this reader recorded, and what that rests on, so a program reading the
    JSON does not have to know it: the `edits_with_no_recorded_read` key of `--json`."""
    if harness_refuses:
        # Read or written: a session can create a file through the shell and then edit it, and the
        # harness allows that edit, so "read" alone would claim a read that may never have happened.
        means = ("Claude Code refuses an edit to a file the session has not read or written, so the session "
                 "read or wrote each of these in a way this reader does not record.")
    elif unclassified:
        means = (f"No read of these is recorded, and {_count_phrase(unclassified, 'shell command was', 'shell commands were')} "
                 "not classified, so a read may be among them.")
    else:
        means = "No read of these is recorded by a tool or a shell command this reader classifies."
    return {"files": list(files), "harness_refuses_unread_edit": harness_refuses, "unclassified_commands": unclassified, "means": means}


def _excerpt(text: str, limit: int = 80) -> str:
    said = " ".join(text.split())
    return said if len(said) <= limit else said[: limit - 1] + "…"


def _outcome(session: Session, declared: Declared | None, record: RunRecord | None) -> dict[str, Any]:
    if record is None:
        return outcome(session, declared)
    trace = record.schema == TRACE_SOURCE
    words = (
        ("The trace says nothing of the task to check the outcome against." if trace else "The record has no task line to check the outcome against.")
        if record.task is None
        else "The task's words were not recorded, so the files, tests and commands they name cannot be checked."
    )
    expect = record.task.expect if record.task is not None else ()
    unseen = (
        "a trace shows only the reads of tools it knows by name, so whether the run opened it cannot be told"
        if trace
        else "a run record keeps no reads, so whether the run opened it cannot be told"
    )
    return outcome(
        session, declared, expect=expect, recorded=record.checks, no_prompt=words, asked="the task", reads_unseen=unseen,
    )


#: What a line says about the work. A line's band is declared where the line is BUILT, from the
#: report's own data -- never matched out of the finished sentence. Reading a band back off the text
#: would mean a reworded sentence changes band silently, and every measurement defect this project
#: has filed was a selection that looked right while being wrong. `_BAND_ORDER` is also print order.
DID_NOT_HOLD = "DID NOT HOLD"
NOT_CONFIRMED = "NOT CONFIRMED"
CONFIRMED = "CONFIRMED"
NOT_MEASURED = "NOT MEASURED"
#: Printed with no heading, under everything else: the run's own furniture, not a finding about it.
CONTEXT = "CONTEXT"
_BAND_ORDER = (DID_NOT_HOLD, NOT_CONFIRMED, CONFIRMED, NOT_MEASURED, CONTEXT)

#: The distinction the two worst-news bands turn on, written down because it is the doctrine and not
#: a presentation choice: DID NOT HOLD is for something that WAS measured and came out wrong -- a
#: check that ran and failed, a loop, a limit exceeded, a claim with the record against it.
#: NOT CONFIRMED is for something nothing measured at all. "Untested" is the second, not the first:
#: the work may be perfect, and that is exactly the point -- nobody looked.


class _Banded:
    """Report lines, each with the band it was built under."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str]] = []

    def add(self, band: str, line: str) -> None:
        self.rows.append((band, line))

    def extend(self, band: str, lines: Sequence[str]) -> None:
        for line in lines:
            self.add(band, line)

    def of(self, band: str) -> list[str]:
        return [line for mine, line in self.rows if mine == band]

    def __bool__(self) -> bool:
        return bool(self.rows)


def _outcome_band(out: dict[str, Any]) -> str:
    """One band for the whole outcome block, from the checks' own answers.

    The block is kept whole because it carries its own inner indentation: a prompt's checks are
    listed under the prompt they came from, and banding them one by one would orphan the list from
    its heading. When the prompt declared nothing to check there is no block at all -- only the note
    saying so, and that is something the audit could not measure rather than something that failed.
    """
    checks = list(out.get("checks") or [])
    if not checks:
        return NOT_MEASURED
    answers = {str(check.get("answer")) for check in checks}
    if "failed" in answers:
        return DID_NOT_HOLD
    if "unknown" in answers or out.get("not_checked"):
        return NOT_CONFIRMED
    return CONFIRMED


def _what_would_confirm_it(report: dict[str, Any]) -> str:
    """The one command that would let the NEXT audit answer, or "" when there honestly isn't one.

    Derived from what this report found, never templated. Offering `--learn` to a project that
    already declares its checks would be advice for a problem it does not have, and a suggestion
    that is wrong once is worth less than no suggestion at all.

    It never claims to fix THIS session: `--learn` is explicit that a session which can declare its
    own check could pass its own audit, so what it buys is the next report, and the line says so.
    """
    after = report.get("after_last_edit") or {}
    named = list(report.get("looks_like_a_check") or [])
    if named:
        # A file of this project whose name says it, and that ran. Only a person can say yes: run by the
        # session itself it does not count for that session.
        what = "that is this project's check" if len(named) == 1 else "those are this project's checks"
        return f"if {what}, run this yourself and audit again:  {learn_line(named)}"
    if int(report.get("unclassified_commands") or 0) and (not after or int(after.get("unclassified") or 0)):
        return ('assurance audit --learn "<the command that tests this project>"'
                "  — run it yourself: a session cannot teach itself its own check")
    declared = report.get("declared") or {}
    commands = [*(declared.get("tests") or []), *(declared.get("checks") or [])]
    if commands:
        return f"run {commands[0]} after your last edit, then audit again"
    return ""


def _run_counts(session: Session, report: dict[str, Any]) -> list[str]:
    """The run's own furniture as counts, with every sentence behind it one flag away.

    These were seven sentences at the same indent as the findings, and two of them were the longest
    lines in the whole report: an MCP line of 334 characters and a hook line of 264 on a fourteen-day
    session. Not one of them is a finding. `--json` carries all of it whole -- every server, skill,
    hook and agent, all the refused calls, all the unclassified command kinds -- which is what makes
    the pointer below true rather than a nicety.
    """
    inv = report.get("inventory") or {}
    parts: list[str] = []
    servers = list(inv.get("mcp_servers") or [])
    if servers:
        parts.append(f"{len([s for s in servers if s.get('calls')])} of {len(servers)} MCP servers used")
    skills = inv.get("skills") or {}
    listed, used = list(skills.get("listed") or []), dict(skills.get("used") or {})
    if listed:
        parts.append(f"{len(used)} of {len(listed)} skills")
    elif used:
        parts.append(_count_phrase(len(used), "skill", "skills"))
    agents = dict((inv.get("agents") or {}).get("used") or {})
    if agents:
        parts.append(_count_phrase(len(agents), "agent", "agents"))
    hooks = list(inv.get("hooks") or [])
    if hooks:
        parts.append(_count_phrase(len(hooks), "hook", "hooks"))
    typed = dict(inv.get("commands") or {})
    if typed:
        parts.append(_count_phrase(sum(typed.values()), "command typed", "commands typed"))
    # The pointer is earned, not decorative: it is printed only when this line actually stands in
    # for sentences a reader can no longer see. On a small session that had no servers, skills,
    # hooks or agents, nothing was collapsed, and telling someone to go and read `--json` for the
    # turn count they are already looking at is the sort of line that teaches people to skip lines.
    collapsed = bool(servers or listed or used or agents or hooks or typed)
    if report.get("run"):
        kept = sum(n for kind, n in session.records.items()
                   if kind in ("task", "model", "decision", "outcome", "claim"))
        if kept:
            parts.append(_count_phrase(kept, "record", "records"))
    else:
        turns = session.assistant_turns + session.user_turns
        if turns:
            parts.append(_count_phrase(turns, "turn", "turns"))
    if not parts:
        return []
    counted = " · ".join(parts)
    if not collapsed:
        return [counted]
    return [counted, "assurance audit --json for the detail behind this line."]


def format_report(session: Session, loops: list[Stalled], report: dict[str, Any]) -> str:
    """The text report: a header, tool counts, loops, what ran after the last edit, then what could
    not be classified or read.

    "Edited without reading it first" is printed only for sources whose harness does not already
    refuse an edit to an unread file; for Claude Code that line would report this reader's blind
    spot as the agent's fault.
    """
    empty = (
        not session.tool_calls
        and session.not_read == 0
        and session.unmatched_results == 0
        and session.assistant_turns == 0
        and session.user_turns == 0
        and not session.records
    )
    if empty:
        return "No tool calls in this session."

    run = report.get("run")
    sid = session.session_id[:8] if session.session_id else "?"
    duration = _duration_phrase(report.get("duration_seconds"))
    where = session.cwd or str(session.path)
    header = f"Agent run {session.session_id}" if run else f"{agent_name(session.source)} session {sid}"
    if duration:
        header += f" — {duration}"
    if where:
        header += f" in {where}"

    lines = [header]
    others = [name for name in (run or {}).get("runs_in_file", []) if name != session.session_id]
    if others:
        which = "the last to appear" if (run or {}).get("latest") == session.session_id else "the one named"
        lines.append(
            f"{_count_phrase(len(others) + 1, 'run', 'runs')} in this record; this is {which}. "
            f"`--run <id>` audits another: {', '.join(others[:3])}{' and more' if len(others) > 3 else ''}."
        )
    lines.extend((run or {}).get("read_as") or [])
    n = report["tool_calls"]
    failed = report["failed"]
    refused = list(report.get("refused_calls") or [])
    if n or failed:
        fail_bit = f", {failed} failed" if failed else ""
        fail_bit += f", {len(refused)} refused" if refused else ""
        breakdown = _tool_breakdown(report["by_tool"])
        call_bit = _count_phrase(n, "tool call", "tool calls")
        if report.get("subagent_calls"):
            call_bit += f" ({report['subagent_calls']} by sub-agents)"
        lines.append(f"{call_bit}{fail_bit} — {breakdown}" if breakdown else f"{call_bit}{fail_bit}")

    body = _Banded()
    claim = _claim_line(report)
    if claim:
        # A last word with something against it is a contradiction. One with nothing against it is
        # the sentence that says so -- and says that is not the same as being borne out.
        body.add(DID_NOT_HOLD if (_the_claim(report) or {}).get("against") else NOT_CONFIRMED, claim)
    for loop in loops:
        body.add(DID_NOT_HOLD, _loop_line(loop))

    # Claude Code refuses to edit a file the session has not read or written, so in its transcripts an
    # edit with no visible read means the session read or wrote the file some way this reader does
    # not see, not that the agent skipped the read. Printing it would report our blind spot as the agent's fault.
    # Elsewhere it prints, with the shell commands that could hold the read beside it.
    unseen = report.get("edits_with_no_recorded_read") or {}
    if unseen.get("files") and not unseen.get("harness_refuses_unread_edit"):
        body.add(NOT_CONFIRMED, _end_sentence(f"No read recorded before editing: {', '.join(unseen['files'])}" + (
            f"; {_count_phrase(unseen['unclassified_commands'], 'shell command was', 'shell commands were')} not "
            "classified, so a read may be among them" if unseen.get("unclassified_commands") else ""
        )))

    # One band per verdict ROW, read off that row's own `state`. The push can be tested while the
    # working tree is not -- that is why these are three lines and not one -- so a single band for
    # all three would say the false half, which is the mistake `verdict_lines` exists to avoid.
    for row in report.get("verdicts") or []:
        line = _verdict_line(row)
        if line:
            body.add(CONFIRMED if row.get("state") == "tested" else NOT_CONFIRMED, line)

    repeated = report.get("repeated_after_compaction") or {}
    for line in repeated_work_lines(repeated):
        # `repeated_work_lines` reports a TALLY of what it could settle, never "none was found".
        # So a zero with undecided candidates beside it is an incomplete search, and filing it under
        # CONFIRMED would turn that line's deliberately careful wording into the reassurance it
        # refuses to give. Only a zero with nothing left undecided is a clean answer.
        if repeated.get("reported"):
            body.add(DID_NOT_HOLD, line)
        elif repeated.get("undecided"):
            body.add(NOT_CONFIRMED, line)
        else:
            body.add(CONFIRMED, line)

    after = report.get("after_last_edit")
    if after is not None:
        ran = int(after.get("tests") or 0) + int(after.get("checks") or 0)
        body.add(CONFIRMED if ran else NOT_CONFIRMED, _after_last_edit_line(after))
    outcome = report.get("outcome") or {}
    body.extend(_outcome_band(outcome), outcome_lines(outcome))
    body.extend(CONTEXT, decision_lines(report.get("decisions")))
    body.extend(CONTEXT, model_lines(report.get("model_calls")))

    if refused:
        they = "it" if len(refused) == 1 else "they"
        # A refusal is the harness working, not the agent failing: the count is in the header and
        # the full list is in `--json`, so this belongs beside the furniture and not in a finding.
        body.add(CONTEXT, f"Refused, so {they} never ran: {_refused_summary(refused)}.")

    unclassified = int(report.get("unclassified_commands") or 0)
    which = _unclassified_breakdown(report.get("unclassified_by_command") or {})
    which = f" ({which})" if which else ""
    if unclassified == 0:
        if not run or any(call.name == "Bash" for call in session.tool_calls):
            body.add(CONFIRMED, "Every shell command was classified.")
    elif unclassified == 1:
        body.add(
            NOT_CONFIRMED,
            f"Not classified: 1 shell command{which}, so whether it read, wrote or tested anything "
            "is unknown.",
        )
    else:
        body.add(
            NOT_CONFIRMED,
            f"Not classified: {unclassified} shell commands{which}, so whether they read, wrote or "
            "tested anything is unknown.",
        )

    over = report.get("over_configured_limit")
    if over:
        body.add(
            DID_NOT_HOLD,
            f"Over the configured limit: {over['tool_calls']} tool calls against "
            f"{over['limit']} (from {over['source']})",
        )
    over_models = report.get("over_model_limit")
    if over_models:
        body.add(
            DID_NOT_HOLD,
            f"Over the configured limit: {over_models['model_calls']} model calls against "
            f"{over_models['limit']} (from {over_models['source']})",
        )

    for note in report.get("project_limit_notes") or []:
        body.add(NOT_MEASURED, note)

    # A `declared_notes` entry exists only when this session changed the project file, and it says
    # so while also saying what the change cost. When one is present this plain sentence is the same
    # fact a second time, which on a long report is one of two near-identical lines in a row.
    if report.get("changed_limits_file") and not report.get("declared_notes"):
        body.add(NOT_MEASURED, "This session changed .assurance/config.toml — the limits file for this project.")

    declared = report.get("declared")
    if declared and (declared["tests"] or declared["checks"]):
        commands = [*declared["tests"], *declared["checks"]]
        shown = ", ".join(commands[:3]) + (f", {len(commands) - 3} more" if len(commands) > 3 else "")
        body.add(CONTEXT, _end_sentence(
            f"Counted as tests and checks because {' and '.join(declared['from'])} declares them: {shown}"))
    for note in report.get("declared_notes") or []:
        body.add(NOT_MEASURED, note)

    if run:
        missing = list(report.get("not_recorded") or [])
        if missing:
            # What the record does not hold is the definition of what could not be measured.
            body.add(NOT_MEASURED, f"Not in the record: {'; '.join(missing)}.")
    # `Not read: 0 lines.` is a coverage CLAIM -- the whole transcript was read -- and reads as the
    # opposite of the same function's `Not read: 7994 lines`. One sentence, two bands, decided by
    # the number and not by the words, which is the whole reason bands are assigned at the source.
    body.add(
        NOT_MEASURED if session.not_read else CONFIRMED,
        _not_read_line(session.not_read, session.not_read_reasons),
    )

    if session.unmatched_results == 1:
        body.add(NOT_MEASURED, "1 tool result matched no tool call.")
    elif session.unmatched_results:
        body.add(NOT_MEASURED, f"{session.unmatched_results} tool results matched no tool call.")

    if body:
        for band in _BAND_ORDER:
            these = body.of(band)
            if not these:
                continue
            lines.append("")
            if band != CONTEXT:
                lines.append(band)
            lines.extend(f"  {note}" for note in these)
            if band == NOT_CONFIRMED:
                fix = _what_would_confirm_it(report)
                if fix:
                    lines.append(f"  → {fix}")
    counts = _run_counts(session, report)
    if counts:
        lines.append("")
        lines.extend(f"  {line}" for line in counts)

    if not session.tool_calls and not loops and len(lines) == 1:
        lines.append("No tool calls in this session.")
    return "\n".join(lines)


def _unclassified_breakdown(by_command: dict[str, int]) -> str:
    """`python -c ×53, curl ×33, python - ×48, 21 more kinds` — the top three, largest first."""
    if not by_command:
        return ""
    ranked = sorted(by_command.items(), key=lambda item: (-item[1], item[0]))
    parts = [name if count == 1 else f"{name} ×{count}" for name, count in ranked[:_NAMED_IN_A_BREAKDOWN]]
    rest = len(ranked) - _NAMED_IN_A_BREAKDOWN
    if rest > 0:
        parts.append("1 more kind" if rest == 1 else f"{rest} more kinds")
    return ", ".join(parts)


def _refused_summary(refused: list[str]) -> str:
    """`Bash `cd …` ×7, mcp__ccd_pr__bind_pr ×3, Edit `notes.md`, 42 more` — most refused first.

    Every refused call used to be named. One real 38,411-line session refused 65 of them and the
    line came out at 3,947 characters: fifty wrapped lines on an 80-column terminal, and 57% of an
    otherwise nineteen-line report, for one finding. Measured 2026-12-03, which is also why the
    labels are collapsed rather than only cut: 65 of them were 45 distinct, so deduplicating alone
    saved under a third and the cap is what does the work.

    The whole list stays in `--json`, under `refused_calls`. A human reading a report wants to know
    that calls were refused and roughly which; a program reading the JSON wants all of them.
    """
    ranked = sorted(Counter(refused).items(), key=lambda item: (-item[1], item[0]))
    parts = [name if count == 1 else f"{name} ×{count}" for name, count in ranked[:_NAMED_IN_A_BREAKDOWN]]
    rest = len(ranked) - _NAMED_IN_A_BREAKDOWN
    if rest > 0:
        parts.append("1 more" if rest == 1 else f"{rest} more")
    return ", ".join(parts)


def _refused_label(call: ToolCall, cwd: str) -> str:
    """A refused call as the report names it: the tool, and what it was asked to do, cut short.

    A command keeps its start, which says what it was; a path keeps its end, which says which file.
    """
    if call.name in ("Bash", "PowerShell"):
        what = call.input.get("command")
        text = " ".join(what.split()) if isinstance(what, str) else ""
        if len(text) > _REFUSED_LABEL_MAX:
            text = text[: _REFUSED_LABEL_MAX - 1] + "…"
    else:
        what = call.input.get("file_path")
        text = display_path(what, cwd) if isinstance(what, str) and what else ""
        if len(text) > _REFUSED_LABEL_MAX:
            text = "…" + text[-(_REFUSED_LABEL_MAX - 1) :]
    return f"{call.name} `{text}`" if text else call.name


_REFUSED_LABEL_MAX = 60

#: How many entries a report line names before it counts the rest. Both lines that collapse a long
#: tail read off this one value, so they are capped alike and a reader learns one convention rather
#: than two -- and a comment claiming they match cannot go quiet when one of them changes.
_NAMED_IN_A_BREAKDOWN = 3


def _end_sentence(text: str) -> str:
    """`text` with a full stop, unless it already ends like a sentence: a finding or a list can end in
    a command, and `go test ./...` followed by a full stop read as `./....`."""
    return text if text.endswith((".", "!", "?", "…")) else f"{text}."


def _count_phrase(n: int, singular: str, plural: str) -> str:
    """`1 thing` / `N things` — singular only at exactly 1."""
    return f"1 {singular}" if n == 1 else f"{n} {plural}"


def _repeated_json(work: Any) -> dict[str, Any]:
    return {
        "boundaries": work.boundaries,
        "reported": [
            {"tool": r.tool, "label": r.label, "first": r.first_seq,
             "again": r.again_seq, "boundary": r.boundary_seq}
            for r in work.reported
        ],
        "rejected": work.rejected,
        "undecided": dict(work.undecided),
    }


def repeated_work_lines(work: dict[str, Any]) -> list[str]:
    """Work repeated across a compaction boundary, as a rate rather than an anecdote.

    Silent when the session never compacted: there is no denominator, so there is no rate.

    What it cannot settle is on the same line as what it found, which is the point. A count of
    repeats with "18 browser clicks could not be settled" beside it is a different claim from the
    same count on its own, and the second one reads as completeness it does not have.
    """
    boundaries = int(work.get("boundaries") or 0)
    if not boundaries:
        return []
    reported = list(work.get("reported") or [])
    rejected = int(work.get("rejected") or 0)
    undecided = dict(work.get("undecided") or {})
    crossings = _count_phrase(boundaries, "compaction boundary", "compaction boundaries")
    # Said as a tally of what it could settle, never as "none was found". The second reads as a
    # completed search, and with candidates the record cannot settle there was no completed search.
    parts = [f"{len(reported)} repeated with nothing they depend on changed"]
    if reported:
        named = ", ".join(str(r.get("label")) for r in reported[:3])
        more = f" and {len(reported) - 3} more" if len(reported) > 3 else ""
        parts[0] += f" ({named}{more})"
    if rejected:
        parts.append(f"{rejected} had an edit in between, so not repeated work")
    if undecided:
        which = ", ".join(f"{tool} ×{n}" if n > 1 else tool
                          for tool, n in sorted(undecided.items(), key=lambda kv: (-kv[1], kv[0]))[:3])
        parts.append(f"{sum(undecided.values())} the record cannot settle ({which})")
    return [_end_sentence(f"Repeats across {crossings}: " + ", ".join(parts))]


def verdict_lines(rows: list[dict[str, Any]]) -> list[str]:
    """One line each for the push, the latest commit and the working tree.

    Separately, because a session has no single true answer. 7668d5fa pushed at 21:46 over a suite
    that passed at 15:49 and then edited one more file at 21:47: the push was tested, the tree was
    not, and the one-sentence version said the false half.

    A `tested` line names the run and when it started -- the start, because what makes a run evidence
    for an edit is that it began after it. A reader then checks a timestamp instead of deciding who to
    believe.

    What came after what is decided by ORDER in the record, never by the clock, exactly as
    `stop_notice` decides it: a transcript is append-only, and its timestamps can be wrong, missing or
    non-monotonic. `realistic-session.jsonl` is non-monotonic -- an edit stamped 11:05 is followed in
    record order by passing runs stamped 10:10 and 10:11 -- so its report shows evidence whose clock
    reads earlier than the edit it covers. The verdict is right and the fixture's clock is not. Do not
    tidy the fixture to make this line look better; that is fitting the record to the tool.
    """
    return [line for line in (_verdict_line(row) for row in rows) if line]


def _verdict_line(row: dict[str, Any]) -> str:
    """One row's line, or "" when the row says nothing.

    Split out of `verdict_lines` so the report can band each row by its own `state` without
    zipping two lists and trusting them to stay the same length. `verdict_lines` is the same
    function it was and keeps its callers.
    """
    what = str(row.get("what") or "")
    state = str(row.get("state") or "")
    when = _clock(row.get("at"))
    edits = list(row.get("edits") or [])
    evidence = str(row.get("evidence") or "")
    head = f"{what} ({when})" if when else what
    if state == "unchanged":
        return ""  # nothing was edited: a verdict here would be reassurance, not a finding
    if state == "tested":
        return f"{head}: tested" + (f" — {evidence}" if evidence else "")
    since = _count_phrase(len(edits), "edit", "edits")
    said = "untested" if state == "untested" else "unconfirmed"
    line = f"{head}: {since} since, {said}"
    # The last thing known to have passed, even here: it bounds when the gap began.
    return line + (f" (last passing run: {evidence})" if evidence else "")


def _after_last_edit_line(after: dict[str, Any]) -> str:
    when = _clock(after.get("at"))
    prefix = f"After the last edit ({when}):" if when else "After the last edit:"
    tests = int(after.get("tests") or 0)
    checks = int(after.get("checks") or 0)
    if tests == 0 and checks == 0:
        unclassified = int(after.get("unclassified") or 0)
        if not unclassified:
            scripts = int(after.get("one_off_scripts") or 0)
            # Counted out loud: a one-off script may have checked something, and it is not a test.
            did = f"; {_count_phrase(scripts, 'one-off script', 'one-off scripts')} did" if scripts else ""
            return f"{prefix} no test or check command ran{did}"
        which = _unclassified_breakdown(after.get("unclassified_by_command") or {})
        which = f" ({which})" if which else ""
        ran = _count_phrase(unclassified, "unclassified command", "unclassified commands")
        # Unconfirmed, not absent: one of those commands may be the project's own test. The gate
        # still fails -- unknown is not passed -- but the sentence no longer denies the run.
        return f"{prefix} whether a test or check ran is unconfirmed; {ran} ran after it{which}"
    labels = list(after.get("test_labels") or [])
    test_bit = _count_phrase(tests, "test run", "test runs")
    if labels:
        test_bit = f"{test_bit} ({', '.join(labels)})"
    check_bit = _count_phrase(checks, "check", "checks")
    check_labels = list(after.get("check_labels") or [])
    if check_labels:
        check_bit = f"{check_bit} ({', '.join(check_labels)})"
    return f"{prefix} {test_bit}, {check_bit}"


def _loop_action(action: str) -> str:
    """A loop's step as shown to a reader: an edit's content key is how it is told apart, not shown.

    Only a change tool's step carries the key. A command is shown whole, even one that happens to
    end in something shaped like it, such as a comment naming a commit.
    """
    name, _, _ = action.partition(" ")
    return _CONTENT_MARK.sub("", action) if name in _CHANGE_TOOL_NAMES else action


def _loop_line(loop: Stalled) -> str:
    action = _loop_action(loop.action)
    name, _, short = action.partition(" ")
    if short:
        labelled = f"{name} `{short}`"
    else:
        labelled = name or "the same step"
    if loop.error:
        return (
            f"Looped: {loop.rounds} rounds of {labelled} failing the same way, with nothing new read"
        )
    return f"Looped: {loop.rounds} rounds of {labelled}, with nothing new read"


def _tool_breakdown(by_tool: dict[str, int]) -> str:
    if not by_tool:
        return ""
    ranked = sorted(by_tool.items(), key=lambda item: (-item[1], item[0]))
    top = ranked[:5]
    rest = ranked[5:]
    parts = [f"{name} {count}" for name, count in top]
    other = sum(count for _, count in rest)
    if other:
        parts.append(f"{other} other")
    return ", ".join(parts)


#: Tools that change a file. Their loop key carries what they changed, not only where.
_CHANGE_TOOL_NAMES = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
_CONTENT_MARK = re.compile(r" #[0-9a-f]{12}$")


def _short_input(call: ToolCall) -> str:
    data = call.input
    if call.name in ("Bash", "PowerShell"):
        command = data.get("command")
        if isinstance(command, str) and command:
            return command
    if not data:
        return ""  # a tool that took nothing: its name is the whole of what it did
    path = data.get("file_path")
    if isinstance(path, str) and path:
        if call.name in _CHANGE_TOOL_NAMES:
            # Four different edits to one file are four steps, not one step repeated. The loop watch
            # needs "enough of its arguments to tell two calls apart", so what an edit changes is part
            # of its key; the same edit tried again, the real loop, still matches itself.
            change = {key: value for key, value in data.items() if key != "file_path"}
            digest = hashlib.sha256(json.dumps(change, sort_keys=True, default=str).encode("utf-8")).hexdigest()
            return f"{path} #{digest[:12]}"
        return path
    return input_label(data)


def _not_read_line(not_read: int, reasons: dict[str, int] | Any) -> str:
    """`Not read: 0 lines.` unchanged; otherwise name the top reasons."""
    if not_read == 0:
        return "Not read: 0 lines."
    unit = "line" if not_read == 1 else "lines"
    counts = dict(reasons or {})
    if not counts:
        return f"Not read: {not_read} {unit}."
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    top = ranked[:3]
    rest = ranked[3:]
    parts = [f"{name} {count}" for name, count in top]
    if rest:
        lines = sum(count for _, count in rest)
        kinds = "1 other kind" if len(rest) == 1 else f"{len(rest)} other kinds"
        parts.append(f"{kinds} ({lines} {'line' if lines == 1 else 'lines'})")
    return f"Not read: {not_read} {unit} — {', '.join(parts)}."


def _duration_phrase(seconds: float | None) -> str:
    if seconds is None:
        return ""
    # Resumed sessions spanning days are not continuous hours of work.
    if seconds >= 48 * 3600:
        days = int(seconds // 86400)
        return f"spanning {days} day" if days == 1 else f"spanning {days} days"
    if seconds >= 24 * 3600:
        hours = int((seconds - 86400) // 3600)
        return f"spanning 1 day {hours}h"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(round(seconds / 60.0))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    rem = minutes % 60
    if rem:
        return f"{hours}h {rem} min"
    return f"{hours}h"


def _clock(at: float | None) -> str:
    if at is None:
        return ""
    return datetime.fromtimestamp(at).strftime("%H:%M")


def _newest_session(cwd: Path) -> Path | None:
    """The most recent session recorded for `cwd` by either agent.

    Both are searched, and the newer file wins. Looking only where Claude Code writes would have
    `assurance audit` say "no session recorded for this folder" to somebody who had just finished a
    Codex run in it — true about one agent, and read as true about the folder.
    """
    found = [
        path
        for path in (find_latest_session(cwd), find_latest_codex_session(cwd))
        if path is not None and path.is_file()
    ]
    return max(found, key=lambda path: path.stat().st_mtime) if found else None


def _where_sessions_live(limit: int = 400, head: int = 16384) -> list[tuple[str, int]]:
    """Folders that do have sessions, most first, read from the files both agents already wrote.

    The refusal this feeds is produced by scanning both roots, so at the moment it says "no session
    recorded for this folder" it already holds the answer to "then where?". Not saying it cost a
    user three runs and the conclusion that this tool could not read Codex: every one of his fifteen
    Codex sessions was in a single folder he happened not to be standing in, and each refusal was
    correct.

    Bounded on purpose — `limit` files, `head` bytes of each — because this runs on the path where
    something already went wrong, and a diagnostic that takes a minute is its own failure. `cwd` sits
    in the first few records of both formats, so the head is enough.
    """
    counts: Counter[str] = Counter()
    for root in (_looked_in(), _codex_looked_in()):
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.jsonl"))[:limit]:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    blob = handle.read(head)
            except OSError:
                continue
            for line in blob.splitlines():
                if '"cwd"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue  # a head cut mid-line is the normal case, not a problem
                folder = record.get("cwd") or (record.get("payload") or {}).get("cwd")
                if isinstance(folder, str) and folder:
                    counts[folder] += 1
                    break
    return counts.most_common()


def _try_these_instead(cwd: Path) -> str:
    """The sentence that names where to run it, or nothing when there is genuinely nowhere."""
    elsewhere = [(folder, n) for folder, n in _where_sessions_live() if folder != str(cwd)]
    if not elsewhere:
        return ""
    folder, n = elsewhere[0]
    # One folder named, the rest counted. "X, and 19 other folders — run it there" does not say
    # which there; the suggestion has to point at exactly one place to be followable.
    rest = ""
    if len(elsewhere) > 1:
        plural = "" if len(elsewhere) == 2 else "s"
        rest = f" ({len(elsewhere) - 1} other folder{plural} {'has' if len(elsewhere) == 2 else 'have'} some too.)"
    # Absolute, as recorded: `display_path` shortens relative to a session's cwd, and the point here
    # is that it is somewhere the reader is not standing.
    return (f" {n} {'session is' if n == 1 else 'sessions are'} recorded for {folder} — "
            f"run it there.{rest}")


def _looked_in() -> Path:
    import os

    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser() / "projects"
    return Path.home() / ".claude" / "projects"


def _codex_looked_in() -> Path:
    import os

    configured = os.environ.get("CODEX_HOME", "").strip()
    return (Path(configured).expanduser() if configured else Path.home() / ".codex") / "sessions"


if __name__ == "__main__":
    raise SystemExit(main())
