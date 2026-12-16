"""`assurance hook install` proposes a project's own check scripts; a person declares them.

Measured 2026-12-01 on real sessions: a project's `./check-site.sh` and `cloudflare/check-auth.sh` were
reported as "no test or check ran" because nothing declared them, and nobody, the tool's own authors
included, ever wrote the `[audit]` table the notice asked for. So the default proposes it.

Three properties matter more than the convenience, and each is asserted here:

- **Nothing is learned from a session.** The detector reads directory names and permission bits. A
  command harvested from a transcript would be the worker declaring its own test.
- **A proposal is not a claim.** Until the file is written on a person's yes, every report reads as it
  did; `--yes`, `--dry-run`, CI and a missing terminal write nothing.
- **An existing `[audit]` is added to, never rewritten**, and only on its own yes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from assurance_budget import hook_setup
from assurance_budget.notice import Notice
from assurance_budget.project_checks import NEW_FILE_HEADER, Candidate, detect, propose, undeclared_reason, write
from assurance_budget.session_cli import _notice_line
from assurance_budget.sessions import classify_bash, with_learned

UVX = "/opt/homebrew/bin/uvx"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="execute bits are what mark a shell script")


def _file(path: Path, text: str = "#!/bin/sh\nexit 0\n", executable: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def _repo(root: Path) -> Path:
    """A repository like the one measured: shell checks at the top and one folder down, nothing declared."""
    project = root / "project"
    (project / ".git").mkdir(parents=True)
    _file(project / "check-site.sh")
    _file(project / "cloudflare" / "check-auth.sh")
    _file(project / "deploy.sh")  # executable, and not named as a check
    _file(project / "src" / "app.py", "print(1)\n", executable=False)
    return project


def _install(project: Path, root: Path, argv: list[str], *, interactive: bool = True, answer: str = "y",
             env: dict[str, str] | None = None) -> int:
    environ = {
        "CLAUDE_CONFIG_DIR": str(root / "claude"),
        "XDG_STATE_HOME": str(root / "state"),
        "LOCALAPPDATA": str(root / "state"),
        **(env or {}),
    }
    return hook_setup.main(
        ["install", *argv], cwd=project, env=environ, which=lambda name: {"uvx": UVX}.get(name),
        interactive=lambda: interactive, ask=lambda _prompt: answer, platform="darwin", run=lambda _argv: 0,
    )


def _config(project: Path) -> Path:
    return project / ".assurance" / "config.toml"


# --- what is found --------------------------------------------------------------------------------


@posix_only
def test_the_rule_is_names_and_execute_bits_at_the_top_and_one_folder_down(tmp_path: Path) -> None:
    project = tmp_path / "p"
    _file(project / "check-site.sh")
    _file(project / "run-tests.sh")
    _file(project / "ci")
    _file(project / "cloudflare" / "check-auth.sh")
    _file(project / "scripts" / "check_links.py", "print(1)\n", executable=False)
    _file(project / "scripts" / "squiggles.py", "print(1)\n", executable=False)  # named as nothing
    _file(project / "lint.sh", executable=False)  # a shell script that cannot run
    _file(project / "deploy.sh")
    _file(project / "tests" / "test_app.py", "", executable=False)  # pytest's module, not a script
    _file(project / "app" / "tests.py", "", executable=False)  # Django's, likewise
    _file(project / "app" / "conftest.py", "", executable=False)
    _file(project / "node_modules" / "check.sh")
    _file(project / ".github" / "check.sh")
    _file(project / "a" / "b" / "check.sh")  # two folders down
    found = detect(project)
    print([(c.command, c.kind) for c in found])
    assert [(c.command, c.kind) for c in found] == [
        ("./check-site.sh", "checks"),
        ("./ci", "checks"),
        ("./run-tests.sh", "tests"),
        ("cloudflare/check-auth.sh", "checks"),
        ("python scripts/check_links.py", "checks"),
    ]


@posix_only
def test_a_one_off_verifier_and_a_ci_step_are_not_proposed(tmp_path: Path) -> None:
    """The four files a first `hook install` found in a real repository, 2026-12-02. Two are that
    project's checks. The other two are not, and declaring either is the recognition problem pointed
    the other way: `[audit] checks` is what the project must pass, so a verifier for a release five
    versions back, and a CI step that fetches an engine, would be reported as never having run."""
    project = tmp_path / "p"
    _file(project / "scripts" / "check_generators.py", "print(1)\n", executable=False)
    _file(project / "scripts" / "check_public_mirror.py", "print(1)\n", executable=False)
    _file(project / "scripts" / "ci-fetch-engine.sh")
    _file(project / "scripts" / "verify_release_0_1_40.py", "print(1)\n", executable=False)
    assert [c.command for c in detect(project)] == [
        "python scripts/check_generators.py",
        "python scripts/check_public_mirror.py",
    ]


@posix_only
def test_a_word_of_only_digits_means_one_occasion(tmp_path: Path) -> None:
    project = tmp_path / "p"
    _file(project / "check-site.sh")
    _file(project / "check-2026-11-30.sh")  # written for one day
    _file(project / "check-v2-api.sh")  # `v2` is the thing's name, not an occasion
    _file(project / "verify_release_0_1_40.py", "print(1)\n", executable=False)
    _file(project / "verify_release.py", "print(1)\n", executable=False)  # no version: a standing check
    assert [c.command for c in detect(project)] == [
        "./check-site.sh", "./check-v2-api.sh", "python verify_release.py",
    ]


@posix_only
def test_ci_marks_a_check_only_as_the_last_word(tmp_path: Path) -> None:
    """`ci-x` is the CI's x and `x-ci` is x's CI, so the prefix is a step and the suffix is the run."""
    project = tmp_path / "p"
    _file(project / "ci")
    _file(project / "ci-check.sh")  # a check, whatever word comes first
    _file(project / "ci-fetch-engine.sh")
    _file(project / "ci-build.sh")
    _file(project / "local-ci.sh")
    assert [c.command for c in detect(project)] == ["./ci", "./ci-check.sh", "./local-ci.sh"]


@posix_only
def test_a_list_already_one_entry_to_a_line_keeps_that_shape(tmp_path: Path) -> None:
    """Writing into a real repository's config, 2026-12-02, put every new entry after the `[` on the
    opening line and left it ending in a space. It parsed and lost nothing -- six entries became ten
    and every original was kept -- but this is a file a person is told is theirs to read and edit."""
    project = _repo(tmp_path)
    _config(project).parent.mkdir()
    _config(project).write_text(
        "# mine, keep this\n[audit]\nchecks = [\n"
        '  "cloudflare/check-worker.sh",\n  "python3 scripts/squiggles.py",\n]\n',
        encoding="utf-8",
    )
    proposal = propose(project)
    assert proposal is not None
    write(proposal)
    assert _config(project).read_text(encoding="utf-8").split("\n") == [
        "# mine, keep this",
        "[audit]",
        "checks = [",
        '  "./check-site.sh",',
        '  "cloudflare/check-auth.sh",',
        '  "cloudflare/check-worker.sh",',
        '  "python3 scripts/squiggles.py",',
        "]",
        "",
    ]


def test_finding_candidates_opens_no_file(tmp_path: Path) -> None:
    """Names and modes only. A detector that opens files can open a transcript, and one that opens a
    script to read what it runs is guessing from text the agent may have written this session."""
    project = _repo(tmp_path)
    opened: list[str] = []
    armed = [True]

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if armed[0] and event == "open":
            opened.append(str(args[0]))

    sys.addaudithook(hook)  # cannot be removed; disarmed below
    try:
        found = detect(project)
    finally:
        armed[0] = False
    assert found, "the fixture has candidates, so this is not passing on an empty walk"
    assert opened == []


@posix_only
def test_no_command_is_ever_learned_from_session_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one thing that must not be built. A transcript shows the agent running two scripts the name
    rule would never propose, and passing; neither may be proposed, and no transcript or transcript
    folder may be read at all during `hook install`.

    The transcript is planted everywhere code could look for one: under the `CLAUDE_CONFIG_DIR`
    `hook install` is handed, under the process's own `CLAUDE_CONFIG_DIR`, and under `~/.claude`. A
    first version planted it only in the first, and a mutation reading `~/.claude` passed it."""
    project = _repo(tmp_path)
    _file(project / "zz-ship.sh")
    _file(project / "scripts" / "squiggles.py", "print(1)\n", executable=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "env-claude"))
    slug = str(project).replace("/", "-")
    roots = [tmp_path / "claude" / "projects", tmp_path / "env-claude" / "projects", tmp_path / "home" / ".claude" / "projects"]
    lines = []
    for i, command in enumerate(("./zz-ship.sh", "python scripts/squiggles.py")):
        lines.append({"type": "assistant", "sessionId": "s", "cwd": str(project), "timestamp": f"2026-12-01T00:00:0{i}Z",
                      "message": {"role": "assistant", "content": [
                          {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": command}}]}})
        lines.append({"type": "user", "sessionId": "s", "cwd": str(project), "timestamp": f"2026-12-01T00:00:0{i}Z",
                      "toolUseResult": {"stdout": "all checks passed", "stderr": ""},
                      "message": {"role": "user", "content": [
                          {"type": "tool_result", "tool_use_id": f"t{i}", "content": "all checks passed"}]}})
    for root in roots:
        (root / slug).mkdir(parents=True)
        (root / slug / "s.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    (project / ".claude").mkdir()
    (project / ".claude" / "history.jsonl").write_text(json.dumps({"command": "./zz-ship.sh"}) + "\n")

    touched: list[str] = []
    armed = [True]

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if armed[0] and event in ("open", "os.scandir", "os.listdir") and args and args[0] is not None:
            touched.append(str(args[0]))

    sys.addaudithook(hook)
    try:
        assert _install(project, tmp_path, [], answer="y") == 0
    finally:
        armed[0] = False
    written = _config(project).read_text(encoding="utf-8")
    assert "zz-ship" not in written and "squiggles" not in written
    assert '"./check-site.sh"' in written, "the offer ran and wrote, so the absence above is not a skipped offer"
    history = [p for p in touched if p.endswith(".jsonl") or any(str(root) in p for root in roots)]
    assert history == []


# --- the offer ------------------------------------------------------------------------------------


@posix_only
def test_install_proposes_shows_the_exact_file_and_writes_it_on_yes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _repo(tmp_path)
    assert _install(project, tmp_path, [], answer="y") == 0
    out = capsys.readouterr().out
    expected = NEW_FILE_HEADER + '\n[audit]\nchecks = ["./check-site.sh", "cloudflare/check-auth.sh"]\n'
    assert _config(project).read_text(encoding="utf-8") == expected
    for line in expected.splitlines():
        assert f"+{line}\n" in out, line  # every line written was shown first
    assert "deploy.sh" not in out
    assert "Nothing counts until it is declared" in out
    assert "Written:" in out


@posix_only
def test_after_a_yes_running_it_again_changes_nothing_and_proposes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _repo(tmp_path)
    _install(project, tmp_path, [], answer="y")
    before = _config(project).read_bytes()
    capsys.readouterr()
    asked: list[str] = []
    environ = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude"), "XDG_STATE_HOME": str(tmp_path / "state")}
    assert hook_setup.main(["install"], cwd=project, env=environ, which=lambda n: {"uvx": UVX}.get(n),
                           interactive=lambda: True, ask=lambda p: asked.append(p) or "y", platform="darwin",
                           run=lambda _a: 0) == 0
    out = capsys.readouterr().out
    assert _config(project).read_bytes() == before
    assert "Already installed" in out
    assert "look like this project's own" not in out
    assert asked == []


@posix_only
def test_declining_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _repo(tmp_path)
    assert _install(project, tmp_path, [], answer="n") == 1  # the hook was declined too: same answer
    assert not _config(project).exists()
    assert not (project / ".assurance").exists()
    assert "Not written. Nothing about these changes." in capsys.readouterr().out


@posix_only
@pytest.mark.parametrize(
    ("argv", "interactive", "env", "why"),
    [
        (["--yes"], True, {}, "--yes answers for the hook only"),
        (["--dry-run"], True, {}, "Dry run"),
        ([], False, {}, "This is not an interactive terminal"),
        ([], True, {"CI": "true"}, "This is CI"),
        (["--yes"], False, {"CI": "1"}, "This is CI"),
    ],
)
def test_without_a_person_at_a_terminal_it_proposes_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str], interactive: bool, env: dict[str, str], why: str
) -> None:
    project = _repo(tmp_path)
    _install(project, tmp_path, argv, interactive=interactive, answer="y", env=env)
    out = capsys.readouterr().out
    assert not (project / ".assurance").exists()
    assert '+checks = ["./check-site.sh", "cloudflare/check-auth.sh"]' in out  # proposed all the same
    assert f"{why}, so" in out and "was not written" in out


@posix_only
def test_an_existing_audit_table_is_added_to_on_its_own_yes_and_keeps_everything(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _repo(tmp_path)
    original = (
        "# ours, keep this comment\n[budget]\niterations = 40\n\n[audit]\n"
        'tests = ["make test"]  # the real suite\nchecks = ["./check-site.sh"]\nmust_not_touch = ["migrations/"]\n'
    )
    _config(project).parent.mkdir()
    _config(project).write_text(original, encoding="utf-8")

    _install(project, tmp_path, [], answer="n")
    assert _config(project).read_text(encoding="utf-8") == original, "declining leaves it byte for byte"
    out = capsys.readouterr().out
    assert "./check-site.sh  " not in out, "already declared, so not proposed again"

    _install(project, tmp_path, [], answer="y")
    after = _config(project).read_text(encoding="utf-8")
    assert after == original.replace('checks = ["./check-site.sh"]', 'checks = ["cloudflare/check-auth.sh", "./check-site.sh"]')


@posix_only
def test_nothing_is_offered_outside_a_repository_or_when_nothing_is_found(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _repo(tmp_path)
    (project / ".git").rmdir()
    _install(project, tmp_path, [], answer="y")
    assert not (project / ".assurance").exists()
    bare = tmp_path / "bare"
    (bare / ".git").mkdir(parents=True)
    _install(bare, tmp_path, [], answer="y")
    assert not (bare / ".assurance").exists()
    assert "look like this project's own" not in capsys.readouterr().out


@posix_only
def test_a_script_a_manifest_already_runs_is_not_proposed(tmp_path: Path) -> None:
    project = _repo(tmp_path)
    (project / "package.json").write_text(json.dumps({"scripts": {"check": "./check-site.sh && eslint ."}}))
    (project / "Makefile").write_text("verify:\n\tcloudflare/check-auth.sh\n")
    proposal = propose(project)
    # The manifests teach that `npm run check` is a check, not that `./check-site.sh` alone is one,
    # so the script itself is still proposed: what is filtered is a command something already counts.
    assert proposal is not None
    assert [c.command for c in proposal.candidates] == ["./check-site.sh", "cloudflare/check-auth.sh"]
    (_config(project).parent).mkdir()
    _config(project).write_text('[audit]\nchecks = ["cloudflare/check-auth.sh"]\n')
    proposal = propose(project)
    assert proposal is not None and [c.command for c in proposal.candidates] == ["./check-site.sh"]


@posix_only
def test_a_file_changed_after_it_was_shown_is_not_written_over(tmp_path: Path) -> None:
    from assurance_budget.config import ConfigError

    project = _repo(tmp_path)
    proposal = propose(project)
    assert proposal is not None
    _config(project).parent.mkdir()
    _config(project).write_text("[budget]\niterations = 5\n")
    with pytest.raises(ConfigError):
        write(proposal)
    assert _config(project).read_text() == "[budget]\niterations = 5\n"


# --- a proposal is not a claim --------------------------------------------------------------------


@posix_only
def test_an_undeclared_candidate_is_still_unclassified(tmp_path: Path) -> None:
    project = _repo(tmp_path)
    assert propose(project) is not None
    assert classify_bash("./check-site.sh", with_learned(None, project)) == "unclassified"
    write(propose(project))  # type: ignore[arg-type]
    from assurance_budget.config import load_declared

    assert classify_bash("./check-site.sh", with_learned(load_declared(project)[0], project)) == "check"


def _notice(unclassified: dict[str, int]) -> Notice:
    return Notice(level="note", finding="Code was edited and no test or check has passed since", ask="", unclassified=unclassified)


@posix_only
def test_the_report_names_the_missing_declaration_only_where_it_already_says_could_not_be_classified(tmp_path: Path) -> None:
    project = _repo(tmp_path)
    _file(project / "scripts" / "check_links.py", "print(1)\n", executable=False)  # a `python script` candidate
    plain = _notice_line(_notice({"check-site.sh": 2}), "")
    told = _notice_line(_notice({"check-site.sh": 2}), "", project)
    assert 'run `assurance audit --learn "<the command>"`' in plain
    assert "if ./check-site.sh is this project's own test or check, run `assurance audit --learn ./check-site.sh`" in told
    assert "check-site.sh looks like this project's own test or check, and was not counted because nothing declares it" in told
    assert "`assurance hook install` offers to write one." in told

    # No sentence about unclassified commands, no reason added to one.
    nothing = _notice({})
    assert _notice_line(nothing, "", project) == _notice_line(nothing, "")
    # `python script` could be any script: not named as the reason.
    assert _notice_line(_notice({"python script": 1}), "", project) == _notice_line(_notice({"python script": 1}), "")
    # A project that has a config is not told it has none.
    _config(project).parent.mkdir()
    _config(project).write_text("[budget]\niterations = 5\n")
    configured = _notice_line(_notice({"check-site.sh": 2}), "", project)
    assert "hook install" not in configured and "--learn ./check-site.sh" in configured


def test_the_reason_never_breaks_the_hook(tmp_path: Path) -> None:
    assert undeclared_reason(tmp_path / "missing", {"check-site.sh": 1}) == ""
    assert isinstance(Candidate("./x", "checks", "x"), Candidate)


# --- found by the fresh-context review, each with its counterfactual -------------------------------


@posix_only
def test_the_report_does_not_promise_an_offer_hook_install_would_not_make(tmp_path: Path) -> None:
    """`hook install` offers only at a repository's top. A session in a folder without `.git` was told
    "`assurance hook install` offers to write one", and running it there offered nothing."""
    project = _repo(tmp_path)
    assert undeclared_reason(project, {"check-site.sh": 1})
    (project / ".git").rmdir()
    assert undeclared_reason(project, {"check-site.sh": 1}) == ""


@posix_only
def test_a_crlf_config_keeps_its_line_endings(tmp_path: Path) -> None:
    project = _repo(tmp_path)
    _config(project).parent.mkdir()
    _config(project).write_bytes(b"[budget]\r\niterations = 4\r\n")
    proposal = propose(project)
    assert proposal is not None
    write(proposal)
    raw = _config(project).read_bytes()
    assert raw.startswith(b"[budget]\r\niterations = 4\r\n")
    assert b"\n" not in raw.replace(b"\r\n", b""), raw


@posix_only
@pytest.mark.parametrize("form", [
    '[audit]  # mine\nchecks = ["make lint"]\n',
    'audit.checks = ["make lint"]\n',
    'audit = { checks = ["make lint"] }\n',
])
def test_an_audit_table_written_another_way_is_not_offered_a_diff_that_would_not_parse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], form: str
) -> None:
    from assurance_budget.config import ConfigError

    project = _repo(tmp_path)
    _config(project).parent.mkdir()
    _config(project).write_text(form)
    # On 3.11+ the text edit is refused here; on 3.10 assurance's own TOML reader refuses dotted keys
    # and inline tables before that. Either way nothing is offered, which is what matters.
    with pytest.raises(ConfigError, match="cannot add to without rewriting it|Python 3.10 reads this file"):
        propose(project)
    _install(project, tmp_path, [], answer="y")
    assert _config(project).read_text() == form
    out = capsys.readouterr().out
    assert "not proposed, because" in out and "+[audit]" not in out


@posix_only
def test_a_file_name_that_is_not_one_command_is_not_proposed(tmp_path: Path) -> None:
    """`check-x;y.sh` was proposed, refused on write, and took every other candidate down with it."""
    project = _repo(tmp_path)
    _file(project / "check-x;y.sh")
    _file(project / "check it.sh")
    _file(project / "odd dir" / "check.sh")
    assert [c.command for c in detect(project)] == ["./check-site.sh", "cloudflare/check-auth.sh"]
    proposal = propose(project)
    assert proposal is not None
    write(proposal)


@posix_only
def test_yes_says_to_rerun_without_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The wizard runs `install --yes` in a terminal; "run it in a terminal" told a person already in one."""
    project = _repo(tmp_path)
    _install(project, tmp_path, ["--yes"], interactive=True)
    assert "Run `assurance hook install` without --yes to be asked." in capsys.readouterr().out


@posix_only
def test_a_path_that_would_read_as_an_option_is_proposed_with_dot_slash(tmp_path: Path) -> None:
    """Found by a second outside read: `-odd/check-it.sh` was proposed bare. It still matched runs,
    since a declared path is compared by its file name, but it is not a command anyone can paste."""
    project = tmp_path / "p"
    _file(project / "-odd" / "check-it.sh")
    assert [c.command for c in detect(project)] == ["./-odd/check-it.sh"]
