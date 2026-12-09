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
- `uv run pytest` and `trunk check` passing locally.
- A line in `CHANGELOG.md` under **Unreleased** if users will notice the
  change.

CI runs the tests on Python 3.13 and 3.14, builds the package and runs
Trunk on every pull request.

## Releasing

A release is a pull request that bumps the version in
`pkg/pyproject.toml`, `pkg/kyo_mcp/__init__.py` and `pkg/uv.lock`
(run `uv lock`), and adds a dated `## X.Y.Z (YYYY-MM-DD)` section to
`CHANGELOG.md`.
Kyo's minor version follows the OKF spec it implements (0.3.x is OKF
v0.3), so any other release, even one that changes behaviour, is a patch.

Merging it is the release. The Release workflow sees a version with no
`vX.Y.Z` tag yet, so it tests and builds, publishes to PyPI, then creates
the tag and the GitHub release, with that CHANGELOG section as its notes.
Pushes that don't change the version release nothing.

## AI-assisted contributions

Contributions written with the help of AI tools are welcome, on the same
footing as any other, provided the person submitting them has done the
following:

1. **Disclose it.** Say in the pull request which parts were written with
   AI assistance and which tools you used.
2. **Validate it carefully.** Read and understand every line you submit.
   You are responsible for the change, not the tool. Be ready to explain
   any part of it in review.
3. **Test it locally.** Run the full test suite and `trunk check` on your
   machine, and add tests that cover the new or changed behaviour.
4. **Trial it for a week.** Use your branch as your everyday Kyo for at
   least seven days against a real catalogue, with whatever memory
   systems you normally sync to, and note any problems you hit. Describe
   how you trialled it in the pull request.
5. **Re-run the tests at the end of the trial.** Rebase on the latest
   `main` and confirm the tests still pass before asking for review.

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
