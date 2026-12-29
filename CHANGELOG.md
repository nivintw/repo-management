<!--
SPDX-FileCopyrightText: © 2026 Tyler Nivin
SPDX-License-Identifier: MIT
-->

# Changelog

<!-- release-please manages this file; new releases are prepended above the history below. -->

## [6.0.0](https://github.com/nivintw/repo-management/compare/v5.3.0...v6.0.0) (2026-12-29)


### ⚠ BREAKING CHANGES

* plan and apply now compare resolved per-repo configs against the git baseline (--base) by default and skip unchanged repos and sections. Pass --base <ref> (e.g. github.event.before on push) or --drift for full-fleet reconciliation and non-git directories.

### Features

* Diff resolved per-repo configs against git baseline by default ([49be57b](https://github.com/nivintw/repo-management/commit/49be57bc5aab00b3623bc4ee4a6356f808fb69a1))


### Bug Fixes

* Harden baseline git reading, duplicate validation, and workflow guards ([3929ed2](https://github.com/nivintw/repo-management/commit/3929ed2399f168e2fb2b31b04e35fd06b53a47d4))

## [5.3.0](https://github.com/nivintw/repo-management/compare/v5.2.0...v5.3.0) (2026-12-23)


### Features

* Detect renamed/duplicate repos in plan_repos and allow exempt bypass_mode ([1edd47d](https://github.com/nivintw/repo-management/commit/1edd47d9c57b0e181e493faa124f6d28232cbf98)), closes [#178](https://github.com/nivintw/repo-management/issues/178)

## [5.2.0](https://github.com/nivintw/repo-management/compare/v5.1.0...v5.2.0) (2026-12-23)


### Features

* Replace PyGithub with async httpx client, auto-create repos, and handle archived repos ([64e745c](https://github.com/nivintw/repo-management/commit/64e745cfb76c4ce3359ad9d43db75a53bfbfc1ce)), closes [#323](https://github.com/nivintw/repo-management/issues/323)


### Bug Fixes

* Require explicit visibility when creating missing repositories ([b76abf2](https://github.com/nivintw/repo-management/commit/b76abf20aaab5dc3c272d583f5d36345a20c9d45))
* Use full random jitter in exponential backoff ([7e90e40](https://github.com/nivintw/repo-management/commit/7e90e408960ebc44398429544e6bfde802838edc))

## [5.1.0](https://github.com/nivintw/repo-management/compare/v5.0.0...v5.1.0) (2026-12-20)


### Features

* **docs:** Migrate reusable docs workflow and site to Starlight + Bun ([92e4414](https://github.com/nivintw/repo-management/commit/92e4414be9d3209dc67e00bc84a305fd8f1fa7e1)), closes [#316](https://github.com/nivintw/repo-management/issues/316) [#161](https://github.com/nivintw/repo-management/issues/161)


### Bug Fixes

* **copier:** Use HTTPS _src_path for native Renovate copier lookup ([f847ae0](https://github.com/nivintw/repo-management/commit/f847ae049d10401a3192c67fe7f02f31d5d9ccad)), closes [#160](https://github.com/nivintw/repo-management/issues/160)

## [5.0.0](https://github.com/nivintw/repo-management/compare/v4.0.0...v5.0.0) (2026-12-01)


### ⚠ BREAKING CHANGES

* **cli:** plan, apply and validate no longer accept -c/--config; pass --config-dir (default config). Config files are all .yml: base.yaml and projects.yaml are now base.yml and projects.yml.

### Features

* **cli:** Find the config files and run every repo in one command ([d176cc1](https://github.com/nivintw/repo-management/commit/d176cc1050a168e98309fc9ef2def7a77c302ac1))
* **reconciler:** Isolate failures per repo and per manager ([79f0b6a](https://github.com/nivintw/repo-management/commit/79f0b6a998f30c7082074c788b7bfeddb5334c88))


### Bug Fixes

* **client:** Let fleet-fatal errors escape the repo fetch ([39f9a44](https://github.com/nivintw/repo-management/commit/39f9a44603909977772ff14a9e564fa57bd166cc))
* **client:** Wait out rate limits and transient failures instead of failing ([875064f](https://github.com/nivintw/repo-management/commit/875064fc156bd7d7c70220ed252697273dd44e46))
* **cli:** Report an interrupted apply and harden error output ([2485770](https://github.com/nivintw/repo-management/commit/24857701e5ea85f517fbedd8167584ef05bb102f))
* **cli:** Report the unfinished repo when an apply is interrupted ([165fd83](https://github.com/nivintw/repo-management/commit/165fd83d0e50583695c9509dd57015a138d7d615))
* **pages:** Report a failed Pages read like any other section ([c7720fc](https://github.com/nivintw/repo-management/commit/c7720fc5d389a03c6c68b9ffeb2f15085f82bc72))
* **reconciler:** Attempt every change independently at apply ([294e5fb](https://github.com/nivintw/repo-management/commit/294e5fb04c94a637cd0ef0208fd9b309fbc1a0d9))
* **reconciler:** Complete the fleet-fatal contract in preflight ([9052344](https://github.com/nivintw/repo-management/commit/905234466a14537fa1355e5e4c6f391f228cd3cd))
* **reconciler:** Isolate failed writes per domain, not per change ([f9dbafe](https://github.com/nivintw/repo-management/commit/f9dbafecd58824eacc40be5b7839ca7cf31b61dc))
* **reconciler:** Let fleet-fatal conditions escape apply, and escape repo names ([87f77c8](https://github.com/nivintw/repo-management/commit/87f77c8ed9a09b68525d9f3284959dc1e6c5de6b))
* **reconciler:** Plan repos on daemon workers so a stuck one never holds the run open ([b6ede16](https://github.com/nivintw/repo-management/commit/b6ede16a07e9d28e6a48407ec7732940935858e1))
* **reconciler:** Stop doubling the not-attempted label ([3329f7a](https://github.com/nivintw/repo-management/commit/3329f7a9fe8f89933930d243cf4726da86de00aa))
* **reconciler:** Surface a rejected token from any worker as soon as it happens ([af5a423](https://github.com/nivintw/repo-management/commit/af5a423264619a0b880506f7a884f6765d051767))
* Reject stray config files and stop catching the CLI's own exits ([bebf190](https://github.com/nivintw/repo-management/commit/bebf190600a9f3ac8df3dc112f9fcdbd5088f0ab))
* Stop treating a rate limit as a missing grant ([bbda867](https://github.com/nivintw/repo-management/commit/bbda8679d1702837b8aa337b3ac879aa7e622fdf))

## [4.0.0](https://github.com/nivintw/repo-management/compare/v3.0.0...v4.0.0) (2026-11-30)


### ⚠ BREAKING CHANGES

* unlisted labels, autolinks and rulesets are no longer deleted. Set labels_mode, autolinks_mode or rulesets_mode to authoritative to keep deleting them, or mark individual items

### Features

* Drop the add-only note from plan and apply ([f38c1a1](https://github.com/nivintw/repo-management/commit/f38c1a18901360d8507e6a7108661353ab0df98e)), closes [#282](https://github.com/nivintw/repo-management/issues/282)
* Manage labels, autolinks and rulesets per item ([8276852](https://github.com/nivintw/repo-management/commit/827685263fa03079e3fb09ced054c8651017d922)), closes [#282](https://github.com/nivintw/repo-management/issues/282)


### Bug Fixes

* Show the name when a label's case changes ([d956d77](https://github.com/nivintw/repo-management/commit/d956d778cb3f3dfc7e245c72241585b4d73f0ee3)), closes [#282](https://github.com/nivintw/repo-management/issues/282)

## [3.0.0](https://github.com/nivintw/repo-management/compare/v2.2.1...v3.0.0) (2026-11-30)


### ⚠ BREAKING CHANGES

* unlisted secrets, variables and webhooks are no longer deleted, and an empty list no longer deletes them all. Mark the ones to remove with `absent: true`.

### Features

* Manage secrets, variables and webhooks per item ([bd3baeb](https://github.com/nivintw/repo-management/commit/bd3baebb5fa0076b5d5eae83616516080bc6f828))


### Bug Fixes

* Report unresolvable ruleset bypass slugs as config errors ([afcda51](https://github.com/nivintw/repo-management/commit/afcda5121b35f2335e622ce44e58f425f389af65))

## [2.2.1](https://github.com/nivintw/repo-management/compare/v2.2.0...v2.2.1) (2026-11-19)


### Bug Fixes

* **renovate:** Give trivy its own group so its checksum refresh runs ([735b499](https://github.com/nivintw/repo-management/commit/735b499a6211dcfbac9c5ff007f482e93ed8d233))

## [2.2.0](https://github.com/nivintw/repo-management/compare/v2.1.1...v2.2.0) (2026-11-19)


### Features

* **renovate:** Track prek mise hook tools and the mise CLI pin ([5ba13e9](https://github.com/nivintw/repo-management/commit/5ba13e91f22b55b4a81ea5197171f5d7fb4ce1dd)), closes [#250](https://github.com/nivintw/repo-management/issues/250)

## [2.1.1](https://github.com/nivintw/repo-management/compare/v2.1.0...v2.1.1) (2026-11-14)


### Bug Fixes

* **renovate:** Group regex-manager pins by ecosystem too ([07e0bed](https://github.com/nivintw/repo-management/commit/07e0bed11927ca9f026bf423122187f64768cefe))

## [2.1.0](https://github.com/nivintw/repo-management/compare/v2.0.3...v2.1.0) (2026-11-14)


### Features

* **renovate:** Shared Renovate config and a reusable per-repo workflow ([e44c7b2](https://github.com/nivintw/repo-management/commit/e44c7b2e4ea54b359864490f1b1c04a8631cf9ff))


### Bug Fixes

* **renovate:** Address review of the shared config and reusable workflow ([15274fd](https://github.com/nivintw/repo-management/commit/15274fd5d7998cb0f98834e42420f83d84631900))

## [2.0.3](https://github.com/nivintw/repo-management/compare/v2.0.2...v2.0.3) (2026-11-14)


### Bug Fixes

* **renovate:** Hold bare commit-hash pin updates for a human ([963acbb](https://github.com/nivintw/repo-management/commit/963acbbb6ae7dca6ab6d5f5cf78ebbbe59ba49af))
* **renovate:** Hold the downstream docs.yml pin fleet-wide ([c926db1](https://github.com/nivintw/repo-management/commit/c926db18b4a6009db8b057a1644c5945d7db97a9))

## [2.0.2](https://github.com/nivintw/repo-management/compare/v2.0.1...v2.0.2) (2026-11-05)


### Bug Fixes

* **renovate:** Let the token write commit statuses ([d88a8e7](https://github.com/nivintw/repo-management/commit/d88a8e7c51c849e38f65b48e8587988dcfc2e5a0))

## [2.0.1](https://github.com/nivintw/repo-management/compare/v2.0.0...v2.0.1) (2026-11-05)


### Bug Fixes

* **publish:** Bump twine so the release build check passes ([e9fbcd9](https://github.com/nivintw/repo-management/commit/e9fbcd91881a89d1397ca9bbf214ff3a8a29744a))

## [2.0.0](https://github.com/nivintw/repo-management/compare/v1.15.0...v2.0.0) (2026-11-05)


### ⚠ BREAKING CHANGES

* **rulesets:** Rule fields now nest under `parameters`, and `required_checks` is now `required_status_checks`. The flat form fails at load. Omitting `parameters` stays valid where every field has a default, such as
* **config:** `collaborators`, `teams`, and `deploy_keys` no longer remove entries absent from config. A deployment relying on that pruning must now set `collaborators_mode`, `teams_mode`, or `deploy_keys_mode` to `authoritative` explicitly. Repositories are otherwise unaffected, and no other section changes.

### Features

* **config:** Make membership sections add-only by default ([a02c659](https://github.com/nivintw/repo-management/commit/a02c6594490a8ae00c41976f9b5d8cbf41382aee))
* **rulesets:** Use the GitHub API shape as the rule schema ([1bc8361](https://github.com/nivintw/repo-management/commit/1bc83611fd9fbe42cba06a221ac19953029a5ec9))


### Bug Fixes

* **cli:** Report blocking diagnostics as problems ([781213e](https://github.com/nivintw/repo-management/commit/781213ed32e577bf5299c7c1d48cebb8783298b5))
* **collaborators:** Stop treating public-repo read access as a grant ([d557606](https://github.com/nivintw/repo-management/commit/d5576062b1fadb0ff053414dc0f532ec824cf940))
* **config:** Close the review findings on add-only membership ([ea288ec](https://github.com/nivintw/repo-management/commit/ea288ec38d80f538ad691ec2b07aa3399ecf4ff9))
* **config:** Declare the labels that automation and dry-dock rely on ([dcf4db5](https://github.com/nivintw/repo-management/commit/dcf4db5d8878f8e1e4e85c70590af3966586fcfa))
* **config:** Reject duplicate entries that merging would hide ([d4bd712](https://github.com/nivintw/repo-management/commit/d4bd712425bd237d525e39f0aa2c89ff2fe7bfde))
* **config:** Treat logins and team slugs as case-insensitive ([106f4c1](https://github.com/nivintw/repo-management/commit/106f4c176367dfafbd44ad97269bef6d6d4ec744))
* **labels:** Compare colors case-insensitively ([152c78a](https://github.com/nivintw/repo-management/commit/152c78a977395a79c53996b6c66b33c74d313210))
* **plan:** Show what differs in ruleset update lines ([0338200](https://github.com/nivintw/repo-management/commit/03382001a597e2357023e077fec8a8a9402a4ea7))
* **rulesets:** Compare the fork sync setting only where GitHub reports it ([60c7730](https://github.com/nivintw/repo-management/commit/60c7730de1964d9abb93f2bb5fbd4caa6ae075fc))
* **rulesets:** Count an unreported fork sync setting as false ([42b7d49](https://github.com/nivintw/repo-management/commit/42b7d49a3c32948fce985509f848deed808ad44c))
* **rulesets:** Flag the fork-sync setting on any non-fork ([3c4202d](https://github.com/nivintw/repo-management/commit/3c4202d7e849540ee8d42b870b3db569e96a9514))

## [1.15.0](https://github.com/nivintw/repo-management/compare/v1.14.0...v1.15.0) (2026-07-24)


### Features

* **actions:** manage fork-PR, external access, retention, and SHA-pinning ([cb8b4aa](https://github.com/nivintw/repo-management/commit/cb8b4aa338b2e46a863d0872f746346b3afad216))

## [1.14.0](https://github.com/nivintw/repo-management/compare/v1.13.0...v1.14.0) (2026-07-21)


### Features

* **codeowners:** add consumer-specifiable header comment ([9533e00](https://github.com/nivintw/repo-management/commit/9533e00dab14f7d547b07496eccdb6bd479d3bf7)), closes [#164](https://github.com/nivintw/repo-management/issues/164)
* **rulesets:** resolve a bypass actor id from a provided slug ([5e63b28](https://github.com/nivintw/repo-management/commit/5e63b2810c30285f7fa54b6ca036592f7995dd6b)), closes [#167](https://github.com/nivintw/repo-management/issues/167)


### Bug Fixes

* **rulesets:** harden bypass-actor slug resolution and codeowners header ([a4515ad](https://github.com/nivintw/repo-management/commit/a4515ad23f7af982c28c6c46d91dfb97a63778dd))

## [1.13.0](https://github.com/nivintw/repo-management/compare/v1.12.0...v1.13.0) (2026-07-20)


### Features

* **docs:** migrate reusable docs workflow to Astro/Starlight ([87373d9](https://github.com/nivintw/repo-management/commit/87373d97c2ff3108a27a38860886c6e4861ec315)), closes [#158](https://github.com/nivintw/repo-management/issues/158)


### Bug Fixes

* **ci:** pin docs workflow Node to full semver (22.12.0) ([8eb8bb9](https://github.com/nivintw/repo-management/commit/8eb8bb9e36cd01ccc1a3183e847321d26512c7bb))

## [1.12.0](https://github.com/nivintw/repo-management/compare/v1.11.1...v1.12.0) (2026-07-15)


### Features

* **projects:** create a title-addressed board when it doesn't exist ([cf1a066](https://github.com/nivintw/repo-management/commit/cf1a0669a872f1dc34a1d1e69df512f14c8bd5d2)), closes [#151](https://github.com/nivintw/repo-management/issues/151)


### Bug Fixes

* **projects:** fail loudly where a board can't reach its declared state ([9c6d06f](https://github.com/nivintw/repo-management/commit/9c6d06fdb05527a99e7b6c3af8c4f9a778c34c05)), closes [#151](https://github.com/nivintw/repo-management/issues/151)
* **projects:** gate a create's field writes before the first one lands ([687624b](https://github.com/nivintw/repo-management/commit/687624b22dfb2178574f7619c60e3f501b98d2e6)), closes [#151](https://github.com/nivintw/repo-management/issues/151)
* **projects:** ignore closed boards, and stop reading names as markup ([4e97174](https://github.com/nivintw/repo-management/commit/4e971743fd9366a33133e1e00767206fa9b4a1ba)), closes [#151](https://github.com/nivintw/repo-management/issues/151)

## [1.11.1](https://github.com/nivintw/repo-management/compare/v1.11.0...v1.11.1) (2026-07-14)


### Bug Fixes

* **apply:** preflight every write's payload so a missing secret aborts cleanly ([0b94273](https://github.com/nivintw/repo-management/commit/0b94273e8d5dea92c639285bb04b64287e34a5e8)), closes [#148](https://github.com/nivintw/repo-management/issues/148)
* **environments:** map a write-time unresolved variable to ConfigError ([f6f6255](https://github.com/nivintw/repo-management/commit/f6f6255061f0ea5470a6f5356b032835e6275d97)), closes [#148](https://github.com/nivintw/repo-management/issues/148)
* **secrets:** resolve values at consumption so plan never crashes on unset env ([bb9c4b6](https://github.com/nivintw/repo-management/commit/bb9c4b6e0225cc0f587503b11be4342aef0d46c2)), closes [#148](https://github.com/nivintw/repo-management/issues/148)

## [1.11.0](https://github.com/nivintw/repo-management/compare/v1.10.0...v1.11.0) (2026-07-09)


### Features

* **security:** enable the Dependabot security floor, dedup the Renovate seam ([1d6f83d](https://github.com/nivintw/repo-management/commit/1d6f83da5c18ea27f8c849da46dfc764ade5f8eb))

## [1.10.0](https://github.com/nivintw/repo-management/compare/v1.9.0...v1.10.0) (2026-07-09)


### Features

* **secrets:** re-push only when the source secret is newer than the target ([ad97a32](https://github.com/nivintw/repo-management/commit/ad97a32406d6f09993b136094b37c13ee7bce8c0)), closes [#141](https://github.com/nivintw/repo-management/issues/141)


### Bug Fixes

* **ci:** adopt the two-phase stranded-Release-PR query to stop the GraphQL node-limit crash ([1dd4306](https://github.com/nivintw/repo-management/commit/1dd430676f7c1a5347e963f756eb23599c4b42a2)), closes [#140](https://github.com/nivintw/repo-management/issues/140)
* **secrets:** read target updated_at via getattr so an undatable container degrades ([165b8be](https://github.com/nivintw/repo-management/commit/165b8be7690835763c3ee5bd849103e47a48f70f))


### Performance Improvements

* **secrets:** skip the source-timestamp read when no secret is env-sourced ([156fdad](https://github.com/nivintw/repo-management/commit/156fdad62e3b33f056aa3b3704e011c3871803fb))

## [1.9.0](https://github.com/nivintw/repo-management/compare/v1.8.0...v1.9.0) (2026-07-09)


### Features

* **projects:** Add ProjectsManager for declarative board schema ([d5e4f30](https://github.com/nivintw/repo-management/commit/d5e4f30dee3174f25bc15d303c01217101ac56eb))
* **projects:** Add roadmap status/reconcile/insights automations ([3b5a7a1](https://github.com/nivintw/repo-management/commit/3b5a7a1cd563cc10535607a9c4f51f1c199eed88))
* **projects:** Add roadmap status/reconcile/insights workflows ([5a4c863](https://github.com/nivintw/repo-management/commit/5a4c863bfb18f46cf1172bf8bee4ba3a5324628c))
* **projects:** Declare ROADMAP_PROJECT_TOKEN so apply-config won't prune it ([f315723](https://github.com/nivintw/repo-management/commit/f3157232d1be769ded1138cdabac5d70467d1da8))


### Bug Fixes

* **projects:** Address Copilot review — field-value/label truncation + wording ([9b16ab0](https://github.com/nivintw/repo-management/commit/9b16ab0610c6da1ddfd9ca11363c4eddf217b1b8))
* **projects:** Address Copilot round 2 — label ambiguity, mention safety, week date ([ddf1c90](https://github.com/nivintw/repo-management/commit/ddf1c9090e50b1b0c536077021888518b97d866c))
* **projects:** Address Copilot round 3 — doc ref, option casing, sweep concurrency ([e50d20e](https://github.com/nivintw/repo-management/commit/e50d20ea14cdffda89692ab692ca136fdaf98a55))
* **projects:** Correct token guidance — user boards need a classic project-scope PAT ([99f7888](https://github.com/nivintw/repo-management/commit/99f78885a42872679e2b5270ff6c9cd2f1a136f2))
* **projects:** Exclude archived items and fail loud on empty/misconfigured boards ([440034a](https://github.com/nivintw/repo-management/commit/440034a8e9e8f506f11b37ee4b1d104bef8e784f))
* **projects:** HTML-escape board titles/phase in the status update body ([6840503](https://github.com/nivintw/repo-management/commit/68405039648ba04cb79b09f7c366b3f1204ddb72))

## [1.8.0](https://github.com/nivintw/repo-management/compare/v1.7.7...v1.8.0) (2026-07-07)


### Features

* Expand the config surface — patterns, push rulesets, teams, CODEOWNERS ([f74a507](https://github.com/nivintw/repo-management/commit/f74a50715cef4119ebefb9c63ea112e1ee2ac1fb))


### Bug Fixes

* Harden deployment-branch-policy pattern handling (Copilot review) ([0a5676e](https://github.com/nivintw/repo-management/commit/0a5676eaa7bba67c89a1a2eab920431518580a30))

## [1.7.7](https://github.com/nivintw/repo-management/compare/v1.7.6...v1.7.7) (2026-07-06)


### Bug Fixes

* Harden and correct the stranded-Release-PR non-bot-commit guard ([5517914](https://github.com/nivintw/repo-management/commit/5517914d486de0266beca427c7c126f3fe9c638f))
* Restore labeled error message for an unreadable pin file ([ac83a75](https://github.com/nivintw/repo-management/commit/ac83a75be7943f67b26c04555dcc356d20252e6b))

## [1.7.6](https://github.com/nivintw/repo-management/compare/v1.7.5...v1.7.6) (2026-07-06)


### Bug Fixes

* Bump the stale docs.yml pin and cover it in the trigger paths ([fbad55a](https://github.com/nivintw/repo-management/commit/fbad55acddabd3387c717d66fc78d46c7be5d841)), closes [#118](https://github.com/nivintw/repo-management/issues/118)

## [1.7.5](https://github.com/nivintw/repo-management/compare/v1.7.4...v1.7.5) (2026-07-06)


### Bug Fixes

* Address review-pr findings on the copier update ([5381479](https://github.com/nivintw/repo-management/commit/53814792ac9f28bf400470f82a506d4ee34e138b))

## [1.7.4](https://github.com/nivintw/repo-management/compare/v1.7.3...v1.7.4) (2026-07-06)


### Bug Fixes

* Flip public repos to workflow-based Pages, fold ddns into package.yml ([3ffc57a](https://github.com/nivintw/repo-management/commit/3ffc57acbfd6af938fd87f42dccc3a2ceff6682a)), closes [#88](https://github.com/nivintw/repo-management/issues/88)

## [1.7.3](https://github.com/nivintw/repo-management/compare/v1.7.2...v1.7.3) (2026-07-06)


### Bug Fixes

* Request pages permission when minting the CI App token ([93dc546](https://github.com/nivintw/repo-management/commit/93dc5469da47f745ba44b9ea48bdd6014feb29f9)), closes [#106](https://github.com/nivintw/repo-management/issues/106)

## [1.7.2](https://github.com/nivintw/repo-management/compare/v1.7.1...v1.7.2) (2026-07-06)


### Bug Fixes

* Use full ref path for the release-tag ruleset's pattern ([e269830](https://github.com/nivintw/repo-management/commit/e2698304c4ef4f42e177826c274b070798854bf0)), closes [#103](https://github.com/nivintw/repo-management/issues/103)

## [1.7.1](https://github.com/nivintw/repo-management/compare/v1.7.0...v1.7.1) (2026-07-06)


### Bug Fixes

* Flip repo-management's GitHub Pages source to Actions-based builds ([70aef90](https://github.com/nivintw/repo-management/commit/70aef903b761ce2381d36600f776d5d398ffdf8a)), closes [#87](https://github.com/nivintw/repo-management/issues/87)

## [1.7.0](https://github.com/nivintw/repo-management/compare/v1.6.1...v1.7.0) (2026-07-06)


### Features

* Declare workflow-based Pages config, pin docs-site's caller SHA ([8c671ba](https://github.com/nivintw/repo-management/commit/8c671ba045e1bc68f89742234f605f54ef0bb902)), closes [#87](https://github.com/nivintw/repo-management/issues/87)


### Bug Fixes

* Defer the pages: config flip out of this PR to avoid a deploy race ([7f7f1af](https://github.com/nivintw/repo-management/commit/7f7f1afe37838c9a83785880f9a6674641de8e3b)), closes [#87](https://github.com/nivintw/repo-management/issues/87)
* Exclude not-yet-live doc-site links from lychee ([b8bed15](https://github.com/nivintw/repo-management/commit/b8bed15c3b8cd0865de267b327809cf69a99a6fb)), closes [#87](https://github.com/nivintw/repo-management/issues/87)
* Rename docs/index.html -&gt; legacy-index.html, keep legacy site self-consistent ([4635e48](https://github.com/nivintw/repo-management/commit/4635e488ee23ae1a040fd2842af87ff175e1e3f1)), closes [#87](https://github.com/nivintw/repo-management/issues/87)
* Watch overrides/** in docs-site.yml's push trigger ([0642f4b](https://github.com/nivintw/repo-management/commit/0642f4bc5162f796664a1bb96d70ce4b7af5f4ac)), closes [#87](https://github.com/nivintw/repo-management/issues/87)

## [1.6.1](https://github.com/nivintw/repo-management/compare/v1.6.0...v1.6.1) (2026-07-06)


### Bug Fixes

* Reconcile stale references and comments from review ([3b10fcd](https://github.com/nivintw/repo-management/commit/3b10fcdc04353e3f1d3a914872606eadf5e623ed)), closes [#91](https://github.com/nivintw/repo-management/issues/91)

## [1.6.0](https://github.com/nivintw/repo-management/compare/v1.5.0...v1.6.0) (2026-07-05)


### Features

* Add reusable MkDocs Material docs-build-and-deploy workflow ([fef7f1f](https://github.com/nivintw/repo-management/commit/fef7f1f035ad5a18fb01cbfce7e06a4109f146c6)), closes [#86](https://github.com/nivintw/repo-management/issues/86)


### Bug Fixes

* Address review findings on the reusable docs workflow ([5994058](https://github.com/nivintw/repo-management/commit/599405831fddc2f956d64169ba662787733c3f30))

## [1.5.0](https://github.com/nivintw/repo-management/compare/v1.4.1...v1.5.0) (2026-07-04)


### Features

* Close the settings-coverage audit and speed up Renovate cadence ([4f4a26b](https://github.com/nivintw/repo-management/commit/4f4a26b0733a616c868b6c5dd354e5bf3318eefe))


### Bug Fixes

* Address review-pr findings on the new managers ([8fa53e4](https://github.com/nivintw/repo-management/commit/8fa53e49a48c0a3745edf3a3605e4941265d953c))
* Don't resend or display an in-sync security_and_analysis field ([821d8d4](https://github.com/nivintw/repo-management/commit/821d8d4376075aa12a984e9af1a7f46122ce602f))
* Enforce the merge-commit title/message pairing GitHub's API requires ([46014c7](https://github.com/nivintw/repo-management/commit/46014c7da4d827c8efe47c4c178e272a85a7e5c5))
* Merge deploy_keys by the same normalized identity the manager diffs by ([ae2ac60](https://github.com/nivintw/repo-management/commit/ae2ac60290116cc5006f30d808faedb07601a425))
* Reject autolink url_template missing the &lt;num&gt; placeholder ([956f7e9](https://github.com/nivintw/repo-management/commit/956f7e933ac0b6835ec43b4d175e88c594ba2a7d))

## [1.4.1](https://github.com/nivintw/repo-management/compare/v1.4.0...v1.4.1) (2026-07-04)


### Bug Fixes

* Require a longer release age for credential-receiving actions ([4cac927](https://github.com/nivintw/repo-management/commit/4cac9278abf03ed65abbe71234f2e57a83a4e751)), closes [#77](https://github.com/nivintw/repo-management/issues/77)

## [1.4.0](https://github.com/nivintw/repo-management/compare/v1.3.0...v1.4.0) (2026-07-04)


### Features

* Add Actions permissions manager and v* tag ruleset ([c14ae9b](https://github.com/nivintw/repo-management/commit/c14ae9b0ff04a4dac6ce5e1973db73c59458e199))


### Bug Fixes

* Address Copilot review on PR [#79](https://github.com/nivintw/repo-management/issues/79) ([6390992](https://github.com/nivintw/repo-management/commit/639099230daebed91e8c62ea3a7f982dc213eff1))
* Enforce ActionsConfig invariant and add tag-ruleset admin bypass ([890d15f](https://github.com/nivintw/repo-management/commit/890d15f982d62a45e8bc89dd611dc3b033b355e8))

## [1.3.0](https://github.com/nivintw/repo-management/compare/v1.2.2...v1.3.0) (2026-07-03)


### Features

* Add a documentation site (GitHub Pages, docs/) ([1d26452](https://github.com/nivintw/repo-management/commit/1d26452fc6b1f6656706ef16a7fd6770b3f4d16f)), closes [#74](https://github.com/nivintw/repo-management/issues/74)
* Automerge non-major dependency PRs fleet-wide ([535d7dd](https://github.com/nivintw/repo-management/commit/535d7dd0423bfb5588ee1ba8e8d52ab5577a2bf6)), closes [#69](https://github.com/nivintw/repo-management/issues/69)
* Manage the Actions workflow-approval permission in settings ([6782e00](https://github.com/nivintw/repo-management/commit/6782e00dfff27203d94f5c302377fa98ea967937)), closes [#70](https://github.com/nivintw/repo-management/issues/70)


### Bug Fixes

* Address Copilot review on PR [#75](https://github.com/nivintw/repo-management/issues/75) ([cc883ac](https://github.com/nivintw/repo-management/commit/cc883ac1c17fa66de6fabb33f5dc2666e2473ea4))
* Address review-battery findings ([5483ec5](https://github.com/nivintw/repo-management/commit/5483ec5b6885a428eae287396625188a3afa4dd8))
* Make the README stand alone as the PyPI long description ([60df255](https://github.com/nivintw/repo-management/commit/60df255f30b5e6e62f90a391470e7be937d095bb)), closes [#74](https://github.com/nivintw/repo-management/issues/74)

## [1.2.2](https://github.com/nivintw/repo-management/compare/v1.2.1...v1.2.2) (2026-07-03)


### Bug Fixes

* Address review findings in the publish pipeline ([fdf107e](https://github.com/nivintw/repo-management/commit/fdf107e8e5f2f4471acde83a1a9a12e2e9714c8e))
* Rehearse releases on TestPyPI before publishing to PyPI ([9d43561](https://github.com/nivintw/repo-management/commit/9d43561b587df2d80d6b7db0439ec2989ca3b37f))

## [1.2.1](https://github.com/nivintw/repo-management/compare/v1.2.0...v1.2.1) (2026-06-29)


### Bug Fixes

* Arm the binary-checksum tamper gate in the central Renovate runner ([6bb3c15](https://github.com/nivintw/repo-management/commit/6bb3c154126db8987c89c98f9f9b5cff556c25ca)), closes [#48](https://github.com/nivintw/repo-management/issues/48)

## [1.2.0](https://github.com/nivintw/repo-management/compare/v1.1.0...v1.2.0) (2026-06-29)


### Features

* Add central self-hosted Renovate runner for the fleet ([73d69da](https://github.com/nivintw/repo-management/commit/73d69da44c81174b397281cbfabfdf594574af60)), closes [#42](https://github.com/nivintw/repo-management/issues/42)


### Bug Fixes

* Gate Renovate dry-run on workflow_dispatch event explicitly ([38750de](https://github.com/nivintw/repo-management/commit/38750deaff30df3596a1ab0890ab894fc5dd2326))
* Reject multi-owner fleets in list-repos --format names ([a1526c8](https://github.com/nivintw/repo-management/commit/a1526c84c422267b73219e5e9ab45ae9ff712939))

## [1.1.0](https://github.com/nivintw/repo-management/compare/v1.0.3...v1.1.0) (2026-06-28)


### Features

* Preview config plans on pull requests ([722f345](https://github.com/nivintw/repo-management/commit/722f3458a359058a1f659560959b833ea3dde514)), closes [#35](https://github.com/nivintw/repo-management/issues/35)
* Skip already-present secrets on apply, add --force-secrets ([df7f54b](https://github.com/nivintw/repo-management/commit/df7f54b4bfc0303798f44575901c1f0776c643c9)), closes [#37](https://github.com/nivintw/repo-management/issues/37)


### Bug Fixes

* Allowlist release-please's autorelease labels fleet-wide ([3d726d4](https://github.com/nivintw/repo-management/commit/3d726d47eb4844f44cbf7ed7b0cf59857588649b))
* Give the plan token write-level admin so the preview is accurate ([5298ae2](https://github.com/nivintw/repo-management/commit/5298ae28a10292cb286f6f7ab0607d36d91fc0ab))
* Manage ddns credentials via the package layer ([f85945f](https://github.com/nivintw/repo-management/commit/f85945f4c3f55c8423f440c44f6f736b3fe1a349)), closes [#22](https://github.com/nivintw/repo-management/issues/22)

## [1.0.3](https://github.com/nivintw/repo-management/compare/v1.0.2...v1.0.3) (2026-06-28)


### Bug Fixes

* Reject empty env values so unset secrets fail fast ([0516e04](https://github.com/nivintw/repo-management/commit/0516e04cac87e097485b94f5a24baea00b36161f))
* Track the scaffold repo's rename to copier-batteries-included-template ([4088e44](https://github.com/nivintw/repo-management/commit/4088e447c822608302bd0ff1f327c3fa84042eea)), closes [#29](https://github.com/nivintw/repo-management/issues/29)

## [1.0.2](https://github.com/nivintw/repo-management/compare/v1.0.1...v1.0.2) (2026-06-28)


### Bug Fixes

* Track the scaffold repo's rename to copier-batteries-included-template ([4088e44](https://github.com/nivintw/repo-management/commit/4088e447c822608302bd0ff1f327c3fa84042eea)), closes [#29](https://github.com/nivintw/repo-management/issues/29)

## [1.0.1](https://github.com/nivintw/repo-management/compare/v1.0.0...v1.0.1) (2026-06-28)


### Bug Fixes

* Reject empty env values so unset secrets fail fast ([0516e04](https://github.com/nivintw/repo-management/commit/0516e04cac87e097485b94f5a24baea00b36161f))

## v1.0.0 (2026-06-26)

### Features

- manage Actions variables + dogfood repo config with apply-on-main
- manage GitHub Actions variables
- rulesets + shared/extendable config, with authoritative sections
- make every declared config section authoritative
- replace branch protection with rulesets and shared/extendable config
- YAML-driven GitHub repository manager
- add YAML-driven GitHub repository manager

### Bug Fixes

- make ruleset diffing idempotent against server-supplied fields
- correct reconciliation bugs found in review

### Code Refactoring

- derive ruleset serialization from pydantic model_dump
- batch settings edits and unify manager conventions

### Continuous Integration

- apply repo config on main and add the fleet config
- authenticate the CI App via the CI_CLIENT_ID variable

### Documentation

- document secret and branch-protection limitations
