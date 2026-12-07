"""Nothing in this repository can open an outbound connection. Every package, not one.

`test_no_module_consults_a_model.py` is the narrow version of this and stays where it is: it walks
`assurance_core` and forbids `socket` outright, which is right for a package that is pure arithmetic
and touches no sockets at all.

This is the wider claim, and it is the one the energy use-case page actually makes to an operator
inside an OT boundary. That page's scenario —
`test_energy_the_whole_audit_runs_with_networking_refused` — runs the real `audit` command with the
socket layer refusing, and proves that **one path on one session** opened nothing. Useful, and it
carries its own control. But it is a statement about a run, and the question an operator is asking is
about the code: *can anything in here reach out at all.*

So this walks every non-test module in every package and asks that instead. It is the half a reviewer
can check without trusting a fixture, and it is falsifiable: plant a module that reaches, and it is
named.

**Why this cannot simply forbid `socket` the way core's gate does.** `assurance_budget.serve` is a
local endpoint an agent posts traces to, so it imports `socket` and binds one. Binding is inbound and
is the opposite of the thing being promised. A gate that forbade the word would either be false or
would force `serve` out of the package, so the property is **outbound reach** — connecting out,
resolving a name, fetching a URL — and `socket` is permitted with the one module that uses it named
below, so nobody tidies it away believing it is an oversight.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tooling.tree import package_dirs

#: Importing any of these means a module can reach out, whatever it then does with it.
OUTBOUND_IMPORTS = frozenset({
    "urllib.request", "urllib.error", "http.client", "requests", "httpx", "aiohttp", "urllib3",
    "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc.client", "webbrowser",
})

#: And these calls reach out without needing one of those imports. `connect` and `getaddrinfo` are
#: the socket-level pair; `urlopen` is `urllib.request` under an alias.
OUTBOUND_CALLS = frozenset({"connect", "connect_ex", "create_connection", "urlopen", "getaddrinfo"})

#: `urllib.parse` splits a URL and fetches nothing. A substring search for "urllib" flags it, and
#: this is the entry a text grep over this tree gets wrong — see the test at the bottom.
PERMITTED = frozenset({"urllib", "urllib.parse", "socket", "socketserver", "http", "http.server"})

#: The only module that may hold a socket, and what it does with it. Named rather than discovered so
#: that a second one is a decision somebody writes down instead of a line nobody notices.
BINDS_A_SOCKET = "assurance_budget/serve.py"


def _is_a_test(path: Path) -> bool:
    """A test module, wherever it lives.

    This used to be a directory check for `/tests/`, which was the same thing while every test sat
    under `packages/<p>/tests`. On 2026-11-27 the use-case cases moved INSIDE two packages so they
    would travel in the wheel, and this gate failed on exactly one line of them:
    `create_connection(...)` in the energy scenario -- the monkeypatch that proves the audit's
    socket block actually bites. A test that proves the network is refused has to name the call it
    refuses, and it is not the audit path.

    So the exclusion is by what a module is rather than where it sits, which is what the first line
    of this file has claimed all along.
    """
    return path.name.startswith("test_") or path.name == "conftest.py"


#: Directories whose contents are not this tree's source: build output, test trees, and any
#: virtualenv that happens to sit inside a package.
#:
#: Matched against `path.parts` rather than against `str(path)`. The first version of this asked
#: `"/build/" in str(path)`, which is **always false on Windows**, where the separator is `\`. All
#: four Windows jobs on #166 went red on one visible assertion, and that was the least of it: the
#: three exclusions here were inert on that platform, so the walk took in build artifacts and any
#: vendored `.venv` — which is `the-bound-does-not-name-the-subject` exactly, a loosened walk
#: auditing stale copies of our own code instead of the tree.
#:
#: `parts` has no separator in it to get wrong, and it cannot be fooled by a directory called
#: `xbuild` the way a substring search can.
_NOT_SOURCE = frozenset({"build", "tests", ".venv"})


def _outside_the_source(path: Path) -> bool:
    return bool(_NOT_SOURCE & set(path.parts))


def _modules() -> list[Path]:
    """Every non-test module in every package of this tree, found rather than listed."""
    found: list[Path] = []
    for directory in package_dirs().values():
        for path in sorted(directory.rglob("assurance_*/**/*.py")):
            if _outside_the_source(path) or _is_a_test(path):
                continue
            found.append(path)
    return found


def _shipped_tests() -> list[Path]:
    """Test modules that live inside a package and therefore travel in its wheel."""
    found: list[Path] = []
    for directory in package_dirs().values():
        for path in sorted(directory.rglob("assurance_*/**/*.py")):
            if _outside_the_source(path):
                continue
            if _is_a_test(path):
                found.append(path)
    return found


def reaches_outward(path: Path) -> list[str]:
    """Where `path` can open an outbound connection, as `file:line: what`, or an empty list.

    AST and not a text search, for a measured reason. A grep for `urlopen|urllib|requests\\.|httpx|
    socket\\.` over this tree flags **three** files and every one is a false positive: `codex.py` and
    `serve.py` on `urllib.parse`, which parses a URL and fetches nothing, and `deps/archives.py` on a
    dict whose KEYS are the strings "urllib" and "urllib.request" — a table of module names it warns
    about, matched as if it were a call.
    """
    found: list[str] = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in OUTBOUND_IMPORTS:
                    found.append(f"{path.name}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and (node.module or "") in OUTBOUND_IMPORTS:
            found.append(f"{path.name}:{node.lineno}: from {node.module} import ...")
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in OUTBOUND_CALLS:
                found.append(f"{path.name}:{node.lineno}: {name}(...)")
    return found


def test_this_gate_walks_every_package_and_not_a_subset() -> None:
    """Guards the guard, by the set of directories rather than a count.

    Not `>= N`: a floor is satisfied by walking MORE than intended, and this repository has already
    had that — a loosened glob swept in a `.venv` holding stale copies of its own library, and
    `152 >= 100` passed on exactly the mistake the bound was written to catch.
    """
    walked = {
        next(parent.name for parent in path.parents if parent.name.startswith("assurance_"))
        for path in _modules()
    }
    # The front door ships no module of its own, so it contributes nothing to walk -- derived from
    # the directory's absence rather than special-cased by name.
    expected = {
        f"assurance_{d.name}"
        for d in package_dirs().values()
        if (d / f"assurance_{d.name}").is_dir()
    }
    assert walked == expected, f"walked {sorted(walked)}, expected {sorted(expected)}"
    assert len(_modules()) >= 90, f"only {len(_modules())} modules found, which cannot be right"


def test_the_only_modules_this_skips_are_the_cases_that_ship_in_a_wheel() -> None:
    """The exclusion above has to stay small and stay visible, so it is named here.

    An exclusion nobody looks at is how a gate quietly stops covering its subject. This asserts
    both directions: something IS excluded (or the rule is dead code pretending to be a safeguard)
    and what is excluded is only the shipped cases and their conftest.
    """
    skipped = _shipped_tests()
    assert skipped, (
        "nothing is excluded any more, so either the shipped cases moved out of the packages or "
        "the rule stopped matching -- either way this gate's exclusion is not what it says"
    )
    outside_cases = [p for p in skipped if p.parent.name != "cases"]
    assert not outside_cases, (
        "a test module now ships inside a package outside a `cases` directory, and this gate skips "
        f"it: {[str(p) for p in outside_cases]}"
    )
    assert {p.parent.parent.name for p in skipped} == {"assurance_budget", "assurance_cli"}, (
        f"the set of packages shipping cases changed: {sorted(p.parent.parent.name for p in skipped)}"
    )


def test_no_module_can_open_an_outbound_connection() -> None:
    """The claim, over every module. The one permitted socket is named, not excused silently."""
    modules = _modules()
    assert modules, "no modules walked, so this test would pass having read nothing"

    reaching = {str(path): reaches_outward(path) for path in modules}
    reaching = {name: where for name, where in reaching.items() if where}

    assert not reaching, (
        "a module can now reach out: "
        + "; ".join(f"{name} ({', '.join(where)})" for name, where in sorted(reaching.items()))
        + ". The energy page promises an operator inside an OT boundary that this cannot happen, "
        "and `uvx assurance audit` is sold as working with no network at all."
    )


def test_the_one_module_that_holds_a_socket_still_only_binds_one() -> None:
    """`serve` is permitted a socket because it listens. If it ever connects, this says so.

    Inbound is the opposite of the promise, so the exception is narrow and checked rather than
    written into a permitted list and forgotten.
    """
    # `as_posix()` rather than `str()`: the constant above is written with a forward slash, and on
    # Windows `str(path)` uses `\`, so this matched nothing and the assertion below reported the
    # one permitted module as missing. That was the visible half of #166's Windows failure.
    serving = [p for p in _modules() if p.as_posix().endswith(BINDS_A_SOCKET)]
    assert len(serving) == 1, f"{BINDS_A_SOCKET} is not where it was: found {serving}"
    text = serving[0].read_text(encoding="utf-8")
    assert "import socket" in text, f"{BINDS_A_SOCKET} no longer holds a socket, so this test is stale"
    assert not reaches_outward(serving[0]), "the one module allowed a socket started reaching out with it"


def test_the_gate_fires_on_a_module_that_reaches(tmp_path: Path) -> None:
    """A gate nobody has seen fail is a gate nobody knows works.

    Planted rather than mutating a real module, as core's narrower gate does the same thing.
    """
    planted = tmp_path / "planted.py"
    planted.write_text(
        "import socket\n"
        "import urllib.request\n"
        "from httpx import Client\n"
        "def fetch(host):\n"
        "    socket.create_connection((host, 443))\n"
        "    return urllib.request.urlopen('https://' + host)\n",
        encoding="utf-8",
    )
    caught = reaches_outward(planted)
    assert len(caught) >= 4, caught
    assert any("urllib.request" in c for c in caught)
    assert any("httpx" in c for c in caught)
    assert any("create_connection" in c for c in caught)
    assert any("urlopen" in c for c in caught)
    # And the bare `import socket` on its own is NOT a finding, which is the distinction this gate
    # exists to make: holding a socket is not reaching out with one.
    binds_only = tmp_path / "binds.py"
    binds_only.write_text("import socket\ns = socket.socket()\ns.bind(('127.0.0.1', 0))\n", encoding="utf-8")
    assert reaches_outward(binds_only) == [], "binding was reported as reaching out"


def test_a_text_search_gets_this_wrong_which_is_why_the_gate_parses(tmp_path: Path) -> None:
    """The measured reason this is an AST walk. Three files in this tree defeat a grep.

    `deps/archives.py` holds the strings "urllib" and "urllib.request" as KEYS in a table of modules
    it warns about. A text search cannot tell a dictionary key from a call, so it reports a module
    that fetches nothing — and somebody then either weakens the pattern or edits working code.
    """
    import re

    pattern = re.compile(r"urlopen|urllib|requests\.|httpx|socket\.")
    by_text = [p for p in _modules() if pattern.search(p.read_text(encoding="utf-8"))]
    by_ast = [p for p in _modules() if reaches_outward(p)]

    assert by_ast == [], "this test describes a clean tree and the tree is not clean"
    assert len(by_text) >= 3, (
        "a text search no longer over-reports, so either the tree changed or the pattern did; "
        f"it found {[p.name for p in by_text]}"
    )
    assert any("archives" in p.name for p in by_text), (
        "the dict-key false positive is gone, so the clearest example in this tree of why a text "
        "search cannot answer this question has moved"
    )
