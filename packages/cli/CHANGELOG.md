# 0.6.12

- **Carries the command list the first-run wizard shows.** `assurance_cli` declares the
  subcommands and their one-line descriptions and passes them in, so the menu is not a second
  place the command list lives and cannot disagree with `--help`.

# 0.6.11

- **The command no longer dies on a console that cannot encode an em dash.** `cmd.exe` on a US
  Windows install uses code page 437, which has no em dash, and any line carrying one raised
  `UnicodeEncodeError` before it printed. The guard runs as the first statement of `main`, so
  `--help` and a usage error are covered too, and a character the console cannot represent is
  replaced rather than fatal.
- **A records file written before this version can contain a provider's error message, and a
  message can quote the prompt that caused it.** `--records` is the file this tool tells you is safe
  to share, and `error` was the one field the workspace salt does not cover. A code was always the
  intent and the mapping branch enforced it, but a provider sending `error` as a bare string, a list
  of strings, or a list of error objects fell through to a plain stringification — and the last of
  those is why "the providers send objects" was no defence, because a list of objects is not a
  mapping. Three of seven shapes came through verbatim, one carrying an email address and a quoted
  prompt fragment. Only a code shape passes now; anything else becomes the same `error` the mapping
  branch already wrote for a message, and a code-shaped string over 64 characters becomes `error`
  too, because a 65-character code is a message without spaces. **If you have shared a records file
  written by an earlier version, `error` is the field to check.**
- **Every records line now says what form its record key is in**, `digest` or `raw`. A reader could
  not work it out: with a salt set and `--hash-keys` absent, the key is the real key and the salt id
  is non-empty anyway, so a salt id has never meant the keys were hashed.
- **Every records line now carries the run id** `--run-record` already carried, so both artifacts
  agree on one id and anything joining them can count distinct runs. It defaults to the output
  file's name, which is stable across runs, so counting runs wants `--run` set per run.
- **`assurance notices` is listed in `assurance --help`, and `drift` and `init` are on the front
  page.** All three dispatched and all three were absent from a list that claimed to name them. The
  check that should have caught it compared eight hand-written names against a table of nine, so it
  missed two and asserted a third that is not forwarded at all. Both lists are now derived from what
  the front door actually routes, and compared for equality in both directions, so a line naming a
  command that does not exist fails too.
- **`pytest` is pinned below 9.2 in the dev extra.** 9.2.0 fails with an internal error on Python
  **3.10.0** on a test with no project code in it; 9.1.1 does not, and 9.2.0 is fine on 3.12 and
  3.13. Narrower than it first looked, and said plainly because the first draft of this line was
  broader: CI's 3.10 jobs have been passing on 9.2.0 all along, on a later 3.10.x, so this was never
  a CI failure. The pin keeps a developer on 3.10.0 exactly from losing an afternoon to it, and
  nothing more.

# 0.6.10

- **The digests written into the two shareable artifacts are salted with a secret the workspace
  holds.** Unsalted, a 16-character digest of a record key is reversible for any predictable key
  space, and a digest of a reply is the reply whenever the reply space is small — for a classifier
  returning one of a dozen labels it comes back in microseconds. Salted, the digests still count
  distinct replies and join across jobs and days, and cannot be enumerated without the salt. The
  salt lives outside any repository and never enters an artifact; a short salt id does, so a join
  across two differently salted files fails loudly instead of returning zero matches. With no salt
  configured the command still works and says on stderr that the digests are reversible, naming the
  one command that sets one. The claim is salted per workspace, not content-free.
- **A deeply nested line no longer crashes the reader.** `json.loads` raises `RecursionError` for
  the same class of input as `JSONDecodeError` — a line that is not what it claims to be — when the
  nesting outruns the C stack, and only one of the two was caught. It mattered for two reasons
  beyond tidiness: the published exit table reserves `1` for "something to look at", so a parser
  crash reported as a finding about the caller's job, and a traceback is the one output path here
  never designed to be content-free. Caught wherever `JSONDecodeError` is, and not bounded by a
  depth constant, because the real limit is how much stack is left at the moment of parsing and it
  moves between machines. An unparseable *manifest* is exit 2, since it is a file the command was
  told to read.
