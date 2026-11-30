<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

<!-- Shared content fragment, included via pymdownx.snippets (`--8<-- "install.md"`) from
     any docs page that needs install instructions, so they can't drift between copies
     (nivintw/repo-management#96).

     No inline SPDX header when markdown is frontmatter-first: markdown is then licensed via
     REUSE.toml's `**/*.md` annotation (see .config/licenserc.toml), and a line-1 header here
     would both defeat that convention and — since this fragment is spliced INTO other pages —
     inject the comment wherever it's included. When markdown is not frontmatter-first, hawkeye
     headers markdown inline, so the header above is present to satisfy that. -->

```bash
uv tool install repo-management    # or: pip install repo-management
```

Requires Python 3.14+. Commands that talk to GitHub need a token, read from `$GITHUB_TOKEN`
(or `--token`) and scoped for whatever you manage; see
[permissions by section](cli.md#permissions-by-section). `validate` and `list-repos` need none.
