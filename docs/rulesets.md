<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

# Rulesets reference

Repository rulesets — branch, tag, or push protection rules — are declared under a config's `rulesets:` section. Each entry is matched to a live ruleset by `name` and updated to exactly the declared spec.

## Ruleset shape

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | required | Match key |
| `target` | `branch` \| `tag` \| `push` | `branch` | |
| `enforcement` | `active` \| `evaluate` \| `disabled` | `active` | |
| `bypass_actors` | list | `[]` | See [Bypass actors](#bypass-actors) |
| `conditions` | object | empty `ref_name` | See [Conditions](#conditions). On a branch or tag ruleset, an empty `include` matches no ref, so the ruleset is created but enforces nothing |
| `rules` | list | `[]` | See [Rule types](#rule-types) |
| `absent` | bool | `false` | `true` deletes the repo-level ruleset with this `name` if it exists; every other field is ignored |

```yaml
rulesets:
  - name: main-branch-protection
    target: branch
    enforcement: active
    conditions:
      ref_name:
        include: ["~DEFAULT_BRANCH"]
        exclude: []
    bypass_actors:
      - actor_type: OrganizationAdmin
        bypass_mode: always
    rules:
      - type: pull_request
        parameters:
          required_approving_review_count: 1
          dismiss_stale_reviews_on_push: true
      - type: required_status_checks
        parameters:
          required_status_checks: [ci, lint]
          strict_required_status_checks_policy: true
```

Rulesets merge across `extends:` layers the same way as the config's other keyed lists — by `name`, same-key item replaces in place, new items append. See [composing with extends](config.md#composing-with-extends) in the config reference.

## Tag rulesets

Setting `target: tag` protects tags instead of branches — the same rule types, conditions, and bypass actors apply, just matched against tag names. A common case is locking down release tags so only an automated release process can create them, closing a publish trust boundary: if a CI workflow trusts "pushing a `v*` tag" as the signal to publish, anyone who can push that tag can trigger a publish from an arbitrary tree.

```yaml
rulesets:
  - name: protect release tags
    target: tag
    enforcement: active
    conditions:
      ref_name:
        include: ["refs/tags/v*"]
        exclude: []
    rules:
      - type: creation
      - type: update
      - type: deletion
    bypass_actors:
      - actor_type: RepositoryRole
        actor_id: 5   # Repository Admins (a built-in base role — no slug, use its id)
        bypass_mode: always
      - actor_type: Integration
        actor_slug: my-release-app   # resolved to the App's id at plan time
        bypass_mode: always
```

The `bypass_actors` entries are what let the automated process (here, a GitHub App) still create/move/delete the tag while everyone else is blocked by the three rules above. Naming the App by `actor_slug` beats hand-copying its numeric id; see [Bypass actors](#bypass-actors) for which types resolve by slug. Give admins a bypass too, not just the automation: without one, a broken App installation or key locks every repo owner out of their own tags until the ruleset itself is edited.

## Push rulesets

GitHub partitions rule types by target. A `push` ruleset accepts *only* the four file-restriction rule types — `file_path_restriction`, `max_file_path_length`, `file_extension_restriction`, and `max_file_size` — and every other rule type is branch/tag-only. This tool enforces the partition at config-load time (a load error), not at apply (a 422): the four file rules require `target: push`, any other rule type on a push target is rejected, and the four file rules are rejected on a branch/tag target.

A push ruleset selects no refs, so it must *not* carry a `conditions.ref_name` include/exclude — declaring one is rejected at load.

GitHub only allows push rulesets on repositories owned by an organization. On a personal repository the config still loads, and GitHub rejects the ruleset at apply: that write fails, the repo's remaining ruleset changes are reported *not attempted*, its other sections still apply, and the run exits non-zero.

```yaml
rulesets:
  - name: block-binaries-and-large-files
    target: push
    enforcement: active
    rules:
      - type: max_file_size
        parameters:
          max_file_size: 100
      - type: file_extension_restriction
        parameters:
          restricted_file_extensions: [".exe", ".dll"]
```

## Matching and drift

A ruleset is matched to a live one by `name`. Once matched, every declared list — `rules`, `bypass_actors`, and the ref-name include/exclude patterns in `conditions` — must hold the same items as the live list, not just a subset. Order doesn't matter: reordering `rules` or `bypass_actors` isn't drift. A rule someone added by hand in the GitHub UI counts as drift and triggers an update that removes it, same as any other mismatch.

Only what the config sends is compared. A parameter whose default below is *unset* — `allowed_merge_methods`, a status check's `integration_id`, a workflow's `ref`/`sha` — is left out when you don't declare it, so a value set for it in the GitHub UI isn't drift; server-supplied metadata, such as the `actor_id` GitHub attaches to an `OrganizationAdmin` bypass actor, is ignored the same way. That's why values GitHub fills in on its own can't cause spurious churn on every plan. Every other parameter is sent at its listed default even when you don't declare it, so a UI change to it (say `dismiss_stale_reviews_on_push`) *is* drift and the next `apply` reverts it. One setting you do declare counts as `false` when GitHub doesn't report it: [`update_allows_fetch_and_merge`](#update).

A ruleset that doesn't exist yet is created, and its `plan` line is a short preview: just the `target`, the `enforcement`, and the sorted list of rule types — not the full parameters.

An update line in `plan` shows only what differs, as `live -> config`. Rules are keyed by type, so a changed rule shows just its changed fields, and a rule being added or removed shows whole, with `None` on the side it's absent from. A list that differs shows whole on both sides, such as `bypass_actors`, or the `include` patterns in `conditions`:

```text
~ [rulesets] ruleset:protect tags: {'conditions': {'ref_name': {'include': ['refs/tags/v*']}}, 'rules': {'deletion': {'type': 'deletion'}}} -> {'conditions': {'ref_name': {'include': ['refs/tags/x*']}}, 'rules': {'deletion': None}}
```

Rulesets inherited from an organization or enterprise are never matched or deleted: the listing call uses `includes_parents=false`, so only rulesets defined directly on the repo are ever in scope.

!!! warning
    `rulesets:` is [add-only](config.md#add-only-sections-and-their-modes) by default: a repo-level ruleset whose name isn't in the config is left alone, and `rulesets: []` manages nothing. Under `rulesets_mode: authoritative`, any repo-level ruleset whose name isn't in the config gets deleted, and an explicit empty list (`rulesets: []`) deletes every one of them. Under either mode, a listed ruleset marked `absent: true` is deleted if it exists, and listing one name twice is a load error. Omitting the `rulesets:` key entirely leaves existing rulesets untouched whatever the mode. Creates and updates run before authoritative deletes, and a rejected write stops the rest of that repo's ruleset changes, so a failed replacement never deletes the old ruleset.

## Conditions

Conditions select which refs a ruleset applies to, via `ref_name.include` and `ref_name.exclude` pattern lists.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `ref_name.include` | list[string] | `[]` | Full ref patterns (`refs/heads/main`, `refs/tags/v*`), or one of two special tokens: `~DEFAULT_BRANCH`, `~ALL`. A bare `v*` matches no ref |
| `ref_name.exclude` | list[string] | `[]` | |

```yaml
conditions:
  ref_name:
    include: ["~DEFAULT_BRANCH"]
    exclude: ["refs/heads/releases/**"]
```

## Bypass actors

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `actor_type` | `Integration` \| `OrganizationAdmin` \| `RepositoryRole` \| `Team` \| `DeployKey` | required | |
| `actor_id` | int | unset | The numeric id. Required for `Integration`, `RepositoryRole`, and `Team` **unless** `actor_slug` is set; must be omitted for `DeployKey`; ignored for `OrganizationAdmin` |
| `actor_slug` | string | unset | A human-readable name resolved to `actor_id` at plan time — an App slug (`Integration`), a team slug (`Team`), or a **custom** repository-role name (`RepositoryRole`). Set exactly one of `actor_id`/`actor_slug` for those types |
| `bypass_mode` | `always` \| `pull_request` | `always` | |

!!! tip "Name a bypass actor by slug, not a hidden id"
    You rarely know an App's or team's numeric id off-hand. Give `actor_slug` instead and the
    tool looks the id up via the GitHub API when it plans:

    - `Integration` → the App's slug (`GET /apps/{slug}`)
    - `Team` → the team's slug within the repo's org (`GET /orgs/{org}/teams/{slug}`)
    - `RepositoryRole` → a **custom** repository role's name (matched case-insensitively). GitHub's
      built-in base roles (read/triage/write/maintain/admin) have no name→id endpoint, so those
      still need a literal `actor_id`.

    A slug that doesn't resolve is never silently dropped: that repo's whole `rulesets` plan
    becomes one `! [rulesets] plan: ConfigError: …` line, `plan` exits non-zero, and `apply` skips
    the repo, while other repos and that repo's other sections still plan. A custom-role name that
    matches more than one role once case is ignored fails the same way, rather than guessing.

    A slug must be non-empty, can't contain `/` or a line break, and can't be `.` or `..`; any of
    those is rejected when the config loads. (This keeps a slug from steering the lookup to a
    different path.)

!!! note
    The `actor_type`/`actor_id` coherence is validated at config load, following GitHub's own
    rule: "Required for Integration, RepositoryRole, Team, and User actor types. If actor_type
    is OrganizationAdmin, actor_id is ignored. If actor_type is DeployKey, this should be null."
    Supplying `actor_slug` satisfies the "required" half without a literal id. This model does
    not include the `User` actor type.

## Rule types

Each entry in `rules:` uses the [GitHub REST API's](https://docs.github.com/en/rest/repos/rules) shape: a `type`, plus that type's fields nested under `parameters`. The tables below list the fields inside `parameters`. You can omit `parameters` when every field in a rule's table has a default, so `- type: update` is valid; a rule with a required field needs it. A field placed directly on the rule is rejected at load.

The groups below cover every supported type.

### Parameterless

These take no parameters — just the `type`:

```yaml
rules:
  - type: creation
  - type: deletion
  - type: non_fast_forward
  - type: required_linear_history
  - type: required_signatures
```

### Pattern rules

`commit_message_pattern`, `commit_author_email_pattern`, `committer_email_pattern`, `branch_name_pattern`, and `tag_name_pattern` all share the same parameter shape:

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `operator` | `starts_with` \| `ends_with` \| `contains` \| `regex` | required | |
| `pattern` | string | required | |
| `name` | string | unset | Label shown for the pattern in the GitHub UI |
| `negate` | bool | `false` | |

```yaml
rules:
  - type: commit_message_pattern
    parameters:
      operator: regex
      pattern: '^(feat|fix|docs|refactor|chore)(\(.+\))?: .+'
      name: conventional-commits
```

### update

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `update_allows_fetch_and_merge` | bool | `false` | Forks only; see below |

`update_allows_fetch_and_merge` controls whether a fork can sync the matching branch from its
upstream. It doesn't affect ordinary pushes, which the rule blocks either way.

It only exists on forks. GitHub stores, returns, and enforces it there, but on any other repository
it accepts the value and discards it. GitHub's documentation doesn't mention this, so this tool
handles it for you:

- Setting it on a non-fork, to either value, is reported as an error, because it does nothing
  there. `plan` exits non-zero and `apply` skips that repo. Remove it, or move that repo to a
  config that doesn't set it.
- A bare `- type: update` doesn't set it, so it's allowed on any repository. On a fork it means
  `false`, which is also how GitHub reads an omitted value, so the fork can't sync and an apply
  changes a live `true` back to `false`. To let a fork sync, set `true`.
- `plan` counts a value GitHub doesn't report as `false`, so a bare `update` rule on a non-fork
  never shows up as a change.
- `true` on a fork that doesn't report the value shows up as a change, because nothing confirms the
  fork can sync.

This was measured on GitHub's API using a public fork, syncing through the API. Private forks and
tag rulesets on forks weren't tested.

### pull_request

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `required_approving_review_count` | int | `0` | |
| `dismiss_stale_reviews_on_push` | bool | `false` | |
| `require_code_owner_review` | bool | `false` | |
| `require_last_push_approval` | bool | `false` | |
| `required_review_thread_resolution` | bool | `false` | |
| `allowed_merge_methods` | list of `merge` \| `squash` \| `rebase` | unset | Unset leaves it unmanaged: whatever is live stays, and isn't drift |

### required_status_checks

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `required_status_checks` | list of `{context, integration_id?}` | `[]` | A bare string is also accepted, as shorthand for `{context: ...}` |
| `strict_required_status_checks_policy` | bool | `false` | |
| `do_not_enforce_on_create` | bool | `false` | |

```yaml
rules:
  - type: required_status_checks
    parameters:
      required_status_checks: [ci, lint]   # shorthand for [{context: ci}, {context: lint}]
      strict_required_status_checks_policy: true
```

### required_deployments

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `required_deployment_environments` | list[string] | `[]` | Environment names |

### merge_queue

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `check_response_timeout_minutes` | int | `60` | |
| `grouping_strategy` | `ALLGREEN` \| `HEADGREEN` | `ALLGREEN` | |
| `max_entries_to_build` | int | `5` | |
| `max_entries_to_merge` | int | `5` | |
| `merge_method` | `MERGE` \| `SQUASH` \| `REBASE` | `MERGE` | |
| `min_entries_to_merge` | int | `1` | |
| `min_entries_to_merge_wait_minutes` | int | `5` | |

### File restrictions

Four separate rule types, each gating one kind of file-level change. They're valid only on a `push` ruleset; [Push rulesets](#push-rulesets) explains the restriction.

| Rule type | Field | Default | Notes |
| --- | --- | --- | --- |
| `file_path_restriction` | `restricted_file_paths` | `[]` | Paths that cannot be added or modified |
| `max_file_path_length` | `max_file_path_length` | required | Maximum path length, in characters |
| `file_extension_restriction` | `restricted_file_extensions` | `[]` | Extensions that cannot be added or modified |
| `max_file_size` | `max_file_size` | required | Maximum blob size, in MB |

### workflows

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `workflows` | list of `{repository_id, path, ref?, sha?}` | `[]` | `repository_id` and `path` required per entry |
| `do_not_enforce_on_create` | bool | `false` | |

```yaml
rules:
  - type: workflows
    parameters:
      workflows:
        - repository_id: 123456789
          path: .github/workflows/ci.yml
          ref: refs/heads/main
```

### code_scanning

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `code_scanning_tools` | list of `{tool, security_alerts_threshold, alerts_threshold}` | `[]` | `security_alerts_threshold` defaults to `high_or_higher`, `alerts_threshold` to `errors` |

### copilot_code_review

A branch-target rule that requests an automatic Copilot review on the PR flow. It supersedes the deprecated `automatic_copilot_code_review_enabled` `pull_request` parameter.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `review_on_push` | bool | `false` | Re-review when new commits are pushed |
| `review_draft_pull_requests` | bool | `false` | Also review draft PRs |

!!! note "Not supported yet"
    A few settings in GitHub's API aren't modelled yet, and a config using one fails to load:

    - the `code_quality`, `code_coverage`, and `license_compliance_scanning` rule types
    - the `pull_request` parameters `required_reviewers`, `dismissal_restriction`, and
      `require_extra_approval_for_unattributed_changes`
    - the `ignored_file_paths` parameter on `file_path_restriction` and `max_file_size`
    - the `exempt` bypass mode and the `User` bypass actor type