- **`--hash-keys`.** The reply-content promise is about prompts and replies, and holds; the record
  key is caller data and is kept verbatim, because per-key coverage cannot be stated without it.
  Callers use natural keys and a run record is built to be shared, so this writes a stable digest
  into `--records` and `--run-record` while the report you read keeps the real keys. Stable across
  jobs, so lineage and a rollup across days still work on the digest.
- A file where no line could be read says so, rather than reporting "all returned" of nothing.
- **`--lineage`: per-key coverage that counts the work, not the lines.** A pipeline resending a
  failed record must give the resend a new record ID, so keys-sent against keys-returned calls the
  original a gap and the resend an extra — wrong twice about one record that succeeded. Declare what
  you resent and each expected key gets one final state: `returned`, `recovered`, `missing`,
  `refused`, or the latest accounted attempt's verdict. Chains of several hops are followed.
- **A resend link is declared, never inferred**, and an unmapped key in the output stays an
  unexpected key. Guessing the edge from a name or an ordering would put a prediction inside a
  coverage number, and a map that adopts whatever turns up cannot fail.
- **A malformed resend map is refused with its reason, not resolved**: two resends for one original,
  a key that is both a resend and a record of its own, a chain past the bound. Which branch was
  meant is not something to guess at.
- **`missing` means an absence of information, not a failure.** A key whose attempts all errored is
  `errored`; `missing` is the only state that means this cannot tell you. The evidence keeps the
  whole chain, because "truncated then OK" and "OK first time" are the same verdict and very
  different facts. `expired` never becomes `recovered` without a declared resend, since Anthropic
  expiry destroys the result.
- **Check A, request-to-response binding.** Where a provider echoes the request — Bedrock echoes
  `modelInput` — it is hashed against what went up under that key. `binding_mismatch` means the line
  answers a different request and the record is refused; `binding_unverified` means the echo was
  absent or unreadable, which is neither a pass nor an accusation. The hash is over a canonical form
  (keys sorted, no whitespace, non-ASCII escaped), written down in the module because the caller must
  reproduce it — over raw bytes a provider's reserialisation would mismatch every record, and a check
  that always fires is indistinguishable from a broken one.
- **Check B reaches the per-key report**: `totalRecordCount − processedRecordCount` is a coverage
  fact, not a footnote about the manifest.
- **Check C propagates.** With any unknown usage the token sum is a floor on every surface — per-key
  report, summary, manifest comparison and the emitted run-record lines — because a floor labelled in
  one place and printed as a total in another is an understatement that reappears where nobody looks.
- `--fail-on-uncovered [N]` exits 1 above N uncovered keys, and will not pass while the check that
  finds an empty reply is unconfigured.
- **`assurance batch sent.jsonl out.jsonl.out`**: what an LLM batch job actually returned, per
  record — `returned`, `errored`, `truncated`, `empty`, `unreadable`, `expired`, `canceled` or
  `refused`. Bedrock, OpenAI Batch and Anthropic Message Batches, from local files, no new
  dependency. `--fail-on-record` and `--fail-on-truncation [rate]` are the CI gates.
- **A gate does not pass a check that was not configured.** `--fail-on-record` asks about `empty`,
  so asking for it with no `--token-floor` and no `--item-pattern` exits 1 and says why: only a
  wholly blank reply could have been found, and exit 0 would report the job clean on the strength
  of a check that never ran. Naming the states instead (`--fail-on-record errored truncated`) says
  you did not mean to ask about reply content, and passes. Exit 1 rather than 2 because both
  READMEs publish 1 as "something it couldn't check" and 2 as "could not run".
- **`empty` and `unreadable` are separate states.** An empty reply is an observation; an unreadable
  one is the absence of one. A reply body matching none of the eight shapes this knows is counted
  and reported, never read as a pass, and `--stop-path` / `--content-path` / `--output-tokens-path`
  name the fields of a model that shipped after this release.
- AWS states that `modelOutput`'s format depends on the invocation type: Converse's body calls the
  stop reason `stopReason` and the InvokeModel bodies call it `completionReason` or `stop_reason`,
  so a check that greps one name finds no truncation on half of Bedrock. Each body is named
  separately and the test for truncation runs once per shape.
- Content-free by construction: `output_tokens`, a 16-character digest prefix, a count of a declared
  `--item-pattern`, and how much of the reply repeats itself. The text is read and discarded.
