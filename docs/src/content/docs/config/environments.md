---
title: "Environments"
description: "Deployment environments, protection rules, and environment-scoped secrets/variables."
---

<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

Deployment environments, matched by `name` (case-insensitively): protection rules plus
environment-scoped `secrets`/`variables`.

:::caution[The environment list is authoritative; its secrets and variables are not]
A live environment the config doesn't list is **deleted**, along with its secrets. Within a
listed environment, `secrets` and `variables` have the same shape and the same per-item rule
as the top-level [secrets and variables](/repo-management/config/secrets-and-variables/): an unlisted one is never
touched, `absent: true` deletes one, and `secrets: []` manages nothing. But
`environments: []` deletes **every** environment on the repo.
:::

Listing one environment twice, or one secret/variable twice within an environment (names ignore
case), is a load error. Through [`extends:`](/repo-management/config/#composing-with-extends) environments
merge field by field, and their secrets/variables merge per item by name.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | **required** | Match key |
| `wait_timer` | int | unmanaged | Minutes to wait before allowing deployment |
| `reviewers` | list[reviewer] | unmanaged | Required reviewers; see below |
| `prevent_self_review` | bool | unmanaged | |
| `deployment_branch_policy.protected_branches` | bool | `false` | Mutually exclusive with `custom_branch_policies`; the whole policy is unmanaged while `deployment_branch_policy` is unset |
| `deployment_branch_policy.custom_branch_policies` | bool | `false` | Mutually exclusive with `protected_branches` |
| `deployment_branch_policy.patterns` | list of `{name, type}` | unmanaged | The custom branch/tag patterns allowed to deploy; requires `custom_branch_policies: true` |
| `secrets` | list[secret] | unmanaged | Same shape as the top-level `secrets` section |
| `variables` | list[variable] | unmanaged | Same shape as the top-level `variables` section |

Setting both `protected_branches: true` and `custom_branch_policies: true` is a config error
at load time — GitHub's API rejects that combination too, but with an opaque error, so it's
caught earlier here.

Because environments merge field by field through `extends:`, a child that switches a base's
policy mode must also turn the base's mode off, or the merged policy has both set:

```yaml
# base sets protected_branches: true; the child switches to custom patterns
deployment_branch_policy:
  protected_branches: false
  custom_branch_policies: true
  patterns: [{name: main}]
```

Switching the other way, from custom patterns to protected branches, also needs
`patterns: null`, because patterns are only allowed with `custom_branch_policies: true`.

Each entry in `patterns` has a `name` (required, non-empty — a branch/tag name or glob like
`v*` or `releases/*`) and a `type` (`branch` \| `tag`, default `branch`). The same
`(name, type)` pair listed twice is a load error.

:::note
`custom_branch_policies: true` alone enables custom policies but registers no patterns, so
nothing can deploy until at least one pattern is declared. `patterns` is an authoritative
set — the manager creates/deletes to match it exactly (patterns have no update, only
create/delete); an empty list removes all patterns, and leaving `patterns` unset leaves them
unmanaged. Declaring `patterns` requires `custom_branch_policies: true` (a config-load error
otherwise).
:::

```yaml
environments:
  - name: pypi
    deployment_branch_policy:
      custom_branch_policies: true
      patterns:
        - {name: "v*", type: tag}
        - {name: "releases/*", type: branch}
```

Each reviewer is a `User` (by `login`) or a `Team` (by `slug`), resolved to the numeric ID
GitHub's API requires when the plan runs — a `Team` reviewer requires an org-owned
repository. On a personal repo, or for a login or slug that doesn't resolve, that repo's whole
environments plan fails as one `! [environments] plan: …` line; every other section and repo
still plans, `plan` exits non-zero, and `apply` skips that repo (see
[Every repo is independent](/repo-management/cli/#every-repo-is-independent)). `login`/`slug` must be a valid GitHub identifier (letters, digits, and internal
hyphens only — no `/`), since the value is used directly in the resolution request. That is
stricter than the `teams:` section's slug rule, so a team slug containing `_` or `.` can't be a
reviewer.

```yaml
environments:
  - name: production
    wait_timer: 10
    reviewers:
      - {type: User, login: octocat}
      - {type: Team, slug: platform}
    prevent_self_review: true
    deployment_branch_policy: {protected_branches: true}
    secrets:
      - {name: DEPLOY_TOKEN, value_from_env: PROD_DEPLOY_TOKEN}
    variables:
      - {name: REGION, value: us-east-1}
```

:::note
GitHub's create-environment endpoint is a single call covering wait timer, reviewers,
self-review prevention, and branch policy together — there's no partial-update form. An
unset field on an *existing* environment is preserved at its current live value rather
than reset, the same policy [settings](/repo-management/config/settings/) and [actions](/repo-management/config/actions/) use for
their own unmanaged fields. For a brand-new environment, an unset field falls back to
GitHub's own defaults (`wait_timer: 0`, no reviewers, `prevent_self_review: false`, no
branch policy) instead.
:::

For a brand-new environment there's nothing yet to diff its secrets/variables against, so
its protection rules and its declared secrets/variables are folded into one `CREATE` change:
applying it creates the environment first, then pushes each secret/variable against the
newly-created environment. A missing secret value is caught before the environment is created,
and the repo is skipped. If GitHub rejects one of the follow-up writes, the environment exists
but is incomplete; the failure is reported, every other change still applies, and the next
`apply` finishes it.
