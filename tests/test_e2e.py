# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""End-to-end tests running the real CLI, reconciler, and all managers against FakeGitHub."""

import asyncio
import base64
import datetime as dt
import re
from pathlib import Path

import pytest
from conftest import FakeGitHub, FakeProjectsBoard
from typer.testing import CliRunner

from repo_management import cli
from repo_management.changes import Action, Change
from repo_management.client import BadCredentialsError
from repo_management.config import (
    Autolink,
    Label,
    ProjectsConfig,
    Secret,
    Settings,
    SharedConfig,
    TeamAccess,
    Variable,
    Webhook,
)
from repo_management.graphql import GraphQLClient
from repo_management.managers.labels import LabelsManager
from repo_management.managers.projects import (
    AmbiguousProjectError,
    ProjectNotFoundError,
    ProjectsManager,
)
from repo_management.managers.settings import SettingsManager
from repo_management.reconciler import ApplyReport, Plan, apply_plans, plan_repos, preflight_plan
from repo_management.roadmap import (
    Board,
    StatusFieldInfo,
    build_status_update,
    fetch_board,
    plan_reconcile,
    post_status_update,
    render_insights_svg,
)
from repo_management.ruleset import BypassActor, Conditions, Ruleset

runner = CliRunner()


def _wire_cli(monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub) -> None:
    """Point CLI's ``get_client`` at fresh clients sharing ``fake``'s stateful server."""
    monkeypatch.setattr(cli, "get_client", lambda _token=None, **_kw: fake.new_client())


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


_FULL_REPO_YAML = """\
repos:
  - org/new-repo
settings:
  visibility: private
  description: Managed end-to-end
  topics: [python, automation]
  allow_squash_merge: true
  squash_merge_commit_title: PR_TITLE
  squash_merge_commit_message: PR_BODY
  delete_branch_on_merge: true
labels_mode: authoritative
labels:
  - {name: bug, color: "#D73A49", description: Something is broken}
  - {name: chore, color: cccccc}
autolinks_mode: authoritative
autolinks:
  - {key_prefix: "JIRA-", url_template: "https://jira.example.com/<num>"}
codeowners:
  - {pattern: "*", owners: ["@org/core"]}
collaborators_mode: authoritative
collaborators:
  - {username: alice, permission: maintain}
teams_mode: authoritative
teams:
  - {slug: core, permission: push}
deploy_keys_mode: authoritative
deploy_keys:
  - {title: ci-deploy, key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITEST ci@org", read_only: true}
webhooks:
  - {url: "https://hooks.example.com/gh", events: [push]}
pages:
  enabled: true
  build_type: workflow
  cname: docs.example.com
  https_enforced: true
actions:
  enabled: true
  allowed_actions: selected
  sha_pinning_required: true
  selected_actions:
    github_owned_allowed: true
    verified_allowed: true
    patterns_allowed: ["astral-sh/*"]
  default_workflow_permissions: read
  can_approve_pull_request_reviews: false
  access_level: organization
  artifact_and_log_retention_days: 14
  fork_pr_contributor_approval: all_external_contributors
  fork_pr_workflows_private_repos:
    run_workflows_from_fork_pull_requests: true
    send_write_tokens_to_workflows: false
    send_secrets_and_variables: false
security:
  secret_scanning: true
  secret_scanning_push_protection: true
  vulnerability_alerts: true
  automated_security_fixes: true
  private_vulnerability_reporting: true
rulesets_mode: authoritative
rulesets:
  - name: main-guard
    enforcement: active
    conditions:
      ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}
    bypass_actors:
      - {actor_type: Integration, actor_slug: renovate, bypass_mode: exempt}
      - {actor_type: Team, actor_slug: core, bypass_mode: pull_request}
      - {actor_type: RepositoryRole, actor_slug: release-mgr, bypass_mode: always}
    rules:
      - {type: deletion}
      - {type: required_linear_history}
      - {type: pull_request, parameters: {required_approving_review_count: 1}}
environments:
  - name: production
    wait_timer: 5
    prevent_self_review: true
    reviewers:
      - {type: User, login: alice}
      - {type: Team, slug: core}
    deployment_branch_policy:
      custom_branch_policies: true
      patterns:
        - {name: main, type: branch}
        - {name: "v*", type: tag}
    secrets:
      - {name: ENV_SECRET, value_from_env: ENV_SECRET_VAL}
    variables:
      - {name: ENV_VAR, value: prod}
secrets:
  - {name: REPO_SECRET, value_from_env: REPO_SECRET_VAL}
variables:
  - {name: REPO_VAR, value_from_env: REPO_VAR_VAL}
"""