- `--manifest manifest.json.out` compares Bedrock's own six counts against the records:
  `totalRecordCount − processedRecordCount` is reported as its own category, records never
  attempted, and the provider's token total is stated beside the sum of the records rather than
  preferred. A sum with any unknown usage in it is called a floor.
- `--error-file` for OpenAI, which keeps its failures in a separate file: without it the shortfall
  is reported as unaccounted for rather than missing.
- `--run-record` writes the job as `assurance.run/1` lines, so `assurance audit` and
  `--fail-on-claim` work on a batch job unchanged; `--records` writes one line per record for
  `assurance drift`. Two files because a run record also carries a task line, an outcome line per
  check and a claim, and those would sit in the denominator of a rate.

# 0.6.9

- `assurance audit` is described as reading Claude Code **or Codex**, in the command list and in
  its own `--help`. Needs `assurance-budget` 0.2.28, which does the reading.

# 0.6.8

- **`assurance coupling` is forwarded**, to `assurance_budget.coupling`, and listed in `assurance`
  with no arguments. Needs `assurance-budget` 0.2.26.

# 0.6.7

- `assurance notices` is forwarded to `assurance-budget` 0.2.23: after each thing the Stop hook said,
  did the next turn do what it asked?

# 0.6.6

- `assurance clearance PATH --declaration FILE --principal ID`: whether the person who asked is
  cleared for every owner their change reaches. Joins `assurance-reach` to `assurance-authority`
  without either package depending on the other — both are imported lazily here, so neither gains
  a dependency.
- The decision goes through `authority.review`, so there is one implementation of the rule and a
  declaration `assurance authority` would refuse is refused identically.
- It never answers over part of a change: a reached file whose owner is unowned or undetermined
  makes the result NOT_ASKED, never PROCEED. Exit 1 for a finding, including one it could not check.

# 0.6.5

- **`assurance reach`** reaches `assurance-reach`: what a change to a file or folder reaches, by a code
  graph such as Graphify's, and how far behind the code that graph is. Listed in `--help`, on the start
  screen, and in `--version`.

# 0.6.4

- **`assurance serve`** reaches `assurance-budget`'s local endpoint, where any agent sends its traces or
  run records and any workflow asks for a run's audit. Listed in `--help` and on the start screen.

# 0.6.3

- **The start screen** says what the tool is for and lists the commands, without the line "No model,
  no network, no account."

# 0.6.2

- **`assurance hook`** reaches `assurance-budget`'s `hook install | remove | status`, which adds the
  Claude Code Stop hook after showing the change and takes it out again. Listed in `--help` and on the
  start screen.

# 0.6.1

- **`audit` comes first** on the start screen, in `assurance --help`, and in the command list; the
  start screen shows `assurance audit --demo` and where to set up the Stop hook. The help text leads
  with what the tool is for: *your AI agent says it's done; this tells you what it didn't check.*
- **`assurance --version` names every installed part:** `assurance 0.1.2 (cli 0.6.1, budget 0.2.2,
  deps 0.2.4, authority 0.1.4, …)`, on one line. It printed only the cli's version, so someone who had
  installed `assurance 0.1.1` was told `assurance 0.6.0`.

# 0.6.0

- **Operator ceilings** for `assurance budget` / `assurance audit` (config files and `ASSURANCE_MAX_*`),
  forwarded through `assurance-budget`.
- **Skipped directories are not files.** `assurance check` reports them as
  `N directories skipped (.git, node_modules, …)` instead of folding them into
  `N files not opened`.
- **`assurance audit`** is forwarded to `assurance-budget` (Claude Code session reader).

**First run.** `assurance` with no arguments prints a short start-here screen instead of an argparse
error. `--version` prints the installed version. `assurance check` with no folder uses the current
directory. Tool directories (`.git`, `node_modules`, `__pycache__`, …) are skipped on the walk and
named under "not opened" as `<name>/ (skipped)`, so what was not looked at is still said.

**One command reaches every tool.** `assurance budget …` and `assurance authority …` forward to
those packages whole, the way `assurance deps …` already did, and `assurance --help` lists them.
This is what `pip install assurance` — the new front-door package — relies on. A sibling that is not
installed exits 2 with the command that installs it.

