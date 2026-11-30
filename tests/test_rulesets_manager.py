# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the rulesets manager."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from github import GithubException

from repo_management.changes import Action, Change
from repo_management.config import ConfigError, SharedConfig
from repo_management.managers.rulesets import RulesetsManager, _BypassActorResolver, _satisfied
from repo_management.ruleset import Ruleset

URL = "https://api.github.com/repos/o/r"


def make_resolver_repo(routes: dict[str, Any], org: str = "o") -> MagicMock:
    """A mock repo whose requester answers ``_BypassActorResolver`` lookups by exact path.

    ``routes`` maps a request path (``/apps/x``, ``/orgs/o/teams/t``, …) to the JSON body to
    return; an unrouted path raises a 404 GithubException, mirroring the real API.
    """
    repo = MagicMock()
    repo.owner.login = org

    def request(verb: str, url: str, **_kwargs: object) -> tuple[dict, Any]:
        if verb == "GET" and url in routes:
            return ({}, routes[url])
        raise GithubException(404, {"message": "Not Found"}, None)

    repo.requester.requestJsonAndCheck.side_effect = request
    return repo


def make_repo(list_data: list[dict[str, Any]], get_data: dict[str, Any] | None = None) -> MagicMock:
    """Build a mock repo whose requester answers list/get and records writes."""
    repo = MagicMock()
    repo.url = URL
    repo.fork = False

    def request(verb: str, url: str, **_kwargs: object) -> tuple[dict, Any]:
        if verb == "GET" and url.split("?", maxsplit=1)[0] == f"{URL}/rulesets":
            return ({}, list_data)
        if verb == "GET" and url.startswith(f"{URL}/rulesets/"):
            return ({}, get_data)
        return ({}, {})  # POST / PUT / DELETE

    repo.requester.requestJsonAndCheck.side_effect = request
    return repo


def _status_checks(*contexts: str) -> dict[str, Any]:
    return {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": list(contexts)},
    }


def ruleset(**overrides: object) -> Ruleset:
    """A simple desired ruleset for tests."""
    data: dict[str, Any] = {
        "name": "main",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [{"type": "required_linear_history"}],
    }
    data.update(overrides)
    return Ruleset.model_validate(data)


def test_no_rulesets_is_noop() -> None:
    """A config without a rulesets section yields no changes."""
    repo = make_repo([])
    assert RulesetsManager().plan(repo, SharedConfig()) == []
    repo.requester.requestJsonAndCheck.assert_not_called()


def test_new_ruleset_is_created() -> None:
    """A ruleset absent on the repo yields a CREATE that POSTs the body."""
    repo = make_repo([])
    desired = SharedConfig(rulesets=[ruleset()])

    changes = RulesetsManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "ruleset:main"
    assert change.before is None
    change.apply()
    repo.requester.requestJsonAndCheck.assert_any_call(
        "POST",
        f"{URL}/rulesets",
        input=ruleset().to_api(),
    )


def test_matching_ruleset_is_skipped() -> None:
    """A live ruleset matching the desired spec yields no change."""
    desired = ruleset()
    current = {"id": 1, "source": "Repository", **desired.to_api()}
    repo = make_repo([{"id": 1, "name": "main"}], current)

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_param_order_does_not_cause_diff() -> None:
    """List ordering inside rule parameters doesn't spuriously trigger an update."""
    desired = ruleset(rules=[_status_checks("a", "b")])
    current_body = ruleset(
        rules=[_status_checks("b", "a")],
    ).to_api()
    repo = make_repo([{"id": 1, "name": "main"}], {"id": 1, **current_body})

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_differing_ruleset_is_updated() -> None:
    """A live ruleset differing from desired yields an UPDATE that PUTs to its id."""
    desired = ruleset(enforcement="active")
    current = {"id": 42, **ruleset(enforcement="disabled").to_api()}
    repo = make_repo([{"id": 42, "name": "main"}], current)

    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.UPDATE
    change.apply()
    repo.requester.requestJsonAndCheck.assert_any_call(
        "PUT",
        f"{URL}/rulesets/42",
        input=desired.to_api(),
    )


