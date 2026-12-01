# Security

If you believe you have found a security issue, please report it privately:

**Email:** hello@i-ops.dev

Include enough detail to reproduce the issue. We aim to acknowledge reports within one week.

## What this package is, which decides what a report about it means

`assurance` is the front door. It ships **no module of its own** — no code runs from this
distribution. What it contains is a set of pinned dependencies and the Claude Code plugin, so
installing it installs `assurance-cli`, `assurance-budget`, `assurance-deps`,
`assurance-authority` and `assurance-reach` at versions this package names.

That makes two kinds of report meaningful here rather than in a sibling:

- **A dependency is pinned to a version with a known issue.** `assurance-budget` is pinned
  exactly rather than floored, deliberately: one version is one audit, and the hook and the
  plugin run `assurance@<version>`. A report that the pin is stale is a report about this
  package.
- **The plugin or the hook installs something unexpected.** `assurance hook install` writes a
  single command into your settings file, backs the file up first, and asks before writing. If
  it ever does more than that, report it here.

Anything about what a check *concludes* belongs to the package that computed it, and any address
reaches the same place.

## What the tools here do not do

They make no network request while auditing, hold no credential, and send nothing anywhere. The
checks read files already on the machine. If you observe otherwise, that is a security issue and
not a feature request.
