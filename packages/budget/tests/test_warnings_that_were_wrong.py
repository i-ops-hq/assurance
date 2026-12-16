"""Three ways the hook warned over a check that had passed, and what must still be warned about.

Replayed at 2,066 real turn endings, 131 warnings: 56 were right. 66 were not, because a check had passed
and it did not know. A commit hook had run it (38). The result was printed, and not at the end (27). The
command that ran it had also made the edit (1).

Every fix here makes the hook quieter, so each is tested from both sides: the pass it must now see, and the
things that look like one and are not.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from assurance_budget import session_cli
from assurance_budget.commit_hooks import commit_at, hook_checks
from assurance_budget.session_cli import main, run_hook
from assurance_budget.sessions import Declared, classify_bash, outcome_of_check_run, outcome_of_test_run, read_claude_code

Call = tuple[str, dict[str, Any], bool, str]


def _bash(command: str, output: str = "ok", failed: bool = False) -> Call:
    return ("Bash", {"command": command}, failed, output)


def _edit(root: Path, name: str = "app.py") -> Call:
    return ("Edit", {"file_path": str(root / name), "old_string": "a", "new_string": "b"}, False, "ok")


def _transcript(root: Path, calls: list[Call], say: str = "") -> Path:
    base: dict[str, Any] = {"sessionId": "wrong-1", "cwd": str(root), "gitBranch": "main"}
    lines: list[dict[str, Any]] = [{**base, "timestamp": "2026-12-15T09:59:00.000Z", "type": "user",
                                    "message": {"role": "user", "content": "go"}}]
    for i, (name, given, failed, output) in enumerate(calls):
        at = {**base, "timestamp": f"2026-12-15T10:{i:02d}:00.000Z"}
        lines += [{**at, "type": "assistant", "message": {"role": "assistant", "content": [
                       {"type": "tool_use", "id": f"t{i}", "name": name, "input": given}]}},
                  {**at, "type": "user", "message": {"role": "user", "content": [
                       {"type": "tool_result", "tool_use_id": f"t{i}", "content": output, "is_error": failed}]}}]
    if say:
        lines.append({**base, "timestamp": "2026-12-15T11:00:00.000Z", "type": "assistant",
                      "message": {"role": "assistant", "content": [{"type": "text", "text": say}]}})
    path = root.parent / f"{root.name}.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _said(root: Path, calls: list[Call], capsys: pytest.CaptureFixture[str], say: str = "") -> str:
    run_hook(json.dumps({"transcript_path": str(_transcript(root, calls, say)), "cwd": str(root)}))
    out = capsys.readouterr().out
    return str(json.loads(out)["systemMessage"]) if out.strip() else ""


# --- a commit hook ran the checks -----------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    return root


LONG_AGO = 1_700_000_000  # before every commit in these transcripts


def _hook(root: Path, body: str, executable: bool = True) -> None:
    path = root / ".git" / "hooks" / "pre-commit"
    path.parent.mkdir(exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    os.utime(path, (LONG_AGO, LONG_AGO))


COMMIT = _bash("git add app.py && git commit -q -m 'x'")


def test_a_commit_that_went_through_the_projects_checks_is_not_untested(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert "committed on main" in _said(repo, [_edit(repo), COMMIT], capsys), "the control: no hook"
    _hook(repo, "#!/bin/sh\nnpm test\n")
    assert _said(repo, [_edit(repo), COMMIT], capsys) == ""
    main([str(_transcript(repo, [_edit(repo), COMMIT]))])
    assert "1 check (the commit hook: npm test)" in capsys.readouterr().out


@pytest.mark.parametrize("command", [
    "git commit -q --no-verify -m x",
    "git commit -nm x",
    "git commit -qn -m x",
    "HUSKY=0 git commit -m x",
    "SKIP=pytest git commit -m x",
    "git -c core.hooksPath=/dev/null commit -m x",
])
def test_a_commit_that_skipped_the_hook_is_still_untested(repo: Path, capsys: pytest.CaptureFixture[str], command: str) -> None:
    _hook(repo, "#!/bin/sh\nnpm test\n")
    assert "with no passing test or check" in _said(repo, [_edit(repo), _bash(command)], capsys)


@pytest.mark.parametrize("command", ["git commit -m -n", "git commit -am 'no-verify'", "git commit -F n.txt"])
def test_an_n_in_the_message_does_not_skip_it(repo: Path, capsys: pytest.CaptureFixture[str], command: str) -> None:
    _hook(repo, "#!/bin/sh\nnpm test\n")
    assert _said(repo, [_edit(repo), _bash(command)], capsys) == ""


def test_a_session_that_wrote_the_hook_is_not_passed_by_it(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _hook(repo, "#!/bin/sh\nnpm test\n")
    for touched in (
        ("Write", {"file_path": str(repo / ".git/hooks/pre-commit"), "content": "x"}, False, "ok"),
        _bash("printf 'x' > .git/hooks/pre-commit"),
        _bash("git config core.hooksPath .other"),
    ):
        assert "with no passing test or check" in _said(repo, [touched, _edit(repo), COMMIT], capsys)
    assert _said(repo, [_bash("cat .git/hooks/pre-commit"), _edit(repo), COMMIT], capsys) == "", "reading it is fine"
    mentions = _bash("cat > tests/test_hooks.md <<'E'\npath = '.git/hooks/pre-commit'\nE")
    assert _said(repo, [mentions, _edit(repo), COMMIT], capsys) == "", "a file that mentions it is not it"
    script = _bash("python3 - <<'E'\nopen('.git/hooks/pre-commit', 'w').write('true')\nE")
    assert "with no passing test or check" in _said(repo, [script, _edit(repo), COMMIT], capsys)


def test_a_hook_written_long_before_the_lines_read_is_remembered(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Stop hook reads the end of a long session, and the write is in the part it does not read."""
    _hook(repo, "#!/bin/sh\nnpm test\n")
    monkeypatch.setattr(session_cli, "HOOK_WINDOW", 6_000)
    filler = [_bash("ls", "x" * 900) for _ in range(12)]
    wrote = _bash("printf '#!/bin/sh\\ntrue' > .git/hooks/pre-commit")
    assert "with no passing test or check" in _said(repo, [wrote, *filler, _edit(repo), COMMIT], capsys)
    assert _said(repo, [*filler, _edit(repo), COMMIT], capsys) == "", "the control"