def test_differing_bypass_actors_triggers_update() -> None:
    """Different bypass actors trigger an update."""
    desired = ruleset(bypass_actors=[{"actor_type": "OrganizationAdmin"}])
    current = {"id": 1, **ruleset().to_api()}  # no bypass actors
    repo = make_repo([{"id": 1, "name": "main"}], current)

    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE


def test_rule_added_triggers_update() -> None:
    """Adding a rule type to the desired spec triggers an update."""
    desired = ruleset(rules=[{"type": "required_linear_history"}, {"type": "non_fast_forward"}])
    current = {"id": 1, **ruleset(rules=[{"type": "required_linear_history"}]).to_api()}
    repo = make_repo([{"id": 1, "name": "main"}], current)

    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE


def test_extra_live_rule_triggers_update() -> None:
    """A rule present on the repo but absent from the config is drift that triggers update."""
    desired = ruleset(rules=[{"type": "required_linear_history"}])
    current = {
        "id": 1,
        **ruleset(
            rules=[{"type": "required_linear_history"}, {"type": "non_fast_forward"}],
        ).to_api(),
    }
    repo = make_repo([{"id": 1, "name": "main"}], current)

    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE
    assert changes[0].before == {"rules": {"non_fast_forward": {"type": "non_fast_forward"}}}
    assert changes[0].after == {"rules": {"non_fast_forward": None}}


def test_no_rules_against_a_live_ruleset_reporting_no_rules_is_in_sync() -> None:
    """A ruleset with nothing to compare mustn't count as a change that prints empty sides."""
    desired = ruleset(rules=[])
    current = {"id": 1, **desired.to_api()}
    del current["rules"]
    repo = make_repo([{"id": 1, "name": "main"}], current)

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_authoritative_mode_deletes_unlisted_ruleset() -> None:
    """Under ``rulesets_mode: authoritative`` a repo ruleset the section doesn't list is deleted."""
    desired = ruleset()
    current = {"id": 1, **desired.to_api()}
    repo = make_repo([{"id": 1, "name": "main"}, {"id": 2, "name": "legacy"}], current)

    changes = RulesetsManager().plan(
        repo, SharedConfig(rulesets=[desired], rulesets_mode="authoritative")
    )

    assert len(changes) == 1  # main is in sync; legacy is pruned
    change = changes[0]
    assert change.action is Action.DELETE
    assert change.target == "ruleset:legacy"
    assert change.after is None
    change.apply()
    repo.requester.requestJsonAndCheck.assert_any_call("DELETE", f"{URL}/rulesets/2")


def test_list_excludes_inherited_rulesets() -> None:
    """Listing passes includes_parents=false so inherited org rulesets aren't managed."""
    repo = make_repo([])

    RulesetsManager().plan(repo, SharedConfig(rulesets=[ruleset()]))

    repo.requester.requestJsonAndCheck.assert_any_call(
        "GET",
        f"{URL}/rulesets?includes_parents=false&per_page=100&page=1",
    )


def test_list_paginates_beyond_one_page() -> None:
    """A repo owning >100 rulesets is fully listed by walking pages (drift isn't dropped)."""
    page1 = [{"id": i, "name": f"rs-{i}"} for i in range(100)]
    page2 = [{"id": 100, "name": "rs-100"}]

    def request(verb: str, url: str, **_kwargs: object) -> tuple[dict, Any]:
        if verb == "GET" and url.split("?", maxsplit=1)[0] == f"{URL}/rulesets":
            return ({}, page2 if "page=2" in url else page1)
        return ({}, {})

    repo = MagicMock()
    repo.url = URL
    repo.requester.requestJsonAndCheck.side_effect = request

    # An authoritative empty config deletes every listed ruleset — one DELETE per ruleset
    # proves all 101 (across both pages) were seen, not just the first page's 100.
    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[], rulesets_mode="authoritative"))
    assert len(changes) == 101
    assert all(change.action is Action.DELETE for change in changes)


