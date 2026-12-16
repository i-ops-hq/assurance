# Run it after every session

Add a Stop hook, and Claude Code runs the audit each time Claude says it's finished. Claude Code opens
every hook message with "Stop says", so the hook names its level first, and there are three:

| Level | When | Who is asked |
|---|---|---|
| **note** | This turn edited code and no test or check has passed since. It names the command to run: every command your project says must pass, else the last test the session ran here that passed, else the last one it ran. | You. Claude is not asked anything, so the session is not kept going. Said once per stretch of untested edits, until something passes. |
| **suggested review** | The last test or check after the last code edit failed; a path your project protects was changed without your last prompt naming it; or Claude's last message says the tests pass when nothing verified the edit, or right after a test that failed. | You, and with `--nudge` Claude: fix it, or say plainly why not. |
| **stop and check** | The turn pushed, merged, published, deployed, ran a migration or committed on main, while code edited before it (with Edit or Write, or with `sed -i`, `>`, `git apply`, a script and the like) had no test or check after it that visibly passed, or while a command your project says must pass, or a test your last prompt names, had not passed after it. | You, and with `--nudge` Claude: verify it before anything builds on it. |

A failure is shown as the runner printed it: the test that failed and its count line, such as
`tests/test_invoice.py::test_eur_rounding; 1 failed, 11 passed in 0.33s`. Work done by Claude's
sub-agents counts as the session's: a test a sub-agent ran, or a file it edited, is read from the
sub-agent's own transcript beside the session's.

**It reads what changed, not only that something did.** Before it calls code untested, it compares
the code with the last moment a test or check passed: a file put back to content that passed is
tested, and a change confined to version fields (`"version": "1.4.3"`, `version = "0.1.31"`,
`<version>`, and the same version number changed the same way elsewhere) is not new code. A
dependency bump is new code. Edits and writes are compared from the transcript, which records each
file before and after; a file changed by a shell command is read from disk, and its earlier version
from git. Anything it cannot read stays untested.

**It says what the untested change reaches.** With a code graph in the project
(Graphify writes one to `graphify-out/graph.json`), the finding names how many files the change reaches, who owns them
by CODEOWNERS, and which tests reach it, and asks for those tests rather than "the project's tests". A
change nothing else depends on is not said at all; one that reaches a protected path or another
owner's code is raised to a suggested review.

**Without a graph, it says what has changed with it in git history.** Files that keep changing in the
same commits are coupled, so the finding says, for example, *"in git history, formula.rb has changed
together with test/formula_spec.rb in 18 of the 24 commits that changed it in the last 400"*, and,
when no test command is known to run here, asks for those tests. It is history, not structure, and it
is worded as history; it never raises a finding's level. It reads the last 400 commits, leaves out of
the scoring any commit that touched more than 40 files, and names a file only when the two changed
together at least 3 times and at least twice as often as chance would have them. A file that changes
with everything is coupled to nothing. A repository with fewer than 30 commits says nothing about it.

**`assurance notices` says whether any of it helped:** after each thing the hook said, did the next
turn run the test, fix the failure or put the protected file back? Read from the transcripts on this
machine, over the last 30 days by default; nothing is sent anywhere.

An edit is an edit however it was made: with Claude's Edit and Write tools, with `sed -i` or a redirect, or by
a script inside a command (`python3 - <<'PY' … p.write_text(…)`). For a script, three things have to agree:
Claude Code recorded that the file changed while the command ran, the script names the file, and the script
writes. The record alone is not enough, because another session may have changed the file at that moment.
A file written by a generator the command only names (`python scripts/build.py`) is not seen.

