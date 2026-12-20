---
title: "Secrets and variables"
description: "Actions secrets and repository variables."
---

<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

Actions secrets and repository variables share the same config shape — a `name` plus
exactly one of `value` or `value_from_env` — and the same diff/reconciliation logic, reused
again by [environments](/repo-management/config/environments/) for environment-scoped secrets/variables. They
differ only in how GitHub exposes their
values, which changes how each is diffed.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | **required** | Match key |
| `value` | string | unset | Literal value; exactly one of `value`/`value_from_env` |
| `value_from_env` | string | unset | Env var to read the value from |
| `absent` | bool | `false` | `true` deletes the item if it exists; every other field is ignored |

Providing both `value` and `value_from_env`, or neither, is a validation error unless
`absent: true` is set.

Names match case-insensitively, because GitHub stores them uppercase: a config `gist_pat` is the
live `GIST_PAT`, in plans, duplicate checks and `extends:` merging alike. Listing one name twice
in a list (say `token` and `TOKEN`) is a load error, and so is a repeat within one environment.

```yaml
secrets:
  - name: DEPLOY_TOKEN
    value_from_env: DEPLOY_TOKEN

variables:
  - name: ENVIRONMENT
    value: production
```

Both sections are [managed per item](/repo-management/config/#deleting-one-item-with-absent-true):
a secret or variable the config doesn't list is never touched, and one listed with
`absent: true` is deleted if it exists.

```yaml
secrets:
  - name: OLD_TOKEN
    absent: true
```

`absent` entries are never re-pushed by `--force-secrets` or source timestamps, and their
`value_from_env` doesn't need to be set. If an `absent` entry still carries `value` or
`value_from_env`, loading the config warns that those fields are ignored. An empty list
(`secrets: []`) manages nothing; to remove secrets, list each one with `absent: true`.

## Recipes

**How do I retire a secret or webhook across the fleet?**

1. In the shared base, set `absent: true` on the item's existing entry, or add an entry with
   `absent: true` if it isn't listed (a webhook by its `url` and `events`). Don't add a second entry for an
   item already listed: the same name twice in one list is a load error. Its other fields can
   stay; they're ignored, and loading warns about them.
2. Check that no config extending the base lists the same name (for a webhook, the same `url`
   with overlapping `events`).
   A child's entry replaces the base's whole, so it would keep the item on that child's repos.
3. Run `plan`: `-` lines appear only on repos where the item still exists.
4. `apply`. Leaving the entry in the base stops the item coming back from that file, but a
   child that lists it again still overrides it. Removing the entry just stops deleting.

**How do I rotate a secret?**

1. Update the value at its source (the repo secret behind `value_from_env`).
2. Under GitHub Actions, the next `apply` re-pushes it automatically, because the source's
   timestamp is newer. Rotating the source doesn't start an apply by itself: in the reference
   deployment, dispatch the `apply-config` workflow (or wait for the next config change). To
   be certain, run `apply --force-secrets` (see the [CLI flags](/repo-management/cli/#apply)).

## secrets

Secret values are write-only: GitHub never returns them, so apply never diffs the current
value against the declared one. By default a secret already present on the repo is left
alone — re-pushing it every apply would be pure churn. Values are never printed in plans.

Because the value is write-only payload — never shown, never diffed — a secret is resolved
only when `apply` performs the write, not while building the diff. So `plan` shows every
would-set / would-update / would-delete line **without needing any secret value present** in
the environment; a missing `value_from_env` source surfaces at `apply`, not `plan`. It's caught
before any of that repo's writes run, so the repo is skipped whole rather than half-applied —
and only that repo: every other one in the fleet still applies, and the run exits non-zero.
The skip, and why, is listed before the confirm prompt, whose change count leaves that repo out.
This covers environment secrets too, including those of a brand-new environment.

Two things override that skip-if-exists default for an existing secret:

- **`--force-secrets`** (on both `plan` and `apply`) re-pushes *every* declared secret
  unconditionally — the blunt rotation lever.

- **Source timestamps (automatic under Actions).** GitHub does expose each secret's
  `updated_at`, even though it hides the value. When `plan` or `apply` runs inside GitHub Actions, the
  tool reads the `updated_at` of its *own* repo's Actions secrets — the ones backing the
  `value_from_env` sources — and re-pushes a target secret only when its source changed more
  recently than the target's own `updated_at`. So rotating a secret at the source propagates
  to the fleet on the next apply, while an unchanged secret (or one a target already holds a
  newer copy of) is skipped — no `--force-secrets`, no fleet-wide churn. A local `plan` (no
  `GITHUB_REPOSITORY`) skips this read, so it can show fewer secret updates than the same plan
  run in CI.

  For a secret to be timestamp-propagated, two conditions must hold — and both **degrade
  quietly to skip-if-exists** (never a wrong overwrite):

  - The env var must be named **identically** to the source secret it reads —
    `FOO: ${{ secrets.FOO }}`, not `FOO: ${{ secrets.BAR }}`. The comparison keys off the
    source secret's *name*, so a renamed mapping just won't match. (This repo's
    `test_workflow_secrets` enforces the identity for its own workflows.)

  - The source secret must be a **repo-level** Actions secret — org-level secrets inherited
    by the repo aren't returned by the read.

    An inline `value:` secret and a local run (no `GITHUB_REPOSITORY`) likewise keep the plain
    default.

Both overrides apply the same way to environment-scoped secrets
([environments](/repo-management/config/environments/)).

:::caution[Uncertainty leaves the old value in place]
Every path the comparison can't resolve — a source it can't read (a permission error logs
a warning but does **not** fail the run; a token GitHub rejects stops the run like
anywhere else), a name mismatch, an undatable side — biases
toward *not* re-pushing. That protects a value someone rotated by hand, but it means a
source rotation can silently fail to propagate. When you need a rotation to reach the fleet
for certain, use **`--force-secrets`** rather than relying on the automatic comparison.
:::

:::caution
Literal `value:` is supported for convenience, but a secret's value in plain YAML is a
secret in your git history. Prefer `value_from_env` and keep the actual value out of the
repo entirely.
:::

## variables

Variable values are readable on GitHub and shown in plain text in plans. Unlike secrets, an
existing variable is only pushed when its resolved value actually differs from what's on
the repo — so a variable's value *is* resolved at `plan` time (it's needed to compute the
diff).

A variable whose `value_from_env` source is unset or empty can't be diffed, so it's reported
as a per-item `!` error line and makes the plan exit non-zero. It does **not** abort the rest
of the plan — every other repo, section, and resolvable variable still prints, so one missing
value never hides the whole diff. `apply` skips that repository entirely, and says so before
prompting; every other repo still applies and the run exits non-zero.