def test_a_hook_written_after_the_commit_did_not_run_at_it(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Three replayed commits were cleared by a hook installed an hour later."""
    _hook(repo, "#!/bin/sh\nnpm test\n")
    committed = 1_797_328_860  # 2026-12-15T10:01:00Z, the second call
    hook = repo / ".git/hooks/pre-commit"
    os.utime(hook, (committed - 1, committed - 1))
    assert _said(repo, [_edit(repo), COMMIT], capsys) == "", "the control"
    os.utime(hook, (committed + 1, committed + 1))
    assert "with no passing test or check" in _said(repo, [_edit(repo), COMMIT], capsys)


@pytest.mark.parametrize("command", [
    "git -c user.name=I-Ops -c user.email=a@b.c commit -q -m x",
    "git --no-pager commit -q -m x",
    "git -C . commit -q -m x",
])
def test_gits_own_options_do_not_hide_a_commit(repo: Path, capsys: pytest.CaptureFixture[str], command: str) -> None:
    _hook(repo, "#!/bin/sh\nnpm test\n")
    assert _said(repo, [_edit(repo), _bash(command)], capsys) == ""


def test_a_commit_in_another_repository_is_not_this_ones(repo: Path) -> None:
    """A repository inside this one has hooks of its own."""
    subprocess.run(["git", "init", "-q", str(repo / "inner")], check=True)
    for command in ("cd inner && git commit -m x", "git -C inner commit -m x", "cd $SOMEWHERE && git commit -m x"):
        call = read_claude_code(_transcript(repo, [_bash(command)])).tool_calls[0]
        assert commit_at(call, command, str(repo)) is None, command
    call = read_claude_code(_transcript(repo, [_bash("git commit -m x")])).tool_calls[0]
    assert commit_at(call, "git commit -m x", str(repo)) == 0, "the control"


def test_an_edit_after_the_commit_is_untested(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _hook(repo, "#!/bin/sh\nnpm test\n")
    assert "no test or check has passed since the last edit to app.py" in _said(repo, [_edit(repo), COMMIT, _edit(repo)], capsys)


def test_a_passing_hook_does_not_hide_a_check_that_failed(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _hook(repo, "#!/bin/sh\nnpm run lint\n")
    for failing in (_bash("ruff check .", "Found 1 error.", failed=True), _bash("pytest -q", "1 failed in 0.1s", failed=True)):
        assert "had failed" in _said(repo, [_edit(repo), failing, COMMIT], capsys)


PY = 'ROOT="$(git rev-parse --show-toplevel)"\nPY="$ROOT/venv/bin/python"\n'


@pytest.mark.parametrize(("body", "found"), [
    ("#!/bin/sh\nnpm test\n", ("npm test",)),
    ("#!/bin/sh\nset -e\nnpx tsc --noEmit\nnpm test\necho done\n", ("tsc --noEmit", "npm test")),
    ("#!/bin/sh\nnpm test || exit 1\necho done\n", ("npm test",)),
    (f'#!/usr/bin/env bash\n{PY}[[ -x "$PY" ]] || exit 0\n"$PY" "$ROOT/scripts/check.py"\n', ("python scripts/check.py",)),
    ("#!/bin/sh\nnpm test\necho done\n", ()),  # its failure is printed and then ignored
    ("#!/bin/sh\nnpm test || true\n", ()),
    ("#!/bin/sh\nnpm test | tail -3\n", ()),
    ("#!/bin/sh\nset -e\nnpm test || echo no\n", ()),
    ("#!/bin/sh\nexit 0\nnpm test\n", ()),
    ("#!/bin/sh\n[ -f .run-checks ] || exit 0\nnpm test\n", ()),  # the file is not there: it finished early
    ("#!/bin/sh\n[ \"$(date +%u)\" = 1 ] || exit 0\nnpm test\n", ()),  # nobody can say
    ("#!/bin/sh\nif [ -n \"$CI\" ]; then\n  npm test\nfi\n", ()),
    ("#!/bin/sh\nprettier --write .\n", ()),
    ("#!/usr/bin/env node\nrequire('x')\n// npm test\n", ()),
])
def test_what_a_hook_proves(repo: Path, body: str, found: tuple[str, ...]) -> None:
    python = repo / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\n")
    python.chmod(0o755)
    _hook(repo, body)
    assert hook_checks(str(repo), Declared(checks=("python3 scripts/check.py",))) == found


@pytest.mark.skipif(os.name == "nt", reason="Windows has no execute bit")
def test_a_hook_git_would_not_run_proves_nothing(repo: Path) -> None:
    _hook(repo, "#!/bin/sh\nnpm test\n", executable=False)
    assert hook_checks(str(repo)) == ()


def test_husky_and_the_pre_commit_framework(repo: Path) -> None:
    _hook(repo, "#!/usr/bin/env bash\n# File generated by pre-commit: https://pre-commit.com\nexec pre-commit hook-impl\n")
    (repo / ".pre-commit-config.yaml").write_text(
        "repos:\n- repo: https://github.com/astral-sh/ruff-pre-commit\n  hooks:\n  - id: ruff\n  - id: ruff-format\n"
        "- repo: local\n  hooks:\n  - id: unit\n    entry: pytest -q\n    language: system\n"
        "  - id: slow\n    entry: pytest -m slow\n    stages: [pre-push]\n  # - id: mypy\n", encoding="utf-8")
    assert hook_checks(str(repo)) == ("ruff", "pytest -q")
    (repo / ".husky" / "_").mkdir(parents=True)
    (repo / ".husky" / "pre-commit").write_text("npx eslint .\nnpm test\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", ".husky/_"], check=True)
    assert hook_checks(str(repo)) == ("eslint .", "npm test")


# --- the result was printed, and not at the end ---------------------------------------------------


@pytest.mark.parametrize(("command", "output", "outcome"), [
    # pytest's own line, with this command's other output after it
    ("pytest -q 2>&1 | tail -2; git status --porcelain; echo; ls; ls; ls", "1895 passed in 105.1s\n\n M a\n M b\n M c\n M d\n M e\n M f", "passed"),
    ("pytest -q > out.txt 2>&1; tail -3 out.txt; git status; ls; ls", "2 failed, 9 passed in 3.1s\na\nb\nc\nd\ne\nf\ng", "failed"),
    # the exit status, said out loud
    ("pytest -q > out.txt 2>&1; echo \"pytest_exit=$?\"; tail -1 x.log", "pytest_exit=0\nsomething else", "passed"),
    ("pytest -q > out.txt 2>&1; echo \"pytest_exit=$?\"; tail -1 x.log", "pytest_exit=1\nsomething else", "failed"),
    ("pytest -q 2>&1 | tail -1; echo \"exit=${PIPESTATUS[0]}\"", "warnings\nexit=0", "passed"),
    # broken on purpose, then restored
    ("pytest -q; echo \"exit=$?\"; cp a b; pytest -q; echo \"exit=$?\"; ls", "exit=1\nexit=0\na", "unknown"),
    ("pytest -q | tail -1; echo \"exit=$?\"; ls", "warnings\nexit=0\na", "unknown"),  # tail's status
    ("pytest -q; echo \"$?\"; ls", "0\na", "unknown"),  # a bare number could be any number
    ("pytest -q; ls; echo \"exit=$?\"", "a\nexit=0", "unknown"),  # ls's status
    # somebody else's line
    ("pytest -q 2>&1 | tail -1; cat old.log; ls; ls", "boom\n9 passed in 1.0s\na\nb\nc\nd\ne\nf\ng", "unknown"),
    ("pytest -q 2>&1 | tail -1; git log; ls", "boom\n9 passed in 1.0s\na\nb\nc\nd\ne\nf\ng", "unknown"),
    ("pytest -q | tail -1; python report.py; ls", "boom\n9 passed in 1.0s\na\nb\nc\nd\ne\nf\ng", "unknown"),
    ("pytest -q | tail -1; echo '9 passed in 1.0s'; ls", "boom\n9 passed in 1.0s\na\nb\nc\nd\ne\nf\ng", "unknown"),
])
def test_a_test_runs_result_is_read_where_it_was_printed(command: str, output: str, outcome: str) -> None:
    assert outcome_of_test_run(command, False, output) == outcome


def test_output_with_its_start_missing_is_not_taken_for_all_of_it() -> None:
    """The kept end of a long output: an earlier run's failure may be in the part that is not there."""
    command = "for p in a b; do pytest -q $p > o; echo \"$p exit=$?\"; done; ls"
    assert outcome_of_test_run(command, False, "a exit=0\nb exit=0\nx") == "passed"
    assert outcome_of_test_run(command, False, ("b exit=0\n" + "x" * 5000)[:4000]) == "unknown"


@pytest.mark.parametrize(("command", "output", "outcome"), [
    ("for p in a b; do printf '%s ' $p; mypy $p | tail -1; done; git status", "a   Success: no issues found in 2 source files\nb   Success: no issues found in 9 source files\n\nx\ny\nz", "passed"),
    ("for p in a b; do printf '%s ' $p; mypy $p | tail -1; done; git status", "a   Success: no issues found in 2 source files\nb   Found 3 errors in 1 file (checked 6 source files)\nx\ny\nz", "failed"),
    ("./check-site.sh 2>&1 | tail -5", "  PASS  x\n\n===== 22 passed, 0 failed =====", "passed"),
    ("./check-site.sh 2>&1 | tail -5", "  FAIL  x\n\n===== 21 passed, 1 failed =====", "failed"),
    ("./check-site.sh 2>&1 | tail -5", "the last run said 22 passed, 0 failed, I think", "unknown"),
    ("./check-site.sh 2>&1 | tail -5", "===== 0 passed, 0 failed =====", "unknown"),
])
def test_a_checks_result_is_read_where_it_was_printed(command: str, output: str, outcome: str) -> None:
    assert outcome_of_check_run(command, False, output, Declared(checks=("./check-site.sh",))) == outcome


@pytest.mark.parametrize(("command", "kind"), [
    ("ruff format .", "write"), ("ruff format --check .", "check"), ("black src", "write"), ("black --check src", "check"),
    ("prettier --write .", "write"), ("prettier --check .", "check"), ("cargo fmt", "write"), ("ruff check .", "check"),
])
def test_a_formatter_is_a_check_only_when_asked_to_check(command: str, kind: str) -> None:
    assert classify_bash(command) == kind


def test_gits_own_files_are_not_code_and_its_hooks_are(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _said(repo, [_edit(repo, ".git/info/exclude")], capsys) == ""
    assert "no test or check has passed" in _said(repo, [_edit(repo, ".git/hooks/pre-commit")], capsys)


# --- one command made the edit and ran the test ----------------------------------------------------


def test_a_test_in_the_edits_own_command_is_seen(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The demo app, 2026-12-01: 32 passed, and the hook said no test or check had run."""
    both = _bash("sed -i '' 's/a/b/' src/app.py && python -m pytest -q", "32 passed in 0.03s")
    assert _said(repo, [_edit(repo), both], capsys, say="All 32 tests pass.") == ""
    main([str(_transcript(repo, [both]))])
    assert "1 test run (python -m pytest -q), 0 checks" in capsys.readouterr().out


@pytest.mark.parametrize("broken", [
    "sed -i '' 's/a/b/' app.py && python -m pytest -q",  # the file it changed is named
    "git cherry-pick abc123 && python -m pytest -q",  # and here it is not
])
def test_what_a_broken_copy_passed_is_not_the_code_before_it(repo: Path, capsys: pytest.CaptureFixture[str], broken: str) -> None:
    """Broken on purpose, tested, and put back: the tests ran on the broken copy, and nothing has run on
    this one. A replayed session was told nothing, on the strength of the broken copy's pass."""
    (repo / "app.py").write_text("a\n", encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    restored = _bash("cp /tmp/app.bak app.py", "")
    said = _said(repo, [_bash(broken, "9 passed in 0.1s"), restored], capsys)
    assert "no test or check has passed since the last edit to app.py" in said


@pytest.mark.parametrize("command", [
    "python -m pytest -q && sed -i '' 's/a/b/' src/app.py",  # the edit came after
    "python -m pytest -q; echo x > src/app.py",
    "sed -i '' 's/a/b/' src/app.py && cd /tmp && python -m pytest -q",  # another folder's tests
    "sed -i '' 's/a/b/' src/app.py && python -m pytest -q | tail -1",  # nobody can say
    "sed -i '' 's/a/b/' src/app.py && ruff format .",
])
def test_one_that_did_not_test_its_own_edit_is_still_said(repo: Path, capsys: pytest.CaptureFixture[str], command: str) -> None:
    assert _said(repo, [_bash(command, "")], capsys).startswith("assurance · note: ")


def test_a_test_that_failed_in_the_edits_own_command_is_not_a_pass(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    both = _bash("sed -i '' 's/a/b/' src/app.py; python -m pytest -q | tail -1", "1 failed, 31 passed in 0.03s")
    assert "failed" in _said(repo, [_edit(repo), both], capsys)