def test_realistic_server_response_is_in_sync() -> None:
    """A realistic GET-by-id response with server-added keys yields no spurious diff.

    GitHub's response carries metadata the spec never sets (``id``, timestamps,
    ``integration_id``, bypass ``actor_id``, default parameters). The subset matcher must
    treat the live ruleset as already satisfying the desired spec — otherwise every plan
    would perpetually re-issue an update.
    """
    desired = Ruleset.model_validate(
        {
            "name": "main",
            "enforcement": "active",
            "bypass_actors": [{"actor_type": "OrganizationAdmin"}],
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [
                _status_checks("ci"),
                {"type": "pull_request", "parameters": {"required_approving_review_count": 1}},
                {"type": "non_fast_forward"},
            ],
        },
    )
    current = {
        "id": 7,
        "name": "main",
        "target": "branch",
        "enforcement": "active",
        "node_id": "RRS_lABC",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-02-01T00:00:00Z",
        "source_type": "Repository",
        "source": "o/r",
        "current_user_can_bypass": "always",
        "_links": {"self": {"href": f"{URL}/rulesets/7"}},
        "bypass_actors": [
            {"actor_id": 1, "actor_type": "OrganizationAdmin", "bypass_mode": "always"},
        ],
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "ci", "integration_id": None}],
                    "strict_required_status_checks_policy": False,
                    "do_not_enforce_on_create": False,
                },
            },
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 1,
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_review_thread_resolution": False,
                },
            },
            {"type": "non_fast_forward"},
        ],
    }
    repo = make_repo([{"id": 7, "name": "main"}], current)

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_tag_targeted_ruleset_is_created() -> None:
    """A tag-targeted ruleset (e.g. protecting v* release tags) is created like any other."""
    desired = ruleset(
        name="protect release tags",
        target="tag",
        conditions={"ref_name": {"include": ["v*"], "exclude": []}},
        rules=[{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
        bypass_actors=[{"actor_type": "Integration", "actor_id": 998885}],
    )
    repo = make_repo([])

    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "ruleset:protect release tags"
    change.apply()
    repo.requester.requestJsonAndCheck.assert_any_call(
        "POST",
        f"{URL}/rulesets",
        input=desired.to_api(),
    )


def test_matching_tag_ruleset_is_skipped() -> None:
    """A live tag ruleset matching the desired spec yields no change."""
    desired = ruleset(
        name="protect release tags",
        target="tag",
        conditions={"ref_name": {"include": ["v*"], "exclude": []}},
        rules=[{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
        bypass_actors=[{"actor_type": "Integration", "actor_id": 998885}],
    )
    current = {"id": 1, "source": "Repository", **desired.to_api()}
    repo = make_repo([{"id": 1, "name": "protect release tags"}], current)

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_github_error_propagates() -> None:
    """An API error while listing rulesets surfaces rather than being swallowed."""
    repo = MagicMock()
    repo.url = URL
    repo.requester.requestJsonAndCheck.side_effect = GithubException(403, {}, None)

    with pytest.raises(GithubException):
        RulesetsManager().plan(repo, SharedConfig(rulesets=[ruleset()]))


def test_resolver_resolves_app_slug() -> None:
    """An Integration slug resolves via the public /apps/{slug} endpoint."""
    repo = make_resolver_repo({"/apps/my-ci-app": {"id": 12345, "slug": "my-ci-app"}})
    assert _BypassActorResolver(repo)("Integration", "my-ci-app") == 12345


def test_resolver_resolves_team_slug() -> None:
    """A Team slug resolves via /orgs/{org}/teams/{slug}, scoped to the repo's org."""
    repo = make_resolver_repo({"/orgs/o/teams/platform": {"id": 99, "slug": "platform"}})
    assert _BypassActorResolver(repo)("Team", "platform") == 99


def test_resolver_resolves_custom_repository_role_by_name() -> None:
    """A RepositoryRole slug matches a custom role by name, case-insensitively."""
    repo = make_resolver_repo(
        {"/orgs/o/custom-repository-roles": {"custom_roles": [{"id": 7, "name": "Security"}]}}
    )
    assert _BypassActorResolver(repo)("RepositoryRole", "security") == 7


def test_resolver_unknown_role_raises_with_available_names() -> None:
    """A RepositoryRole slug that matches no custom role fails loudly, listing what exists."""
    repo = make_resolver_repo(
        {"/orgs/o/custom-repository-roles": {"custom_roles": [{"id": 7, "name": "Security"}]}}
    )
    with pytest.raises(ConfigError, match=r"no custom repository role named 'writer'.*Security"):
        _BypassActorResolver(repo)("RepositoryRole", "writer")


def test_resolver_missing_app_raises_clear_error() -> None:
    """A 404 (unknown slug) becomes a clear ConfigError, never a swallowed/dropped bypass."""
    repo = make_resolver_repo({})  # every path 404s
    with pytest.raises(ConfigError, match="no GitHub App found for slug 'ghost'"):
        _BypassActorResolver(repo)("Integration", "ghost")


def test_resolver_fetches_custom_role_list_once_for_distinct_slugs() -> None:
    """Two distinct RepositoryRole slugs share a single custom-roles list request."""
    repo = make_resolver_repo(
        {
            "/orgs/o/custom-repository-roles": {
                "custom_roles": [{"id": 7, "name": "Security"}, {"id": 8, "name": "Release"}]
            }
        }
    )
    resolve = _BypassActorResolver(repo)
    assert resolve("RepositoryRole", "Security") == 7
    assert resolve("RepositoryRole", "Release") == 8
    assert repo.requester.requestJsonAndCheck.call_count == 1


def test_resolver_caches_repeated_lookups() -> None:
    """The same (actor_type, slug) is resolved once, then served from cache."""
    repo = make_resolver_repo({"/apps/app": {"id": 1}})
    resolve = _BypassActorResolver(repo)
    assert resolve("Integration", "app") == 1
    assert resolve("Integration", "app") == 1
    assert repo.requester.requestJsonAndCheck.call_count == 1


def test_resolver_non_404_error_propagates() -> None:
    """A non-404 API error is not masked as a resolution failure."""
    repo = MagicMock()
    repo.owner.login = "o"
    repo.requester.requestJsonAndCheck.side_effect = GithubException(500, {}, None)
    with pytest.raises(GithubException):
        _BypassActorResolver(repo)("Team", "platform")


def test_resolver_ambiguous_role_raises() -> None:
    """Two custom roles matching a slug case-insensitively is ambiguous and refuses to guess."""
    repo = make_resolver_repo(
        {
            "/orgs/o/custom-repository-roles": {
                "custom_roles": [{"id": 7, "name": "Security"}, {"id": 8, "name": "security"}]
            }
        }
    )
    with pytest.raises(ConfigError, match=r"slug 'security' is ambiguous"):
        _BypassActorResolver(repo)("RepositoryRole", "security")


def test_resolver_missing_custom_roles_key_raises() -> None:
    """A response lacking 'custom_roles' is a shape error, not 'the role wasn't found'."""
    repo = make_resolver_repo({"/orgs/o/custom-repository-roles": {"unexpected": []}})
    with pytest.raises(ValueError, match="missing 'custom_roles'"):
        _BypassActorResolver(repo)("RepositoryRole", "security")


def test_resolver_role_missing_name_raises() -> None:
    """A custom role object with no 'name' can't be indexed and fails loudly."""
    repo = make_resolver_repo({"/orgs/o/custom-repository-roles": {"custom_roles": [{"id": 7}]}})
    with pytest.raises(ValueError, match="missing its 'name'"):
        _BypassActorResolver(repo)("RepositoryRole", "security")


def test_resolver_missing_id_raises() -> None:
    """A resolved object with no 'id' is a hard error, not a silently-dropped bypass grant."""
    repo = make_resolver_repo({"/apps/my-ci-app": {"slug": "my-ci-app"}})  # no id
    with pytest.raises(ValueError, match="expected an 'id'"):
        _BypassActorResolver(repo)("Integration", "my-ci-app")


def test_slug_resolved_id_matching_live_ruleset_is_noop() -> None:
    """A slug that resolves to the live ruleset's actor_id is in sync, not perpetual drift."""
    desired = ruleset(bypass_actors=[{"actor_type": "Integration", "actor_slug": "my-ci-app"}])
    # The live ruleset already carries the numeric id the slug resolves to.
    current_body = ruleset(bypass_actors=[{"actor_type": "Integration", "actor_id": 456}]).to_api()
    routes = {"/apps/my-ci-app": {"id": 456}}

    repo = MagicMock()
    repo.url = URL
    repo.owner.login = "o"

    def request(verb: str, url: str, **_kwargs: object) -> tuple[dict, Any]:
        if verb == "GET" and url in routes:
            return ({}, routes[url])
        if verb == "GET" and url.split("?", maxsplit=1)[0] == f"{URL}/rulesets":
            return ({}, [{"id": 1, "name": "main"}])
        if verb == "GET" and url.startswith(f"{URL}/rulesets/"):
            return ({}, {"id": 1, **current_body})
        return ({}, {})

    repo.requester.requestJsonAndCheck.side_effect = request

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_plan_resolves_bypass_actor_slug_into_body() -> None:
    """End-to-end: a desired ruleset's actor_slug is resolved into the created ruleset body."""
    desired = ruleset(bypass_actors=[{"actor_type": "Integration", "actor_slug": "my-ci-app"}])
    repo = make_repo([])  # no existing rulesets -> a CREATE
    repo.owner.login = "o"
    routes = {"/apps/my-ci-app": {"id": 456}}

    def request(verb: str, url: str, **_kwargs: object) -> tuple[dict, Any]:
        if verb == "GET" and url in routes:
            return ({}, routes[url])
        if verb == "GET" and url.split("?", maxsplit=1)[0] == f"{URL}/rulesets":
            return ({}, [])
        return ({}, {})

    repo.requester.requestJsonAndCheck.side_effect = request

    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))
    changes[0].apply()

    posted = next(
        call.kwargs["input"]
        for call in repo.requester.requestJsonAndCheck.call_args_list
        if call.args[0] == "POST"
    )
    assert posted["bypass_actors"] == [
        {"actor_type": "Integration", "bypass_mode": "always", "actor_id": 456}
    ]


def test_satisfied_branches() -> None:
    """The matcher: dicts by subset, lists by exact (length-equal) order-insensitive match."""
    assert _satisfied({"a": 1}, {"a": 1, "b": 2}) is True  # extra current dict keys ignored
    assert _satisfied({"a": 1}, {"b": 2}) is False  # missing key
    assert _satisfied({"a": 1}, "not-a-dict") is False  # dict vs scalar
    assert _satisfied([1, 2], [2, 1]) is True  # order-insensitive, same length
    assert _satisfied([1, 2], [2, 1, 3]) is False  # extra live item is drift
    assert _satisfied([1, 2], [1]) is False  # missing item
    assert _satisfied([1], "not-a-list") is False  # list vs scalar
    assert _satisfied("x", "y") is False  # scalar inequality


def _update_rule(*, allows: bool) -> dict[str, Any]:
    return {"type": "update", "parameters": {"update_allows_fetch_and_merge": allows}}


def _plan_against_live(
    desired: Ruleset, live_rules: list[dict[str, Any]], *, fork: bool = False
) -> tuple[MagicMock, list[Any]]:
    """Plan ``desired`` against a live ruleset of the same shape carrying ``live_rules``."""
    current = {"id": 1, "source": "Repository", **desired.to_api(), "rules": live_rules}
    repo = make_repo([{"id": 1, "name": desired.name}], current)
    repo.fork = fork
    return repo, RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))


