"""The legal and safety-critical pages' claims, as cases that run the page's own commands.

These ship inside the wheel for the same reason `assurance_budget.cases` does: the claims are read
by people deciding whether to let an agent near regulated work, and "clone the repository" is not
an answer to "can you prove that". Both subpackages run from one line:

    uvx --with 'pytest>=8,<9.2' --from assurance pytest --pyargs assurance_budget.cases assurance_cli.cases

Unlike budget's, these need no fixture isolating the runner's home. That was measured rather than
assumed -- run against a planted `~/.config/assurance/config.toml` they pass unchanged and write
nothing into it, because nothing on this path reads a user config. `assurance_cli.batch` does read
`~/.config/assurance/batch-salt`, and no case here reaches it.

Nothing in the package imports this subpackage. It imports `pytest`, which is not a runtime
dependency of `assurance-cli`.
"""