_UPDATE_REPO_YAML = """\
repos: [org/new-repo]
codeowners:
  - {pattern: "/docs/", owners: ["@org/core"]}
collaborators:
  - {username: alice, permission: admin}
webhooks:
  - {url: "https://hooks.example.com/gh", events: [push, release], secret_from_env: HOOK_SECRET}
pages:
  enabled: true
  build_type: legacy
  source: {branch: main, path: /docs}
rulesets:
  - name: main-guard
    enforcement: evaluate
    conditions: {ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}}
    rules: [{type: deletion}]
environments:
  - name: production
    wait_timer: 10
    reviewers: [{type: User, login: alice}]
    deployment_branch_policy:
      custom_branch_policies: true
      patterns: [{name: release/*, type: branch}]
    variables: [{name: ENV_VAR, value: staging}]
variables:
  - {name: REPO_VAR, value: updated-var}
"""

_PRUNE_REPO_YAML = """\
repos: [org/new-repo]
settings:
  description: Updated
  squash_merge_commit_title: PR_TITLE
  squash_merge_commit_message: BLANK
labels_mode: authoritative
labels:
  - {name: bug, color: 0000ff}
  - {name: chore, absent: true}
autolinks_mode: authoritative
autolinks: []
codeowners: []
collaborators_mode: authoritative
collaborators: []
teams_mode: authoritative
teams: []
deploy_keys_mode: authoritative
deploy_keys: []
webhooks:
  - {url: "https://hooks.example.com/gh", events: [push, release], absent: true}
pages: {enabled: false}
security:
  secret_scanning: false
  vulnerability_alerts: false
  automated_security_fixes: false
  private_vulnerability_reporting: false
rulesets_mode: authoritative
rulesets: []
environments: []
secrets:
  - {name: REPO_SECRET, absent: true}
variables:
  - {name: REPO_VAR, absent: true}
"""


