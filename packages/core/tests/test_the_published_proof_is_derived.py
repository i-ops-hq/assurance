"""The numbers on the use-cases page come from the cases, and the command on it is the real one.

`docs/use-cases/README.md` makes a claim about this project's own evidence: so many pages, so many
cases that run the real audit against what those pages promise, every session claim with a control.
That is the one claim on the site a reader can check in a minute, so it is the worst one to get
wrong -- and it was wrong. Until 2026-11-27 that page said each case "is paired with its
counterfactual" while seven of the sixteen session claims had no control at all. Nobody wrote a
false sentence on purpose; the sentence was written once and the file moved under it.

So no figure on that page is typed. Each one is derived here from the cases themselves, and the
page fails the build when it disagrees. The same goes for the command: a published "run it
yourself" that nobody runs is a worse claim than none, because it is checked by exactly the reader
you most wanted to convince.

What this cannot check is the published command against PyPI, because the package carrying the
cases is not released at the moment this runs. It holds the string the release will publish, and
the equivalent form was executed against built wheels before it was written down.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tooling.tree import ROOT

PAGE = ROOT / "docs" / "use-cases" / "README.md"

#: The two files, by the subpackage they ship in. A case lives inside the package it tests so that
#: it travels in the wheel; `tooling.tree.suite_paths` is what keeps CI collecting them there.
CASES = {
    "assurance_budget": ROOT / "packages/budget/assurance_budget/cases/test_use_case_scenarios.py",
    "assurance_cli": ROOT / "packages/cli/assurance_cli/cases/test_use_case_scenarios.py",
}

#: Published verbatim, and executed in its equivalent form before being published. The pytest bound
#: is the one this project tests against: `--with pytest` alone resolves to the newest, and 9.2.0
#: raises `AttributeError: 'NodeId' object has no attribute '_str_cache'` on a trivial test under
#: Python 3.10.0.
#: `--from pytest` rather than `--from assurance`: uv warns that the named package provides no
#: `pytest` executable, and a warning on the first line is a poor opening for a page about whether
#: a run can be believed. Both forms were executed; this is the quiet one.
COMMAND = (
    "uvx --with assurance --from 'pytest>=8,<9.2' pytest "
    "--pyargs assurance_budget.cases assurance_cli.cases"
)


def _cases(path: Path) -> list[str]:
    """The case functions in one file: `test_*`, less the meta-tests that check the file itself.

    "scenario" in the name is the file's own convention for a test about the cases rather than a
    case, and it is the convention the pairing bookkeeping already uses. Taking it from there
    rather than inventing a second rule means the two cannot disagree about what a case is.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name.startswith("test_")
        and "scenario" not in node.name
    ]


def _all_tests(path: Path) -> list[str]:
    """Every test function, cases and the meta-tests alike: what `pytest` will report."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.name for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]


def _pages() -> list[str]:
    return sorted(p.name for p in (ROOT / "docs" / "use-cases").glob("*.md") if p.name != "README.md")


def test_every_number_on_the_page_is_one_the_cases_produce() -> None:
    per_file = {name: _cases(path) for name, path in CASES.items()}
    for name, found in per_file.items():
        assert found, f"{name} contributed no cases, so any total below is missing a whole file"
    cases = sum(len(found) for found in per_file.values())
    pages = _pages()
    assert len(pages) >= 5, pages

    text = PAGE.read_text(encoding="utf-8")
    counted = ", ".join(f"{name}: {len(found)}" for name, found in sorted(per_file.items()))
    assert f"{len(pages)} pages, {cases} cases" in text, (
        f"the page does not say '{len(pages)} pages, {cases} cases'. Derived from {counted}, and "
        f"pages {pages}. Correct the page: it is the published claim, and this is the measurement."
    )

    # What the reader's own run prints is a different number from the number of cases, because the
    # meta-tests that hold this page honest are tests too. A reader who runs the command and counts
    # 38 against a page claiming 37 has found a discrepancy, and the page should have told them.
    functions = sum(len(_all_tests(path)) for path in CASES.values())
    extra = functions - cases
    assert extra >= 1, "no meta-test left, so the sentence about the extra test is now wrong"
    assert f"{functions} tests" in text, (
        f"a reader running the command sees '{functions} passed' and the page does not account for "
        f"it. {cases} of them are cases; the other {extra} check the cases."
    )


def test_the_pairing_figure_on_the_page_is_the_one_the_file_holds() -> None:
    """The session claims and their controls, taken from the file that declares them."""
    from assurance_budget.cases.test_use_case_scenarios import _FALSIFIES, _PAIRED_ELSEWHERE

    covered = {name for names in _FALSIFIES.values() for name in names}
    claims = len(covered) + len(_PAIRED_ELSEWHERE)
    assert claims > 0 and covered, "the pairing maps are empty, so this would assert nothing"

    text = PAGE.read_text(encoding="utf-8")
    assert f"{len(covered)} of the {claims}" in text, (
        f"the page does not say '{len(covered)} of the {claims}'. {len(covered)} session claims are "
        f"paired in the file and {len(_PAIRED_ELSEWHERE)} name their control elsewhere."
    )


def test_the_page_publishes_the_command_that_was_run() -> None:
    text = PAGE.read_text(encoding="utf-8")
    assert COMMAND in text, f"the page does not carry the published command verbatim:\n  {COMMAND}"
    for subpackage in CASES:
        assert f"--pyargs" in COMMAND and subpackage in COMMAND, subpackage


def test_every_use_case_page_links_to_files_that_exist() -> None:
    """A moved file turns a published link into a 404, and the move is what just happened.

    Every one of these paths changed on 2026-11-27 when the cases moved inside their packages so
    they would travel in the wheel. The first version of this test read the index alone and passed,
    while `energy.md`, `pharma.md` and `safety-critical.md` each still pointed at
    `packages/<p>/tests/test_use_case_scenarios.py` -- three dead links on the pages making the
    claim, found by grepping the tree rather than by the test written to find them. So it reads
    every page now, and says how many it read, because a link check that looks at one file is the
    same mistake in a smaller font.
    """
    pages = sorted((ROOT / "docs" / "use-cases").glob("*.md"))
    assert len(pages) >= 6, f"only {len(pages)} page(s) found: {[p.name for p in pages]}"

    checked: list[str] = []
    missing: list[str] = []
    for page in pages:
        for link in re.findall(r"\]:?\s*\(?\.\./\.\./([^)\s#]+)\)?", page.read_text(encoding="utf-8")):
            checked.append(f"{page.name} -> {link}")
            if not (ROOT / link).exists():
                missing.append(f"{page.name} links to {link}, which is not there")
    assert not missing, "; ".join(missing)
    assert len(checked) >= 5, (
        f"only {len(checked)} repository link(s) found across {len(pages)} pages, which cannot be "
        f"right: {checked}"
    )
