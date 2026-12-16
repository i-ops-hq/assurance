# 0.1.48

- **Pins the batch above:** budget 0.2.39, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- **The plugin's one command works.** From 0.1.39 to 0.1.47, `/assurance:audit` passed an empty session id and
  stopped with an error. It now names the session it is run from, and a test runs the command the skill gives.
- **The Stop hook sees edits made by a script inside a command**, which is how Claude makes many of them in auto
  mode, and knows when a commit hook already ran your checks. Most of what it used to get wrong was one of these.
- The details, the figures and what is still not seen are in budget 0.2.39.

# 0.1.47

- **Pins the batch above:** budget 0.2.38, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- One fix, released now because the hook shows it to people: **an agent that quotes "tests pass" is no
  longer told it claimed its tests pass.** A false accusation is the quickest way to teach someone to
  ignore the hook.
- The redirected output added to the checks in 0.1.46 has since been run on a real Windows laptop, in
  `cmd.exe` with cp1252. Six commands wrote complete files, with no crash and no menu codes in them.

# 0.1.46

- **Pins the batch above:** budget 0.2.37, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- The release exists for one fix, and it is a Windows one: **the first-run wizard declines a console
  that would print its escapes rather than act on them**, which `cmd.exe` does by default. A menu
  that redraws in place cannot degrade, so standing down is the only honest option. Found by running
  the shipped command on a real Windows laptop rather than reasoning about it, and the redirected
  case -- `uvx assurance > out.txt`, where the locale code page genuinely does apply -- is now
  covered by spawning the five entry points as processes with their streams piped.
- Also carried: **`hook install` from your home directory no longer prints a backup that
  misdescribes itself** -- two scopes naming one file were planned twice, so the second write copied
  aside what the first had already changed and called that copy "the file as it was".
- Five packages are deliberately NOT in this batch. cli, mcp, authority, deps and reach gained only
  the new console helper, which none of them calls. cli also carries the shipped use-case scenarios,
  which no user is waiting on, and releasing it would make `assurance-mcp`'s floor stale and drag a
  second package in behind it -- two more releases, and every PyPI mirror re-fetching every file of
  both, for no change anyone would notice. It travels with the next batch.

# 0.1.45

- **Pins the batch above:** budget 0.2.36, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- One change, and it is the one people see first: **`assurance audit` now answers in bands** —
  DID NOT HOLD, NOT CONFIRMED, CONFIRMED, NOT MEASURED — with the inventory collapsed to a counts
  line and one derived next step. It is released rather than held because the report being hard to
  read is a defect every user meets on their first run, and because the previous release is what
  made that plain: it cut the longest line from 1,800 characters to 190 and the report still could
  not be understood, which is how we learned the problem was never length.

# 0.1.44

- **Pins the batch above:** budget 0.2.35, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- Two changes travel together: the detector that shipped yesterday proposing only a project's real
  checks, and every package now pointing at `i-ops.dev/assurance` rather than a level above it.
- **`Homepage` is the assurance page on all eight packages**, including the four that declared none.
  The page it points at has been live for weeks and nothing in the repository linked to it, so the one
  link PyPI offers led somewhere else.

# 0.1.43

- **Pins the batch above:** budget 0.2.34, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- One change, released on its own rather than held, because it is a defect people are hitting now
  without being able to see it: the audit could not recognise a project's own `check-*.sh` or
  `scripts/*.py` checks, so it called tested work untested. Nobody reported it, because that failure
  looks exactly like an agent ignoring the notice.

# 0.1.42

- **Pins the batch above:** budget 0.2.33, cli 0.6.12, deps 0.2.5, authority 0.1.5, reach 0.1.2.
- Three merged changes travel together rather than as three releases: the first-run wordmark and
  wizard, the front door being held to the same gates as the packages behind it, and the README's
  figures. Nobody was hitting a defect, so they were batched.

# 0.1.41

- **Pins the batch above:** budget 0.2.32, cli 0.6.11, deps 0.2.5, authority 0.1.5, reach 0.1.2.

