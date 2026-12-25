# Contributing to Kyo

Thank you for helping. Bug reports, fixes, tests, documentation and new
features are all welcome.

## Before you start

- For a bug fix or a test, open a pull request directly.
- For a new tool, a change to how Kyo reads or writes OKF files, or
  anything that changes existing behaviour, open an issue first so the
  design can be agreed before you write the code.

## Setting up

Kyo's Python package lives in `pkg/` and is managed with
[uv](https://docs.astral.sh/uv/).

```bash
cd pkg
uv sync
uv run pytest
uv run pyright
```

Linting and formatting use [Trunk](https://docs.trunk.io/cli). From the
repository root:

```bash
trunk check
trunk fmt
```

## What a pull request needs

- One focused change, with a clear description of what it does and why.
- Tests that fail without the change and pass with it, for a bug fix or a
  new behaviour.
- `uv run pytest`, `uv run pyright` and `trunk check` passing locally.
- A **How to verify** section: the commands, or a short transcript, that
  show the change working, so a reviewer can see it for themselves.
- A line in `CHANGELOG.md` under **Unreleased** if users will notice the
  change.

CI runs the tests on Python 3.13 and 3.14, builds the package, runs an
end-to-end smoke test against it and runs Trunk on every pull request. The
smoke test (`uv run python scripts/smoke_test.py` in `pkg/`) uses Kyo as a
person and an agent would, in a throwaway home directory. If your change
adds a user-facing path, add a step for it there.

If your change touches indexing, search or moves, run
`uv run python scripts/benchmark.py` in `pkg/`, which takes about half a
minute. It compares 1,000 and 10,000 made-up notes with a saved baseline.
Times differ between machines, but the counts of notes read should not grow.

## AI-assisted contributions

Contributions written with the help of AI tools are welcome, on the same
footing as any other, provided the person submitting them has done the
following:

1. **Disclose it.** Say in the pull request which parts were written with
   AI assistance and which tools you used.
2. **Validate it carefully.** Read and understand every line you submit.
   You are responsible for the change, not the tool. Be ready to explain
   any part of it in review.

Otherwise it needs what every pull request needs, above.

A pull request that doesn't meet these may be closed, with no judgement on
the idea itself; you are welcome to reopen it once it does.

## Licensing of contributions

Kyo is licensed under the [Mozilla Public License 2.0](LICENSE). By
submitting a contribution you agree that it is licensed under the same
terms, and that you have the right to submit it.

Files vendored from Open Knowledge Format keep their Apache License 2.0
(see [docs/THIRD_PARTY.md](docs/THIRD_PARTY.md)). Don't edit them in
place; changes to them belong upstream.

## Reporting a security issue

Please don't open a public issue for a vulnerability. Use GitHub's
[private vulnerability reporting](https://github.com/uairhahs/kyo-mcp/security/advisories/new)
instead.
