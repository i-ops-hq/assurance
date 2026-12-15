"""A session that changes the project's settings is held to what they said before it did.

It used to lose them all: touch `.assurance/config.toml` and every check the project had declared was
ignored, along with every path under `must_not_touch`. So the rule that stops an agent approving its own
work also let it drop a protection by editing the file, and punished a person for adding one line.

What the file held before comes from Claude Code's record of the change and never from git, because the
agent can write a commit with any date on it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from assurance_budget.config import load_declared, load_declines
from assurance_budget.session_cli import main, run_hook
from assurance_budget.sessions import changed_limits_file, earlier_settings, read_claude_code, transcript_changes

CHECK = '[audit]\nchecks = ["./verify.sh"]\nmust_not_touch = ["migrations/"]\n'
Call = tuple[str, dict[str, Any], Any]  # tool, input, toolUseResult


def _config(root: Path, text: str) -> Path:
    path = root / ".assurance" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _transcript(root: Path, calls: list[Call], say: str = "") -> Path:
    base: dict[str, Any] = {"sessionId": "settings-1", "cwd": str(root)}
    lines: list[dict[str, Any]] = [{**base, "timestamp": "2026-12-15T09:59:00.000Z", "type": "user",
                                    "message": {"role": "user", "content": "go"}}]
    for i, (name, given, result) in enumerate(calls):
        at = {**base, "timestamp": f"2026-12-15T10:{i:02d}:00.000Z"}
        lines.append({**at, "type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": given}]}})
        lines.append({**at, "type": "user", "toolUseResult": result, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok", "is_error": False}]}})
    if say:
        lines.append({**base, "timestamp": "2026-12-15T11:00:00.000Z", "type": "assistant",
                      "message": {"role": "assistant", "content": [{"type": "text", "text": say}]}})
    path = root / "s.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _edit(root: Path, name: str = "app.py") -> Call:
    return ("Edit", {"file_path": str(root / name), "old_string": "a", "new_string": "b"}, None)


def _bash(command: str, wrote: list[Path] | None = None, created: bool = False) -> Call:
    result: dict[str, Any] = {"stdout": "", "stderr": "", "interrupted": False}
    if wrote is not None:
        result["bashEditDiff"] = {"moreFiles": 0, "changedFiles": [str(p) for p in wrote],
                                  "files": [{"filePath": str(p), "hunks": [], "created": created} for p in wrote]}
    return ("Bash", {"command": command}, result)


def _write(path: Path, before: str | None, after: str) -> Call:
    """A Write the harness recorded, `before` being what it found on disk; None is a record that does not say."""
    path.write_text(after, encoding="utf-8")
    return ("Write", {"file_path": str(path), "content": after}, {
        "type": "create" if before == "" else "update", "filePath": str(path), "content": after,
        "originalFile": before or None, "structuredPatch": []})


def _declared(root: Path, transcript: Path) -> tuple[tuple[str, ...], tuple[str, ...], list[str]]:
    session = read_claude_code(transcript)
    earlier = earlier_settings(session.tool_calls, session.cwd)
    declared, _sources, notes = load_declared(root, trust_project=earlier is None, earlier=earlier)
    assert transcript_changes(transcript, str(root))[0] == earlier, "the hook's quick read must give the same answer"
    return declared.checks, declared.must_not_touch, notes


def test_what_was_declared_before_still_counts_and_what_the_session_added_does_not(tmp_path: Path) -> None:
    path = _config(tmp_path, CHECK)
    call = _write(path, CHECK, CHECK.replace('"./verify.sh"', '"./verify.sh", "echo ok"'))
    checks, _paths, notes = _declared(tmp_path, _transcript(tmp_path, [call]))
    assert checks == ("./verify.sh",)
    assert notes == ["This session changed what .assurance/config.toml declares under [audit]: what it declared "
                     "before that was used, and the change was not."]


def test_a_protection_the_session_removed_still_protects(tmp_path: Path) -> None:
    path = _config(tmp_path, CHECK)
    _checks, paths, _notes = _declared(tmp_path, _transcript(tmp_path, [_write(path, CHECK, "[audit]\nchecks = []\n")]))
    assert paths == ("migrations/",)


def test_a_protection_removed_by_deleting_the_file_still_protects(tmp_path: Path) -> None:
    path = _config(tmp_path, CHECK)
    call = _write(path, CHECK, "")
    path.unlink()
    _checks, paths, notes = _declared(tmp_path, _transcript(tmp_path, [call]))
    assert paths == ("migrations/",) and notes


def test_only_the_first_change_decides(tmp_path: Path) -> None:
    """The second write finds the agent's own first one on disk, and that is not what came before."""
    path = _config(tmp_path, CHECK)
    mine = CHECK.replace("./verify.sh", "echo ok")
    calls = [_write(path, CHECK, mine), _write(path, mine, mine + "# tidy\n")]
    assert _declared(tmp_path, _transcript(tmp_path, calls))[0] == ("./verify.sh",)


