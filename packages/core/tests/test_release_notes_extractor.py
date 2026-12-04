"""The release-notes workflow can read a CHANGELOG section out of any package, however large it is.

Written after three releases in a row published to PyPI and then produced no GitHub Release:
`budget-v0.2.34`, `v0.2.35` and `v0.2.36` each failed with exit 141 and *no output whatsoever*,
while every tag of every other package in the same period succeeded. 141 is SIGPIPE, and the step
has exactly one pipe in it: `git show <tag>:<CHANGELOG> | awk ... {exit}`. `awk` exited at the
heading below the one it wanted, closing the pipe while `git show` was still writing; `git` died of
SIGPIPE and `set -o pipefail` turned that into the step's exit status.

Only `budget` was hit because only `budget`'s CHANGELOG is big enough to outrun the pipe buffer --
74 KB against 34 KB for the next largest. It is a race, not a threshold, which is why `v0.2.33` at
68 KB got away with it once and nothing since has: a file that keeps growing loses that race more
often, and the three consecutive failures are what that looks like from outside.

The fix is for the extractor to read its input to the end. These tests hold both halves: that the
program in the workflow still does, and that it extracts the right bytes while doing it. Both read
the program out of `release-notes.yml` rather than restating it, because a copy of a shell snippet
in a test file is a second home for one fact -- it would go green on its own copy while the
workflow that actually runs stayed broken.
"""

from __future__ import annotations

import re
import subprocess

import pytest

from tooling.tree import ROOT, package_dirs

WORKFLOW = ROOT / ".github" / "workflows" / "release-notes.yml"
#: The `awk` invocation inside the `SECTION=$(...)` assignment, captured as the single-quoted
#: program it runs. Anchored on `-v v=` so it cannot match some other awk added later.
_AWK = re.compile(r"""awk -v v="# \$VERSION" '([^']*)'""")


def _program() -> str:
    found: list[str] = _AWK.findall(WORKFLOW.read_text())
    assert len(found) == 1, f"expected one awk program in {WORKFLOW.name}, found {len(found)}: {found}"
    return found[0]


def test_the_extractor_reads_its_input_to_the_end() -> None:
    """`exit` is the defect itself: it closes the pipe and kills `git show` mid-write.

    A rewrite that stops printing at the next heading is fine and is what ships; a rewrite that
    stops *reading* reintroduces a failure that prints nothing and names nothing.
    """
    program = _program()
    assert "exit" not in program, (
        f"the release-notes extractor exits early again: {program!r}. Stop printing at the next "
        "heading (`on=0`), never stop reading -- see this file's docstring for what that cost."
    )


def test_it_pulls_the_declared_version_out_of_every_packages_changelog() -> None:
    """Run the workflow's own program against each real CHANGELOG, biggest file included.

    Without this half, `test_the_extractor_reads_its_input_to_the_end` would be satisfied by an
    extractor that reads everything and selects nothing -- which is how an instrument in this
    project has gone wrong before. So this asserts on the bytes, and prints them when it fails.
    """
    program = _program()
    empty: list[str] = []
    for dist, directory in sorted(package_dirs().items()):
        changelog = directory / "CHANGELOG.md"
        if not changelog.exists():
            continue
        version = re.search(r'^version = "(.+)"$', (directory / "pyproject.toml").read_text(), re.M)
        assert version, f"{dist} declares no version"
        heading = f"# {version.group(1)}"
        assert heading in changelog.read_text(), f"{dist}: {changelog.name} has no {heading!r} section"

        done = subprocess.run(
            ["awk", "-v", f"v={heading}", program],
            stdin=changelog.open("rb"),
            capture_output=True,
            check=True,
        )
        section = done.stdout.decode()
        if not section.strip():
            empty.append(f"{dist} at {heading}")
        else:
            # The section must stop at the next heading, or every release's notes would be the
            # whole file. A `#`-at-column-0 line inside the slice means the extractor ran past it.
            assert not re.search(r"^# ", section, re.M), (
                f"{dist} at {heading}: the slice ran into the next section --\n{section[:400]}"
            )
    assert not empty, f"extracted nothing for: {', '.join(empty)}"


@pytest.mark.parametrize("dist", ["assurance-budget", "assurance"])
def test_the_two_packages_of_the_failed_release_are_both_covered(dist: str) -> None:
    """The test above iterates whatever exists; these two are the ones that broke, so name them.

    `assurance-budget` is the package whose CHANGELOG outgrew the pipe, and `assurance` is the
    front-door package released alongside it -- the pair this file was written during.
    """
    directory = package_dirs()[dist]
    assert (directory / "CHANGELOG.md").exists()
    assert (directory / "CHANGELOG.md").stat().st_size > 0
