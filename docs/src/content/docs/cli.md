---
title: "CLI reference"
description: "Commands, flags, permissions, and error handling for repo-management."
---

<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

The `repo-management` command drives a directory of [YAML config files](/repo-management/config/) against GitHub: validate them offline, preview the diff, or apply it. There are four repo subcommands — `validate`, `plan`, `apply`, and `list-repos` — plus a [`projects`](/repo-management/projects/) command group for managing a GitHub Projects v2 roadmap board (documented separately, since a board is owner-level rather than per-repo).

The four repo subcommands all read the same set of files: every `*.yml` and `*.yaml` file in the
config directory (`--config-dir`, default `config`). A file that declares its own `repos:` is
applied to those repos; a file without one is only a base for other files to `extends:`. See
[The config directory](/repo-management/config/#the-config-directory) for the rules. Every file is loaded
before GitHub is contacted, and a file that fails to load stops the command.

## validate

```console
repo-management validate [--config-dir DIR]
```

Validates every config file in the directory without contacting GitHub — no network access. Use it to catch schema errors before you need a token.

| Flag | Description |
| --- | --- |
| `--config-dir` | Directory holding the config files. Default: `config`. |

On success:

```text
✓ {dir} is valid ({n} repo(s))
```

## plan

```console
repo-management plan [--config-dir DIR] [--repo owner/name] [--token TOKEN] [--base REF | --drift] [--force-secrets]
```

Read-only. By default, resolves every repo's effective config (after `extends:` merging and order-independent normalization) against `--base` (defaulting to the repo's default branch, auto-fetching from `origin` if missing on a shallow checkout) and queries GitHub **only for repos and sections that changed** — unchanged repos make zero API calls. Pass `--drift` to check every managed repo and every section against live GitHub.

| Flag | Description |
| --- | --- |
| `--config-dir` | Directory holding the config files. Default: `config`. |
| `--repo` / `-r` | Limit the run to a single `owner/name` repo, whichever config file lists it. Errors if no file in the directory lists it. Plans that repo in full unless `--base` is also passed. |
| `--token` | GitHub token to authenticate with. Default: `$GITHUB_TOKEN`. Not required when zero repos changed. |
| `--base` | Git ref to compare resolved per-repo configs against (defaults to `origin/HEAD` → `origin/main` → `origin/master` → `main` → `master`). Mutually exclusive with `--drift`. An all-zero SHA (`0000…`) is treated as an empty baseline (all repos planned as new). |
| `--drift` | Check every managed repo and every section against live GitHub, ignoring the git baseline (full drift check). Required to catch out-of-band UI drift or runtime value changes to `value_from_env` variables when YAML didn't change. Mutually exclusive with `--base`. |
| `--force-secrets` | Re-push every declared secret, as if rotating them. In diff mode, automatically includes `secrets`, environments with secrets, and webhooks with `secret_from_env` even when YAML didn't change. By default an existing secret is left alone (values can't be read back), unless it uses `value_from_env` and the source repo's secret named by that `value_from_env` (on `$GITHUB_REPOSITORY`, set under GitHub Actions) was updated more recently, in which case it is re-pushed. |

### Output

Repos and their managers are planned concurrently over async HTTP/2 (bounded by a 20-request
concurrency limit), and the output always follows config
order: files sorted by name, and each file's repos in the order it lists them. For each repo,
either it's already in sync:

```text
✓ {repo}: in sync
```

or it lists the pending changes, one indented line per change (`, {p} problem(s)` is appended to the header when there are `!` lines, described below):

```text
{repo} — {n} change(s):
  + [domain] target = value
  ~ [domain] target: before -> after
  - [domain] target (was value)
```