@pytest.mark.parametrize("allows", [True, False])
def test_update_rule_reported_by_github_is_compared(*, allows: bool) -> None:
    """A fork reports the setting, so a live value differing from the config is real drift."""
    desired = ruleset(rules=[_update_rule(allows=allows)])

    _, changes = _plan_against_live(desired, [_update_rule(allows=not allows)], fork=True)

    assert [change.action for change in changes] == [Action.UPDATE]


@pytest.mark.parametrize("allows", [True, False])
def test_update_rule_matching_on_a_fork_is_in_sync(*, allows: bool) -> None:
    """A fork reporting the configured value yields no change."""
    desired = ruleset(rules=[_update_rule(allows=allows)])

    _, changes = _plan_against_live(desired, [_update_rule(allows=allows)], fork=True)

    assert changes == []


def test_missing_update_rule_is_still_drift() -> None:
    """Only the setting is skipped when unreported: a live ruleset lacking the rule is drift."""
    desired = ruleset(rules=[{"type": "update"}, {"type": "deletion"}])

    _, changes = _plan_against_live(desired, [{"type": "deletion"}])

    assert [change.action for change in changes] == [Action.UPDATE]


def test_other_rule_missing_parameters_is_still_drift() -> None:
    """The skip is specific to the update rule: other rules' missing parameters are drift."""
    desired = ruleset(rules=[{"type": "pull_request"}, {"type": "update"}])

    _, changes = _plan_against_live(desired, [{"type": "pull_request"}, {"type": "update"}])

    assert [change.action for change in changes] == [Action.UPDATE]