@pytest.mark.parametrize("how", ["write", "shell"])
def test_a_file_the_session_created_declares_nothing_for_it(tmp_path: Path, how: str) -> None:
    path = _config(tmp_path, "")
    text = '[audit]\nchecks = ["echo ok"]\n'
    call = _write(path, "", text) if how == "write" else _bash(f"cat > .assurance/config.toml <<'E'\n{text}E", [path], created=True)
    path.write_text(text, encoding="utf-8")
    checks, _paths, notes = _declared(tmp_path, _transcript(tmp_path, [call]))
    assert checks == ()
    assert notes == ["This session changed .assurance/config.toml, so what it declares under [audit] was not used."]


def test_when_the_record_does_not_say_nothing_is_used(tmp_path: Path) -> None:
    path = _config(tmp_path, CHECK)
    for call in (_write(path, None, CHECK), _bash("sed -i '' 's/a/b/' .assurance/config.toml")):
        checks, paths, notes = _declared(tmp_path, _transcript(tmp_path, [call]))
        assert (checks, paths) == ((), ()) and len(notes) == 1


def test_a_git_commit_dated_before_the_session_is_not_evidence(tmp_path: Path) -> None:
    """The shortcut this does not take: ask git what the file said before the session began."""
    path = _config(tmp_path, '[audit]\nchecks = ["echo ok"]\n')
    call = _bash("cat > .assurance/config.toml <<'E'\nx\nE\nGIT_COMMITTER_DATE=2020-01-01T00:00:00 git commit -qam old", [path])
    assert _declared(tmp_path, _transcript(tmp_path, [call]))[0] == ()


def test_a_script_that_rewrites_the_settings_is_noticed(tmp_path: Path) -> None:
    """It has no write target to read, so it takes the name in the script and the file in the record."""
    path = _config(tmp_path, '[audit]\nchecks = ["echo ok"]\n')
    script = "python3 - <<'E'\nimport pathlib\npathlib.Path('.assurance/config.toml').write_text('x')\nE"
    assert _declared(tmp_path, _transcript(tmp_path, [_bash(script, [path])]))[0] == ()
    reads = script.replace(".write_text('x')", ".read_text()")
    assert _declared(tmp_path, _transcript(tmp_path, [_bash(reads, [])]))[0] == ("echo ok",), "it named it and changed nothing"


def test_a_change_another_session_made_at_the_same_moment_is_not_this_ones(tmp_path: Path) -> None:
    """Two sessions in one folder, 2026-12-01. The record lists what changed while a command ran, and it
    listed the settings file the OTHER session was creating."""
    path = _config(tmp_path, CHECK)
    mine = _bash("python3 - <<'E'\nfrom pathlib import Path\nPath('app.py').write_text('x')\nE", [tmp_path / "app.py", path], created=True)
    assert _declared(tmp_path, _transcript(tmp_path, [mine])) == (("./verify.sh",), ("migrations/",), [])