# 0.1.40

- **Carries `assurance-budget` 0.2.31 and `assurance-cli` 0.6.10.** The `notices` crash fix is the
  one a user is hitting now; the rest were held so one release carries them all. `assurance batch`
  is new, and the digests it writes into shareable artifacts are salted per workspace.

# 0.1.39

- **The Claude Code plugin ships no hook and no script, so it can be listed again.** Anthropic's
  plugin directory accepts command hooks, inline shell, pre-approved tools and files outside a short
  allowed list only from organizations it has verified, and i-ops-hq is not one. Every version after
  0.1.30 was refused on four of those at once, so the directory served 0.1.30 from 13 October while
  each new release was held. The plugin is now five files that run nothing by themselves: a manifest,
  an icon, a README, a privacy note, and one skill. `/assurance:audit` asks Claude to run
  `uvx assurance@0.1.39 audit`, and Claude asks you before it does.

- **The audit that runs by itself moved to `assurance hook install`, and did not go away.** That is
  the same hook, writing into your own settings, showing the change and backing up what was there
  first — and the package is not a plugin, so the directory has no say over it. Installing the plugin
  and the hook together used to double every finding; the plugin has no hook now, so it is just the
  ordinary setup.

- **The listing no longer says "After each turn".** That described the hook the plugin used to ship.
  A skill reports when you ask it to, and the description in `plugin.json` and `marketplace.json` now
  says that instead.

- **Nothing in the plugin reads a file of yours.** The script used to open your Claude Code settings
  and grep them, to stay quiet when you had installed the hook yourself. Those files can hold
  credentials, and the directory flagged it (`MCP_FORWARDS_CREDENTIAL_ENV`). With the script gone
  there is nothing left to read them, and the only variable the plugin names anywhere is
  `$CLAUDE_SESSION_ID`.

- **The four rules are tests now, not intentions.** `test_plugin.py` fails if a hook of any type
  comes back, if a file outside the allowed types or starting with `#!` is added, if inline shell
  appears in a skill, or if `allowed-tools` names anything beyond Read, Grep, Glob and LS. Each was
  counterfactualled by putting the violation back and confirming its guard fails.

- Released out of batch on purpose: the newest version had been refused since 21 October and installs
  were eight versions back. `assurance-budget` stays at 0.2.30, pinned exactly; it did not change.

# 0.1.38

- **A test run that verified nothing is no longer reported as a pass.** `pytest -q` prints its final
  line without the `=` banner the outcome check read, so a suite whose every test was skipped came
  back indistinguishable from one that passed — in the report, in the gates a program stops on, and
  in the Stop hook, which had nothing to say against a claim that the tests pass. The quiet form is
  read now, and a run that verified nothing is called that. `assurance-budget` 0.2.30, pinned
  exactly.

- **Every use-case page says where the audit sits in a workflow you already have**, as one diagram
  per page, and three industries were added: pharmaceutical manufacturing, energy and utilities, and
  safety-critical software. What each page claims is held by a scenario test in the repository rather
  than by its author, so a page that stops being true fails the suite — which is how the defect
  above was found.

# 0.1.37

- **An exporter is told when `assurance serve` closes a connection.** A request the server refuses
  — one past the size limit, or to an endpoint it does not have — ends that connection, and the
  answer now says `Connection: close` rather than leaving the sender to find out on its next batch,
  when the socket is already gone. Connections carrying requests the server accepts are untouched
  and stay open. `assurance-budget` 0.2.29, pinned exactly.

- **An audit of a Codex session says Codex.** A claim finding and the report's last word both said
  "Claude" over a Codex rollout, one line under a header that already said "Codex session". Both
  name the agent whose session was read now.

# 0.1.36

- **`assurance audit` reads Codex sessions as well as Claude Code ones.** Run it in a folder where
  you have used either and it takes the newest session of the two, with nothing to configure and no
  flag saying which agent you used. Everything the audit says is said the same way about both: what
  ran after the last edit, where it looped, whether the outcome matches what you asked for, and
  what could not be classified. The guarantee was always computed by code rather than by a model,
  which is why a second agent took a reader and not a rewrite.