**`pin` no longer reports silence as a pass.**

- **One server that fails to start no longer aborts the rest.** `--save` raised on the first
  unreachable server and pinned nothing for the healthy ones; `--check` verified none of them. Each
  server is now tried on its own, with a 30-second limit, and one that fails is named with why.
- **An unchecked server fails the gate.** `--check` printed nothing and exited 0 while an HTTP server
  in the config went unchecked. It now ends every run with
  `N tool(s) checked across M of K server(s)` and exits 1 when any configured server was not
  verified. `--allow-unverified` exits 0 and still names them.
- **The pin file stores the config path relative to the project**, so a committed lockfile no longer
  carries one developer's home directory.
- **Claude Desktop's config is found on Windows and Linux**, not only macOS.
- `SECURITY.md` now says plainly that `pin` starts the servers in your MCP config.

Found 2026-09-24 with a real `.mcp.json` holding a healthy stdio server, an HTTP server and a stale
command path.

**A directory `check` cannot list is named, not fatal.** The walk used `Path.rglob`, which raised
`PermissionError` on the first unlistable directory and ended the whole check — over MCP the agent
was told only "Error executing tool". Now the directory is reported with the files that were not
opened, and everything readable is still counted.

# 0.5.12

**`diff` can now fail on a key that should not be there.** `--fail-on-unexpected` exits 1 when the
found set holds a key the expected set never had.

It came from checking an agent's brief against an independent record: Apple's 8-K-family filings
since June, read from SEC EDGAR. The real brief held up, 2 of 2. A copy with one filing added that
does not exist, written to test the gate, passed too: the sentence named it, `also present and not
expected: 2026-08-14 8-K`, and `--fail-on-gap` exited 0, because nothing expected was missing. **A
gate that prints the invented filing and passes it is reading the wrong line.**

`--fail-on-gap` is unchanged, on purpose. For a retriever, a document outside the declared set costs
nothing and is often the more interesting line, which is why `unexpected` has never counted against
`complete`. The two findings answer different questions, so each has its own flag, and asking for
both asks both.

# 0.5.11

**`check` could not see a series that had a gap in it** — the one thing it exists to find. Four
consecutive monthly files were detected and reported. Deleting the middle one produced *"No dated
or numbered series detected."* Cadence was read from spacing, and **a gap is uneven spacing by
definition**, so the tool went blind at the exact moment the folder acquired the defect. You had to
already know the answer to be told it: `--expect monthly --from … --to …` answered correctly the
whole time.

The refusal was right for what it was written to prevent. Asserting `--expect daily` over five
incident reports gives "1 of 36 days" — a denominator nobody ever expected, arrived at by the
caller's own instruction. What spacing cannot tell apart, density can: three months of four fills
75% of its own range, five incident reports fill five of sixty-six days.

**A series has to be more there than not.** Over half the periods in its own range present, and the
absences are reported as gaps; at half or below, the existing refusal stands and still names the
flags that would work. Deliberately a majority rather than a tuned number — anything finer would be
a threshold chosen until particular folders passed. The F1 dataset in this README, six files across
sixty-one months, still refuses, unchanged.

The derivation says the range was inferred, that no cadence was detected, and how to override it.

# 0.5.10

- **`assurance deps` is a sixth command**, a door onto the new `assurance-deps` package: what a
  Python install is about to execute, read without executing it. It ships separately because most
  people want the coverage commands and not the dependency gate —
  `pip install 'assurance-cli[deps]'` — and an install that never asked for it keeps working.
- The whole tail is forwarded rather than re-declared, so there is no second copy of those flags
  here to drift from the ones that own them. It is short-circuited before argparse, because
  argparse claims `--help` for the top-level parser whatever a `REMAINDER` positional says, and
  `assurance deps --help` printed the wrong usage and then called the flag unrecognised.

# 0.5.9

**The filename is a claim about the file, and until now nothing tested it.**

`check` already opened every file and read every row into memory. It kept the row count and the
numeric totals and threw the dates away. So two folders got confidently wrong answers:

- A folder where January and February had been merged into one file reported *"not in this folder:
  February 2024"*, and `--fail-on-gap` exited 1. The build failed over a month that was present.
