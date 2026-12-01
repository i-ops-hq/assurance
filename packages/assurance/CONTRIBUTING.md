# Contributing

`assurance` is the front door: the name a stranger installs, and the package that decides which
versions of everything else they get. **It ships no module of its own.** What is here is a
`pyproject.toml` of pins, a README, a CHANGELOG, and the Claude Code plugin.

So almost every change that looks like it belongs here belongs somewhere else, and knowing which
is most of the work.

## Where a change actually goes

| what you want to change | where it lives |
|---|---|
| what a check concludes, or a finding's wording | `packages/budget`, `packages/core` |
| the `assurance` command, its flags, its output | `packages/cli` |
| what a dependency brought with it | `packages/deps` |
| whether a principal may do something | `packages/authority` |
| what a change reaches | `packages/reach` |
| the versions a user gets, the plugin, this README | **here** |

A pull request against this package that edits behaviour is a pull request against the wrong
package, and the first review comment will say so. That is not a brush-off: the behaviour lives
one directory over and the fix is welcome there.

## The lines this package may not cross

- **No module.** If this distribution starts shipping code, the thing a user installs stops being
  a declaration of versions and becomes a runtime with its own bugs. Six of the repository's
  standards gates report `n/a` here precisely because there is nothing to walk, and that is a
  property worth keeping rather than an accident.
- **`assurance-budget` is pinned exactly, not floored.** One version is one audit. The hook and
  the plugin run `assurance@<version>`, so with a floor, `assurance@0.1.24` would run whatever
  budget existed later and a pinned version would name a minimum rather than what ran. Raising it
  and bumping this package happen in the same commit or not at all.
- **Every pin names the version the tests ran against.** `sibling floors` in the repository's
  standards gate holds that, and it accepts an exact pin as the floor met more strictly.
- **The README's commands must be real.** `tests/test_readme_blocks.py` takes every `assurance`
  subcommand this README tells a reader to run and checks the installed CLI actually has it. A
  front-door README that names a command which no longer exists is the worst documentation bug
  this repository can ship, because it is the first thing anybody runs.

## Before you open a pull request

```bash
python -m pytest packages/assurance/tests -q
```

The wheel test here is slower than the others and worth the wait: it builds this package, installs
it into a clean virtualenv the way a user would, and checks the `assurance` command runs. Nothing
else in the repository covers the thing people actually type.
