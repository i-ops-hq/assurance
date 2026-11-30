"""These cases must not read the configuration of whoever is running them.

This is the one home of a fixture that `packages/budget/tests/conftest.py` imports, and it lives
here rather than there because these cases ship inside the wheel and the reason for the fixture
ships with them. A reviewer running them from `uvx` is exactly the person most likely to have an
`[audit]` section of their own, and without this they would get different answers from the ones the
pages claim -- which is issue #133 reproduced in front of the audience the cases exist to convince.

Reported as #133 by @varmapuneeth18. `config._user_config_path()` resolves
`~/.config/assurance/config.toml`, or `%APPDATA%\\assurance\\config.toml` on Windows, from the real
home directory. An `[audit]` section there changes what the audit prints, so seven tests failed on
a machine that had one and passed everywhere else.

A green suite that depends on whose machine it ran on is worth less than no suite, and in a project
about checking claims it is the wrong defect to carry.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _a_home_of_its_own(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() reads this one on Windows
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert not Path.home().joinpath(".config", "assurance", "config.toml").exists()