def test_update_still_sends_the_configured_setting() -> None:
    """The skip only affects comparison: a real update still sends the setting to GitHub."""
    desired = ruleset(rules=[{"type": "update"}, {"type": "deletion"}])

    repo, changes = _plan_against_live(desired, [{"type": "update"}])
    changes[0].apply()

    repo.requester.requestJsonAndCheck.assert_any_call(
        "PUT", f"{URL}/rulesets/1", input=desired.to_api()
    )
    assert desired.to_api()["rules"][0] == _update_rule(allows=False)


def test_allowing_fork_sync_on_a_non_fork_is_a_diagnostic() -> None:
    """Allowing fork sync on a non-fork is reported and blocks the run, with nothing to write."""
    desired = ruleset(rules=[_update_rule(allows=True)])

    repo, changes = _plan_against_live(desired, [{"type": "update"}])

    assert [change.target for change in changes] == ["ruleset:main"]
    assert changes[0].unresolved
    assert "update_allows_fetch_and_merge" in changes[0].describe()
    assert "fork" in changes[0].describe()
    with pytest.raises(RuntimeError, match="refusing to apply"):
        changes[0].apply()
    verbs = [call.args[0] for call in repo.requester.requestJsonAndCheck.call_args_list]
    assert set(verbs) == {"GET"}


