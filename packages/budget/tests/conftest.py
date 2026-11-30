"""Every test here runs with a home directory of its own.

The fixture itself lives in `assurance_budget/cases/conftest.py` and is imported, not repeated.
It had to move there because the use-case cases ship inside the wheel and need it when they are run
from an installed package, where nothing under `packages/budget/tests/` exists. Keeping a second
copy here is the defect `tooling/tree.py` was written about: a remedy copied by hand into some of
the places that need it is a remedy that looks applied.

Read that file for why this exists at all -- it is issue #133, and it is about a green suite that
depended on whose machine it ran on.
"""

from __future__ import annotations

from assurance_budget.cases.conftest import _a_home_of_its_own

__all__ = ["_a_home_of_its_own"]
