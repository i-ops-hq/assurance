"""An edit made by a script inside a command: `python3 - <<'PY' … p.write_text(…)`.

Measured over 681 changes to project code in real sessions, 2026-12-15: 392 were made this way and 13 of those
were seen, so the hook was silent over most of what it exists to ask about. The command's words cannot say what
a script changed. Claude Code records it (`bashEditDiff`), and a record of what changed WHILE a command ran can
name another session's file, so each test here has its other side: the record alone is never enough.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from assurance_budget.commit_hooks import commit_at, hook_checks, touches_the_hook
from assurance_budget.session_cli import run_hook
from assurance_budget.sessions import (
    Declared,
    changed_paths_in_project,
    classify_bash,
    edited_paths,
    read_claude_code,
    verifies_after_its_own_edit,
)

Step = tuple[str, str, tuple[str, ...]]  # command, output, the files recorded as changed while it ran

SCRIPT = "python3 - <<'PY'\nfrom pathlib import Path\np = Path('src/app.py'); s = p.read_text()\np.write_text(s.replace('a', 'b'))\nPY"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    return root


def _transcript(root: Path, steps: list[Step], say: str = "") -> Path:
    base: dict[str, Any] = {"sessionId": "script-1", "cwd": str(root), "gitBranch": "main"}
    lines: list[dict[str, Any]] = [{**base, "timestamp": "2026-12-15T09:59:00.000Z", "type": "user",
                                    "message": {"role": "user", "content": "go"}}]
    for i, (command, output, wrote) in enumerate(steps):
        at = {**base, "timestamp": f"2026-12-15T10:{i:02d}:00.000Z"}
        result: dict[str, Any] = {"stdout": output, "stderr": "", "interrupted": False}
        if wrote:
            result["bashEditDiff"] = {"files": [{"filePath": str(root / path), "hunks": []} for path in wrote]}
        lines += [{**at, "type": "assistant", "message": {"role": "assistant", "content": [
                       {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": command}}]}},
                  {**at, "type": "user", "toolUseResult": result, "message": {"role": "user", "content": [
                       {"type": "tool_result", "tool_use_id": f"t{i}", "content": output, "is_error": False}]}}]
    if say:
        lines.append({**base, "timestamp": "2026-12-15T11:00:00.000Z", "type": "assistant",
                      "message": {"role": "assistant", "content": [{"type": "text", "text": say}]}})
    path = root.parent / f"{root.name}.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _said(root: Path, steps: list[Step], capsys: pytest.CaptureFixture[str], say: str = "") -> str:
    run_hook(json.dumps({"transcript_path": str(_transcript(root, steps, say)), "cwd": str(root)}))
    out = capsys.readouterr().out
    return str(json.loads(out)["systemMessage"]) if out.strip() else ""


def _edited(root: Path, command: str, *wrote: str) -> list[str]:
    call = read_claude_code(_transcript(root, [(command, "ok", wrote)])).tool_calls[0]
    return [os.path.relpath(path, root).replace(os.sep, "/") for path in edited_paths(call, str(root))]


# --- what counts --------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    SCRIPT,
    "python3 -I - <<'PY'\nimport io\np = 'src/app.py'; s = io.open(p, encoding='utf-8').read()\nio.open(p, 'w', encoding='utf-8').write(s)\nPY",
    "cd src && python3 -c \"p='app.py'; s=open(p).read(); open(p,'w').write(s)\"",
    "node - <<'JS'\nconst fs = require('fs'); fs.writeFileSync('src/app.py', 'x')\nJS",
    "uv run python - <<'PY'\nimport json\njson.dump({}, open('src/app.py', 'w'))\nPY",
    "S=/tmp/x; cat > \"$S/edit.py\" <<'PY'\nfrom pathlib import Path\nPath('src/app.py').write_text('x')\nPY\npython3 \"$S/edit.py\"",
    "for f in 1; do python3 - <<'PY'\nopen('src/app.py', 'a').write('x')\nPY\ndone",
])
def test_a_script_that_names_and_writes_a_changed_file_edited_it(repo: Path, command: str) -> None:
    assert _edited(repo, command, "src/app.py") == ["src/app.py"]


@pytest.mark.parametrize(("command", "wrote"), [
    (SCRIPT, ()),  # not recorded as changed: nothing to go on
    (SCRIPT, ("src/other.py",)),  # another session's file, changed at that moment
    (SCRIPT.replace("app.py", "my-app.py"), ("src/app.py",)),  # a name inside a longer name
    ("python3 - <<'PY'\nprint(open('src/app.py').read())\nPY", ("src/app.py",)),  # it only reads
    ("grep -n write_text src/app.py", ("src/app.py",)),  # no script
    ("cat > /tmp/edit.py <<'PY'\nopen('src/app.py', 'w').write('x')\nPY", ("src/app.py",)),  # saved, never run
    ("python3 scripts/build.py && git diff -- src/app.py", ("src/app.py",)),  # a generator's own business
    ("cat > /tmp/a.md <<'E'\nrun p.write_text on src/app.py\nE\npython3 -c 'print(1)'", ("src/app.py",)),  # prose beside a script
])
def test_the_record_alone_never_blames_a_command(repo: Path, command: str, wrote: tuple[str, ...]) -> None:
    assert _edited(repo, command, *wrote) == []


def test_a_file_outside_the_project_is_not_its_code(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo / "inner")], check=True)
    inner = "python3 - <<'PY'\nopen('inner/app.py', 'w').write('x')\nPY"
    assert _edited(repo, inner, "inner/app.py") == [], "a repository nested in this one has code of its own"
    above = "python3 - <<'PY'\nopen('../app.py', 'w').write('x')\nPY"
    call = read_claude_code(_transcript(repo, [(above, "ok", ("../app.py",))])).tool_calls[0]
    assert changed_paths_in_project(call, str(repo)) == () and edited_paths(call, str(repo)) == []


# --- what the hook says -------------------------------------------------------------------------------


def test_the_hook_asks_about_an_edit_a_script_made(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _said(repo, [(SCRIPT, "ok", ())], capsys) == "", "the control: no record, no edit"
    assert "no test or check has passed since the last edit to src/app.py" in _said(repo, [(SCRIPT, "ok", ("src/app.py",))], capsys)
    assert _said(repo, [(SCRIPT, "ok", ("src/app.py",)), ("pytest -q", "3 passed in 0.1s", ())], capsys) == ""


def test_a_test_before_the_scripts_edit_does_not_cover_it(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The one that matters most: a pass, then an edit nobody saw, read as code that passed."""
    steps: list[Step] = [("pytest -q", "3 passed in 0.1s", ()), (SCRIPT, "ok", ("src/app.py",))]
    assert "after the last edit to src/app.py" in _said(repo, steps, capsys, say="All 3 tests pass.")


