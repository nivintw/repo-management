<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

# Repo Management

Declarative, YAML-driven GitHub repository configuration. Describe how a repository
*should* be configured in a YAML file; `repo-management` reads the live state, shows you
the diff, and reconciles it through the GitHub API.

It is **declarative and idempotent**: re-running when nothing has changed does nothing. A
section you don't mention is left unmanaged. A section you *do* declare manages what it lists;
what happens to things on the repo that it *doesn't* list depends on the section, detailed in
[Section authority](config.md#section-authority):

- `labels`, `autolinks`, `rulesets`, `collaborators`, `teams` and `deploy_keys` are
  **add-only** by default: unlisted items are left alone. Set the matching `*_mode` to
  `authoritative` to remove them;
- `secrets`, `variables` and `webhooks` are managed **per item**: unlisted items are never
  touched;
- in all of those except the three that grant access (`collaborators`, `teams`,
  `deploy_keys`), `absent: true` deletes a listed item;
- `environments` and `codeowners` are the complete desired set: an unlisted environment is
  deleted, and CODEOWNERS holds exactly the listed entries. Each environment's own secrets and
  variables are per item.

## Install

--8<-- "install.md"

## Quick start

```bash
export GITHUB_TOKEN=ghp_...

mkdir config
cat > config/repos.yml <<'EOF'
repos:
  - your-user/your-repo
settings:
  has_wiki: false
  delete_branch_on_merge: true
labels:
  - {name: bug,         color: d73a4a}
  - {name: enhancement, color: a2eeef}
EOF

repo-management validate   # check the YAML (no network)
repo-management plan       # show the diff (read-only)
repo-management apply      # reconcile (prompts before writing)
```

Each command reads every `*.yml`/`*.yaml` file in `config/` (or the directory you pass with
`--config-dir`); a file that declares `repos:` is applied to those repos, and one that doesn't
is a base other files can [`extends:`](config.md#composing-with-extends). See
[The config directory](config.md#the-config-directory).

`plan` prints one line per change: `+` create, `~` update, `-` delete. Secret values are
always redacted. `repo-management list-repos` prints every managed repo with no network
access — see the [CLI reference](cli.md) for every command and
flag.

!!! warning "Read the plan before your first apply"
    A declared `environments:` section deletes environments not in the list, and `codeowners:`
    rewrites the whole CODEOWNERS file. Start with `plan` and read the diff before your first
    `apply`.

    The list sections — `labels`, `autolinks`, `rulesets`, `collaborators`, `teams`,
    `deploy_keys` — are **add-only** by default: they manage what they name and leave
    everything else alone. Set the matching `*_mode` to `authoritative` to make one the
    complete set, which deletes whatever it doesn't list. See
    [Add-only sections](config.md#add-only-sections-and-their-modes).

    `secrets`, `variables` and `webhooks` (and an environment's own secrets and variables) are
    managed [per item](config.md#deleting-one-item-with-absent-true): listing one never removes
    another. In those, and in `labels`, `autolinks` and `rulesets`, `absent: true` deletes the
    item it names. Upgrading from 2.x or 3.x, where some of these sections deleted unlisted
    items? See [Upgrading](config.md#an-empty-list-manages-nothing).

## Reference

<div class="grid cards" markdown>

-   **[CLI](cli.md)**

    `validate`, `plan`, `apply`, `list-repos`, and the `projects` group — flags, output
    formats, and errors.

-   **[Config files](config.md)**

    Every section and field, authority semantics, and composing layers with `extends`.

-   **[Rulesets](rulesets.md)**

    Branch, tag, and push rulesets: rule types, conditions, and bypass actors.

-   **[Projects board](projects.md)**

    Declaratively manage a GitHub Projects v2 roadmap board: fields, status updates, and
    automations.

</div>

## What it manages

Each section below is independent — declare only the ones you want managed — and what a
declared section does to items it doesn't list varies by section (see the warning above).
Full field-by-field detail for every section lives in the [config reference](config.md).

<div class="grid cards" markdown>

-   **`settings`**

    Description, homepage, topics, visibility, feature toggles, merge options, default
    branch, template/archived flags.

-   **`actions`**

    Actions enablement/policy (including selected-actions patterns and SHA-pinning), default
    workflow permissions, workflow-approval permission, fork-PR workflow settings, external
    workflow access, and artifact/log retention.

-   **`security`**

    Secret scanning + push protection, Dependabot vulnerability alerts, automated security
    fixes, private vulnerability reporting.

-   **`rulesets`**

    Repository rulesets (branch, tag, and push) with their rules, bypass actors, and ref-name
    conditions; leave unlisted ones alone (add-only by default), `absent: true` deletes one.

-   **`labels`**

    Create/update labels, matched by name ignoring case; leave unlisted ones alone (add-only by
    default), `absent: true` deletes one.

-   **`collaborators`**

    Add/re-permission direct collaborators; leave unlisted ones alone (add-only by default).

-   **`webhooks`**

    Create/update webhooks, identified by URL plus events (GitHub allows several hooks per
    URL); managed per item, `absent: true` deletes one.

-   **`teams`**

    Grant organization teams a permission on the repo, matched by slug; leave unlisted ones
    alone (add-only by default). Org repos only.

-   **`codeowners`**

    The `.github/CODEOWNERS` file, rendered from the listed patterns and owners. In a
    standalone config `codeowners: []` deletes it; under `extends:` an empty list inherits the
    base's entries (see [composing](config.md#composing-with-extends)).

-   **`deploy_keys`**

    Create deploy keys, matched by key content; leave unlisted ones alone (add-only by default).

-   **`autolinks`**

    Create/delete autolink references, matched by key prefix; leave unlisted ones alone
    (add-only by default), `absent: true` deletes one.

-   **`pages`**

    GitHub Pages build type, source, custom domain, HTTPS enforcement; can also disable
    Pages.

-   **`secrets`**

    Actions secrets (write-only); managed per item, `absent: true` deletes one.

-   **`variables`**

    Actions repository variables; managed per item, `absent: true` deletes one.

-   **`environments`**

    Deployment environments — wait timer, reviewers, self-review prevention, branch
    policy — plus environment-scoped secrets/variables.

</div>

## Fleet automation

Beyond the CLI, the [nivintw/repo-management repository](https://github.com/nivintw/repo-management) —
the tool's home — is itself a working deployment: a control plane that manages its
author's repositories with GitHub Actions, running one `apply` over `config/` whenever a config change
lands on `main` (or on a manual run). A pull request that touches `config/` gets a read-only
`plan` in its job summary first (skipped on fork PRs, which get no secrets). Dependency updates run per repo: each managed repo calls the reusable
`reusable-renovate.yml` workflow, which runs [Renovate](https://docs.renovatebot.com) in that
repo, scoped to itself. A transitional central Renovate runner (scoped to the fleet via
`repo-management list-repos --format names`) still covers repos that haven't adopted the
per-repo model. It doubles as a reference for running the tool this way.

### Reusable workflows

Three workflows in `.github/workflows/` are `workflow_call`, so a fleet repo can call them
instead of copying their logic:

| Workflow | Purpose | Inputs and secrets |
| --- | --- | --- |
| `ci.yml` | The shared lint, format and test gate | `skip-quality-gate` (boolean, default `false`) |
| `docs.yml` | Build and deploy an Astro + Starlight docs site to GitHub Pages | `docs-dir` (default `.`); the caller must grant `contents: read`, `pages: write`, `id-token: write` |
| `reusable-renovate.yml` | Run Renovate in the calling repo, scoped to itself | `client-id` (required), `dry-run`, `log-level`; secret `RENOVATE_APP_PRIVATE_KEY` (required) |

Pin the `uses:` reference by SHA. For configs to copy, see the repository's
[`examples/`](https://github.com/nivintw/repo-management/tree/main/examples): `base.yml`
(a shared base), `repos.yml` (a config that extends it) and `projects.yml` (a Projects v2
board).

## Development

Clone [the repository](https://github.com/nivintw/repo-management), then:

```bash
uv sync                      # create the venv + install everything
uv run pytest                # tests + coverage (coverage gate: 90%)
uvx prek@0.5.12 run --all-files     # the full quality gate (ruff, format, REUSE, typos, …)
```