- **An edit is no longer reported as unread just because the agent reads with the shell.** Codex has
  no Read tool — it runs `cat` or `sed -n` — and the finding was listing every file a session
  touched. On one real session it went from 36 files to three. Claude Code sessions get the same
  improvement in `--json`, where a file the shell created or printed now counts as known.

- The report's first line names the agent whose session it read. It used to say "Claude Code
  session" over any transcript.

Needs `assurance-budget` 0.2.28 and `assurance-cli` 0.6.9, both pulled in by this release.

# 0.1.35

- **`assurance coupling` says less, and says the same thing twice running.** 0.1.34 printed a
  session log or journal against half the repository — ten true rows nobody can act on — because
  changing together *above chance* is not the same as changing together *usually*. A pair must now
  also have changed together in at least 10% of the commits that changed either of them, which
  silences a journal against the repository without silencing the one file it really travels with.
  And the report is deterministic: 0.1.34 chose its subjects from an order Python salts per process,
  so five runs on an unchanged repository gave three different answers. Nothing else changes, and
  every genuine finding — a generated file beside its generator, a module beside its test, a
  Python/TypeScript mirror pair — is untouched. On Windows, `coupling` also no longer ends its report mid-line on a console whose code page
  has no byte for a character in a file name. `assurance-budget` 0.2.27, pinned exactly.

# 0.1.34

- **`assurance coupling`: what usually changes with what you just changed, and did not this time.**
  Run it in any git repository — no code graph, no configuration, nothing sent anywhere. It names
  what history says travels with the files you have changed, marks the ones you have not touched,
  and says how many of those are tests. With a clean tree it answers about the repository instead.
  It is history, never structure: no row claims a dependency, and every report ends with the `git
  log` command that checks it. `assurance-budget` 0.2.26, pinned exactly; `assurance-cli` 0.6.8.

# 0.1.33

- **A warning says what the untested change reaches.** With a code graph in the project, a finding
  names how many files the change reaches, who owns them by CODEOWNERS, and which tests reach it, and
  asks for those tests. A change nothing depends on is not said; one reaching a protected path or
  another owner's code is raised to a suggested review. Without a graph, it says what has changed
  together with the file in git history, as history, and asks for those tests. Also `hook
  install` and `hook remove` now write through a linked settings file and keep its mode.
  `assurance-budget` 0.2.25, pinned exactly.

# 0.1.32

- **No credential reaches the git subprocess.** `assurance-budget` 0.2.24 hands git an explicit list
  of variables instead of the whole environment. Nothing else changes; 0.1.31 was held in review and
  never went live, so this is what 0.1.31's work ships as.

# 0.1.31

- **The plugin offers one skill, `/assurance:audit`.** The `board` skill ran nothing and existed to
  point to Rooms, a different product, so half of what a new user saw in the plugin's menu was an
  advertisement. It is removed, and the plugin's README, privacy note and the hook guide no longer
  mention it. Nothing else changes: `assurance-budget` stays at 0.2.22, pinned exactly.

# 0.1.30

- **Requires `assurance-budget` 0.2.22, pinned exactly:** Maven, Gradle, Bazel, Django, Rails, monorepo
  runners and security scanners recognised; a project's `package.json`, `Makefile` and `justfile`
  scripts read; a run of no tests not counted as a pass; failures quoted as the runner printed them;
  sub-agents' work counted. The plugin and the README's hook command are pinned to this version.

# 0.1.29

- **Requires `assurance-budget` 0.2.21, pinned exactly:** the Stop hook speaks at three levels, a
  *note* when code changed and nothing has tested it yet (told to you once, with the command to run,
  and asked of no one), a *suggested review*, and *stop and check*. The plugin and the README's hook
  command are pinned to this version.
