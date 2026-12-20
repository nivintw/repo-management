---
title: "Config reference"
description: "YAML config schema, section authority, extends composition, and environment-sourced values."
---

<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

A config file names the repositories to manage and a shared block of sections applied to
every one of them. Every key is validated, so a typo becomes a load error, not a silent
no-op — unknown fields anywhere in the schema are rejected.

## File anatomy

A config lists `repos:` — `owner/repo` strings, each validated to be in that exact form —
plus the shared sections below. All sections are optional, but the `repos:` list must have
at least one entry.

```yaml
repos:
  - octocat/hello-world
  - octocat/spoon-knife

settings:
  description: "Example repository"
  private: false
  has_issues: true
  delete_branch_on_merge: true

actions:
  enabled: true
  allowed_actions: all
  can_approve_pull_request_reviews: true

labels:
  - name: bug
    color: d73a4a
    description: Something isn't working
  - name: needs-triage
    color: fbca04

collaborators:
  - username: octocat
    permission: admin

webhooks:
  - url: https://example.com/hooks/ci
    events: [push, pull_request]
    secret_from_env: CI_WEBHOOK_SECRET

secrets:
  - name: DEPLOY_TOKEN
    value_from_env: DEPLOY_TOKEN

variables:
  - name: ENVIRONMENT
    value: production

rulesets:
  - name: main-branch-protection
    target: branch
    rules:
      - type: pull_request
        parameters:
          required_approving_review_count: 1
```

## The config directory

`validate`, `plan`, `apply` and `list-repos` read a directory, not a single file
(`--config-dir`, default `config`). They load every `*.yml` and `*.yaml` file in it; the
extension means nothing, and files with other extensions are ignored.

- A file that declares its own `repos:` is **applied**: its merged settings are reconciled on
  every repo it lists.
