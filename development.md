# Development

## Setting Up uv

This project is set up to use [uv](https://docs.astral.sh/uv/) to manage Python and
dependencies. First, be sure you
[have uv installed](https://docs.astral.sh/uv/getting-started/installation/).

Then [fork the elacosse/talos-pub
repo](https://github.com/elacosse/talos-pub/fork) (having your own
fork will make it easier to contribute) and
[clone it](https://docs.github.com/en/repositories/creating-and-managing-repositories/cloning-a-repository).

## Basic Developer Workflows

The `Makefile` offers shortcuts to `uv` commands for developer convenience. GitHub
Actions use the same checks where practical.

```shell
# First, install all dependencies and set up your virtual environment.
# This simply runs `uv sync --all-extras --dev` to install all packages,
# including dev dependencies and optional dependencies.
make install

# Install dependencies and Git hooks on a new checkout:
make setup

# Run all read-only checks and tests:
make check

# Build wheel:
make build

# Read-only linting, formatting, spelling, typing, and YAML checks:
make lint

# Apply safe automatic fixes and formatting:
make format

# Run tests:
make test

# Delete all the build artifacts:
make clean

# Upgrade and install dependencies:
make upgrade

# To run tests by hand:
uv run pytest   # all tests
uv run pytest -s src/module/some_file.py  # one test, showing outputs

# Build and install current dev executables, to let you use your dev copies
# as local tools:
uv tool install --editable .

# Dependency management directly with uv:
# Add a new dependency:
uv add package_name
# Add a development dependency:
uv add --dev package_name
# Update to latest compatible versions (including dependencies on git repos):
uv sync --upgrade
# Update a specific package:
uv lock --upgrade-package package_name
# Update dependencies on a package:
uv add package_name@latest

# Run a shell within the Python environment:
uv venv
source .venv/bin/activate
```

See [uv docs](https://docs.astral.sh/uv/) for details.

## Planning changes with OpenSpec

This repository includes the OpenSpec core workflow for Codex and Claude Code.
[Install the OpenSpec CLI](https://openspec.dev/docs/installation) to use it.
For a change that benefits from a written plan, invoke `$openspec-propose` in
Codex or `/opsx:propose` in Claude Code with your idea. The workflow creates a
proposal, specifications, design, and tasks under `openspec/changes/`; use the
apply and archive skills to implement and finish the change. The durable specs
live under `openspec/specs/`. See the [OpenSpec quickstart](https://openspec.dev/docs/quickstart)
for the full workflow.

After upgrading the CLI, preview generated integration changes with
`openspec update --dry-run`. To initialize or refresh the core integrations, run
`openspec init --tools codex,claude --profile core` and review the changes.

## Pre-commit Hooks

`make setup` installs the pre-commit hooks. To install only the hooks, run:

```shell
uv run pre-commit install
```

Now, the hooks will run automatically every time you make a commit. You can also run them manually:

```shell
uv run pre-commit run --all-files
```

## IDE setup

If you use VSCode or a fork like Cursor or Windsurf, you can install the following
extensions:

- [Python](https://marketplace.visualstudio.com/items?itemName=ms-python.python)

- [ty](https://marketplace.visualstudio.com/items?itemName=astral-sh.ty) for fast type
  checking and Python language-server features. The extension disables the Python
  extension's language server by default to avoid running two language servers.

## Documentation

- [Talos Developer Documentation](docs/dev/README.md) (system architecture and per-component dev guides)

- [uv docs](https://docs.astral.sh/uv/)

- [ty docs](https://docs.astral.sh/ty/)

* * *

*This file was built with
[simple-modern-uv](https://github.com/jlevy/simple-modern-uv).*
