"""Build this wheel, install it the way a user would, and check the command they typed works.

This package ships no module, so there is nothing to import and the sibling smoke tests do not
apply. What it ships is a set of pins, and the thing a user gets for them is a working
`assurance` command. Nothing else in this repository covered that: every other wheel test imports
its own package, and `pip install assurance` is what almost everybody actually runs.

The siblings are installed from the tree rather than resolved from the index, for the reason
`install_siblings` exists: a floor is raised in the same commit that bumps the sibling it names,
so during that window the index is a release behind and a test that resolved from it would be
checking a version that is not this one.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tooling.tree import build_wheel, install_siblings, venv_python

ROOT = Path(__file__).resolve().parent.parent


def test_installing_this_package_gives_you_a_working_command(tmp_path: Path) -> None:
    wheel = build_wheel(tmp_path / "dist", ROOT)
    vpy = venv_python(tmp_path / "venv")
    installed = install_siblings(vpy, tmp_path, ROOT)
    assert installed, "no siblings were installed, so this test would prove nothing"

    subprocess.run([str(vpy), "-m", "pip", "install", "-q", str(wheel)], check=True)

    # The command, not an import. `--demo` runs the whole audit against a session bundled with
    # the tool, so it exercises the real path and needs no project, no network and no account.
    proc = subprocess.run(
        [str(vpy.parent / "assurance"), "audit", "--demo"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # Assert on what the report says, not that it said something. A command that prints a banner
    # and exits 0 would pass a check for output alone.
    assert "did not run after the last edit" in proc.stdout, (
        "the bundled demo no longer reports the finding this package exists to surface:\n"
        + proc.stdout[:400]
    )