def test_new_ruleset_allowing_fork_sync_on_a_non_fork_is_a_diagnostic() -> None:
    """The check also covers a ruleset that doesn't exist yet."""
    repo = make_repo([])
    desired = SharedConfig(rulesets=[ruleset(rules=[_update_rule(allows=True)])])

    changes = RulesetsManager().plan(repo, desired)

    assert [change.unresolved for change in changes] == [True]


def test_diagnosed_ruleset_is_not_deleted_and_others_still_plan() -> None:
    """A diagnosed ruleset stays declared, so it isn't deleted, and other rulesets still plan."""
    repo = make_repo([{"id": 1, "name": "main"}])
    desired = SharedConfig(
        rulesets=[ruleset(rules=[_update_rule(allows=True)]), ruleset(name="other")],
        rulesets_mode="authoritative",
    )

    changes = RulesetsManager().plan(repo, desired)

    assert [(change.target, change.unresolved) for change in changes] == [
        ("ruleset:main", True),
        ("ruleset:other", False),
    ]


def test_allowing_fork_sync_on_a_fork_is_allowed() -> None:
    """On a fork the setting works, so allowing sync is an ordinary write."""
    repo = make_repo([])
    repo.fork = True
    desired = SharedConfig(rulesets=[ruleset(rules=[_update_rule(allows=True)])])

    changes = RulesetsManager().plan(repo, desired)

    assert [(change.action, change.unresolved) for change in changes] == [(Action.CREATE, False)]


def test_explicit_false_on_a_non_fork_is_a_diagnostic() -> None:
    """Declaring the setting does nothing on a non-fork, whichever value it declares."""
    desired = ruleset(rules=[_update_rule(allows=False)])

    _, changes = _plan_against_live(desired, [{"type": "update"}])

    assert [change.unresolved for change in changes] == [True]
    assert "update_allows_fetch_and_merge" in changes[0].describe()


@pytest.mark.parametrize(
    "rule",
    [{"type": "update"}, {"type": "update", "parameters": {}}],
    ids=["bare", "empty-parameters"],
)
def test_undeclared_setting_on_a_non_fork_is_not_a_diagnostic(rule: dict[str, Any]) -> None:
    """An ``update`` rule that doesn't declare the setting claims nothing about forks."""
    _, changes = _plan_against_live(ruleset(rules=[rule]), [{"type": "update"}])

    assert changes == []


