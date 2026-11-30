"""The use-case pages' claims, as cases that run against the real audit.

These ship inside the wheel on purpose. The claims live on pages that people read when they are
deciding whether to let an agent near regulated code, and the answer to "can you prove that" should
not be "clone the repository and set up dev dependencies". One line runs them:

    uvx --with 'pytest>=8,<9.2' --from assurance pytest --pyargs assurance_budget.cases

The pytest bound is the one this project tests against, and it is in the published command rather
than left to resolve: `uvx --with pytest` takes the newest, and pytest 9.2.0 raises
`AttributeError: 'NodeId' object has no attribute '_str_cache'` on a trivial test under Python
3.10.0, which is a confusing first impression of a tool whose whole subject is whether a test run
can be believed.

Nothing in the package imports this subpackage. It imports `pytest`, which is not a runtime
dependency of `assurance-budget`, so it is importable only where pytest is present -- which is
every place it is meant to be imported from.
"""