- The README is a front page now: what it does, the three levels, use cases by industry, and the
  commands. The detail moved to `docs/guide/`, and each use case has a page in `docs/use-cases/`.

# 0.1.28

- `assurance clearance` arrives with `assurance-cli` 0.6.6: whether the person who asked is cleared
  for every owner their change reaches.
- `assurance reach --before X --after Y --declared PATH` arrives with `assurance-reach` 0.1.1: did
  the change do what it said, and nothing else?
- Floors moved to `assurance-cli>=0.6.6` and `assurance-reach>=0.1.1`; `assurance-budget` stays
  pinned exactly.

# 0.1.27

- **`assurance-budget` is pinned exactly, at 0.2.20.** It is the audit, and `assurance@<version>`, as
  the Stop hook, the plugin and the README run it, named only a minimum: once a newer budget existed,
  an older version number ran it. Now one version is one audit. The README's hook command and the
  plugin are pinned to this version.

# 0.1.26

- **Requires `assurance-budget` 0.2.20:** `--json`, `--fail-on-claim` and the report hold a Claude Code
  session's last reply, when it says the tests pass, against the last test or check that failed before
  it, as the Stop hook already did. The README's hook command and the plugin are pinned to this
  version.

# 0.1.25

- **Requires `assurance-budget` 0.2.19:** the Stop hook says when Claude claims the tests pass right after
  they failed, whether or not it saw an edit. The README's hook command and the plugin are pinned to
  this version.

# 0.1.24

- **`assurance reach`** (`assurance-reach` 0.1.0, new, and `assurance-cli` 0.6.5): what a change to a
  file or folder reaches, by a code graph such as Graphify's, with each hop's call site, what the graph
  read kept apart from what it inferred, how far behind the code the graph is, and what could not be
  determined. The README's hook command and the plugin are pinned to this version.

# 0.1.23

- **The Stop hook says a finding once** (`assurance-budget` 0.2.18), and **the plugin's hook stands down
  when a hook in your own settings already runs the audit after every turn**: Claude Code runs both,
  and each said every finding, so each showed twice.
- **Requires `assurance-budget` 0.2.18:** `assurance audit --json` no longer lists a Claude Code edit
  under `edited_without_read`, since that harness refuses an edit to a file the session has not read
  or written;
  the reader's unseen reads go under `edits_with_no_recorded_read`, with what they rest on. The
  README's hook command and the plugin are pinned to this version.

# 0.1.22

- **Requires `assurance-cli` 0.6.4 and `assurance-budget` 0.2.17:** `assurance serve`, a local endpoint any
  agent sends its traces (OTLP/HTTP, protobuf or JSON) or run records to, and any workflow asks for a
  run's audit and a verdict it can stop on. The README's hook command and the plugin are pinned to this
  version.

# 0.1.21

- **Requires `assurance-budget` 0.2.16:** `assurance audit` reads an OpenTelemetry trace of any agent,
  by the GenAI, OpenInference and OpenLLMetry conventions, and `FileExporter` writes one from the tracer
  a Python agent already has. `--fail-on-claim` stops a workflow on a run whose own claim the record
  goes against. The README's hook command and the plugin are pinned to this version.

# 0.1.20

- **Requires `assurance-budget` 0.2.15:** the Stop hook reads each command from where it ran, so a
  commit, push, edit or test in another repository is no longer counted as this project's, and a commit
  on another branch is no longer said to be on main. The README's hook command and the plugin are
  pinned to this version.

# 0.1.19

- **Requires `assurance-budget` 0.2.14:** a recorder for your own agent's code. It writes the run
  record `assurance audit` reads, records each Anthropic and OpenAI SDK call without its words, and
  stops a run only at limits someone set. The README's hook command and the plugin are pinned to this
  version.

# 0.1.18

- **Requires `assurance-budget` 0.2.13:** `assurance audit` reads a run record any agent's own code can
  write (`assurance.run/1`), not only Claude Code sessions, and holds each gate's decision against what
  the step then did. `--fail-on-outcome` makes the audit a gate on what was declared. The README's
  hook command and the plugin are pinned to this version.