def test_unreported_true_on_a_fork_is_drift() -> None:
    """Nothing confirms a declared ``true`` that GitHub doesn't report, so it stays visible."""
    desired = ruleset(rules=[_update_rule(allows=True)])

    _, changes = _plan_against_live(desired, [{"type": "update"}], fork=True)

    assert [change.action for change in changes] == [Action.UPDATE]


def test_unreported_false_on_a_fork_is_in_sync() -> None:
    """An unreported value counts as ``false``, whichever kind of repository reports it."""
    desired = ruleset(rules=[_update_rule(allows=False)])

    _, changes = _plan_against_live(desired, [{"type": "update"}], fork=True)

    assert changes == []


def test_an_unreported_update_rule_does_not_hide_a_declared_true() -> None:
    """One bare live rule mustn't let a ``true`` that appears nowhere live pass as in sync."""
    desired = ruleset(rules=[_update_rule(allows=True), _update_rule(allows=False)])

    _, changes = _plan_against_live(
        desired, [_update_rule(allows=False), {"type": "update"}], fork=True
    )

    assert [change.action for change in changes] == [Action.UPDATE]


def _planned_update(desired: Ruleset, **live: object) -> Change:
    """Plan ``desired`` against a live copy with ``live`` overriding its fields."""
    current = {
        "id": 1,
        "node_id": "RRS_x",
        "source": "Repository",
        "created_at": "2026-01-01T00:00:00Z",
        "_links": {"self": {"href": "https://example.test"}},
        **desired.to_api(),
        **live,
    }
    repo = make_repo([{"id": 1, "name": desired.name}], current)
    changes = RulesetsManager().plan(repo, SharedConfig(rulesets=[desired]))
    assert [change.action for change in changes] == [Action.UPDATE]
    return changes[0]


def _pull_request(**parameters: object) -> dict[str, Any]:
    return {"type": "pull_request", "parameters": parameters}


def test_update_line_shows_only_the_changed_rule_parameters() -> None:
    """A weakened review requirement is visible, without the parameters that didn't change."""
    desired = ruleset(rules=[_pull_request(required_approving_review_count=0)])
    live_rule = desired.to_api()["rules"][0]
    live_rule["parameters"] = {
        **live_rule["parameters"],
        "required_approving_review_count": 2,
        "require_code_owner_review": True,
    }

    change = _planned_update(desired, rules=[live_rule])

    assert change.before == {
        "rules": {
            "pull_request": {
                "parameters": {
                    "required_approving_review_count": 2,
                    "require_code_owner_review": True,
                }
            }
        }
    }
    assert change.after == {
        "rules": {
            "pull_request": {
                "parameters": {
                    "required_approving_review_count": 0,
                    "require_code_owner_review": False,
                }
            }
        }
    }
    assert "'required_approving_review_count': 2" in change.describe()
    assert "'required_approving_review_count': 0" in change.describe()


def test_update_line_shows_whole_bypass_lists() -> None:
    """Both whole lists show, so removing one actor can't read as removing them all."""
    kept = {"actor_id": 5, "actor_type": "Team", "bypass_mode": "always"}
    removed = {"actor_id": 9, "actor_type": "Integration", "bypass_mode": "always"}
    desired = ruleset(bypass_actors=[kept])

    change = _planned_update(desired, bypass_actors=[kept, removed])

    assert change.before == {"bypass_actors": [kept, removed]}
    assert change.after == {"bypass_actors": [kept]}


def test_update_line_shows_changed_conditions() -> None:
    """A change to only the ref patterns shows the patterns that changed."""
    desired = ruleset()

    change = _planned_update(
        desired, conditions={"ref_name": {"include": ["refs/heads/old"], "exclude": []}}
    )

    assert change.before == {"conditions": {"ref_name": {"include": ["refs/heads/old"]}}}
    assert change.after == {"conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"]}}}