@pytest.mark.parametrize(("command", "after"), [
    (SCRIPT + "\npython -m pytest -q", True),
    ("python -m pytest -q\n" + SCRIPT, False),
])
def test_a_test_in_the_same_command_counts_only_after_the_script(repo: Path, command: str, after: bool) -> None:
    call = read_claude_code(_transcript(repo, [(command, "3 passed in 0.1s", ("src/app.py",))])).tool_calls[0]
    assert verifies_after_its_own_edit(call, str(repo)) is after


def test_a_protected_path_a_script_changed_is_seen(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`must_not_touch` reads the same list of changed files, so a script walked past it too."""
    (repo / ".assurance").mkdir()
    (repo / ".assurance" / "config.toml").write_text("[audit]\nmust_not_touch = ['src/**']\n", encoding="utf-8")
    transcript = _transcript(repo, [(SCRIPT, "ok", ("src/app.py",))])
    assert changed_paths_in_project(read_claude_code(transcript).tool_calls[0], str(repo)) == ("src/app.py",)
    assert "this turn changed src/app.py" in _said(repo, [(SCRIPT, "ok", ("src/app.py",))], capsys)


# --- checks it did not know were checks ---------------------------------------------------------------


@pytest.mark.parametrize(("command", "kind"), [
    ("python3 scripts/status_page.py --check", "check"),
    ("./stamp.sh --check", "check"),
    ("node scripts/sync.mjs --check", "check"),
    ("node --check src/a.js", "unclassified"),  # Node's own flag: it parses the file
    ("python3 scripts/status_page.py", "unclassified"),
    ("python3 -m pytest --version", "read"),
    ("pytest --help", "read"),
    ("pytest -q", "test"),
])
def test_a_script_told_to_check_is_a_check_and_asking_a_version_is_not(command: str, kind: str) -> None:
    assert classify_bash(command) == kind


LONG_AGO = 1_700_000_000


def _hook(root: Path, script: str, name: str = "scripts/squiggles.py") -> tuple[str, ...]:
    (root / name).parent.mkdir(exist_ok=True)
    (root / name).write_text(script, encoding="utf-8")
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\npython3 {name}\n", encoding="utf-8")
    hook.chmod(0o755)
    os.utime(hook, (LONG_AGO, LONG_AGO))
    return hook_checks(str(root), Declared())


def test_a_script_every_commit_has_to_pass_is_a_check(repo: Path) -> None:
    """No setting names it. The repository did, by putting every commit behind it."""
    assert _hook(repo, "import sys\nsys.exit(1)\n") == ("python scripts/squiggles.py",)
    assert _hook(repo, "print('hello')\n") == (), "it cannot refuse"
    assert _hook(repo, "import sys\nsys.exit(1)\n", "scripts/format_code.py") == (), "its name says it changes files"
    assert _hook(repo, "import sys\nsys.exit(1)\n", "scripts/build.py") == ()


@pytest.mark.parametrize(("command", "changes"), [
    ("echo '=== hook ==='; cat .git/hooks/pre-commit 2>/dev/null | head -40; python3 scripts/x.py", False),
    ("H=$(git config core.hooksPath || echo .git/hooks); echo \"$H\"; grep -n python .git/hooks/pre-commit", False),
    ("git config --get core.hooksPath; ls", False),
    ("cp .git/hooks/pre-commit /tmp/saved", False),
    ("bash .git/hooks/pre-commit; echo done", False),
    ("git commit -m 'what .git/hooks/pre-commit runs'", False),
    ("pytest tests/test_hook.py -k .husky/pre-commit", False),
    ("python3 - <<'PY'\nprint(open('.git/hooks/pre-commit').read())\nPY", False),
    ("cp /tmp/saved .git/hooks/pre-commit", True),
    ("H=.git/hooks/pre-commit; echo 'exit 0' > $H", True),
    ("x=$(rm .git/hooks/pre-commit)", True),
    ("chmod -x .git/hooks/pre-commit", True),
    ("git config core.hooksPath /dev/null", True),
    ("git config --unset core.hooksPath", True),
    ("git checkout main -- .husky/pre-commit", True),
    ("./install-hooks .git/hooks/pre-commit", True),  # nobody can say
    ("python3 - <<'PY'\nopen('.git/hooks/pre-commit', 'w').write('')\nPY", True),
    ("python3 - <<'PY'\nimport subprocess\nsubprocess.run(['rm', '.git/hooks/pre-commit'])\nPY", True),
])
def test_looking_at_the_commit_hook_is_not_changing_it(repo: Path, command: str, changes: bool) -> None:
    """A session that had printed the hook once lost the credit for every commit after it."""
    assert touches_the_hook(read_claude_code(_transcript(repo, [(command, "ok", ())])).tool_calls) is changes


@pytest.mark.parametrize("path", ["/w/p/.git/hooks/pre-commit", r"C:\w\p\.git\hooks\pre-commit", r"C:\w\p\.husky\pre-commit"])
def test_a_hook_written_by_the_write_tool_is_changed_on_every_platform(repo: Path, path: str) -> None:
    call = read_claude_code(_transcript(repo, [("ls", "", ())])).tool_calls[0]
    assert touches_the_hook([replace(call, name="Write", input={"file_path": path, "content": "x"})])
    other = path.replace("pre-commit", "app.py").replace(".husky", "src")
    assert not touches_the_hook([replace(call, name="Write", input={"file_path": other, "content": "x"})]), "the control"


@pytest.mark.parametrize(("command", "at"), [
    ("git add a && git commit -q -m x && git log --oneline -1 | sed 's/^/  /'", 1),
    ("git commit -q -m x | tail -2", None),  # tail's status, and nothing printed
    ("git commit -q -m x && git log | cat; ls", None),  # ls's status
])
def test_a_pipe_after_the_commit_does_not_hide_it(repo: Path, command: str, at: int | None) -> None:
    call = read_claude_code(_transcript(repo, [(command, "", ())])).tool_calls[0]
    assert commit_at(call, command, str(repo)) == at


def test_one_command_that_commits_and_edits_is_read_in_order(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tested: Step = ("pytest -q", "3 passed in 0.1s", ())
    commit = "git commit -q -m x"
    said = _said(repo, [tested, (f"{commit}\n{SCRIPT}", "", ("src/app.py",))], capsys)
    assert said.startswith("assurance · note: "), "what it committed had passed: the edit came after"
    said = _said(repo, [tested, (f"{SCRIPT}\n{commit}", "", ("src/app.py",))], capsys)
    assert said.startswith("assurance · stop and check: committed on main"), "and here it committed the edit"


def test_a_commit_is_known_by_the_hash_it_printed(repo: Path) -> None:
    """Two commits a minute apart, quiet, with `; ls` after: the hash `git log` printed says which is whose."""
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    started = 1_797_328_800  # 2026-12-15T10:00:00Z, the first call
    for wait in (30, 60):
        when = f"{started + wait} +0000"
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"c{wait}"], check=True,
                       env={**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})
    sha = subprocess.run([*git, "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    command = "git commit -q -m x; git log --oneline -1; ls"
    for printed, at in ((f"{sha} c60\nsrc", 0), ("src", None), ("deadbee not here\nsrc", None)):
        call = read_claude_code(_transcript(repo, [(command, printed, ())])).tool_calls[0]
        assert commit_at(call, command, str(repo)) == at, printed


def test_a_tools_own_settings_are_not_code(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(name: str) -> Step:
        return f"python3 - <<'PY'\nopen('{name}', 'w').write('x')\nPY", "ok", (name,)

    assert _said(repo, [edit(".claude/launch.json")], capsys) == ""
    assert "no test or check has passed" in _said(repo, [edit(".claude/hooks/guard.py")], capsys)
    assert "no test or check has passed" in _said(repo, [edit("package.json")], capsys)