# 0.1.17

- **The plugin can point you to Rooms.** When you ask to see your agents' work as a picture, across
  sessions, branches or teammates, Claude can tell you about Rooms, a free local board from the same
  makers, and how to open it (`/assurance:board`). It is words only: it runs nothing, holds no
  permission, and says to install or change nothing unless you ask. The audit is 0.1.16's; the
  README's hook command and the plugin are pinned to this version.

# 0.1.16

- **Requires `assurance-budget` 0.2.12:** your settings (`must_run`, `must_not_touch`, declared tests
  and checks) are read on Python 3.10 too, with no new dependency, and the Stop hook says once when it
  cannot read them instead of going quiet. The README's hook command and the plugin are pinned to this
  version.

# 0.1.15

- **Requires `assurance-budget` 0.2.11:** the report checks the outcome against the last prompt (what
  happened to the files, tests and commands it names) and against two new settings under `[audit]`:
  `must_run`, commands that must pass after the last code edit, and `must_not_touch`, paths a session
  must not change. The Stop hook weighs each turn against both at its two levels. The plugin's listing
  and privacy policy say so, and the README's hook command and the plugin are pinned to this version.

# 0.1.14

- **Requires `assurance-budget` 0.2.10:** the report ends with what the session touched next to what
  it had (MCP servers, skills, agents, hooks, commands), and `--json` carries it as `inventory`. The
  plugin's privacy policy says the transcript is used for this too. The README's hook command and the
  plugin are pinned to this version.

# 0.1.13

- **Requires `assurance-budget` 0.2.9:** the Stop hook speaks when something is at stake and names the
  level first: *check before proceeding* when untested code is pushed, merged, published, deployed or
  committed on main, *review suggested* when a test fails or Claude says the tests pass with nothing
  behind it. Routine editing is silent, and each finding is said once. The plugin's listing says so,
  and the README's hook command and the plugin are pinned to this version.

# 0.1.12

- **Requires `assurance-cli` 0.6.3:** the start screen `assurance` prints no longer carries "No model,
  no network, no account." The README's hook command and the plugin are pinned to this version.

# 0.1.11

- **`/assurance:audit` no longer shows uv's install line.** On a first run, uv printed "Installed 8
  packages in 7ms" above the report. The plugin's script leaves uv's own progress lines out; uv's
  errors, the audit's messages and its exit status come through as before. The audit is 0.1.10's.

# 0.1.10

- **Requires `assurance-budget` 0.2.8:** `/assurance:audit` passes its session's id, so the audit
  reads that session's transcript and no other.
- **The plugin has a privacy policy,** `plugins/assurance/PRIVACY.md`, linked from its README as
  "Privacy": what it reads, what for, that it keeps and sends nothing, and what uv downloads.

# 0.1.9

- **The plugin's listing says what it does, and no more.** It ended "No model, no network, no
  account."; the plugin fetches its pinned package the first time it runs, so "no network" was not
  true. The line is gone from the listing and from the plugin's README. The audit is 0.1.8's.

# 0.1.8

- **Requires `assurance-budget` 0.2.7:** a command that ends in dots, like `go test ./...`, is named
  with one full stop. The README's hook command and the plugin are pinned to this version.

# 0.1.7

- **The plugin's script calls `uvx` by name.** Anthropic's plugin directory refused it as an
  "unpinned uvx launcher": the script found `uvx` and ran it from a variable, which a scanner cannot
  read. It now puts the places uv installs itself on the end of `PATH` (the macOS desktop app starts
  hooks without them) and runs `uvx assurance==<version>`, so the program and its pin are both in
  plain sight. It finds `uvx` in the same places, in the same order, as before.
- **The plugin has an icon**, `.claude-plugin/icon.svg`, for its listing.

# 0.1.6

- **Requires `assurance-budget` 0.2.6:** Go projects work: `gotestsum`, `staticcheck` and `go tool`
  are recognised, and a piped Go test or check is read from what it printed. The README's hook
  command and the plugin are pinned to this version.