- A file named `2024-03.csv` holding February rows reported *"3 of 3 months"*, complete, exit 0. A
  month that was genuinely absent passed.

The read was already paid for. `check` now compares the periods in a file's own rows against the
period its name claims, and says when they disagree.

**This release warns; it does not renumber.** Counts, `complete` and exit codes are exactly what
they were, so a folder that answered one way yesterday answers the same way today with more said
about it. Whether content should decide the denominator is the next question, and it should be
answered by looking at what these warnings turn up on real folders rather than by guessing now.

Three things it refuses to do, because a careless version of this manufactures a new class of
confident wrong answer:

- **It does not guess an ambiguous date.** `05/01/2024` is the 5th of January to half the world and
  the 1st of May to the other half. Columns written that way are reported as unreadable.
- **It does not pick between date columns that disagree.** `created_at` and `report_date` are both
  dates and they are not both the period. When they land in the same period either will do; when
  they do not, the clash is named.
- **It does not warn on a stray row.** A January report generated on the 1st of February carries one
  February timestamp. A period must hold at least 5% of a file's dated rows to be reported, the
  threshold is stated in the output, and every warning carries its own row counts.

When a claim cannot be tested at all — no column reads as dates — the output says so rather than
letting silence read as agreement.

Also: the date tally is stripped from `.assurance.json`. It is a count per distinct date per column,
and five years of daily rows took a baseline from a few hundred bytes to 57kB, in a file whose whole
point is that it lives in your repository. Both the write and the comparison go through the same
filter, because dropping it on write alone made every unchanged file compare unequal to its own
record.

New JSON field: `coverage.name_vs_content`.

# 0.5.8

Found by installing the published 0.5.7 from PyPI and probing it the way an outside tester would,
rather than by re-reading the diff that shipped it. All four are defects 0.5.7 introduced.

- **A baseline whose `files` entry is not an object still raised.** 0.5.7 guarded the top level and
  stopped there, so `{"files": "not a dict"}` parsed fine and then `.items()` on a string raised
  `AttributeError` out of the command — the same traceback the guard was added to remove, one layer
  down.
- **The `--expect` refusal named a route that is closed.** It said to *"pass --from / --to in weekly
  form"*, and following that exactly returned the same refusal, because the guard runs before the
  range is ever read. It now offers only what works, and says why there is no conversion: a file
  named for a month does not say which week it belongs to.
- **A single key that looks like a path was refused with advice nobody could follow.** The message
  said to *"pass an inline list as comma-separated keys"*, and for one key there is no comma to add
  — while `--found src/a.py` is ordinary input, since the README lists changed files among the
  things keys are. The message now names the exact string to type, `src/a.py,`, and a trailing comma
  marks an inline list.
- **"1 filenames parsed to a point."** Small, but it is the first sentence a stranger reads.

# 0.5.7

Eight defects filed against 0.5.6 by an outside reader who ran the commands and read the source.
Every one reproduced exactly as written. **Requires `assurance-core>=0.13.2`**, which is where the
week-53 fix lives.

- **A `.xlsx` that is not a zip archive died with a traceback.** `_profile_xlsx` caught `OSError`
  and `ValueError`; openpyxl raises `zipfile.BadZipFile` for a CSV renamed by hand, a truncated
  download, or an HTML error page saved with the wrong extension. With `--json` there was no JSON on
  stdout at all, and through `assurance-mcp` an agent got *"Error executing tool"* and nothing else.
  The period is now reported as unreadable and the rest of the folder is still checked.
- **A malformed `.assurance.json` raised `JSONDecodeError` out of the command.** Baselines are meant
  to be committed, so a merge-conflict marker in one is an ordinary way to arrive here. It is now
  reported as unreadable with exit 2 — the exit table's "could not run", not a finding — and the
  coverage check still runs and prints.
- **`--from` later than `--to` reported the empty range as complete.** A `Coverage` with no
  expectations is complete by the arithmetic: nothing was required, so nothing is missing. It
  answered *"0 of 0"*, `complete: true`, and exit 0 even under `--fail-on-gap`. Refused now, rather
  than sorted, because the two flags are two assertions and one of them is wrong.
- **`diff` with an empty expected set did the same thing**, and is refused the same way: no
  denominator is not a full one.
