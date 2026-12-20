---
title: "Deploy keys and autolinks"
description: "Deploy keys and autolink references."
---

<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

Grouped together because both share the same reconciliation quirk: GitHub's REST API has no
update endpoint for either resource, so a config change that would otherwise be a single
in-place update is instead planned as a delete of the stale item paired with a create of the
new one.

## deploy_keys

Deploy keys, matched by `key` content (not `title` — GitHub allows duplicate titles, but key
content is the real identity).

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `title` | string | **required** | |
| `key` | string | **required** | The public key content; match key |
| `read_only` | bool | `true` | |

```yaml
deploy_keys:
  - title: ci-deploy
    key: "ssh-ed25519 AAAAC3Nza... ci@example"
    read_only: true
```

Matching normalizes each key to just its algorithm and base64 body, dropping any trailing
`ssh-keygen`-style comment and ambient whitespace a YAML block scalar can introduce — so a
key that's unchanged except for its comment isn't planned as a spurious delete+recreate. The
same normalizer governs the `extends:` keyed-list merge for this section, so two entries
differing only by comment/whitespace can't survive a merge as if they were different keys. Listing the same key twice in one file is a load error.

:::caution
Changing `title` or `read_only` for the same key content is planned as a **delete of the
old key paired with a create of the new one**, not a single in-place update — GitHub's
deploy-key API has no update endpoint. The delete runs first, since GitHub won't hold the
same key twice. If the delete is rejected the old key stays (and the create fails too); if
the create is rejected after the delete succeeded, the key is gone and the run exits
non-zero until the next `apply` recreates it.
:::

### deploy_keys_mode

`deploy_keys` is one of the [add-only](/repo-management/config/#add-only-sections-and-their-modes)
sections. By default a key present on the repo but **not listed** here is left alone; set
`deploy_keys_mode: authoritative` to delete unlisted keys instead. Deploy keys grant access, so
they take no `absent: true`: under add-only, rotating a key leaves the old one live until you
delete it in GitHub (see [Revoking access](/repo-management/config/#revoking-access)).

```yaml
deploy_keys:
  - {title: ci-deploy, key: "ssh-ed25519 AAAAC3Nza... ci@example"}
deploy_keys_mode: authoritative   # default: add-only
```

:::note[The mode does not affect the delete+create pair above]
Here two different things both look like a delete. `add-only` suppresses only the pruning
of **unlisted** keys. A key you *do* list whose `title` or
`read_only` drifted is still reconciled — and, since there's no update endpoint, that
reconciliation *is* a delete plus a create. Suppressing that too would leave a listed key
permanently unable to reach its declared state, with no error to tell you.
:::

## autolinks

Autolink references, matched by `key_prefix` — a prefix like `TICKET-` in commit messages
and PR text is turned into a link using `url_template`.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `key_prefix` | string | **required** | Match key |
| `url_template` | string | **required** unless `absent` | Must contain `<num>` |
| `is_alphanumeric` | bool | `true` | Whether the reference may include letters, not just digits |
| `absent` | bool | `false` | `true` deletes the autolink if it exists; every other field is ignored |

```yaml
autolinks:
  - key_prefix: "TICKET-"
    url_template: "https://example.atlassian.net/browse/TICKET-<num>"
```

:::caution
Like deploy keys, GitHub's autolinks API has no update endpoint — a changed
`url_template`/`is_alphanumeric` for an existing `key_prefix` is a delete-and-recreate,
not an in-place update. As with deploy keys the delete runs first, so a rejected create
leaves the prefix unlinked until the next `apply`.
:::

### autolinks_mode

`autolinks` is [add-only](/repo-management/config/#add-only-sections-and-their-modes) by default too: an
autolink on the repo whose `key_prefix` isn't listed is left alone. Set
`autolinks_mode: authoritative` to delete unlisted autolinks instead, or list one with
`absent: true` to delete just that one; an absent entry needs no `url_template`. Listing one
`key_prefix` twice is a load error.

```yaml
autolinks:
  - key_prefix: "TICKET-"
    url_template: "https://example.atlassian.net/browse/TICKET-<num>"
  - key_prefix: "OLD-"
    absent: true
```

As with deploy keys, the mode only decides what happens to **unlisted** autolinks: a listed one
whose `url_template` or `is_alphanumeric` changed is still replaced by a delete plus a create
under either mode.