- **The plugin's script names the package it runs.** It ran `assurance@$VERSION`; it now writes the
  version out where it runs it, so what runs can be read without following a variable, including by
  Anthropic's plugin directory, which refuses a launcher it cannot see pinned.
- **The plugin README says what the hook reads:** the transcript Claude Code keeps of the session
  that just ended, on your machine, and it sends that nowhere.

# 0.1.5

- **Requires `assurance-budget` 0.2.5:** a call Claude Code refused is no longer counted as a failure,
  a test, an edit or an unclassified command, and `permission-mode` records are read as bookkeeping.
  The README's hook command and the plugin are pinned to this version.
- **The README says to take the hook out yourself.** In auto mode, Claude Code refuses to let Claude
  remove it, as tampering with an audit, so `assurance hook remove` is for your own terminal.

# 0.1.4

- **Requires `assurance-budget` 0.2.4 and `assurance-cli` 0.6.2:** `assurance hook install`,
  `remove` and `status`, with a hook that runs without the network; a project's own tests and checks
  declared under `[audit]`; results read from jest, vitest, mocha, `node --test`, bun and cargo; a
  faster Stop hook on long sessions; Windows, including commands run through the PowerShell tool; and
  different edits to one file no longer reported as a loop. The README's hook command and the plugin
  are pinned to this version.
- **The plugin's hook no longer keeps Claude going when PyPI is out of reach.** uv exits 2 when it
  cannot reach the index, the script passed that on, and a Stop hook that exits 2 tells Claude to keep
  going: behind a proxy or during an outage, every turn would have ended with Claude told not to stop.
  The script now runs the copy uv already has without the network, fetches only on a first run, and
  when that fails says the turn was not audited and exits 0. The plugin README's "no network beyond
  fetching the package once" is now what the script does.
- **A Claude Code plugin**, `assurance@i-ops-hq`: `claude plugin marketplace add i-ops-hq/assurance`,
  then `claude plugin install assurance@i-ops-hq`. It runs the Stop hook pinned to this release, and
  `claude plugin disable` / `uninstall` pause it or take it out. It looks for `uvx` where uv installs
  it, because the desktop app can start hooks without your terminal's PATH, falls back to an
  `assurance` installed with pip, and without either says the turn was not audited and lets the
  session end. `/assurance:audit` shows the whole report in a session; only you can run it, so it
  adds nothing to Claude's context until you do.
- **`assurance hook install` / `remove` / `status`** in the README, as the way to add the Stop hook
  and take it out; the hand-written JSON stays as the alternative.
- **The README's sample report shows the corrected "after the last edit" line**: no test or check
  the audit recognises ran, and the two commands after the edit that it could not classify are named.
  The change itself is in `assurance-budget`.

# 0.1.3

- **Requires `assurance-budget` 0.2.3:** the Stop hook no longer treats a test piped into `tail` as
  passed, and counts edits made with `sed -i`, `>` and similar. The README's hook command is pinned to
  this version.

# 0.1.2

- **Requires `assurance-budget` 0.2.2 and `assurance-cli` 0.6.1:** `assurance audit --hook` runs the
  audit after every Claude Code turn (and with `--nudge` sends Claude back to run the tests it
  skipped), `assurance audit --demo` shows a report on a bundled sample, the unclassified line names
  what it could not classify, and `assurance --version` names every installed part.

# 0.1.1

- **Requires `assurance-budget` 0.2.1**, so `uvx assurance audit` gets its fixes: paths shown relative
  to the session folder on macOS, no false report of a limits-file change for a path outside the
  project, singular wording at 1, and repeated test commands grouped.

# 0.1.0

- **First release: `pip install assurance` installs every command-line tool**, and `uvx assurance`
  runs one without installing anything. No code of its own — it depends on `assurance-cli`,
  `assurance-deps`, `assurance-budget` and `assurance-authority`, and declares the `assurance`
  command so `uvx` and `pipx` find it on the package that was named.