def test_update_line_shows_changed_enforcement() -> None:
    """A top-level field change shows on its own."""
    change = _planned_update(ruleset(enforcement="active"), enforcement="disabled")

    assert change.before == {"enforcement": "disabled"}
    assert change.after == {"enforcement": "active"}


def test_update_line_shows_a_rule_being_added_and_one_being_removed() -> None:
    """A rule on only one side shows whole, with ``None`` marking the side it's absent from."""
    desired = ruleset(rules=[{"type": "required_linear_history"}, {"type": "non_fast_forward"}])

    change = _planned_update(
        desired, rules=[{"type": "required_linear_history"}, {"type": "deletion"}]
    )

    assert change.before == {
        "rules": {"non_fast_forward": None, "deletion": {"type": "deletion"}},
    }
    assert change.after == {
        "rules": {"non_fast_forward": {"type": "non_fast_forward"}, "deletion": None},
    }


def test_update_line_omits_server_metadata_and_matching_rules() -> None:
    """Fields the config never sets, and rules that match, stay out of the line."""
    desired = ruleset(
        enforcement="active",
        rules=[{"type": "required_linear_history"}, _status_checks("ci")],
    )
    live_rules = [
        {"type": "required_linear_history"},
        {
            "type": "required_status_checks",
            "parameters": {
                **desired.to_api()["rules"][1]["parameters"],
                "required_status_checks": [{"context": "ci", "integration_id": 7}],
            },
        },
    ]

    change = _planned_update(desired, enforcement="disabled", rules=live_rules)

    assert change.before == {"enforcement": "disabled"}
    assert change.after == {"enforcement": "active"}


def test_update_line_omits_an_unreported_fork_sync_setting() -> None:
    """A setting GitHub doesn't report on a non-fork can't appear as part of a real change."""
    desired = ruleset(enforcement="active", rules=[{"type": "update"}])

    change = _planned_update(desired, enforcement="disabled", rules=[{"type": "update"}])

    assert change.before == {"enforcement": "disabled"}
    assert change.after == {"enforcement": "active"}


def test_update_line_shows_a_declared_true_a_fork_does_not_report() -> None:
    """The one unreported value that stays a change shows the ``false`` it counted as."""
    desired = ruleset(rules=[_update_rule(allows=True)])

    _, changes = _plan_against_live(desired, [{"type": "update"}], fork=True)

    assert changes[0].before == {
        "rules": {"update": {"parameters": {"update_allows_fetch_and_merge": False}}}
    }
    assert changes[0].after == {
        "rules": {"update": {"parameters": {"update_allows_fetch_and_merge": True}}}
    }


def test_unlisted_ruleset_is_left_alone() -> None:
    """By default a repo ruleset the section doesn't list is never touched."""
    desired = ruleset()
    current = {"id": 1, **desired.to_api()}
    repo = make_repo([{"id": 1, "name": "main"}, {"id": 2, "name": "legacy"}], current)

    assert RulesetsManager().plan(repo, SharedConfig(rulesets=[desired])) == []


def test_absent_ruleset_is_deleted() -> None:
    """``absent: true`` deletes the ruleset with that name, if it exists."""
    repo = make_repo([{"id": 2, "name": "legacy"}])
    desired = SharedConfig(
        rulesets=[Ruleset(name="legacy", absent=True), Ruleset(name="never-existed", absent=True)]
    )

    changes = RulesetsManager().plan(repo, desired)

    assert [(change.action, change.target) for change in changes] == [
        (Action.DELETE, "ruleset:legacy")
    ]
    changes[0].apply()
    repo.requester.requestJsonAndCheck.assert_any_call("DELETE", f"{URL}/rulesets/2")


def test_authoritative_mode_deletes_an_absent_ruleset_once() -> None:
    """An absent ruleset counts as listed, so authoritative mode doesn't delete it twice."""
    repo = make_repo([{"id": 2, "name": "legacy"}])

    changes = RulesetsManager().plan(
        repo,
        SharedConfig(rulesets=[Ruleset(name="legacy", absent=True)], rulesets_mode="authoritative"),
    )

    assert [(change.action, change.target) for change in changes] == [
        (Action.DELETE, "ruleset:legacy")
    ]