- **`--expect` relabelled the unit instead of refusing.** Six monthly files answered `--expect
  weekly` with *"5 of 6 weeks from 2024-01 to 2024-06"*, exit 0 — the range was still built from the
  detected monthly points and only the noun changed. It is refused when it contradicts the
  filenames. Weekly asserted over daily names is a real conversion and still works.
- **One of `--from` / `--to` was accepted and then ignored.** Output was byte-identical to running
  with no flags, derivation line and all, so somebody who knew the series should have run through
  September was told *"5 of 6"* instead of *"5 of 9"*. The end that was given is now honoured and the
  other inferred, with the derivation line saying which half came from where.
- **Files the command never opened are named.** They have been counted since 0.4 and printed only
  when *nothing* tabular was found, which is the one case where they are least surprising. It was
  silent exactly where it mattered: a folder holding `2024-03.pdf` beside the CSVs was told March is
  "not in this folder", and the file that would have answered for March went unmentioned. Now in the
  summary and under `not_opened` in the JSON.
- **macOS AppleDouble sidecars made the real file ambiguous.** macOS writes `._name` beside every
  file it copies onto exFAT, FAT, SMB, or into a zip, and the sidecar carries the original filename
  — so it parsed to the same period and reported *"more than one candidate for 2024-03"* with March
  sitting there readable. Any folder that arrived as a zip from a Mac hit this for every file.
  Hidden files are no longer candidates, and are counted under "not opened" rather than dropped.
- **A mistyped path was read as a one-key inline list.** `--found ./retrieved.txt` with that file
  absent gave *"0 of 3 items — not in the found set: doc-1, doc-2, doc-3"* and exit 0: a confident
  ratio produced entirely by a typo. A spec that looks like a path and is not there is refused with
  exit 2. Inline lists are untouched.
- **The README claimed yearly corpora work.** They do not, deliberately: a bare year is the same
  four digits a hundred other things are numbered with. The sentence now says so instead.
- **`check --help` explains its flags**, including that `--expect` needs a range when no series is
  detected at all.

# 0.5.6

- **Requires `assurance-core>=0.13.1`**, which is where the cadence guard lives. Six month-points at
  twelve-month gaps are no longer read as a monthly series, so the folder that produced *"0 of 36
  months"* is declined at the cadence step rather than reaching this package's own guard.
- The README's third example is updated to what the tool now actually prints for that folder. It was
  correct for 0.5.3 against core 0.13.0 and would have gone stale the moment the floor rose — a
  README quoting output the installed stack no longer produces is the same defect as a count under a
  label that describes something wider.

# 0.5.5

- **A refusal now names the flags that would answer the folder.** *"No dated or numbered series
  detected."* was a full stop. Asserting the shape often does work — and **neither flag works
  alone**: without `--expect` the kind is `None` and the function returns before the range is ever
  read; without a range there is nothing to enumerate. Nothing said so, and `--help` carries no text
  on either flag. It now prints a command you can run, built from the points it actually parsed.
- **The conditional in that message is load-bearing.** For a genuinely irregular set, asserting a
  cadence produces the fabricated denominator this tool exists to refuse — legitimate when a caller
  means it, a trap when they are following a suggestion. So it says *"if these really are a daily
  series"*, and ends *"if they are not a series, this refusal is the answer."*
- Found while reviewing the upstream spacing guard that produces this case. The guard is right; the
  silence after it was ours.

# 0.5.4

- **A truncated count is labelled with the window it covers.** A folder of 59 monthly files spanning
  2020-01 to 2024-12 answered *"35 of 36 months from 2020-01 to 2024-12"*. Both halves were true —
  the ratio covered the capped window, the span covered the corpus — and together they read as a
  36-month corpus that is nearly whole, when it is a 60-month corpus with **24 months not counted at
  all**. A reader takes the label as the scope of the count. It now reads *"35 of 36 months from
  2022-01 to 2024-12 ... 24 earlier months back to 2020-01 were not counted"*.
- The inferred range is unchanged and still in the derivation; only the label of the **count**
  narrowed to what was actually examined.
- Three scenarios in the README, each one real output from a real folder, plus what this is not for.

# 0.5.3