Claude Code 2.1.269 and later keeps that record in auto mode and `bypassPermissions` mode, when it tells
Claude to edit files through Bash. In the other modes Claude normally edits with its own tools, which are
always seen, and a script's edit is not recorded unless your user settings have
[`"bashEditDiffEnabled": true`](https://code.claude.com/docs/en/settings-reference#basheditdiffenabled).
Without a record, an edit made by a script is not counted. Claude Code calls the record best effort.

Otherwise it stays quiet: edits to prose and assets (`.md`, images, `LICENSE`, …) and to an editor's or
agent's own settings (`.claude/*.json`, `.vscode/*.json`) need no test. It says
each finding once. A test piped into `tail` or followed by `; echo` doesn't count as passed: its exit
status is the other command's, so the result is read from the runner's summary line, or from a status the
command prints itself (`echo "exit=$?"`), or reported as unknown.

A script of your own that was told to check (`python scripts/build.py --check`) counts as a check.

A commit that went through your git pre-commit hook counts as checked when that hook runs a test, a check, or
a script in your repository that can refuse, and would have stopped the commit. Plain shell hooks, husky and
the pre-commit framework are read. It does not count when the commit skipped the hook (`--no-verify`,
`HUSKY=0`), when the hook ignores the failure or can finish before the check, or when the session changed the
hook itself. A formatter such as `ruff format` is not a check unless it was asked to check (`--check`).

Each command is read from where it ran, from the folder the shell was in and through `cd`,
`pushd` and `git -C`: an edit, a test, a commit or a push in another repository, or in one nested in
your project's folder, is not counted as your project's, and a commit after `git checkout -b` is not
on main. `assurance audit` still reports everything, whether the hook spoke or not.

```bash
uvx assurance@latest hook install   # shows the change to ~/.claude/settings.json, asks, then writes it
uvx assurance hook status           # where it is installed, which version, and whether it can run
uvx assurance hook remove           # takes it out again, wherever it is; nothing else changes
```

`install` pins the hook to the version it runs as, and running it again after an upgrade moves the
pin. The hook runs that version with `uvx --offline`, from the copy uv fetched when you installed it:
without the flag uv asks PyPI again every few minutes and exits 2 when it cannot reach it, and a Stop
hook that exits 2 tells Claude to keep going. `--scope project` writes it to the repository's
`.claude/settings.json`, so everyone who works on the project gets the audit once they commit it and
each fetches it once (`install` prints the command); `--scope local` is only you, in this repository.
`--no-nudge` tells you without asking Claude to act. It only ever touches the assurance hook,
refuses a settings file it cannot parse, and keeps the file as it was in
`~/.local/state/assurance/backups/` (Windows: `%LOCALAPPDATA%\assurance\backups\`). It nudges at
most once per turn, and it never fails or blocks a session: if it can't read the transcript it says
so and lets Claude finish. Take it out from your own terminal: in auto mode, Claude Code refuses to let
Claude remove it, as tampering with an audit.

Or install it as a **Claude Code plugin**, and let Claude Code add, pause and remove it:

```bash
claude plugin marketplace add i-ops-hq/assurance
claude plugin install assurance@i-ops-hq     # --scope project to turn it on for everyone on the repository
claude plugin disable assurance@i-ops-hq     # pause it; `enable` turns it back on
claude plugin uninstall assurance@i-ops-hq   # take it out; `claude plugin marketplace remove i-ops-hq` forgets the source too
```

The plugin runs the same hook, pinned to the release, and finds `uvx` even when Claude Code starts
hooks without your terminal's PATH. It fetches that version the first time it runs and uses the copy
from then on, without the network. It also adds `/assurance:audit`, which shows the whole report
for the session you run it in; only you can run it, so it adds nothing to Claude's context until you do.
The plugin and `assurance hook install` no longer collide. Since 0.1.39 the plugin ships no hook at
all: it is one skill, `/assurance:audit`, which you run when you want a report. The audit that runs
by itself after every turn comes from `assurance hook install` and nowhere else, so installing both
is now the ordinary setup rather than a mistake.

**Read what a plugin runs before you install it, this one included.** A plugin runs as you. In
February 2026 Snyk scanned 3,984 agent skills from two public registries, ClawHub and skills.sh, of the
kind Claude Code, Cursor and OpenClaw load: 36.82% had at least one security flaw, 13.4% a critical
one, and 76 carried confirmed malicious payloads for credential theft, backdoors and data exfiltration
([ToxicSkills](https://snyk.io/blog/toxicskills-malicious-ai-agent-skills-clawhub/)). This plugin is
[`plugins/assurance/`](../../plugins/assurance): five files, none of which runs anything on its own —
a manifest, an icon, a README, a privacy note, and one skill that only you can invoke. The skill
asks Claude to run `uvx assurance@<version> audit`, and Claude asks you before it does.
It calls no model and sends nothing anywhere; the network is used once, by `uvx`, to fetch the pinned
package from PyPI.

**Why it has no hook.** Anthropic's plugin directory accepts hooks, shell scripts, inline shell and
pre-approved tools only from organizations it has verified, and i-ops-hq is not one. Rather than
ship a plugin that cannot be listed, the automatic audit lives in the package, where you install it
into your own settings and can see it there.

On Windows, Claude Code runs hooks in Git Bash when Git for Windows is installed, and in PowerShell
when it is not. `assurance hook install` writes a hook both shells can run. Commands Claude runs
through the PowerShell tool are read like Bash ones: `Set-Content app.py` counts as an edit and
`pytest` as a test. Their result is taken from what the runner printed, because that tool's error
flag has not been checked against its exit status.

<details>
<summary>Or add it by hand</summary>

```json
{
  "hooks": {
    "Stop": [
      { "hooks": [{ "type": "command", "command": "uvx --offline assurance@0.1.48 audit --hook --nudge" }] }
    ]
  }
}
```

Put it in `~/.claude/settings.json` for every project, or `.claude/settings.json` for one. Leave out
`--nudge` to be told without Claude being asked. Run `uvx assurance@0.1.48 --version` once first:
`--offline` runs the copy uv already has, so the hook never waits on PyPI.

The version is pinned on purpose. A hook runs after every turn in every project, so it should run a
version you chose: unpinned, `uvx` keeps whichever version it cached first and switches without
telling you when that cache is pruned. To upgrade, change the number.

Installed with pip instead of uv? Use `"command": "assurance audit --hook --nudge"`. If Claude Code
reports `command not found`, put the full path from `which uvx` (or `which assurance`) in the command;
`assurance hook install` does that for you.

</details>

[Back to the README](../../README.md)
