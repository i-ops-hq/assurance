"""When a project's own check script ran and was not recognised, the report gives the command that
teaches it, ready to copy. It used to print `--learn "<the command that tests this project>"` and leave
the reader to work out which of nineteen commands that was."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest

from assurance_budget.session_cli import main, run_hook


def _script(root: Path, name: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)


def _session(root: Path, commands: list[str]) -> Path:
    base: dict[str, Any] = {"sessionId": "name-it", "cwd": str(root)}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("Edit", {"file_path": str(root / "app.py"), "old_string": "a", "new_string": "b"}),
        *(("Bash", {"command": command}) for command in commands)]
    lines: list[dict[str, Any]] = [{**base, "timestamp": "2026-12-15T09:59:00.000Z", "type": "user",
                                    "message": {"role": "user", "content": "go"}}]
    for i, (name, given) in enumerate(calls):
        at = {**base, "timestamp": f"2026-12-15T10:{i:02d}:00.000Z"}
        lines += [{**at, "type": "assistant", "message": {"role": "assistant", "content": [
                       {"type": "tool_use", "id": f"t{i}", "name": name, "input": given}]}},
                  {**at, "type": "user", "message": {"role": "user", "content": [
                       {"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok", "is_error": False}]}}]
    path = root / "s.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _arrow(root: Path, commands: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    main([str(_session(root, commands))])
    return next((line.strip() for line in capsys.readouterr().out.splitlines() if "→" in line), "")


def test_the_arrow_is_the_command_and_running_it_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _script(tmp_path, "check-site.sh")
    arrow = _arrow(tmp_path, ["curl -s localhost", "./check-site.sh --local"], capsys)
    assert arrow == "→ if that is this project's check, run this yourself and audit again:  assurance audit --learn ./check-site.sh"
    # Copied out of the report and run as a person would, then the same session audited again.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert main(shlex.split(arrow.split(":  assurance audit ")[1])) == 0
    main([str(_session(tmp_path, ["curl -s localhost", "./check-site.sh --local"]))])
    assert "1 check (check-site.sh --local)" in capsys.readouterr().out


def test_several_are_one_command_most_run_first(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("cloudflare/check-auth.sh", "cloudflare/check-worker.sh", "scripts/verify_links.py"):
        _script(tmp_path, name)
    arrow = _arrow(tmp_path, ["cloudflare/check-auth.sh", "cloudflare/check-worker.sh", "cloudflare/check-worker.sh",
                              "python3 scripts/verify_links.py"], capsys)
    assert arrow.endswith("assurance audit --learn cloudflare/check-worker.sh --learn cloudflare/check-auth.sh "
                          "--learn \"python scripts/verify_links.py\"")


@pytest.mark.parametrize("command", ["./deploy.sh", "./check-missing.sh", "python build_mockups.py"])
def test_only_a_file_of_the_project_whose_name_says_so_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """An agent that runs a thing does not thereby nominate it: a file that is not there, or whose name
    says something else, is never put in front of a person as their check."""
    _script(tmp_path, "check-site.sh")  # it exists, and did not run
    _script(tmp_path, "deploy.sh")
    assert _arrow(tmp_path, [command], capsys).startswith('→ assurance audit --learn "<the command that tests this project>"')


def test_no_advice_to_teach_when_the_question_is_already_answered(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert "--learn" not in _arrow(tmp_path, ["python -c 'print(1)'"], capsys)


def test_the_json_names_the_file_and_not_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A command line can hold anything, and `--json` is a thing people share."""
    _script(tmp_path, "check-site.sh")
    main([str(_session(tmp_path, ["./check-site.sh --token hunter2"])), "--json"])
    out = capsys.readouterr().out
    assert json.loads(out)["looks_like_a_check"] == ["./check-site.sh"]
    assert "hunter2" not in out


def test_the_hook_gives_the_same_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _script(tmp_path, "check-site.sh")
    run_hook(json.dumps({"transcript_path": str(_session(tmp_path, ["./check-site.sh"])), "cwd": str(tmp_path)}))
    said = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "if ./check-site.sh is this project's own test or check, run `assurance audit --learn ./check-site.sh`" in said
