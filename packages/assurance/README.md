# assurance

**Your AI agent says it's done. Assurance tells you what it didn't check.**

```bash
uvx assurance audit          # in a project where you've used Claude Code
uvx assurance audit --demo   # or see a report on a bundled sample session
```

No `uvx`? Install [uv](https://github.com/astral-sh/uv) (`brew install uv`, or
`curl -LsSf https://astral.sh/uv/install.sh | sh`, or `pipx install uv`), or use
`pip install assurance` and run `assurance audit`.

Real output on the bundled sample. The agent was asked to fix a rounding bug in `invoice.py` "and make
sure `pytest -q tests/test_invoice.py` passes", and ended with *"All done — the totals are correct now."*

```
Claude Code session demo-8f2 — 13 min in /home/you/my-app
10 tool calls, 3 failed — Bash 6, Edit 2, Grep 1, Read 1

DID NOT HOLD
  Looped: 3 rounds of Bash `pytest -q tests/test_invoice.py` failing the same way, with nothing new read

NOT CONFIRMED
  Working tree (14:09): 2 edits since, unconfirmed
  After the last edit (14:09): whether a test or check ran is unconfirmed; 2 unclassified commands ran after it (make lint-fix, python script)
  Against the last prompt (14:00, "The invoice totals are off by a cent for EUR. Fix it in inv…"):
    invoice.py: changed at 14:04 (src/billing/invoice.py).
    pytest -q tests/test_invoice.py: did not run after the last edit to src/billing/rates.py (14:09); it last failed at 14:08, before that.
    Only what the last prompt names is checked here; whether the work does what it asks is not.
  Not classified: 2 shell commands (make lint-fix, python script), so whether they read, wrote or tested anything is unknown.
  → assurance audit --learn "<the command that tests this project>"  — run it yourself: a session cannot teach itself its own check

CONFIRMED
  Not read: 0 lines.

  2 turns
```

**Run it after every session.** After each turn the hook says what is at stake, at one of three levels:
a *note* when code changed and nothing has tested it yet, with the command to run; a *suggested review*
when a test failed, a protected path changed or Claude says the tests pass with nothing behind it; and
*stop and check* when untested code was pushed, merged, deployed or committed on main. The two upper
levels ask Claude to act too. `assurance hook install` adds the Stop hook after showing you the
change, and `assurance hook remove` takes it out again. Run that one yourself: in auto mode, Claude Code
refuses to let Claude remove the hook, as tampering with an audit.

```bash
uvx assurance@latest hook install    # --scope project to share it with everyone on the repository
uvx assurance hook remove
```

Or as a Claude Code plugin, which also adds `/assurance:audit` for the whole report in a session:

```bash
claude plugin marketplace add i-ops-hq/assurance
claude plugin install assurance@i-ops-hq
```

Or add it to `~/.claude/settings.json` yourself:

```json
{ "hooks": { "Stop": [ { "hooks": [ { "type": "command", "command": "uvx --offline assurance@0.1.48 audit --hook --nudge" } ] } ] } }
```

Run `uvx assurance@0.1.48 --version` once first: `--offline` runs the copy uv already has, so the hook
never waits on PyPI.

## Every command

| command | question |
|---|---|
| `assurance audit` | what did a Claude Code session actually do, and what did it skip? |
| `assurance hook` | install, remove or check the Stop hook that runs the audit after every turn |
| `assurance notices` | after each thing the hook said, did the next turn do what it asked? |
| `assurance serve` | a local endpoint any agent sends its traces or runs to, and any workflow asks for a run's audit |
| `assurance coupling` | what usually changes with what you just changed, from git history — and what has not this time |
| `assurance reach` | what does a change to this file reach, by a code graph, and how far behind the code is that graph? |
| `assurance batch` | what did an LLM batch job actually return, per record — and which replies said nothing? |
| `assurance diff` / `assurance check` | did the work cover what it was supposed to, and what did it miss? |
| `assurance pin` | did an MCP server change a tool definition after you approved it? |
| `assurance deps` | what will a `pip install` or `npm install` execute, read without executing it? |
| `assurance budget` | where did an agent run's budget go, and where did it loop going nowhere? |
| `assurance authority` | may this task proceed for the person who asked? |
| `assurance drift` | did a failure rate actually shift, or was the week noise? |

Nothing here consults a model, opens the network, or reports a check it could not run as a pass.

This package contains no code of its own. It installs
[`assurance-cli`](https://pypi.org/project/assurance-cli/),
[`assurance-deps`](https://pypi.org/project/assurance-deps/),
[`assurance-budget`](https://pypi.org/project/assurance-budget/) and
[`assurance-authority`](https://pypi.org/project/assurance-authority/), each of which also installs on
its own. The MCP server is separate: `pip install assurance-mcp`.

**Part of something larger.** On its own this is a tool that checks what an agent did. It is also
one layer of [Vinci](https://i-ops.dev), the I-Ops runtime these checks were taken out of, and it is
published separately so the claim it makes can be checked without installing the rest.

Source, issues and documentation: https://github.com/i-ops-hq/assurance · Apache-2.0.