- A file without its own `repos:` is a **base**, used when an applied file names it in
  [`extends:`](#composing-with-extends). Extending an applied file inherits its settings, not
  its repos.
- A [Projects board config](/repo-management/projects/) may sit in the same directory; the repo commands
  check that it's valid and otherwise leave it to the `projects` commands.
- Any other file is a config error — usually a misspelled `repos:`, or a file that inherits
  `repos:` without declaring its own, whose settings would never apply.
- A repo listed twice — in two files, or twice in one — is a config error, because its
  settings would be ambiguous. Names are compared ignoring case, as GitHub does. A directory
  with no applied file is an error too.

Every file is loaded and validated before GitHub is contacted, and a file that fails to load
stops the command. One `plan` or `apply` covers every repo across all the applied files;
`--repo owner/name` narrows it to one repo, whichever file lists it.

```text
config/
  base.yml           # no repos: — a base only
  public.yml         # extends: base.yml, repos: [me/site, me/lib]
  private.yml        # extends: base.yml, repos: [me/notes]
```

## Section authority

A section you **omit** is left unmanaged: apply never touches that domain. A section you
**declare** manages every item it lists, but list sections differ in what they do with an item
on the repo that the config *doesn't* list, and in whether a listed item can be marked for
deletion:

| Section | An unlisted live item is | Mode key | `absent: true` |
| --- | --- | --- | --- |
| `labels`, `autolinks`, `rulesets` | Left alone, by default | `labels_mode`, `autolinks_mode`, `rulesets_mode` | Deletes the item |
| `collaborators`, `teams`, `deploy_keys` | Left alone, by default | `collaborators_mode`, `teams_mode`, `deploy_keys_mode` | Not supported |
| `secrets`, `variables`, `webhooks`, and an environment's `secrets`/`variables` | Always left alone | none | Deletes the item |
| `environments` | Deleted, with its secrets and variables | none | Not supported |
| `codeowners` | Removed: the file holds exactly the listed entries | none | Not supported |

`settings`, `actions`, `security` and `pages` are mappings, not lists of items; each section's
reference says which of its fields are managed when left unset.

:::caution[Whether you declare a section matters as much as what you put in it]
An omitted section is never touched, whatever its mode. A declared `environments` or
`codeowners` section is the complete desired set, and so is any section whose mode is
`authoritative`: declaring three labels under `labels_mode: authoritative` when the repo
has five deletes the other two. Run `plan` and read its `-` lines before you `apply`.
:::

### Add-only sections and their modes

Six list sections take a companion `*_mode` key, set to `add-only` (the default) or
`authoritative`:

| Key | `add-only` (default) | `authoritative` |
| --- | --- | --- |
| `labels_mode` | Unlisted labels are left alone | Unlisted labels are deleted |
| `autolinks_mode` | Unlisted autolinks are left alone | Unlisted autolinks are deleted |
| `rulesets_mode` | Unlisted repo-level rulesets are left alone | Unlisted repo-level rulesets are deleted |
| `collaborators_mode` | Unlisted direct collaborators are left alone | Unlisted direct collaborators are removed |
| `teams_mode` | Unlisted team grants are left alone | Unlisted team grants are revoked |
| `deploy_keys_mode` | Unlisted keys are left alone | Unlisted keys are deleted |

```yaml
labels:
  - {name: bug, color: d73a4a}
collaborators:
  - {username: octocat, permission: push}

# Opt two sections into deleting what they don't list; the others keep the add-only default.
labels_mode: authoritative
collaborators_mode: authoritative
```

**The mode governs what a section doesn't list, never what it does.** A listed item is
reconciled to exactly its declared state under both modes: a label's drifted color is reset,
a rule added by hand to a listed ruleset is removed, and someone listed as `pull` whose
**direct** grant was bumped to `admin` is returned to `pull`. What add-only changes is that the
section stops asserting anything about items it doesn't name, so a label another tool created,
or access granted through the GitHub UI, is no longer undone at the next apply. The plan says
nothing about unlisted items under add-only. In `labels`, `autolinks` and `rulesets`, a listed
item marked [`absent: true`](#deleting-one-item-with-absent-true) is deleted under either mode.

:::note[Why the default is add-only]
Under `authoritative`, adding a collaborator required a PR — anyone added out-of-band was
silently revoked on the next reconcile — and a label or ruleset another tool created was
deleted at the next apply. That made this tool the only legitimate path to granting access.
The default now assumes the opposite: manage what you name, and leave everything else to
the humans and processes that created it.

If you *want* config to be the sole source of truth for a section — a strong posture, and a
reasonable one, especially for access — set its `*_mode` to `authoritative` explicitly.
:::

### Deleting one item with `absent: true`

**`secrets`**, **`variables`** and **`webhooks`** (and an environment's `secrets`/`variables`)
are managed **per item**, with no mode key at all: only the items you list are managed. An item
the config doesn't list is never touched, so a secret, variable or webhook created by another
tool or by hand survives every apply. **`labels`**, **`autolinks`** and **`rulesets`** behave
the same way under their `add-only` default.

To remove one item from any of these six sections, list it with **`absent: true`**. That always
means *make sure this does not exist*: the item is deleted if it's there and nothing happens if
it isn't. Every other field on the entry is ignored (a webhook keeps its `events`, which say
which of the hooks on its URL to delete), so you can flip an existing entry to `absent: true`
without deleting its other lines: its `value_from_env` no longer needs to be set, and an
autolink no longer needs its `url_template`. Loading such a config prints a warning naming each
ignored field, so it's never ambiguous what the entry will do. Through `extends:`, a child's
`absent: true` replaces the inherited entry whole, so the base's values for that key are
ignored too.

```yaml
secrets:
  - name: DEPLOY_TOKEN
    value_from_env: DEPLOY_TOKEN
  - name: TWINE_TOKEN        # retired: delete it wherever it still exists
    absent: true

webhooks:
  - url: https://old.example/hook
    events: ["*"]            # every hook on this URL
    absent: true

labels:
  - name: wontfix
    absent: true
```

Items merge by key through [`extends:`](#composing-with-extends), so an `absent: true` in a
shared base retires an item across every repo that inherits it, and a child can override it
back to a real entry (or the reverse): the nearest layer wins.

`collaborators`, `teams` and `deploy_keys` don't take `absent`; see
[Revoking access](#revoking-access) for how to remove one.

Listing the same key twice within one list in one file is a config error, since the two entries
would fight over the item on every apply — and that includes one present and one `absent`
entry for the same item. That covers `secrets`, `variables`, `labels` and `rulesets` (by
`name`), `autolinks` (by `key_prefix`), `webhooks` (by `url` plus overlapping `events`),
`environments` (by `name`), an environment's own `secrets`/`variables`,
and `collaborators`, `teams` and `deploy_keys`. Secret and variable names compare
case-insensitively, since GitHub stores them uppercase: `TOKEN` and `token` are one secret, and
a config `gist_pat` matches the live `GIST_PAT` when planning. Environment and label names
compare case-insensitively too.

:::note[`environments` is a hybrid]
The `environments` list itself is authoritative: a live environment the config doesn't list
is deleted, along with its secrets. Inside each listed environment, though, `secrets` and
`variables` are per item, exactly as above.
:::

### An empty list manages nothing

An empty list, such as `secrets: []`, `variables: []`, `webhooks: []` or, under the `add-only`
default, `labels: []`, manages nothing: the plan reports `✓ in sync` whatever the repo holds.
To remove items, list each one with `absent: true`, or, in a section with a mode, pair the
empty list with `authoritative` (see [below](#asserting-nobody-needs-authoritative)). The
exceptions are `environments: []`, which deletes **every** environment on the repo, with its
secrets and variables, and `codeowners: []`, which deletes the CODEOWNERS file.

:::caution[Upgrading from 3.x]
Before 4.0, a declared `labels`, `autolinks` or `rulesets` section was the complete set: an
apply deleted every unlisted item, and an empty list deleted them all. From 4.0 those items
are kept, and neither `plan` nor `apply` mentions them. To keep the old behaviour for a
section, set its `*_mode: authoritative`. To remove only some items, list each one with
`absent: true`.
:::

:::caution[Upgrading from 2.x]
Before 3.0, a declared `secrets`, `variables` or `webhooks` section was the complete set:
an apply deleted every unlisted item, and an empty list deleted them all. From 3.0 those
items are kept, and neither `plan` nor `apply` mentions them. If you relied on that pruning:

1. Before upgrading, run `plan` with 2.x and note every `-` line for a secret, variable or
   webhook.
2. Add an entry with `absent: true` for each one you still want removed.
3. Upgrade, then run `plan`: the same `-` lines should reappear, now from the `absent`
   entries.

`environments: []` still deletes every environment. See the
[changelog](https://github.com/nivintw/repo-management/blob/main/CHANGELOG.md) for the
full list of changes.
:::

### Asserting "nobody" needs `authoritative`

Under `add-only`, an empty list such as `collaborators: []` manages nothing: a plan over a repo
full of unlisted collaborators reports `✓ in sync`. To assert *this repo has no direct
collaborators*, pair the empty list with the mode:

```yaml
collaborators: []
collaborators_mode: authoritative   # removes every direct collaborator
```

The same applies to `teams: []`, `deploy_keys: []`, `labels: []`, `autolinks: []` and
`rulesets: []`.

Three limits apply to this idiom, and to `authoritative` generally:

- **`extends:` can't clear a list.** Lists merge by key, so a child's `collaborators: []` keeps
  everything from its base. Declare the empty list in a config that doesn't inherit one.
- **Pending invitations survive.** They aren't collaborators yet, so an invitation to someone
  unlisted isn't cancelled and can still be accepted.
- **The owner counts as a direct collaborator on a personal repo.** List them, or the plan includes
  removing them.

### A mode without its section does nothing

An **omitted** section is unmanaged regardless of its mode: `teams_mode: authoritative` with no
`teams:` key revokes nothing. Omission always outranks mode. This matters because the modes are
top-level scalars that merge through [`extends:`](#composing-with-extends) independently of
their sections — a base can set a mode for a section a child never declares.

### Revoking access

`collaborators`, `teams` and `deploy_keys` grant access, and revoking access is not the same
kind of act as deleting a label, so they have no `absent: true`.

:::caution[Under add-only, removing a line doesn't revoke access]
Deleting someone from `collaborators:` or a team from `teams:` leaves their access in place,
and the plan says nothing about them. Rotating a deploy key adds the new key and leaves the
**old key live**, so a compromised key stays usable until you delete it.
:::

**How do I revoke a collaborator, team grant or deploy key?**

1. Drop its line from `collaborators:`, `teams:` or `deploy_keys:`. Under add-only that alone
   revokes nothing; it only stops the config from granting it again.
2. Then either remove the access in GitHub (repo settings, or the API), or set the section's
   `*_mode: authoritative`. With `authoritative`, `plan` shows `-` lines for every unlisted
   principal and `apply` removes them **on every repo in that config**, so read the plan first.

:::caution[An escalation inherited from a team or org role can't be walked back this way]
GitHub reports a collaborator's **effective** permission — the highest of their direct,
team, and org grants. So if someone listed here as `pull` is *also* an org owner, or sits
in a team holding `admin`, this section will keep planning `admin → pull` on every run: the
direct grant it writes never lowers the effective one. The plan never converges.

Under `teams_mode: authoritative`, the escalating team's grant is revoked only if that team
isn't listed in `teams:`; a listed team is reasserted at its declared permission, and an
org-owner role is out of reach entirely. Under the `add-only` default nothing is revoked, so
the two compose into a never-converging plan. Fix the escalation at its source (the team's
permission or the org role), or drop the unlisted team with `teams_mode: authoritative`.
:::

## The sections

The seven below (security, labels, collaborators, teams, CODEOWNERS, webhooks, GitHub Pages)
are short enough to stay on this page as sections; the denser or paired ones get their own
reference page:

| Section | Purpose |
| --- | --- |
| [rulesets](/repo-management/rulesets/) | Repository rulesets — target, enforcement, bypass actors, conditions, and rule types |
| [settings](/repo-management/config/settings/) | Repository-level settings and merge options |
| [actions](/repo-management/config/actions/) | Actions enablement, allowed-actions policy, workflow permissions, fork-PR settings, external access, and retention |
| [security](#security) | Secret scanning, Dependabot, and private vulnerability reporting |
| [labels](#labels) | Issue and PR labels |
| [collaborators](#collaborators) | Direct collaborators and their permission level |
| [teams](#teams) | Team → repository permission grants (org-owned repos only) |
| [CODEOWNERS](#codeowners) | Declarative .github/CODEOWNERS file management |
| [webhooks](#webhooks) | Repository webhooks |
| [deploy_keys and autolinks](/repo-management/config/deploy-keys-and-autolinks/) | Deploy keys and autolink references |
| [GitHub Pages](#github-pages) | GitHub Pages configuration |
| [secrets and variables](/repo-management/config/secrets-and-variables/) | Actions secrets and repository variables |
| [environments](/repo-management/config/environments/) | Deployment environments, protection rules, and environment-scoped secrets/variables |

## Security

Repository security posture. Every field is optional and independently managed — each maps
to its own GitHub endpoint, so a plan can show anywhere from zero to four separate changes
for this section (secret scanning and push protection share GitHub's nested
`security_and_analysis` object and are batched into a single change when either differs).

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `secret_scanning` | bool | unmanaged | |
| `secret_scanning_push_protection` | bool | unmanaged | |
| `vulnerability_alerts` | bool | unmanaged | Dependabot vulnerability alerts |
| `automated_security_fixes` | bool | unmanaged | Dependabot security updates |
| `private_vulnerability_reporting` | bool | unmanaged | See note below on how "unset" is determined |

```yaml
security:
  secret_scanning: true
  secret_scanning_push_protection: true
  vulnerability_alerts: true
  automated_security_fixes: true
  private_vulnerability_reporting: true
```

`private_vulnerability_reporting`'s status is read from a raw REST call; a 404 response
(the feature has never been turned on for the repo) is treated as "currently disabled"
rather than an error, the same convention the [Pages](#github-pages) section uses for a
feature that isn't configured yet.

## Labels

Issue and PR labels, matched by `name` ignoring case, as GitHub does. Add-only by default: a
label on the repo that the config doesn't list is left alone. Set `labels_mode: authoritative`
to delete unlisted labels, or mark a listed label `absent: true` to delete just that one (see
[Section authority](#section-authority)).

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `name` | string | **required** | Match key, case-insensitive |
| `color` | string | `ededed` | A leading `#` is stripped and the value lowercased before it's sent |
| `description` | string | unmanaged | Omitted means left as-is on GitHub, not cleared |
| `absent` | bool | `false` | `true` deletes the label if it exists; every other field is ignored |

```yaml
labels:
  - name: bug
    color: d73a4a
    description: Something isn't working
  - name: needs-triage
    color: fbca04
  # release-please manages this one's description itself; omitting it here means this
  # config only enforces the color and never overwrites whatever description it sets.
  - name: "autorelease: pending"
    color: ededed
```

A label is updated only when its `color` differs, when `description` is set in config
and differs from the live value, or when its name differs only by case: a config `Bug` renames
the live `bug` to `Bug`. An omitted `description` never triggers an update and never clears an
existing one. Listing one name twice (`bug` and `Bug`, say) is a load error.

## Collaborators

Direct collaborators and their permission level, matched by `username`.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `username` | string | **required** | Match key |
| `permission` | `pull` \| `triage` \| `push` \| `maintain` \| `admin` | `push` | |

```yaml
collaborators:
  - username: octocat
    permission: admin
```

:::note
Only **direct** collaborators (GitHub affiliation `direct`) can be removed. Access
inherited from an organization or a team is never touched, so this section can't
accidentally revoke org-level access.

By default (`collaborators_mode: add-only`) a direct collaborator this section doesn't list
is also left alone — see [Add-only sections](#add-only-sections-and-their-modes).
:::

GitHub's legacy permission field collapses `maintain` into `write` and `triage` into
`read`, which would never converge as those roles; the manager instead reads each
collaborator's granular `role_name` and maps only `read`/`write` back to `pull`/`push`
(`triage`, `maintain`, and `admin` are reported verbatim), so a config declaring `triage` or
`maintain` reconciles correctly instead of endlessly re-applying.

Usernames match case-insensitively, as they do on GitHub, and so do team slugs under `teams:`:
`Alice` in config is the live `alice`, an override through `extends:` replaces the entry whatever
its case, and listing one person twice is a load error.

:::caution[Personal-account repositories don't have per-collaborator permissions]
GitHub documents the add-collaborator `permission` value as valid only on organization-owned
repositories. On a personal repo, don't expect a declared level such as `pull` to hold.
:::

## Teams

Team → repository permission grants, matched by team `slug`. Each entry grants one team a
permission on the repo.

Org-only: teams exist only in an organization. `validate` can't tell which repos are personal,
so a `teams:` section on a personal-account repo is caught at `plan` time as a `! [teams]` line
for that repo: `plan` exits non-zero and `apply` skips that repo, while every other repo still
applies. Keep `teams:` out of shared bases that configs listing personal repos inherit.

Add-only by default: a team grant present on the repo but absent from config is left alone.
Set `teams_mode: authoritative` to revoke it — under which `teams: []` revokes every team's
grant on the repo. Omitting the section entirely leaves team access unmanaged either way.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `slug` | string | **required** | Match key (the team's URL slug); letters, digits, `-`, `_` and `.`, not starting with `.` |
| `permission` | `pull` \| `triage` \| `push` \| `maintain` \| `admin` | `push` | |

```yaml
teams:
  - slug: platform
    permission: maintain
  - slug: security
    permission: admin
```

Slugs match case-insensitively, as on GitHub, and listing one team twice is a load error. A slug
containing `_` or `.` is valid here, but an environment `Team` reviewer uses the stricter login
charset (letters, digits, internal hyphens), so such a team can be granted access but can't be
named as a [reviewer](/repo-management/config/environments/).

## CODEOWNERS

Manages the single `.github/CODEOWNERS` file via the Contents API, matched by `pattern`. The
rendered file carries a header comment on the first line — by default
`# managed by nivintw/repo-management; use caution before editing manually`, overridable with
`codeowners_header`.

Authoritative: declaring `codeowners:` makes the file exactly the rendered entries;
`codeowners: []` is the authoritative "no owners" state and *deletes* the file if present;
omitting the section leaves CODEOWNERS unmanaged. Owners are passed through verbatim (GitHub
validates them).

`codeowners_header` sits alongside `codeowners` (not inside an entry): it's the header comment
text, given without a leading `#` (rendered as a `# `-prefixed line). It only appears when
`codeowners` writes a file, so it's inert when the section is unset or authoritative-empty.

The file is written as a direct commit to the default branch. A ruleset that requires pull
requests on that branch rejects the write unless the token's actor can bypass it. That failure
costs only the CODEOWNERS change: the repo's other sections still apply, and the run exits
non-zero naming the repo.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `pattern` | string | **required** | Match key; a path pattern like `*` or `/docs/` |
| `owners` | list[string] | **required** (≥1) | `@user`, `@org/team`, or email |
| `codeowners_header` | string | `managed by nivintw/repo-management; use caution before editing manually` | Top-of-file comment text (top-level, sibling to `codeowners`); rendered with a leading `# ` |

```yaml
codeowners_header: "owned by @acme/platform; edit via repo-management config, not by hand"
codeowners:
  - pattern: "*"
    owners: ["@acme/platform"]
  - pattern: "/docs/"
    owners: ["@acme/docs-team", "docs@example.com"]
```

## Webhooks

Repository webhooks. GitHub allows several hooks on one URL as long as their events don't
overlap, so a hook is identified by its `url` plus its `events`:

- **Several entries may share a URL** if their events don't overlap. `*` (every event)
  overlaps everything. Overlapping entries on one URL are a load error.
- **An entry matches the live hook on its URL whose events overlap its own.** Adding or
  removing an event while some overlap remains updates that hook in place. Changing to events
  that don't overlap the live hook's is a different hook: it's created, and the old one is
  left alone.
- **An `absent: true` entry deletes the live hooks on its URL whose events overlap its
  `events`**, and leaves the others. It must list `events`; use `["*"]` to delete every hook
  on the URL.
- **Ambiguity is a problem, not a guess.** A present entry whose events overlap two live hooks,
  or a live hook that two entries both overlap, plans a `!` line: `plan` exits non-zero and `apply`
  skips that repo until the hooks' events are split so each entry matches one hook.

The URL match is on the exact string, with no normalisation: a trailing slash or a different
host case is a different URL. Copy it from the live hook, especially for an `absent: true`
entry, which otherwise matches nothing and leaves the hook in place without a plan line. To
retire a hook across the fleet, see the [recipe](/repo-management/config/secrets-and-variables/#recipes).

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `url` | string | **required** | Identifies the hook, together with `events` |
| `events` | list[string] | `[push]` | Must be non-empty; required on an `absent` entry; `["*"]` is every event |
| `active` | bool | `true` | |
| `content_type` | `json` \| `form` | `json` | |
| `insecure_ssl` | bool | `false` | |
| `secret_from_env` | string | unset | Env var holding the webhook secret |
| `absent` | bool | `false` | `true` deletes the live hooks on `url` whose events overlap `events`; other fields are ignored |

```yaml
webhooks:
  - url: https://example.com/hooks/ci
    events: [push, pull_request]
    secret_from_env: CI_WEBHOOK_SECRET
```

Hooks are [managed per item](#deleting-one-item-with-absent-true): a hook
that no entry matches is never touched. Changing a listed hook's `url`, or changing its
`events` to ones that don't overlap the old, therefore creates a new hook and leaves the old one
in place; list the old one with `absent: true` (and its events) to remove it.

:::note
A webhook with a secret is re-sent on *every* apply, whether or not anything else
changed — the GitHub API never returns a webhook's existing secret, so there's no value
to diff against. Plans show it as `(set)` rather than printing it. So a repo with such a
hook always plans a `~` line for it and never reports `✓ in sync`, and every `apply`
needs its `secret_from_env` variable set — without it, `apply` skips that repo, writes
nothing to it, and exits non-zero.
:::

## GitHub Pages

GitHub Pages configuration. Omitting `pages:` entirely leaves it unmanaged; declaring it
with `enabled: false` disables Pages if it's currently on. A failed Pages read — including
one refused because the token lacks the Pages permission — becomes a `! [pages]` line for that
repo: its other sections still plan, `plan` exits non-zero, and `apply` skips the repo.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `enabled` | bool | `true` | Set `false` to disable an existing Pages site |
| `build_type` | `legacy` \| `workflow` | **required** when enabled | |
| `source.branch` | string | **required** if `source` is set | Must be non-empty; a `source` belongs only to a `legacy` build (see note) |
| `source.path` | `/` \| `/docs` | `/` | |
| `cname` | string | unmanaged | Custom domain |
| `https_enforced` | bool | unmanaged | |

```yaml
pages:
  build_type: legacy
  source: {branch: main, path: "/docs"}
  https_enforced: true
```

`build_type` is required whenever `enabled` is true (the default) — a config error at load
time, not a deferred API rejection, if it's left out.

:::note
Build type and source must cohere, enforced at config load: a `legacy` build *requires* a
`source`, and a `workflow` build must *not* carry a `source` (either mismatch is a
config-load error). When a `source` is present, `source.branch` must be non-empty.
:::

:::note
GitHub's create-Pages-site endpoint only accepts `build_type`/`source` —
`cname`/`https_enforced` are update-only. Creating a new site with those already set
takes a create call followed immediately by an update call, both inside one planned
change.
:::

## Composing with extends

A config can `extends:` one or more base files:

```yaml
extends: ../base/org-defaults.yaml
# or
extends:
  - ../base/org-defaults.yaml
  - ../base/security-baseline.yaml
```

Paths are relative to the file that declares them, and `extends:` is recursive — a base can
itself extend another base. Bases merge underneath the file that extends them, in list
order, and the extending file's own content merges on top of all of them last.

Merge rules:

- **Nearest layer wins.** For every key, the layer closest to the final file takes precedence,
  and it may override anything, including restoring an item a base marked `absent: true`.
- **Scalars** (strings, bools, individual `settings`/`actions` fields): the override wins
  outright.
- **Mappings merge key by key** (`settings`, `actions`, `security`, `pages`, and the mappings
  nested in them, such as `pages.source` or `actions.selected_actions`). An inherited key
  survives unless the child sets it, so to drop one, set it to `null`. Switching `pages` from
  `legacy` to `workflow` needs `source: null`, and switching from `private` to `visibility`
  needs `private: null`; otherwise the merged mapping fails validation.
- **Keyed lists** — `rulesets`, `labels`, `secrets`, `variables`, and `environments` by
  `name`; `collaborators` by `username`; `teams` by `slug`; `codeowners` by `pattern`;
  `webhooks` by `url` plus overlapping `events`; `deploy_keys` by `key`; `autolinks` by
  `key_prefix` — merge
  item-by-item: an override item sharing a base item's
  key *replaces* that item in place (keeping its position), and an override item with a new
  key is appended. A webhook entry whose events overlap several base entries on its URL
  replaces all of them: it takes the first one's place and the others are dropped. A present
  webhook entry that brings back only some of an inherited `absent` entry's events (a child
  restoring `[push]` under a base's `absent` `["*"]`) is a load error, since the base asks for
  all of them gone; list the events to delete explicitly in the absent entry instead. Keys
  compare the way GitHub does: secret and variable names ignoring case,
  collaborator logins, team slugs, label names and environment names ignoring case, deploy
  keys ignoring their comment.
- **`environments` merge field by field**, not whole. A child that sets only `wait_timer` keeps
  the base's reviewers, branch policy and the rest, and an environment's `secrets`/`variables`
  merge per item by name, like the top-level ones.
- **Other lists are replaced whole** by an override: `topics`, a webhook's `events`, an
  environment's `reviewers` and `deployment_branch_policy.patterns`, and
  `selected_actions.patterns_allowed`.
- **An override can't empty or trim a list it inherits.** Lists merge by key, so a child's
  `labels: []` or `codeowners: []` keeps every inherited entry. Sections without `absent`
  (`codeowners`, `collaborators`, `teams`, `deploy_keys`, `environments`) can't drop a single
  inherited item. The only opt-out is `<section>: null`, which un-manages the
  whole section for that config. `secrets`, `variables`, `webhooks`, `labels`, `autolinks` and
  `rulesets` (and an environment's own secrets/variables) can drop one inherited item with
  `absent: true`.
- **Duplicates are checked within each file's own list**, not across layers: the same key in a
  base and a child is an override. Twice in one list is an error in every keyed section except
  `codeowners`, which doesn't check: under `extends:` the later duplicate silently wins, and in
  a standalone file both lines are written to the file.

With `extends: [A, B]`, the layers stack like this, and the nearest one wins for each key:

```text
child.yaml   secrets: gist_pat  absent: true     <- nearest, wins
B.yaml       (merged over A, in list order)
A.yaml       secrets: GIST_PAT  value_from_env   <- furthest
result       GIST_PAT is absent (deleted wherever it exists)
```

To opt a child out of an item its base declares:

- **A secret, variable, webhook, label, autolink or ruleset:** list the same key in the child
  with `absent: true` (for a webhook, its `url` and overlapping `events`). It replaces the
  inherited entry whole, so that repo's apply deletes the item if it exists.
- **Anything else** (a CODEOWNERS entry, collaborator, team, deploy key or environment): there
  is no per-item opt-out. Either set `<section>: null` in the child, which leaves the entire section
  unmanaged for that config, or move the item out of the shared base into the configs that
  want it.

:::note[Known limitation: diamonds]
With `extends: [A, B]` where both extend `C`, `C` is applied again after `A`, so `C`'s
values can override `A`'s.
:::

A circular `extends` chain (A extends B extends A) is detected and rejected as a config
error rather than looping forever.

This repo's own `config/` directory follows the [config directory](#the-config-directory)
rules. `config/base.yml` declares no `repos:`, so it's only the shared baseline that
`config/gha-public.yml` and `config/gha-private.yml` extend. `config/projects.yml` is the
separate board config read by the [`projects`](/repo-management/projects/) commands; it has no `repos:` either,
so `plan` and `apply` never apply it. `config/package.yml`
extends `gha-public.yml`, adds the `pypi` and `testpypi` OIDC Trusted Publishing environments
(inheriting `github-pages` and `copilot`), and manages `ddns`. `config/repo-management.yml`
extends `package.yml` (inheriting its environments without its `repos:`) and adds
`ROADMAP_PROJECT_TOKEN`:

```yaml
# config/package.yml (excerpt) — public PyPI package layer
extends: gha-public.yml

environments:
  - name: pypi
    deployment_branch_policy:
      custom_branch_policies: true
      protected_branches: false
      patterns:
        - {name: "v*", type: tag}
  - name: testpypi
    deployment_branch_policy:
      custom_branch_policies: true
      protected_branches: false
      patterns:
        - {name: "v*", type: tag}

repos:
  - nivintw/ddns
```

```yaml
# config/repo-management.yml
extends: package.yml

secrets:
  - {name: ROADMAP_PROJECT_TOKEN, value_from_env: ROADMAP_PROJECT_TOKEN}

repos:
  - nivintw/repo-management
```

:::caution
`extends:` reads local files by relative path with no sandboxing — treat a base file
with exactly the same scrutiny you'd give the config that includes it. It's a full peer
of the file that extends it, not an inert template.
:::

## Environment-sourced values

`value_from_env` (secrets, variables) and `secret_from_env` (webhooks) read from the
environment — not when the config is loaded and validated, so schema checks require no secrets
present. Each value is resolved **at the point it's consumed**, and that differs by kind
because `plan` and `apply` differ only in writes:

- **Secret values** — Actions secrets and webhook secrets — are write-only payload: never
  shown, never diffed (create/update/delete is decided by name presence and the re-push
  policy). So they're resolved only by `apply`, which checks every one a repo needs before its
  first write to that repo. A read-only `plan` shows
  every would-set / would-update / would-delete line **without any secret value present**, and
  never fails on a missing one.
- **Variable values** are shown in the plan and compared against the repo's current value to
  decide update-vs-no-op, so they're resolved at `plan` time. A variable whose value can't be
  resolved becomes a per-item error that still lets the rest of the plan print (see below) —
  it never aborts the whole diff. `apply` skips a repo with such an error and still applies
  every other repo.

:::caution
An env var that's **unset or empty** is a hard error, and the two are treated identically
on purpose: in GitHub Actions, `${{ secrets.X }}` for an unset secret expands to an empty
string rather than failing the expression, so a presence-only check would silently propagate
an empty value to every managed repo instead of failing loudly. **Where** that error
surfaces follows the resolution point above: for a **secret**, at `apply`, which skips that
repo with nothing written and exits non-zero naming it; for a **variable**, at `plan` — as a
`!` line that makes the plan exit non-zero while still printing every resolvable change, and
that `apply` then skips the repo for.
:::