`+` marks a create, `~` an update, `-` a delete. Secrets, variables and webhooks are [managed per item](/repo-management/config/#deleting-one-item-with-absent-true), and so are labels, autolinks and rulesets under their add-only default, so a `-` line for one of those appears only for an entry marked `absent: true` that exists on the repo, or, under `*_mode: authoritative`, for an item the config doesn't list. A listed autolink whose `url_template` or `is_alphanumeric` changed also shows a `-` and a `+`, because GitHub can't update one in place. The run ends with a summary line:

```text
{total} change(s) across {n} repo(s).
```

Because secret values are write-only payload — resolved only when `apply` writes them, never
to build the diff — `plan` is a true read-only preview that needs **no secret values present**;
it still shows every would-set / update / delete line for secrets. A **variable** value *is*
needed to compute its diff, so one whose `value_from_env` source is unset prints as a `!` line
and makes `plan` exit non-zero — without hiding the rest of the diff:

```text
  ! [domain] target: {reason}
```

The same line reports declared config that can never take effect on that repository, such as a
ruleset [setting fork sync on a non-fork](/repo-management/rulesets/#update). When any `!` line exists, `plan` still prints the full diff, then exits 1 with `error: {p} problem(s) in {n} repo(s) ({names}) — see the ! lines.`

### Every repo is independent

A `!` line is also how a *read* failure surfaces. Managers query GitHub while planning, and
those queries fail for reasons specific to one repository — a plan tier that doesn't carry
rulesets, an Actions endpoint that only exists for one visibility, a token without admin or
without the Pages permission, a repo that was deleted or isn't visible to the token. None of
that aborts the run:

- A **manager** that fails contributes a `!` line for its own domain; the other domains for
  that repo still plan.
- A **repo** that can't be fetched at all contributes a single `! [repo]` line; every other
  repo still plans.

So a failure on the twelfth repo of sixteen costs you that repo's diff and nothing else. The
run still exits non-zero, naming which repos had problems — isolating a fault changes how it's
reported, not whether it counts:

```text
error: {p} problem(s) in {n} repo(s) ({names}) — see the ! lines.
```

:::note
A failure whose type this tool anticipates — a GitHub API rejection, a config problem, a
network error — is reported as a single line (`{ExceptionType}: {message}`), because its
message already says everything useful. Any other type is a bug in this tool rather than a
fact about your repo, so it keeps its full traceback in the `!` line (or, during `apply`,
the `failed` line) instead of being
flattened into one sentence.
:::

:::note
Secret values are always redacted in output as `***`, regardless of `--force-secrets` — the redaction is unconditional on the change itself, not a function of the flag. `--force-secrets` only controls whether an already-present secret is re-planned for rotation in the first place; it never controls whether a secret's value is printed. Variable values, by contrast, are shown in plaintext, so don't put anything sensitive in a `variables:` entry — use a secret instead.
:::

## apply

```console
repo-management apply [--config-dir DIR] [--repo owner/name] [--token TOKEN] [--base REF | --drift] [--force-secrets] [--yes]
```

Applies the same diff [`plan`](#plan) would show. Prints the plan first, then writes the changes to GitHub. Like `plan`, compares resolved per-repo configs against `--base` by default (pass `--base ${{ github.event.before }}` on `push` to `main`, or `--drift` for scheduled/manual full-fleet reconciliation).

:::tip[Prevent dropped runs under GitHub Actions concurrency]
When running `apply --base ${{ github.event.before }}` on `push` to `main`, set `queue: max` (with `cancel-in-progress: false`) in your workflow's `concurrency:` block. GitHub Actions' default single-slot pending queue cancels an older pending push when a third push arrives, and the newer push's `github.event.before..HEAD` range would not cover the cancelled middle push's changes.
:::

| Flag | Description |
| --- | --- |
| `--config-dir` | Directory holding the config files. Default: `config`. |
| `--repo` / `-r` | Limit the run to a single `owner/name` repo, whichever config file lists it. Errors if no file in the directory lists it. Reconciles that repo in full unless `--base` is also passed. |
| `--token` | GitHub token to authenticate with. Default: `$GITHUB_TOKEN`. Not required when zero repos changed. |
| `--base` | Git ref to compare resolved per-repo configs against (see [`plan`](#plan)). Mutually exclusive with `--drift`. |
| `--drift` | Reconcile every managed repo and every section against live GitHub, ignoring the git baseline. Mutually exclusive with `--base`. |
| `--force-secrets` | Re-push every declared secret, as if rotating them (see [`plan`](#plan)). |
| `--yes` / `-y` | Skip the confirmation prompt. |

If every repo is already in sync, it prints `nothing to do` and exits without prompting. If every repo with changes is skipped (see below), it doesn't prompt either: it reports the skips and exits 1. Otherwise, unless `--yes` is given, it asks:

```text
Apply {total} change(s)?
```

:::caution
Declining the prompt exits with `error: aborted` and applies nothing.
:::

Before prompting or writing anything, `apply` decides which repos to hold back (the rules are
[below](#a-failure-costs-one-repo-not-the-fleet)). Skipped repos are named on stderr before the
prompt, and the prompt's count covers only the repos that will actually be written.

When any change was applied — even if others failed — it prints:

```text
✓ applied {n} change(s) in {m} repo(s)
```

where `{m}` is the number of repos that had at least one change land.

followed by any failed writes and the roll-up line.

### A failure costs one repo, not the fleet

`apply` holds the same independence `plan` does, and reports every repo it touched or didn't:

- A repo whose plan carries **any** `!` line is **skipped**. Its diff was computed from
  incomplete state, or it declares config that can't take effect, so writing it wouldn't match
  what the config means. Every healthy repo still applies.
- A repo whose secret payloads won't resolve is likewise skipped, **before any of its writes
  run** — so a missing value never leaves a repo half-written. That guarantee is specifically
  about payloads that can't be resolved; it is not a promise that a repo's writes are
  all-or-nothing in general (see the next point).
- A **failed write** costs only that change. Every other change — in the same section or any
  other — is still attempted.

:::caution[Deploy keys and autolinks replace delete-first]
GitHub can't update a deploy key or an autolink in place, and won't hold two with the same
key or prefix, so changing one is a delete followed by a create. If the delete succeeds and
the create is rejected, the item is gone until the next `apply` recreates it.
:::

Skips and failures print to stderr, each naming the repo (and, for a write, the target):

```text
skipped owner/beta: {n} problem(s) — see the ! line(s) above
skipped owner/gamma: ConfigError: {message}
failed owner/alpha webhook:x: {ExceptionType}: {message}
error: {n} change(s) failed in {n} repo(s) ({names}); {n} skipped ({names}).
```

The first `skipped` form is a repo with `!` lines; the second is a repo whose secret values
didn't resolve.

Each clause of the roll-up appears only when its count is non-zero.

:::caution
Anything short of a clean sweep exits non-zero. A partially-applied fleet is a **failed**
run even though some repos were reconciled — re-run once the reported problems are fixed.
`apply` is idempotent, so the repos that already succeeded are no-ops on the next pass.
:::

## list-repos

```console
repo-management list-repos [--config-dir DIR] [--format lines|names] [--changed] [--base REF]
```

Lists managed repos, sorted: the `repos:` lists of every file in the config directory that declares its own. Pass `--changed` (or `--base REF`) to output only repos whose resolved config changed relative to the git baseline (empty output if none changed). No network access.

| Flag | Description |
| --- | --- |
| `--config-dir` | Directory holding the config files. Default: `config`. |
| `--format` / `-f` | Output shape: `lines` or `names`. Default: `lines`. |
| `--changed` | List only repos whose resolved config changed relative to `--base` (or the default branch). |
| `--base` | Git ref to compare resolved per-repo configs against (implies `--changed`). |

### Formats

| Format | Output |
| --- | --- |
| `lines` | One `owner/repo` per line. |
| `names` | A single comma-separated line of bare repo names, with the owner stripped. Requires the fleet to have a single owner — errors otherwise. |

`names` output is sized for scoping a GitHub App token's `repositories:` list to exactly the fleet. Output is plain stdout — no styling or line wrapping — so it's safe to pipe or capture in a narrow terminal.

## projects

```console
repo-management projects {validate|plan|apply|status|reconcile|insights} [-c CONFIG]
```

Manages a GitHub Projects v2 board — its field schema (`plan`/`apply`), a weekly status update (`status`), each item's `Status` (`reconcile`), and a committed insights chart (`insights`). A board is a single owner-level entity, not a repo, so these commands take their own config file and a token with Projects access — a classic PAT with the `project` scope for a user-owned board (fine-grained tokens only cover org-owned boards). See **[Projects board](/repo-management/projects/)** for the full reference and auth details.

## Global behavior

### Authentication

Commands that talk to GitHub ([`plan`](#plan), [`apply`](#apply), and every [`projects`](#projects) subcommand except `validate`) need a token, from `--token` or the `$GITHUB_TOKEN` environment variable. The token needs scopes covering whatever the config manages on the target repos. [`validate`](#validate), [`projects validate`](/repo-management/projects/) and [`list-repos`](#list-repos) never contact GitHub and don't need a token.

#### Permissions by section

A token only needs the permissions for the sections your config declares. With a classic PAT,
`repo` covers every repository section. With a fine-grained PAT or GitHub App, grant the
permissions below: **read** is enough for `plan`, `apply` needs **write**. The exception is
Administration, which `plan` needs at **write** too: GitHub returns the `allow_*` merge settings
and ruleset bypass actors only to write-level tokens, so a read-only `plan` reports false drift
on `settings` and `rulesets`. Every section also needs **Metadata: read**, which fine-grained
tokens always include.

| Section | Fine-grained permission | Classic scope |
| --- | --- | --- |
| `settings` | Administration (write); topics too | `repo` |
| `actions` | Administration | `repo` |
| `security` | Administration | `repo` |
| `labels` | Issues *or* Pull requests | `repo` |
| `collaborators` | Administration to change; listing needs only Metadata | `repo` |
| `teams` | Administration, plus organization **Members: read** | `repo` + `read:org` |
| `codeowners` | Contents | `repo` |
| `webhooks` | Webhooks | `repo` (or the narrower `admin:repo_hook`) |
| `deploy_keys` | Administration | `repo` |
| `autolinks` | Administration | `repo` |
| `secrets` | Secrets | `repo` |
| `variables` | Variables | `repo` |
| `environments` | Actions (read), Administration (write) and Environments; organization **Members: read** for `Team` reviewers | `repo` (+ `read:org` for team reviewers) |
| `rulesets` | Administration; organization **Members: read** to resolve `Team` bypass actors | `repo` (+ `read:org` for `Team` bypass actors) |
| `pages` | Pages, plus Administration to change. Without Pages, the read fails: that repo gets a `! [pages]` line, so `plan` exits non-zero and `apply` skips the repo | `repo` |

Two more reads happen outside a section:

- **Source-secret timestamps.** Under GitHub Actions, `plan` and `apply` read the Actions
  secrets of the repo they run in (`$GITHUB_REPOSITORY`), which needs **Secrets: read** there.
  The read is skipped under `--force-secrets` and when no secret uses `value_from_env`. If
  GitHub refuses it, they warn and leave existing secrets alone; a token GitHub rejects stops
  the run instead.
- **Custom-role bypass actors.** Resolving a `RepositoryRole` bypass actor by `actor_slug` lists
  the organization's custom repository roles. GitHub's fine-grained permission tables don't
  cover that endpoint; its own docs require an organization admin, or an admin of one of the
  organization's repositories, and `admin:org` or `repo` on a classic token.

The `projects` commands use a separate token; see [Projects board](/repo-management/projects/) for its scopes.
Sources: GitHub's
[fine-grained token permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens)
and [GitHub App permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps)
tables.

### Missing, archived, and renamed repositories

- **Missing repositories (HTTP 404):** `plan` shows a `+ [repo] {owner}/{repo}` create change
  with the declared visibility and the sections that will be reconciled immediately after
  creation. Visibility is never defaulted — `settings.visibility` (or `settings.private`) must
  be explicitly specified in config, or `plan` emits a `! [repo]` diagnostic and `apply` skips
  creation. `apply` creates the repository empty (`auto_init: false`, via
  `POST /orgs/{org}/repos` for organizations or `POST /user/repos` for personal accounts, which
  requires a user PAT) and reconciles all declared sections in the same run. Note that a
  repository-scoped GitHub App installation token (e.g. `mint-app-token`'s `repositories:`
  filter) cannot be minted for a repository that does not exist yet — create brand-new
  repositories with a PAT (or an org-scoped App token) first.
- **Archived repositories:**
  - When `settings.archived` is omitted (unmanaged), `plan` and `apply` skip the repository
    with zero extra API calls, print a `⚠` warning advising you to remove it from config (or
    set `settings.archived: false`), and exit 0.
  - When `settings.archived: true`, the repository reports `✓ ...: in sync (archived)` with no
    warning.
  - When `settings.archived: false`, `plan` previews both the unarchive and all pending
    post-unarchive changes upfront, and `apply` unarchives the repository in the first wave
    before reconciling the remaining sections in the same run.
- **Renamed and duplicate repositories:**
  - When a configured repo has been renamed under the same owner on GitHub, the initial
    `GET /repos/{owner}/{repo}` redirect resolves its live `full_name`. If only the old name is
    in config, `plan` and `apply` emit a non-blocking `⚠` warning naming the new `owner/repo`
    and reconcile against the live repository.
  - If a repo was transferred to a **different owner**, planning stops immediately with a
    `! [repo]` diagnostic so `apply` never writes secrets or settings across an ownership
    boundary.
  - If multiple entries resolve to the same repository (ignoring case) — for example, both the
    old name and the new name are listed in config — every colliding plan gets a `! [repo]`
    diagnostic so `plan` exits non-zero and `apply` skips all of them rather than writing
    conflicting config to the same repository.

### Errors

Errors print to stderr as `error: {message}` and exit with status 1 (a command-line usage
error, such as an unknown flag, exits 2). A few carry more context: a repository the token
can't read is reported against that repo as a `! [repo]` line, and `apply`'s roll-up names
every repo it skipped or that had a write fail (see
[`apply`](#a-failure-costs-one-repo-not-the-fleet)).

An error while reading one repository (or resolving a reviewer or bypass actor) costs that
repository's diff, or that one domain of it, and nothing else — see
[Every repo is independent](#every-repo-is-independent).

Conditions that clear up on their own are waited out rather than failed immediately: a response
that says how long to wait (`Retry-After`, or `X-RateLimit-Reset` when quota is exhausted,
capped at one hour) waits that long and pauses concurrent requests behind a shared cooldown
gate, and anything else — a 429 or secondary rate limit without a wait header, a GitHub server
error, a network failure — is retried with exponential backoff and full random jitter (up to two
minutes between tries, up to 20 attempts per request).

One condition stops the whole run with a single `error:` line: a token GitHub rejects as
invalid. It won't fix itself, and every repository would fail the same way. Writes already made
before it are kept; re-run once it's resolved. If it interrupts `apply` (as does Ctrl-C), `apply`
first prints what it had applied, any failed writes, the repo it stopped in, and the repos it
never reached:

```text
not finished: {repo} ({n} change(s) not confirmed)
not reached: {names}
```

A change counted as not confirmed may or may not have landed; the next `apply` plans whatever
is still missing. Ctrl-C while repos are still being planned stops at once; nothing has been written yet.

When a GitHub error stops the whole run — a rejected token, or an API error while reading a
[`projects`](#projects) board — it prints as:

```text
error: {ExceptionType}: {detail}
```