- **A ratio nothing matched is refused rather than printed.** Found on real third-party data: a
  folder of `Formula1_2022season_*.csv` files answered *"0 of 36 months from 2019-01 to 2024-01"*,
  named thirty-three months as absent, and **exited 0** — while holding twenty-eight files it had
  read without trouble. Each year parsed to January of that year, several files shared each January,
  so every expectation in range was ambiguous and none was uniquely matched. When the range was
  inferred *from* these filenames and then not one of them lines up with a period *in* it, the
  inference contradicts itself and no denominator over it is honest.
- `--from` / `--to` still answers. That makes the range the caller's question, and `0 of 12 months`
  is a true and useful answer to one somebody actually asked.
- The refusal exits **1** without needing `--fail-on-gap`, like every other refusal: a folder we
  could not work out is a finding, not a success.

**The cadence itself is still wrong for that folder** — six points at uniform twelve-month gaps
resolve as monthly — and the fix for that is upstream in `assurance-core`. This release stops the
invented ratio; it does not yet read a yearly corpus correctly.

# 0.5.2

- **A folder whose range was inferred is no longer called complete while a name in it went unread.**
  Reported by an outside tester: Aug/Sep/Oct reports beside `Rapport Novembre 2024.csv` answered
  *"3 of 3 months"*, `complete: true`, and `--fail-on-gap` exited **0** — while naming the November
  file as unread in the same sentence. The range was inferred from the names that parsed, so the one
  that did not may be exactly the period that would have extended it. Narrow on purpose: an
  unmatched name alone still does not disqualify a folder, and passing `--from`/`--to` makes the
  range yours again.
- *"could not be read as any of them"* now names the unit — *"could not be read as one of the
  months"*. `them` had no antecedent in a one-line summary.
- The README says what to do about PEP 668 instead of assuming `pip install` works.

# 0.5.1

- **A folder `assurance check` never opened is no longer blamed for its naming.** A folder holding
  `q1-2025.pdf` and `q2-2025.pdf` — an obvious quarterly sequence — was answered with *"Nothing has
  a recognisable sequence in its name"*, which is false about the names and silent about the real
  reason: only tabular files are opened. Three causes had been printing one identical sentence and
  now each says what happened — nothing opened, nothing dated, or nothing there at all.
- The message and `check --help` name the kinds that are read, derived from the same set the code
  filters on rather than written out beside it.
- The README says it too. This is the command the README leads with, so the sentence a stranger
  sees on their own folder was the one thing they could not check for themselves.

# 0.5.0

- **`assurance check` no longer invents missing files.** A folder of weekly reports was answered with
  *"5 of 36 days — not in this folder: 2025-01-20, 2025-01-21 and 28 more"*, and a folder of nine
  irregular incident reports with *"1 of 36 days"*. Both denominators were fabricated, by the tool
  whose whole purpose is refusing to fabricate one. Cadence is now resolved from the spacing across
  the whole set: weekly files report **weeks**, and an irregular set reports **no series** rather
  than a number.
- Files are re-keyed under the resolved cadence, so a weekly series detected from daily-shaped
  filenames still matches the files that produced it.
- `--expect` is unchanged and remains available to assert a cadence rather than infer one.

# 0.4.0

- **`assurance drift`** — read a JSONL or CSV of runs, build a binary series, and report whether
  the failure rate has shifted. Exit 0 in control, 1 on a detected shift, 2 on refused or invalid
  input, so it works as a CI gate. It refuses rather than charting when there is not enough history.
- **`assurance pin`** — snapshot the tool definitions your MCP servers expose, and fail when one
  changes underneath you. `--save` writes `.assurance/mcp-pins.json` to be committed like a
  lockfile; `--check` exits 1 on a changed or added definition. A removed tool is reported and does
  not fail, because gating on it trains people to approve without reading.
- `mcp` is an optional extra (`pip install 'assurance-cli[mcp]'`), bounded `>=1.27.0,<3`, and both
  SDK majors are supported. Without it, `pin` exits 2 with the install command rather than 1.
- Requires `assurance-core>=0.10`.
- `py.typed` added; the package is typed and `mypy --strict` clean.

_Version 0.3.2 was prepared and never released; its `pin` work ships here._

# 0.3.1

- Read a vector store's payload without reshaping it.

# 0.3.0

- `assurance diff` — any two sets, one command, works cold.