def _setup_full_fleet(tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_gh.apps["renovate"] = {"id": 501, "slug": "renovate"}
    fake_gh.org_teams[("org", "core")] = {"id": 601, "slug": "core"}
    fake_gh.custom_roles["org"] = [{"id": 701, "name": "release-mgr"}]
    monkeypatch.setenv("HOOK_SECRET", "whsec_initial")
    monkeypatch.setenv("ENV_SECRET_VAL", "env-super-secret")
    monkeypatch.setenv("REPO_SECRET_VAL", "repo-super-secret")
    monkeypatch.setenv("REPO_VAR_VAL", "hello-world")
    _wire_cli(monkeypatch, fake_gh)
    return _write(tmp_path, "fleet.yml", _FULL_REPO_YAML)


def test_full_lifecycle_create_reconcile_update_and_prune(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create a missing repo, reconcile all 13 sections, re-plan as 0 changes, update, and prune."""
    cfg = _setup_full_fleet(tmp_path, fake_gh, monkeypatch)

    assert runner.invoke(cli.app, ["validate", "--config-dir", str(tmp_path)]).exit_code == 0
    listed = runner.invoke(
        cli.app, ["list-repos", "--config-dir", str(tmp_path), "--format", "names"]
    )
    assert listed.exit_code == 0
    assert listed.stdout.strip() == "new-repo"

    planned = runner.invoke(cli.app, ["plan", "--drift", "--config-dir", str(tmp_path)])
    assert planned.exit_code == 0
    assert "+ [repo] org/new-repo" in planned.stdout

    applied = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(tmp_path), "--yes"])
    assert applied.exit_code == 0, applied.stdout + applied.stderr
    state = fake_gh.repos["org/new-repo"]
    assert state.payload["private"] is True
    assert set(state.payload["topics"]) == {"python", "automation"}
    assert fake_gh.decrypt_secret("org/new-repo", "REPO_SECRET") == "repo-super-secret"
    assert fake_gh.decrypt_secret("org/new-repo", "ENV_SECRET", env="production") == (
        "env-super-secret"
    )
    assert state.codeowners is not None
    assert "@org/core" in base64.b64decode(state.codeowners["content"]).decode()
    main_guard = next(rs for rs in state.rulesets.values() if rs["name"] == "main-guard")
    assert any(a["bypass_mode"] == "exempt" for a in main_guard["bypass_actors"])

    # Re-plan proves idempotency across all 13 managers
    replan = runner.invoke(cli.app, ["plan", "--drift", "--config-dir", str(tmp_path)])
    assert replan.exit_code == 0
    assert "0 change(s)" in replan.stdout

    # In-place updates across codeowners, add-only collaborator, webhook, pages, rulesets, envs
    cfg.write_text(_UPDATE_REPO_YAML, encoding="utf-8")
    upd = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(tmp_path), "--yes"])
    assert upd.exit_code == 0, upd.stdout + upd.stderr
    assert state.variables["REPO_VAR"]["value"] == "updated-var"
    assert state.env_variables["production"]["ENV_VAR"]["value"] == "staging"
    assert state.collaborators["alice"]["role_name"] == "admin"
    assert state.pages is not None
    assert state.pages["build_type"] == "legacy"
    assert [p["name"] for p in state.env_patterns["production"].values()] == ["release/*"]

    # Prune rogue entries + absent items + authoritative empties + paired merge-commit backfill
    state.labels["rogue"] = {"name": "rogue", "color": "ffffff", "description": None}
    state.collaborators["intruder"] = {"login": "intruder", "role_name": "push", "direct": True}
    state.teams["stale-team"] = {"slug": "stale-team", "permissions": {"pull": True}}
    cfg.write_text(_PRUNE_REPO_YAML, encoding="utf-8")
    pruned = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(tmp_path), "--yes"])
    assert pruned.exit_code == 0, pruned.stdout + pruned.stderr
    assert set(state.labels) == {"bug"}
    assert all(
        not bucket
        for bucket in (
            state.collaborators,
            state.teams,
            state.autolinks,
            state.deploy_keys,
            state.webhooks,
            state.rulesets,
            state.environments,
            state.secrets,
        )
    )
    assert state.codeowners is None
    assert state.pages is None
    patch_bodies = [c.json_body for c in fake_gh.calls_to("PATCH", "/repos/org/new-repo")]
    assert any(
        isinstance(b, dict)
        and b.get("squash_merge_commit_message") == "BLANK"
        and b.get("squash_merge_commit_title") == "PR_TITLE"
        for b in patch_bodies
    )
    assert (
        "0 change(s)"
        in runner.invoke(cli.app, ["plan", "--drift", "--config-dir", str(tmp_path)]).stdout
    )


async def test_archived_repo_lifecycle_and_wave_safety(fake_gh: FakeGitHub) -> None:
    """Verify unmanaged warning, explicit archived, unarchive wave, archive deferral, and skips."""
    fake_gh.add_repo("org/old", archived=True, description="stale")
    fake_gh.add_repo("org/pinned", archived=True)
    fake_gh.add_repo("org/revive", archived=True, description="old")
    fake_gh.add_repo("org/retire", archived=False, description="old")

    targets = [
        (
            "org/old",
            SharedConfig(
                settings=Settings(description="new"),
                labels=[Label(name="a", color="ffffff")],
            ),
        ),
        ("org/pinned", SharedConfig(settings=Settings(archived=True))),
        ("org/revive", SharedConfig(settings=Settings(archived=False, description="revived"))),
        ("org/retire", SharedConfig(settings=Settings(archived=True, description="final"))),
    ]
    plans = await plan_repos(fake_gh.client, targets)
    by_repo = {p.title: p for p in plans}

    assert by_repo["org/old"].warnings
    assert by_repo["org/old"].changes == []
    assert [c.path for c in fake_gh.calls if "/org/old/" in c.path] == []
    assert by_repo["org/pinned"].note == "archived"
    assert not by_repo["org/pinned"].warnings
    assert [(c.target, c.wave) for c in by_repo["org/revive"].changes] == [
        ("archived", -1),
        ("settings", 0),
    ]
    assert [(c.target, c.wave) for c in by_repo["org/retire"].changes] == [
        ("settings", 0),
        ("archived", 10),
    ]

    reports: list[ApplyReport] = []
    await apply_plans(plans, reports)
    assert all(not r.failed for r in reports)
    assert fake_gh.repos["org/revive"].payload["archived"] is False
    assert fake_gh.repos["org/retire"].payload["archived"] is True

    # Earlier write failure skips WAVE_ARCHIVE so repo isn't locked half-configured
    fake_gh.add_repo("org/half", archived=False)
    fake_gh.on("POST", "/repos/org/half/labels", {"message": "forbidden"}, status=403)
    half_plans = await plan_repos(
        fake_gh.client,
        [
            (
                "org/half",
                SharedConfig(
                    settings=Settings(archived=True),
                    labels=[Label(name="bug", color="ff0000")],
                ),
            )
        ],
    )
    half_reports: list[ApplyReport] = []
    await apply_plans(half_plans, half_reports)
    assert len(half_reports[0].failed) == 2
    assert fake_gh.repos["org/half"].payload["archived"] is False

    # Unarchive failure skips remaining waves
    fake_gh.add_repo("org/locked", archived=True, description="old")
    fake_gh.on("PATCH", "/repos/org/locked", {"message": "forbidden"}, status=403)
    locked_plans = await plan_repos(
        fake_gh.client,
        [
            (
                "org/locked",
                SharedConfig(
                    settings=Settings(archived=False, description="new"),
                    labels=[Label(name="x", color="ffffff")],
                ),
            )
        ],
    )
    locked_reports: list[ApplyReport] = []
    await apply_plans(locked_plans, locked_reports)
    assert any("unarchiving failed" in err for _, err in locked_reports[0].failed)


async def test_manager_edge_cases_traversal_rotation_and_diagnostics(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover traversal, empty/tiny branch probe, rotation, autolinks, and diagnostics."""
    # 1. Label '..' encodes to %2E%2E and never traverses to DELETE /repos/org/r
    state = fake_gh.add_repo("org/r")
    state.labels[".."] = {"name": "..", "color": "ffffff", "description": None}
    changes = await LabelsManager().plan(
        fake_gh.client,
        await fake_gh.client.get_repo("org/r"),
        SharedConfig(labels=[], labels_mode="authoritative"),
    )
    await changes[0].apply()
    assert fake_gh.calls_to("DELETE", "/repos/org/r") == []
    assert ".." not in state.labels

    # 2. Empty repo (size=0, 0 branches) skips default_branch; tiny repo (size=0, 1 branch) patches
    fake_gh.add_repo("org/empty", size=0, branches=[], default_branch="master")
    fake_gh.add_repo("org/tiny", size=0, branches=["master"], default_branch="master")
    want_main = SharedConfig(settings=Settings(default_branch="main"))
    assert (
        await SettingsManager().plan(
            fake_gh.client, await fake_gh.client.get_repo("org/empty"), want_main
        )
        == []
    )
    assert (
        len(
            await SettingsManager().plan(
                fake_gh.client, await fake_gh.client.get_repo("org/tiny"), want_main
            )
        )
        == 1
    )

    # 3. Source-timestamp secret rotation & --force-secrets
    t1 = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    t2 = dt.datetime(2026, 2, 1, tzinfo=dt.UTC)
    src = fake_gh.add_repo("org/source")
    src.secrets["ROTATE_ME"] = {
        "name": "ROTATE_ME",
        "encrypted_value": "x",
        "updated_at": t2.isoformat(),
    }
    target = fake_gh.add_repo("org/target")
    target.secrets["ROTATE_ME"] = {
        "name": "ROTATE_ME",
        "encrypted_value": "x",
        "updated_at": t1.isoformat(),
    }
    target.secrets["FRESH"] = {
        "name": "FRESH",
        "encrypted_value": "x",
        "updated_at": t2.isoformat(),
    }
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/source")
    monkeypatch.setenv("ROTATE_ME", "new-secret")
    monkeypatch.setenv("FRESH", "same-secret")
    sec_cfg = SharedConfig(
        secrets=[
            Secret(name="ROTATE_ME", value_from_env="ROTATE_ME"),
            Secret(name="FRESH", value_from_env="FRESH"),
        ]
    )
    rot_plans = await plan_repos(fake_gh.client, [("org/target", sec_cfg)])
    assert [c.target for c in rot_plans[0].changes] == ["secret:ROTATE_ME"]
    await apply_plans(rot_plans, [])
    assert fake_gh.decrypt_secret("org/target", "ROTATE_ME") == "new-secret"
    force_plans = await plan_repos(fake_gh.client, [("org/target", sec_cfg)], force_secrets=True)
    assert {c.target for c in force_plans[0].changes} == {"secret:ROTATE_ME", "secret:FRESH"}

    # 4. Autolink replace (DELETE wave 0 + POST wave 1), personal repo teams diagnostic,
    #    ambiguous webhook diagnostic, and ruleset fork-sync / missing bypass-actor diagnostics
    state.autolinks[9] = {
        "id": 9,
        "key_prefix": "TK-",
        "url_template": "https://old.example/<num>",
        "is_alphanumeric": True,
    }
    al_plans = await plan_repos(
        fake_gh.client,
        [
            (
                "org/r",
                SharedConfig(
                    autolinks=[Autolink(key_prefix="TK-", url_template="https://new.example/<num>")]
                ),
            )
        ],
    )
    await apply_plans(al_plans, [])
    assert [a["url_template"] for a in state.autolinks.values()] == ["https://new.example/<num>"]

    fake_gh.add_repo("alice/personal", is_org=False)
    personal_plans = await plan_repos(
        fake_gh.client,
        [("alice/personal", SharedConfig(teams=[TeamAccess(slug="core", permission="push")]))],
    )
    assert personal_plans[0].problems

    state.webhooks[1] = {
        "id": 1,
        "events": ["push"],
        "active": True,
        "config": {"url": "https://e.x/h", "content_type": "json", "insecure_ssl": "0"},
    }
    state.webhooks[2] = {
        "id": 2,
        "events": ["pull_request"],
        "active": True,
        "config": {"url": "https://e.x/h", "content_type": "json", "insecure_ssl": "0"},
    }
    diag_plans = await plan_repos(
        fake_gh.client,
        [
            (
                "org/r",
                SharedConfig(
                    webhooks=[Webhook(url="https://e.x/h", events=["push", "pull_request"])],
                    rulesets=[
                        Ruleset(
                            name="fork-only",
                            enforcement="active",
                            conditions=Conditions(
                                ref_name={"include": ["~DEFAULT_BRANCH"], "exclude": []}
                            ),
                            bypass_actors=[
                                BypassActor(
                                    actor_type="Integration",
                                    actor_slug="no-such-app",
                                    bypass_mode="always",
                                )
                            ],
                            rules=[
                                {
                                    "type": "update",
                                    "parameters": {"update_allows_fetch_and_merge": True},
                                }
                            ],
                        )
                    ],
                ),
            )
        ],
    )
    assert len(diag_plans[0].problems) >= 2


def test_cli_filtering_diagnostics_and_error_isolation(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test --repo filter, missing visibility diagnostic, decline, partial failure, and 401."""
    fake_gh.add_repo("org/good", description="old")
    _wire_cli(monkeypatch, fake_gh)

    _write(
        tmp_path,
        "fleet.yml",
        "repos:\n  - org/good\n  - org/missing-no-vis\nsettings:\n  description: updated\n",
    )
    plan_res = runner.invoke(cli.app, ["plan", "--drift", "--config-dir", str(tmp_path)])
    assert plan_res.exit_code == 1
    assert "! [repo] org/missing-no-vis" in plan_res.stdout

    filtered = runner.invoke(cli.app, ["plan", "--config-dir", str(tmp_path), "--repo", "org/good"])
    assert filtered.exit_code == 0
    assert "1 change(s) across 1 repo(s)." in filtered.stdout
    assert (
        runner.invoke(
            cli.app, ["plan", "--config-dir", str(tmp_path), "--repo", "org/nope"]
        ).exit_code
        == 1
    )

    declined = runner.invoke(
        cli.app, ["apply", "--config-dir", str(tmp_path), "--repo", "org/good"], input="n\n"
    )
    assert declined.exit_code == 1
    assert fake_gh.repos["org/good"].payload["description"] == "old"

    partial = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(tmp_path), "--yes"])
    assert partial.exit_code == 1
    assert fake_gh.repos["org/good"].payload["description"] == "updated"

    noop = runner.invoke(cli.app, ["apply", "--config-dir", str(tmp_path), "--repo", "org/good"])
    assert noop.exit_code == 0
    assert "nothing to do" in noop.stdout

    fake_gh.on("GET", "/repos/org/good", {"message": "Bad credentials"}, status=401)
    assert (
        runner.invoke(
            cli.app, ["plan", "--config-dir", str(tmp_path), "--repo", "org/good"]
        ).exit_code
        == 1
    )


def test_reconciler_preflight_401_and_interrupt(fake_gh: FakeGitHub) -> None:
    """Missing env var fails preflight; 401 aborts siblings; interrupt leaves unconfirmed."""

    async def _run() -> None:
        fake_gh.add_repo("org/a")
        fake_gh.add_repo("org/b")
        plans = await plan_repos(
            fake_gh.client,
            [
                ("org/a", SharedConfig(secrets=[Secret(name="S", value_from_env="MISSING_XYZ")])),
                ("org/b", SharedConfig(variables=[Variable(name="V", value="ok")])),
            ],
        )
        assert preflight_plan(plans[0]) is not None
        assert preflight_plan(plans[1]) is None
        await apply_plans([plans[1]], [])
        assert fake_gh.repos["org/b"].variables["V"]["value"] == "ok"

        fake_gh.on("GET", "/repos/org/a", {"message": "Bad credentials"}, status=401)
        with pytest.raises(BadCredentialsError):
            await plan_repos(fake_gh.client, [("org/a", SharedConfig()), ("org/b", SharedConfig())])

    asyncio.run(_run())

    async def _boom() -> None:
        raise KeyboardInterrupt

    async def _ok() -> None:
        pass

    p1 = Plan("org/one", [Change("labels", Action.CREATE, "a", None, "a", _ok)])
    p2 = Plan("org/two", [Change("labels", Action.CREATE, "b", None, "b", _boom)])
    int_reports: list[ApplyReport] = []
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(apply_plans([p1, p2], int_reports))
    assert len(int_reports) == 2
    assert int_reports[1].unconfirmed == 1


def test_projects_v2_and_roadmap_lifecycle(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end Projects v2 create/adopt/update + roadmap status/insights/reconcile."""
    board_sim = FakeProjectsBoard()
    fake_gh.on("POST", "/graphql", handler=board_sim.handle)
    _wire_cli(monkeypatch, fake_gh)

    proj_file = _write(
        tmp_path,
        "projects.yml",
        """\
owner: alice
title: Roadmap
fields:
  - name: Status
    data_type: single_select
    options:
      - {name: Todo, color: GRAY}
      - {name: In Progress, color: YELLOW}
      - {name: Done, color: GREEN}
  - name: Target
    data_type: date
""",
    )
    assert (
        runner.invoke(cli.app, ["projects", "validate", "--config", str(proj_file)]).exit_code == 0
    )
    assert runner.invoke(cli.app, ["projects", "plan", "--config", str(proj_file)]).exit_code == 0
    assert (
        runner.invoke(cli.app, ["projects", "apply", "--config", str(proj_file), "--yes"]).exit_code
        == 0
    )
    replan = runner.invoke(cli.app, ["projects", "plan", "--config", str(proj_file)])
    assert replan.exit_code == 0
    assert "in sync" in replan.stdout

    # Update single-select options in-place
    proj_file.write_text(
        proj_file.read_text(encoding="utf-8").replace(
            "- {name: Done, color: GREEN}",
            "- {name: Done, color: GREEN}\n      - {name: Blocked, color: RED}",
        ),
        encoding="utf-8",
    )
    assert (
        runner.invoke(cli.app, ["projects", "apply", "--config", str(proj_file), "--yes"]).exit_code
        == 0
    )

    # Number-addressed roadmap commands (status post, insights SVG, reconcile --yes)
    proj_file.write_text(
        re.sub(r"title: Roadmap", "number: 7", proj_file.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    svg_out = tmp_path / "insights.svg"
    assert runner.invoke(cli.app, ["projects", "status", "--config", str(proj_file)]).exit_code == 0
    assert len(board_sim.status_updates) == 1
    assert (
        runner.invoke(
            cli.app, ["projects", "insights", "--config", str(proj_file), "--output", str(svg_out)]
        ).exit_code
        == 0
    )
    assert svg_out.is_file()
    assert (
        runner.invoke(
            cli.app, ["projects", "reconcile", "--config", str(proj_file), "--yes"]
        ).exit_code
        == 0
    )
    assert board_sim.archived_items == ["PVTI_2"]

    # Direct roadmap helpers + board-missing / ambiguous-title errors
    cfg = ProjectsConfig.model_validate(
        {
            "owner": "alice",
            "number": 7,
            "fields": [{"name": "Target", "data_type": "date"}],
        }
    )
    gql_client = GraphQLClient(fake_gh.client)

    async def _check_helpers() -> None:
        board = await fetch_board(gql_client, cfg)
        assert isinstance(board, Board)
        assert isinstance(board.status_field, StatusFieldInfo)
        health, body = build_status_update(board, dt.date(2026, 12, 22))
        assert "r#10" in body
        assert "<svg" in render_insights_svg(board)
        await post_status_update(gql_client, board, health, body)
        assert plan_reconcile(gql_client, board, dt.date(2026, 12, 22), archive_after_days=30)

    asyncio.run(_check_helpers())

    missing_cfg = ProjectsConfig.model_validate(
        {"owner": "alice", "number": 999, "fields": [{"name": "T", "data_type": "date"}]}
    )
    fake_gh.on("POST", "/graphql", {"data": {"user": {"projectV2": None}}})
    with pytest.raises(ProjectNotFoundError):
        asyncio.run(ProjectsManager(gql_client).plan(missing_cfg))

    dup_cfg = ProjectsConfig.model_validate(
        {"owner": "alice", "title": "Dup", "fields": [{"name": "T", "data_type": "date"}]}
    )
    fake_gh.on(
        "POST",
        "/graphql",
        {
            "data": {
                "user": {
                    "id": "U_1",
                    "projectsV2": {
                        "nodes": [
                            {
                                "id": "1",
                                "number": 1,
                                "title": "Dup",
                                "closed": False,
                                "fields": {"nodes": []},
                            },
                            {
                                "id": "2",
                                "number": 2,
                                "title": "Dup",
                                "closed": False,
                                "fields": {"nodes": []},
                            },
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                }
            }
        },
    )
    with pytest.raises(AmbiguousProjectError):
        asyncio.run(ProjectsManager(gql_client).plan(dup_cfg))


def test_renamed_and_transferred_repositories(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same-owner renames warn and reconcile; cross-owner transfers are blocked."""
    fake_gh.add_repo("org/new-name", description="before")
    fake_gh.add_repo("org/new-archived", archived=True)
    fake_gh.add_repo("other-org/moved", description="before")
    fake_gh.add_repo("org/healthy", description="before")
    fake_gh.on(
        "GET",
        "/repos/org/old-name",
        status=301,
        headers={"Location": "https://api.github.com/repos/org/new-name"},
    )
    fake_gh.on(
        "GET",
        "/repos/org/old-archived",
        status=301,
        headers={"Location": "https://api.github.com/repos/org/new-archived"},
    )
    fake_gh.on(
        "GET",
        "/repos/org/moved",
        status=301,
        headers={"Location": "https://api.github.com/repos/other-org/moved"},
    )
    _wire_cli(monkeypatch, fake_gh)

    # Single same-owner renames warn and apply; case-only differs stay silent;
    # in-sync & managed-archived renames keep their ✓ in sync status lines in CLI output
    single_dir = tmp_path / "single"
    single_dir.mkdir()
    _write(
        single_dir,
        "active.yml",
        "repos: [org/old-name, ORG/HEALTHY]\nsettings:\n  description: after\n",
    )
    _write(
        single_dir,
        "archived.yml",
        "repos: [org/old-archived]\nsettings:\n  archived: true\n",
    )
    applied = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(single_dir), "--yes"])
    assert applied.exit_code == 0, applied.stdout + applied.stderr
    assert fake_gh.repos["org/new-name"].payload["description"] == "after"

    replan = runner.invoke(cli.app, ["plan", "--drift", "--config-dir", str(single_dir)])
    assert replan.exit_code == 0
    assert "✓ org/old-name: in sync" in replan.stdout
    assert "✓ org/old-archived: in sync (archived)" in replan.stdout
    assert "renamed on GitHub to org/new-name" in replan.stdout
    assert "renamed on GitHub to org/new-archived" in replan.stdout
    assert "(2 warning(s))" in replan.stdout

    # Cross-owner transfer is blocked with a diagnostic (never writes across owners)
    transfer_dir = tmp_path / "transfer"
    transfer_dir.mkdir()
    _write(transfer_dir, "fleet.yml", "repos: [org/moved]\nsettings:\n  description: stolen\n")
    transfer_res = runner.invoke(
        cli.app, ["apply", "--drift", "--config-dir", str(transfer_dir), "--yes"]
    )
    assert transfer_res.exit_code == 1
    assert "transferred to a different owner (other-org/moved)" in transfer_res.stdout
    assert fake_gh.repos["other-org/moved"].payload["description"] == "before"


def test_duplicate_repository_targets(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Colliding renamed, filtered, missing, and error targets block every affected plan."""
    fake_gh.add_repo("org/new-name", description="untouched")
    fake_gh.add_repo("org/new-archived", archived=True)
    fake_gh.add_repo("org/healthy", description="before")
    fake_gh.add_repo("Org/Cased")
    fake_gh.on(
        "GET",
        "/repos/org/old-name",
        status=301,
        headers={"Location": "https://api.github.com/repos/org/new-name"},
    )
    fake_gh.on(
        "GET",
        "/repos/org/old-archived",
        status=301,
        headers={"Location": "https://api.github.com/repos/org/new-archived"},
    )
    fake_gh.on("GET", "/repos/org/err-repo", {"message": "boom"}, status=403)
    fake_gh.on("GET", "/repos/ORG/CASED", {"message": "boom"}, status=403)
    fake_gh.on(
        "GET",
        "/repos/org/old-cased",
        status=301,
        headers={"Location": "https://api.github.com/repos/Org/Cased"},
    )
    _wire_cli(monkeypatch, fake_gh)

    _write(
        tmp_path,
        "fleet.yml",
        """\
repos:
  - org/old-name
  - org/new-name
  - org/old-archived
  - org/new-archived
  - org/healthy
settings:
  description: updated
""",
    )
    plan_res = runner.invoke(cli.app, ["plan", "--drift", "--config-dir", str(tmp_path)])
    assert plan_res.exit_code == 1
    for title in ("org/old-name", "org/new-name", "org/old-archived", "org/new-archived"):
        assert f"! [repo] {title}:" in plan_res.stdout
    assert "renamed on GitHub to org/new-name" not in plan_res.stdout

    filtered_dup = runner.invoke(
        cli.app, ["plan", "--config-dir", str(tmp_path), "--repo", "org/old-name"]
    )
    assert filtered_dup.exit_code == 1
    assert "! [repo] org/old-name:" in filtered_dup.stdout

    apply_res = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(tmp_path), "--yes"])
    assert apply_res.exit_code == 1
    assert fake_gh.repos["org/new-name"].payload["description"] == "untouched"
    assert fake_gh.repos["org/healthy"].payload["description"] == "updated"

    async def _direct_dups() -> None:
        dup_plans = await plan_repos(
            fake_gh.client,
            [
                ("org/missing", SharedConfig(settings=Settings(visibility="private"))),
                ("ORG/MISSING", SharedConfig(settings=Settings(visibility="private"))),
                ("org/err-repo", SharedConfig()),
                ("org/err-repo", SharedConfig()),
                ("ORG/CASED", SharedConfig()),
                ("org/old-cased", SharedConfig()),
            ],
        )
        assert all(plan.problems for plan in dup_plans)
        assert any("ORG/MISSING" in p.error for p in dup_plans[0].problems if p.error)
        assert any("org/missing" in p.error for p in dup_plans[1].problems if p.error)
        assert any("more than once" in p.error for p in dup_plans[2].problems if p.error)
        assert any("(Org/Cased)" in p.error for p in dup_plans[4].problems if p.error)
        assert any("(Org/Cased)" in p.error for p in dup_plans[5].problems if p.error)
        assert not dup_plans[5].warnings

    asyncio.run(_direct_dups())