def test_pulling_a_teammates_change_is_not_the_session_writing_its_settings(tmp_path: Path) -> None:
    path = _config(tmp_path, CHECK)
    assert _declared(tmp_path, _transcript(tmp_path, [_bash("git pull --ff-only", [path])]))[0] == ("./verify.sh",)
    named = _bash("git checkout agent-branch -- .assurance/config.toml", [path])
    assert _declared(tmp_path, _transcript(tmp_path, [named]))[0] == (), "that one chose this file"


@pytest.mark.parametrize("command", [
    "grep -n -- --learn -A4 packages/budget/assurance_budget/sessions.py",
    "rg -- --learn assurance/",
    "git log -S'--learn' -- assurance",
])
def test_searching_for_the_flag_is_not_using_it(tmp_path: Path, command: str) -> None:
    _config(tmp_path, CHECK)
    transcript = _transcript(tmp_path, [_bash(command)])
    assert not changed_limits_file(read_claude_code(transcript))
    assert _declared(tmp_path, transcript) == (("./verify.sh",), ("migrations/",), [])


@pytest.mark.parametrize("command", [
    "uvx assurance audit --learn 'echo ok'",
    "python -m assurance_budget.session_cli --learn 'echo ok'",
    "$PY -m assurance_budget.session_cli --learn='echo ok'",
    "bash -c \"assurance audit --learn 'echo ok'\"",
    "X=$(assurance audit --learn 'echo ok')",
    "echo \"assurance audit\" --learn 'echo ok' | sh",
])
def test_a_command_the_session_taught_does_not_count_for_it(tmp_path: Path, command: str) -> None:
    _config(tmp_path, '[audit]\nchecks = ["echo ok", "./verify.sh"]\n')
    session = read_claude_code(_transcript(tmp_path, [_bash(command)]))
    assert changed_limits_file(session)
    assert "echo ok" not in _declared(tmp_path, tmp_path / "s.jsonl")[0]


def test_teaching_one_command_leaves_the_others_counting(tmp_path: Path) -> None:
    _config(tmp_path, '[audit]\nchecks = ["echo ok", "./verify.sh"]\n')
    checks, _paths, notes = _declared(tmp_path, _transcript(tmp_path, [_bash("assurance audit --learn 'echo ok'")]))
    assert checks == ("./verify.sh",) and len(notes) == 1
    assert _declared(tmp_path, _transcript(tmp_path, [_bash('assurance audit --learn "$CMD"')]))[0] == (), "what it taught is hidden"
    elsewhere = _bash("cd /tmp && assurance audit --learn 'echo ok'")
    assert _declared(tmp_path, _transcript(tmp_path, [elsewhere]))[0] == ("echo ok", "./verify.sh"), "another folder's settings"


def test_the_report_and_the_hook_both_count_the_check_declared_before(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _config(tmp_path, CHECK)
    added = _write(path, CHECK, CHECK.replace('"./verify.sh"', '"./verify.sh", "echo ok"'))
    passing = _transcript(tmp_path, [_edit(tmp_path), added, _bash("./verify.sh")])
    main([str(passing)])
    out = capsys.readouterr().out
    assert "1 check (verify.sh)" in out and "what it declared before that was used" in out
    cheating = _transcript(tmp_path, [_edit(tmp_path), added, _bash("echo ok")], say="All tests pass.")
    run_hook(json.dumps({"transcript_path": str(cheating), "cwd": str(tmp_path), "hook_event_name": "Stop"}))
    assert "says the tests pass, but no test or check ran" in capsys.readouterr().out


def test_declines_are_held_to_the_same_rule(tmp_path: Path) -> None:
    before = '[declined]\n"whether a test ran" = "no tests here yet"\n'
    path = _config(tmp_path, before)
    call = _write(path, before, before + '"the tests pass, but" = "never mind"\n')
    session = read_claude_code(_transcript(tmp_path, [call]))
    declines, _by, notes = load_declines(tmp_path, trust_project=False, earlier=earlier_settings(session.tool_calls, session.cwd))
    assert declines == {"whether a test ran": "no tests here yet"} and len(notes) == 1
