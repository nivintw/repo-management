<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

# Repo Management

Declarative, YAML-driven management of GitHub repository configuration. Describe how a
repo *should* be configured in a YAML file; `repo-management` reads the live state
asynchronously, shows you the diff, creates missing repositories if needed, and reconciles
them through the GitHub REST and GraphQL APIs (via [httpx]).

It is **declarative and idempotent**: re-running when nothing has changed does nothing.
A section you don't mention is left unmanaged; a section you *do* declare manages what it
lists. `labels`, `autolinks`, `rulesets`, `collaborators`, `teams` and `deploy_keys` are
**add-only** by default — unlisted items are left alone, even ones this tool added — unless
their `*_mode` is `authoritative`. `secrets`, `variables` and `webhooks` are managed **per
item**: unlisted items are never touched. `absent: true` deletes a listed label, autolink,
ruleset, secret, variable or webhook. `environments` and `codeowners` are the complete desired
set. Upgrading from 2.x or 3.x, where some of these sections deleted unlisted items? See
[Upgrading][docs-upgrade].

Full documentation lives at **[nivintw.github.io/repo-management][docs]**; the source code,
issue tracker, and annotated example configs live in the
[nivintw/repo-management repository][repo] on GitHub.

## Install

```bash
uv tool install repo-management    # or: pip install repo-management
```

Requires Python 3.14+. Authentication uses a GitHub token, read from `$GITHUB_TOKEN` (or
`--token`). The token needs the permissions for whatever you manage; the docs list
[permissions by section][docs-permissions].

## Usage

```bash
export GITHUB_TOKEN=ghp_...

repo-management validate   # check the YAML (no network)
repo-management plan       # show the diff (read-only)
repo-management apply      # reconcile (prompts before writing)
```

Each command reads every `*.yml`/`*.yaml` file in `config/` (or `--config-dir DIR`). A file
that declares `repos:` is applied to those repos; one that doesn't is a base other files can
`extends:`.

See the [CLI reference][docs-cli] for every command and flag, the
[config reference][docs-config] for the full config-file schema and every section it
manages, the [rulesets reference][docs-rulesets] for branch/tag ruleset details, and the
[Projects board reference][docs-projects] for declaratively managing a GitHub Projects v2
roadmap board and its automations. The repository's `examples/` has a fully-worked
[`base.yml`][example-base] + [`repos.yml`][example-repos] pair (plus
[`projects.yml`][example-projects] for a board).

## Fleet automation

Beyond the CLI, the [nivintw/repo-management repository][repo] — the tool's home — is
itself a working deployment: a control plane that manages its author's repositories with
GitHub Actions, running one `apply` over `config/` whenever a config change lands on `main` (or on a
manual run). Managed repos are moving to running [Renovate] themselves by calling the
reusable `reusable-renovate.yml` workflow (scoped to that repo); a transitional central
runner, scoped via `repo-management list-repos --format names`, covers repos that haven't
adopted that yet. See
[Fleet automation in the docs][docs-fleet-automation] for how the pieces fit together.
The repo also ships reusable (`workflow_call`) workflows: `ci.yml` (the lint/format/test
gate), `reusable-docs.yml` (the Astro + Starlight docs build fleet repos call) and
`reusable-renovate.yml`; each file documents its inputs in its header comment and `inputs:` descriptions.

## Development

Clone [the repository][repo], then:

```bash
uv sync                      # create the venv + install everything
uv run pytest                # tests + coverage (coverage gate: 90%)
uvx prek@0.6.2 run --all-files     # the full quality gate (ruff, format, REUSE, typos, …)
```

Quality checks run identically locally and in CI via prek hooks: git hygiene, gitleaks,
typos, rumdl, SPDX/REUSE headers, and ruff. Conventional Commits (plain, no gitmoji) are enforced at
commit-msg time. A few hooks shell out to **system tools** prek can't bootstrap — install
them locally too (most are in Homebrew): `hawkeye`, `taplo`, `osv-scanner`.

## Publishing to PyPI

Published to **[PyPI](https://pypi.org/project/repo-management/)** on each GitHub Release via
OIDC **Trusted Publishing**, dress-rehearsed through **TestPyPI** first. See
`.github/workflows/publish.yml`'s header comment for the flow and the one-time
environment/Trusted-Publisher setup.

## License

[MIT][license] — and [REUSE](https://reuse.software)-compliant.

[docs]: https://nivintw.github.io/repo-management/
[httpx]: https://www.python-httpx.org/
[Renovate]: https://docs.renovatebot.com
[repo]: https://github.com/nivintw/repo-management
[example-base]: https://github.com/nivintw/repo-management/blob/main/examples/base.yml
[example-repos]: https://github.com/nivintw/repo-management/blob/main/examples/repos.yml
[example-projects]: https://github.com/nivintw/repo-management/blob/main/examples/projects.yml
[license]: https://github.com/nivintw/repo-management/blob/main/LICENSE
[docs-cli]: https://nivintw.github.io/repo-management/cli/
[docs-upgrade]: https://nivintw.github.io/repo-management/config/#an-empty-list-manages-nothing
[docs-permissions]: https://nivintw.github.io/repo-management/cli/#permissions-by-section
[docs-config]: https://nivintw.github.io/repo-management/config/
[docs-rulesets]: https://nivintw.github.io/repo-management/rulesets/
[docs-projects]: https://nivintw.github.io/repo-management/projects/
[docs-fleet-automation]: https://nivintw.github.io/repo-management/#fleet-automation
