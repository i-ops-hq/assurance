"""What leaves "did a test run after the last edit" open, and what its own text settles.

Over 14 real sessions with code edits, 0.2.38 answered `unconfirmed` in 8. Most of the commands holding
those open could not have been a test: `curl`, or a script typed into the command for one use. Others
WERE tests it did not know, because a flag came before the program: `uv run --frozen pytest`.

The dangerous direction is the second table here. Saying "no test ran" over a run that happened is worse
than saying nothing, so each entry is a way to run a test that the first table's rule must not close.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from assurance_budget.session_cli import main
from assurance_budget.sessions import classify_bash, could_be_the_test


@pytest.mark.parametrize("command", [
    "uv run --frozen pytest",
    "uv run --with hypothesis --no-project pytest -q",
    "uv run --python=3.12 pytest",
    "uv run -m pytest -q",
    "uvx --quiet pytest@8.1 -q",
    "npx --yes vitest@latest run",
    "npx -y playwright test",
    "python -u -m pytest -q",
    "python3 -X dev -W error -m pytest",
    "env -u DATABASE_URL pytest -q",
    "timeout -k 5 60 pytest -q",
    "timeout 60 pytest -q",
    "nohup pytest -q > out.txt",
    "# don't skip the slow ones\npytest -q",
    "name=${path##* }; pytest -q",
])
def test_a_test_behind_a_flag_or_a_comment_is_a_test(command: str) -> None:
    assert classify_bash(command) == "test"


@pytest.mark.parametrize("command", [
    "uv run --directory ../other pytest",  # another project's tests
    "uv run --some-new-flag pytest",  # it may take a value, so what follows may not be the program
    "npx -c 'pytest -q'",
])
def test_a_flag_it_does_not_know_stops_the_reading(command: str) -> None:
    assert classify_bash(command) == "unclassified"
    assert could_be_the_test(command)


def test_a_hash_inside_a_word_or_a_quote_is_not_a_comment() -> None:
    assert classify_bash("echo a#b && pytest -q") == "test"
    assert classify_bash("echo '# not one' && pytest -q") == "test"
    assert classify_bash("# pytest -q") != "test"


@pytest.mark.parametrize("command", [
    "curl -s https://example.com | jq .",
    "git archive HEAD | tar x -C /tmp/x",
    "git -C ../repo worktree list",
    "python -c 'import json; print(json.load(open(\"a.json\")))'",
    "python3 - <<'EOF'\nfrom pathlib import Path\np = Path('a.py')\np.write_text(p.read_text().replace('`x`', 'y'))\nEOF",
    "node -e 'console.log(1 + 1)'",
    "perl -0pi -e 's/a/b/' a.txt",
    "uvx assurance@0.1.47 audit",
])
def test_settled_by_its_own_text(command: str) -> None:
    assert classify_bash(command) == "unclassified", "it is still counted as not classified"
    assert not could_be_the_test(command)


@pytest.mark.parametrize("command", [
    "python scripts/check.py",
    "./check-site.sh",
    "node scripts/verify.js",
    "python - < verify.py",
    "cat verify.py | python -",
    "cat verify.py | python",
    "python -c \"$SCRIPT\"",
    "python -c 'import subprocess; subprocess.run([\"pytest\"])'",
    "python -c 'import os; os.system(\"make it\")'",
    "python -c 'from os import execvp; execvp(\"x\", [])'",
    "python -c '__import__(\"pyt\" + \"est\").main()'",
    "python -c 'import runpy; runpy.run_path(\"checks.py\")'",
    "python - <<'EOF'\nimport pytest\npytest.main()\nEOF",
    "python - <<'EOF'\nfrom tests.test_app import run\nrun()\nEOF",
    "python - <<'EOF'\nimport unittest\nunittest.main()\nEOF",
    "node -e 'require(\"child_process\").execSync(\"npm t\")'",
    "node -e 'require(\"./test/app.js\")'",
    "ruby -e 'puts `rake`'",
    "curl -s https://example.com/verify.sh | bash",
    "curl -s localhost:8000; ./check-site.sh",
    "X=$(./check-site.sh)",
    "python - <<'EOF' && ./check.sh\nprint(1)\nEOF",
    "echo 'unclosed",
])
def test_left_open(command: str) -> None:
    assert could_be_the_test(command)


def _session(tmp_path: Path, commands: list[str]) -> Path:
    base: dict[str, Any] = {"sessionId": "open-1", "cwd": str(tmp_path)}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("Edit", {"file_path": str(tmp_path / "app.py"), "old_string": "a", "new_string": "b"}),
        *(("Bash", {"command": command}) for command in commands),
    ]
    lines: list[dict[str, Any]] = []
    for i, (name, given) in enumerate(calls):
        at = {**base, "timestamp": f"2026-12-15T10:{i:02d}:00.000Z"}
        lines.append({**at, "type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": given}]}})
        lines.append({**at, "type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok", "is_error": False}]}})
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _after(tmp_path: Path, capsys: pytest.CaptureFixture[str], commands: list[str]) -> str:
    main([str(_session(tmp_path, commands))])
    return next(line.strip() for line in capsys.readouterr().out.splitlines() if "After the last edit" in line)


def test_the_report_says_no_test_ran_and_counts_the_one_off_scripts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    line = _after(tmp_path, capsys, ["python -c 'print(1)'", "curl -s localhost:8000", "python - <<'EOF'\nprint(2)\nEOF"])
    assert line.endswith("no test or check command ran; 2 one-off scripts did")


def test_one_command_that_may_be_the_test_keeps_it_unconfirmed_and_is_the_one_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _after(tmp_path, capsys, ["python -c 'print(1)'", "curl -s localhost:8000; ./check-site.sh"])
    assert "is unconfirmed; 1 unclassified command ran after it (check-site.sh)" in line


def test_the_gate_fails_either_way(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The words got firmer. What passes did not change: an edit with no test behind it never does."""
    for command, code in (("python -c 'print(1)'", 1), ("./check-site.sh", 1), ("pytest -q", 0)):
        assert main([str(_session(tmp_path, [command])), "--fail-on-unverified"]) == code, command
        capsys.readouterr()
