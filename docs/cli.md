<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

# CLI reference

The `repo-management` command drives a [YAML config](config.md) against GitHub: validate it offline, preview the diff, or apply it. There are four repo subcommands — `validate`, `plan`, `apply`, and `list-repos` — plus a [`projects`](projects.md) command group for managing a GitHub Projects v2 roadmap board (documented separately, since a board is owner-level rather than per-repo).

## validate

```console
repo-management validate -c CONFIG
```

Validates the config file without contacting GitHub — no network access. Use it to catch schema errors before you need a token.

| Flag | Description |
| --- | --- |
| `--config` / `-c` | Path to the YAML config file. Required. |

On success:

```text
✓ {config} is valid ({n} repo(s))
```

## plan

```console
repo-management plan -c CONFIG [--repo owner/name] [--token TOKEN] [--force-secrets]
```

Read-only. Computes the diff between the config and each repo's current state on GitHub, and prints it without writing anything.

| Flag | Description |
| --- | --- |
| `--config` / `-c` | Path to the YAML config file. Required. |
| `--repo` / `-r` | Limit the run to a single `owner/name` repo from the config. Errors if the repo isn't in the config. |
| `--token` | GitHub token to authenticate with. Default: `$GITHUB_TOKEN`. |
| `--force-secrets` | Re-push every declared secret, as if rotating them. By default an existing secret is left alone (values can't be read back), unless it uses `value_from_env` and the source repo's secret named by that `value_from_env` (on `$GITHUB_REPOSITORY`, set under GitHub Actions) was updated more recently, in which case it is re-pushed. |

### Output

For each repo, either it's already in sync:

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

`+` marks a create, `~` an update, `-` a delete. Secrets, variables and webhooks are [managed per item](config.md#deleting-one-item-with-absent-true), and so are labels, autolinks and rulesets under their add-only default, so a `-` line for one of those appears only for an entry marked `absent: true` that exists on the repo, or, under `*_mode: authoritative`, for an item the config doesn't list. A listed autolink whose `url_template` or `is_alphanumeric` changed also shows a `-` and a `+`, because GitHub can't update one in place. The run ends with a summary line:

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
ruleset [setting fork sync on a non-fork](rulesets.md#update). When any `!` line exists, `plan` still prints the full diff, then exits 1 with `error: {p} problem(s) across {n} repo(s) ({names}) — see the ! line(s) above.`

### Every repo is independent

A `!` line is also how a *read* failure surfaces. Managers query GitHub while planning, and
those queries fail for reasons specific to one repository — a plan tier that doesn't carry
rulesets, an Actions endpoint that only exists for one visibility, a token without admin, a
repo renamed out from under the config. None of that aborts the run:

- A **manager** that fails contributes a `!` line for its own domain; the other domains for
  that repo still plan.
- A **repo** that can't be fetched at all contributes a single `! [repo]` line; every other
  repo still plans.

So a failure on the twelfth repo of sixteen costs you that repo's diff and nothing else. The
run still exits non-zero, naming which repos had problems — isolating a fault changes how it's
reported, not whether it counts:

```text
error: {p} problem(s) across {n} repo(s) ({names}) — see the ! line(s) above.
```

!!! note
    A failure whose type this tool anticipates — a GitHub API rejection, a config problem, a
    network error — is reported as a single line (`{ExceptionType}: {message}`), because its
    message already says everything useful. Any other type is a bug in this tool rather than a
    fact about your repo, so it keeps its full traceback in the `!` line instead of being
    flattened into one sentence.

!!! note
    Secret values are always redacted in output as `***`, regardless of `--force-secrets` — the redaction is unconditional on the change itself, not a function of the flag. `--force-secrets` only controls whether an already-present secret is re-planned for rotation in the first place; it never controls whether a secret's value is printed. Variable values, by contrast, are shown in plaintext, so don't put anything sensitive in a `variables:` entry — use a secret instead.

## apply

```console
repo-management apply -c CONFIG [--repo owner/name] [--token TOKEN] [--force-secrets] [--yes]
```

Applies the same diff [`plan`](#plan) would show. Prints the plan first, then writes the changes to GitHub.

| Flag | Description |
| --- | --- |
| `--config` / `-c` | Path to the YAML config file. Required. |
| `--repo` / `-r` | Limit the run to a single `owner/name` repo from the config. Errors if the repo isn't in the config. |
| `--token` | GitHub token to authenticate with. Default: `$GITHUB_TOKEN`. |
| `--force-secrets` | Re-push every declared secret, as if rotating them. By default an existing secret is left alone (values can't be read back), unless it uses `value_from_env` and the source repo's secret named by that `value_from_env` (on `$GITHUB_REPOSITORY`, set under GitHub Actions) was updated more recently, in which case it is re-pushed. |
| `--yes` / `-y` | Skip the confirmation prompt. |

If every repo is already in sync, it prints `nothing to do` and exits without prompting. If every repo with changes is skipped (see below), it doesn't prompt either: it reports the skips and exits 1. Otherwise, unless `--yes` is given, it asks:

```text
Apply {total} change(s)?
```

!!! warning
    Declining the prompt exits with `error: aborted` and applies nothing.

Before prompting or writing anything, `apply` decides which repos to hold back (the rules are
[below](#a-failure-costs-one-repo-not-the-fleet)). Skipped repos are named on stderr before the
prompt, and the prompt's count covers only the repos that will actually be written.

When any change was applied — even if others failed — it prints:

```text
✓ applied {n} change(s) across {n} repo(s)
```

followed by any failed and not-attempted writes and the roll-up line.

### A failure costs one repo, not the fleet

`apply` holds the same independence `plan` does, and reports every repo it touched or didn't:

- A repo whose plan carries **any** `!` line is **skipped**. Its diff was computed from
  incomplete state, or it declares config that can't take effect, so writing it wouldn't match
  what the config means. Every healthy repo still applies.
- A repo whose secret payloads won't resolve is likewise skipped, **before any of its writes
  run** — so a missing value never leaves a repo half-written. That guarantee is specifically
  about payloads that can't be resolved; it is not a promise that a repo's writes are
  all-or-nothing in general (see the next point).
- A **failed write** costs its own change and the rest of **that domain** for that repo — but
  no other domain. A 403 on webhooks says nothing about whether labels can be written, so
  labels still apply.

Why a failure stops its own domain rather than just its own change: a section's changes often
depend on each other. Under `*_mode: authoritative`, creates and updates run before the deletes
of unlisted items, so a renamed ruleset is a create of the new name followed by a delete of the
old. If the create is rejected (a plan tier without rulesets, an invite cap, an org policy) and
the delete ran anyway, the repo would end up **worse than before the run**: the old ruleset
gone and nothing in its place. So the changes after a failure in the same domain are reported
as `not attempted` rather than run.

!!! warning "Deploy keys and autolinks replace delete-first"
    GitHub can't update a deploy key or an autolink in place, and won't hold two with the same
    key or prefix, so changing one is a delete followed by a create. If the delete fails, the
    create isn't attempted and the old item stays. If the delete succeeds and the create is
    rejected, the item is gone until the next `apply` recreates it.

Skips and failures print to stderr, each naming the repo (and, for a write, the target):

```text
skipped owner/beta: {n} problem(s) in its plan — see the ! line(s) above
failed owner/alpha webhook:x: {ExceptionType}: {message}
not attempted owner/alpha webhook:y: an earlier webhooks write failed
error: {n} change(s) failed across {n} repo(s) ({names}); {n} change(s) not attempted; {n} repo(s) skipped ({names}).
```

Each clause of the roll-up appears only when its count is non-zero.

!!! warning
    Anything short of a clean sweep exits non-zero. A partially-applied fleet is a **failed**
    run even though some repos were reconciled — re-run once the reported problems are fixed.
    `apply` is idempotent, so the repos that already succeeded are no-ops on the next pass.

## list-repos

```console
repo-management list-repos [--config-dir DIR] [--format lines|names]
```

Lists the managed-repo fleet: the union of the `repos:` lists across every applied `*.yml` file in the config directory. `*.yaml` files are treated as extends-only base layers and skipped — they're only reachable through another config's `extends:`. No network access.

| Flag | Description |
| --- | --- |
| `--config-dir` | Directory of applied config files to scan. Default: `config`. |
| `--format` / `-f` | Output shape: `lines` or `names`. Default: `lines`. |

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

Manages a GitHub Projects v2 board — its field schema (`plan`/`apply`), a weekly status update (`status`), each item's `Status` (`reconcile`), and a committed insights chart (`insights`). A board is a single owner-level entity, not a repo, so these commands take their own config file and a token with Projects access — a classic PAT with the `project` scope for a user-owned board (fine-grained tokens only cover org-owned boards). See **[Projects board](projects.md)** for the full reference and auth details.

## Global behavior

### Authentication

Commands that talk to GitHub ([`plan`](#plan), [`apply`](#apply), and every [`projects`](#projects) subcommand except `validate`) need a token, from `--token` or the `$GITHUB_TOKEN` environment variable. The token needs scopes covering whatever the config manages on the target repos. [`validate`](#validate), [`projects validate`](projects.md) and [`list-repos`](#list-repos) never contact GitHub and don't need a token.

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
| `pages` | Pages, plus Administration to change. Without Pages, the read returns 403 and Pages is skipped for that repo with a warning; every other section still reconciles. A 403 that is really an exhausted rate limit is not skipped — it stops the run | `repo` |

Two more reads happen outside a section:

- **Source-secret timestamps.** Under GitHub Actions, `plan` and `apply` read the Actions
  secrets of the repo they run in (`$GITHUB_REPOSITORY`), which needs **Secrets: read** there.
  The read is skipped under `--force-secrets` and when no secret uses `value_from_env`. If
  GitHub refuses it, they warn and leave existing secrets alone; an invalid token or exhausted
  rate limit stops the run instead.
- **Custom-role bypass actors.** Resolving a `RepositoryRole` bypass actor by `actor_slug` lists
  the organization's custom repository roles. GitHub's fine-grained permission tables don't
  cover that endpoint; its own docs require an organization admin, or an admin of one of the
  organization's repositories, and `admin:org` or `repo` on a classic token.

The `projects` commands use a separate token; see [Projects board](projects.md) for its scopes.
Sources: GitHub's
[fine-grained token permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens)
and [GitHub App permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps)
tables.

### Errors

Errors print to stderr as `error: {message}` and exit with status 1 (a command-line usage
error, such as an unknown flag, exits 2). A few carry more context: a repository the token
can't read is reported against that repo as a `! [repo]` line, and `apply`'s roll-up names
every repo it skipped or that had a write fail (see
[`apply`](#a-failure-costs-one-repo-not-the-fleet)).

An error while reading one repository (or resolving a reviewer or bypass actor) costs that
repository's diff, or that one domain of it, and nothing else — see
[Every repo is independent](#every-repo-is-independent). Two conditions still stop the whole
run with a single `error:` line, because they would fail identically for every repository: a
token GitHub rejects as invalid, and an exhausted rate limit. Writes already made before one of
those are kept; re-run once it's resolved.

When a GitHub error stops the whole run — one of those two, or any API error in the
[`projects`](#projects) commands — it prints as:

```text
error: GitHub API error: {detail}
```
