"""Which band each report line is filed under, and that the band is decided by data not wording.

The report used to be sixteen sentences at one indent in no particular order, and on a fourteen-day
session the one line that answered the question sat fifth, in the same voice as `Agents: web-fetch
(1 time)`. The bands are the fix, and the thing that can go wrong with them is not that a heading
fails to print: it is that a line is filed under the wrong one, which turns a report into a lie that
reads well. So these tests are about the filing.

Two of them are about a distinction worth keeping straight, because it is the doctrine and not a
presentation choice. DID NOT HOLD is for something that was MEASURED and came out wrong. NOT
CONFIRMED is for something nothing measured at all -- the work may be perfect, and that is the
point: nobody looked. Access is not assurance, and neither is action success.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from assurance_budget.session_cli import (
    CONFIRMED,
    DID_NOT_HOLD,
    NOT_CONFIRMED,
    NOT_MEASURED,
    audit,
    format_report,
)
from assurance_budget.sessions import read_claude_code

FIXTURES = Path(__file__).resolve().parent / "fixtures"
#: A session whose push and working tree were both tested, and which compacted nothing.
REALISTIC = FIXTURES / "realistic-session.jsonl"
#: The front-page sample: it loops three times on the same failing command.
SAMPLE = Path(__file__).resolve().parents[3] / "examples" / "audit" / "sample-session.jsonl"

HEADINGS = (DID_NOT_HOLD, NOT_CONFIRMED, CONFIRMED, NOT_MEASURED)


def _rendered(path: Path = REALISTIC, **changes: object) -> str:
    """The text report for `path`, with `changes` applied to the report dict first.

    Mutating the report is the point rather than a shortcut: `format_report`'s whole job is to turn
    this dict into text, so a condition set directly in the dict is the condition the renderer will
    actually meet, with none of a hand-built transcript's guesswork in between.
    """
    session = read_claude_code(path)
    loops, report = audit(session, None, None)
    report.update(changes)
    return format_report(session, loops, report)


def _band_of(text: str, needle: str) -> str:
    """The band heading above the line containing `needle`.

    Reading a band back out of the text is exactly what the renderer must never do, which is why it
    belongs here: a test may read the output, because the output is the thing it is checking.
    """
    band = ""
    for line in text.splitlines():
        if line in HEADINGS:
            band = line
        if needle in line:
            return band
    raise AssertionError(f"{needle!r} is in no line of:\n{text}")


def test_a_heading_appears_only_when_a_line_was_filed_under_it() -> None:
    out = _rendered()
    assert DID_NOT_HOLD not in out, "nothing in this session failed, so the worst heading is absent"
    for present in (NOT_CONFIRMED, CONFIRMED, NOT_MEASURED):
        assert present in out


def test_the_worst_news_is_printed_before_the_rest() -> None:
    """A loop was measured and is a failure; an unclassified command is merely unknown."""
    out = _rendered(SAMPLE)
    assert _band_of(out, "Looped:") == DID_NOT_HOLD
    assert _band_of(out, "Not classified:") == NOT_CONFIRMED
    assert out.index(DID_NOT_HOLD) < out.index(NOT_CONFIRMED), "measured failure comes first"


def test_the_same_sentence_is_filed_two_ways_by_its_own_number() -> None:
    """`Not read: 0 lines.` and `Not read: 9 lines` come out of one function and mean opposites.

    This is the test that the band is read off the data. A renderer that matched `Not read:` in the
    finished sentence would file a complete read under the heading for what it could not measure,
    and the report would say the opposite of the truth while looking entirely correct.
    """
    session = read_claude_code(REALISTIC)
    loops, report = audit(session, None, None)

    whole = replace(session, not_read=0, not_read_reasons={})
    assert _band_of(format_report(whole, loops, report), "Not read: 0 lines.") == CONFIRMED

    partial = replace(session, not_read=9, not_read_reasons={"type=progress": 9})
    assert _band_of(format_report(partial, loops, report), "Not read: 9 lines") == NOT_MEASURED


def test_a_zero_with_candidates_it_could_not_settle_is_not_confirmation() -> None:
    """`repeated_work_lines` reports a tally of what it could settle, never "none was found".

    Its own docstring says so, and refuses the second wording on purpose. A zero printed beside
    candidates the record cannot settle is an incomplete search; filing it under CONFIRMED would
    hand back exactly the reassurance that function declines to give.
    """
    clean = {"boundaries": 2, "reported": [], "rejected": 0, "undecided": {}}
    assert _band_of(_rendered(repeated_after_compaction=clean), "Repeats across") == CONFIRMED

    unsettled = {"boundaries": 2, "reported": [], "rejected": 0, "undecided": {"Bash": 18}}
    out = _rendered(repeated_after_compaction=unsettled)
    assert "18 the record cannot settle" in out
    assert _band_of(out, "Repeats across") == NOT_CONFIRMED

    found = {"boundaries": 2, "reported": [{"label": "Bash `pytest -q`"}], "rejected": 0, "undecided": {}}
    assert _band_of(_rendered(repeated_after_compaction=found), "Repeats across") == DID_NOT_HOLD


def test_each_verdict_row_is_filed_on_its_own_state() -> None:
    """The push can be tested while the working tree is not, which is why these are three lines.

    One band for all three would say the false half, which is the mistake `verdict_lines` was
    written to avoid; banding them together would have reintroduced it one layer up.
    """
    rows = [
        {"what": "Push", "state": "tested", "at": None, "edits": [], "evidence": "pytest -q, 10:10"},
        {"what": "Working tree", "state": "unconfirmed", "at": None, "edits": ["a.py"], "evidence": ""},
    ]
    out = _rendered(verdicts=rows)
    assert _band_of(out, "Push: tested") == CONFIRMED
    assert _band_of(out, "Working tree: 1 edit since, unconfirmed") == NOT_CONFIRMED


#: A last edit with nothing run after it, and nothing the audit could not classify. Both fix-line
#: tests need this: the line is printed under NOT CONFIRMED, so a report with nothing unconfirmed
#: has no fix line for the honest reason rather than the one being tested. Writing this probe is
#: how that came to light -- the first version of these two tests passed and proved nothing.
UNCONFIRMED_AND_ALL_CLASSIFIED: dict[str, object] = {
    "unclassified_commands": 0,
    "unclassified_by_command": {},
    "after_last_edit": {"at": None, "tests": 0, "checks": 0, "unclassified": 0},
}


def test_the_fix_line_names_the_projects_own_command_when_it_has_one() -> None:
    """With nothing unclassified, the remedy is not `--learn` -- it is to run what is declared."""
    out = _rendered(
        **UNCONFIRMED_AND_ALL_CLASSIFIED,
        declared={"tests": ["make verify"], "checks": [], "from": [".assurance/config.toml"]},
    )
    assert _band_of(out, "no test or check command ran") == NOT_CONFIRMED
    assert "→ run make verify after your last edit, then audit again" in out
    assert "--learn" not in out, "advice for a problem this project does not have"


def test_the_fix_line_is_absent_when_there_is_nothing_true_to_say() -> None:
    """A suggestion that is wrong once is worth less than no suggestion at all.

    Nothing is declared and nothing went unclassified, so there is no command to name. The band is
    present and carries its finding; what is absent is the arrow.
    """
    out = _rendered(**UNCONFIRMED_AND_ALL_CLASSIFIED, declared=None)
    assert _band_of(out, "no test or check command ran") == NOT_CONFIRMED
    assert "→" not in out


def test_an_unclassified_command_is_told_to_learn_and_told_it_does_not_count_now() -> None:
    """`--learn` is explicit that a session able to declare its own check could pass its own audit.

    So the line may not imply it fixes the report a reader is holding, and says which one it fixes.
    """
    out = _rendered(SAMPLE)
    assert '→ assurance audit --learn "<the command that tests this project>"' in out
    assert "counts from the next session, never this one" in out


def test_the_json_pointer_is_printed_only_when_it_stands_in_for_something() -> None:
    """The realistic fixture has no servers, skills, hooks or agents: nothing was collapsed.

    Sending a reader to `--json` for the turn count they are already looking at is the kind of line
    that teaches people to skip lines.
    """
    assert "--json for the detail" not in _rendered()
    assert "2 turns" in _rendered()

    inventory = {
        "schema": "assurance.inventory/1",
        "mcp_servers": [{"title": "srvA", "calls": 2, "state": "used"}],
        "skills": {"listed": ["a", "b"], "used": {"a": 1}},
        "agents": {"used": {}}, "hooks": [], "commands": {},
    }
    out = _rendered(inventory=inventory)
    assert "1 of 1 MCP servers used · 1 of 2 skills" in out
    assert "assurance audit --json for the detail behind this line." in out


@pytest.mark.parametrize("band", HEADINGS)
def test_every_heading_is_flush_left_and_its_lines_are_indented(band: str) -> None:
    """The hierarchy is the whole change: a heading a reader's eye can find, and members under it."""
    out = _rendered(SAMPLE)
    if band not in out:
        return
    lines = out.splitlines()
    at = lines.index(band)
    assert not band.startswith(" ")
    assert lines[at + 1].startswith("  "), f"{band} has no indented line under it"
