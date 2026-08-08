"""Phase K: the Azure DevOps ScrumProvider, against recorded payloads.

Only the HTTP call is replaced. Everything above it — URL construction, auth
discovery, HTML stripping, state mapping, child ordering, error classification — is
the code that will run against a real organisation.

The question this file answers is not "does ADO work". It is **"did `ScrumProvider`
survive contact with a system nobody designed it for?"** ADO has iterations rather
than sprints, a 1–4 priority scale, hierarchy links instead of a subtask list, and
three different state vocabularies. If the port had needed widening to fit, the port
was wrong.
"""

from __future__ import annotations

import pytest

from shellmate.adapters.scrum.azure_devops import (
    AzureDevOpsScrumProvider,
    _state,
    _strip_html,
)
from shellmate.core.scrum import (
    ScrumProvider,
    ScrumProviderError,
    SprintState,
    TaskProviderState,
    normalize_subtasks,
)
from tests.fixtures import ado


class Recorded(AzureDevOpsScrumProvider):
    """The real adapter with only `_get`/`_post` replaced."""

    def __init__(self, **kw):
        super().__init__(organization="contoso", project="Web", team="Web Team", **kw)
        self._token = ("Basic", "fake")
        self.gets: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict]] = []
        self.no_iterations = False

    async def _get(self, url, params=None):
        params = params or {}
        self.gets.append((url, params))
        if "iterations/" in url and url.endswith("workitems"):
            return ado.ITERATION_WORKITEMS
        if "work/teamsettings/iterations" in url:
            return ado.NO_ITERATIONS if self.no_iterations else ado.ITERATIONS
        if "wit/workitems" in url:
            ids = [int(i) for i in str(params.get("ids", "")).split(",") if i]
            return {"value": [ado.WORK_ITEMS[i] for i in ids if i in ado.WORK_ITEMS]}
        raise AssertionError(f"unexpected GET {url}")

    async def _post(self, url, payload, api_version=None):
        self.posts.append((url, payload))
        return {"id": 1}


@pytest.fixture
def ado_provider():
    return Recorded()


# ── the port ────────────────────────────────────────────────────────────────
def test_it_satisfies_the_scrum_provider_port(ado_provider):
    assert isinstance(ado_provider, ScrumProvider)
    assert ado_provider.name == "azure_devops"


async def test_the_current_iteration_becomes_the_sprint(ado_provider):
    sprint = await ado_provider.get_active_sprint("/irrelevant/repo/path")
    assert sprint.name == "Sprint 31"
    assert sprint.state is SprintState.ACTIVE
    assert sprint.starts_at and sprint.ends_at
    assert sprint.raw["path"].endswith("Sprint 31")


async def test_no_current_iteration_is_no_sprint_not_an_error(ado_provider):
    ado_provider.no_iterations = True
    assert await ado_provider.get_active_sprint("") is None


# ── work items → tasks ──────────────────────────────────────────────────────
async def test_only_top_level_work_items_become_tasks(ado_provider):
    """Children are subtasks. Listing them as tasks would run each one twice."""
    sprint = await ado_provider.get_active_sprint("")
    tasks = await ado_provider.list_tasks(sprint)
    assert [t.id for t in tasks] == ["1001", "1004", "1005"]


async def test_done_and_removed_items_are_returned_so_drift_is_visible(ado_provider):
    """Filtering here would make a task the team removed look like it vanished."""
    sprint = await ado_provider.get_active_sprint("")
    by_id = {t.id: t for t in await ado_provider.list_tasks(sprint)}
    assert by_id["1005"].state is TaskProviderState.REMOVED
    assert by_id["1005"].is_executable() is False
    assert by_id["1004"].is_executable() is True


async def test_html_descriptions_become_prose_an_agent_can_read(ado_provider):
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")
    assert "<" not in task.description and "<" not in task.acceptance_criteria
    assert "Add the link and the page behind it." in task.description
    assert "- Link visible" in task.acceptance_criteria
    assert "- Routes to /tools" in task.acceptance_criteria


async def test_priority_maps_straight_across_and_defaults_the_way_ado_does(ado_provider):
    """ADO is 1..4 with 1 highest — already our 'lower dispatches first' convention."""
    sprint = await ado_provider.get_active_sprint("")
    by_id = {t.id: t for t in await ado_provider.list_tasks(sprint)}
    assert by_id["1001"].priority == 1
    assert by_id["1004"].priority == 2       # unset; ADO's own UI shows 2
    assert by_id["1005"].priority == 4


async def test_the_url_is_the_one_a_human_can_click(ado_provider):
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")
    assert "_workitems/edit/1001" in task.url      # not the _apis REST endpoint
    assert "_apis" not in task.url


async def test_the_assignee_is_a_name_not_a_json_blob(ado_provider):
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")
    assert task.assignee == "Feifei Jin"


# ── children → subtasks ─────────────────────────────────────────────────────
async def test_children_are_ordered_by_the_humans_backlog_rank(ado_provider):
    """The fixture returns them in the wrong order on purpose."""
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")
    subs = await ado_provider.list_subtasks(task)
    assert [s.title for s in subs] == ["Add the toolbar button", "Create the tools page"]
    assert [s.order for s in subs] == [1, 2]
    assert normalize_subtasks(subs) == subs          # already canonical


async def test_a_child_already_done_is_reported_as_done(ado_provider):
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")
    subs = await ado_provider.list_subtasks(task)
    assert subs[0].state is TaskProviderState.DONE   # subtasks.py will skip it


async def test_a_task_with_no_children_has_no_subtasks(ado_provider):
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1004")
    assert await ado_provider.list_subtasks(task) == []


async def test_parent_links_are_not_mistaken_for_children(ado_provider):
    """1001 has a Hierarchy-Reverse link to 999. Following it would execute the
    epic that contains this task."""
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")
    subs = await ado_provider.list_subtasks(task)
    assert "999" not in [s.id for s in subs]


# ── state vocabularies ──────────────────────────────────────────────────────
def test_the_three_built_in_process_templates_all_map():
    for name in ("New", "Approved", "Active", "Resolved", "Closed", "Removed"):
        assert _state(name) is not TaskProviderState.UNKNOWN, name   # Agile
    for name in ("New", "Committed", "Done", "Removed"):
        assert _state(name) is not TaskProviderState.UNKNOWN, name   # Scrum
    for name in ("Proposed", "Active", "Resolved", "Closed"):
        assert _state(name) is not TaskProviderState.UNKNOWN, name   # CMMI


def test_a_customised_state_name_is_workable_rather_than_refused():
    """Companies rename columns. Refusing to run the work would be obnoxious."""
    unknown = _state("Awaiting Sign-off")
    assert unknown is TaskProviderState.UNKNOWN
    from shellmate.core.scrum import TaskRef
    assert TaskRef(id="1", sprint_id="s", title="t", state=unknown).is_executable()


# ── the one write ───────────────────────────────────────────────────────────
async def test_report_status_posts_a_comment_and_changes_nothing_else(ado_provider):
    """Moving a work item to Active is a claim about the team's board that a human
    may have deliberately not made — and undoing it is manual."""
    sprint = await ado_provider.get_active_sprint("")
    task = next(t for t in await ado_provider.list_tasks(sprint) if t.id == "1001")

    await ado_provider.report_status(task, "in review",
                                     "opened a pull request",
                                     {"PR": "https://dev.azure.com/pr/7"})

    assert len(ado_provider.posts) == 1
    url, payload = ado_provider.posts[0]
    assert url.endswith("wit/workItems/1001/comments")
    assert set(payload) == {"text"}                       # nothing but a comment
    assert "ShellMate" in payload["text"] and "in review" in payload["text"]
    assert "https://dev.azure.com/pr/7" in payload["text"]

    # and no PATCH-shaped call was made at all
    assert not any("$ops" in str(p) or "op" in p for _, p in ado_provider.posts)


# ── configuration and failure modes ─────────────────────────────────────────
def test_on_prem_urls_are_supported_because_that_is_who_this_is_for():
    provider = AzureDevOpsScrumProvider(
        organization="DefaultCollection", project="Web",
        base_url="https://tfs.corp.local/tfs", verify_tls=False)
    url = provider._project_url("wit/workitems")
    assert url == "https://tfs.corp.local/tfs/DefaultCollection/Web/_apis/wit/workitems"
    assert provider.verify_tls is False


def test_the_team_scopes_the_iteration_query_but_not_the_work_items():
    provider = AzureDevOpsScrumProvider(organization="c", project="Web", team="Web Team")
    assert "Web/Web Team/_apis" in provider._team_url("work/teamsettings/iterations")
    assert "Web/_apis" in provider._project_url("wit/workitems")


async def test_missing_configuration_says_what_to_set():
    ok, why = await AzureDevOpsScrumProvider(organization="", project="").available()
    assert ok is False
    assert "AZURE_DEVOPS_ORG" in why and "AZURE_DEVOPS_PROJECT" in why


async def test_missing_credentials_are_fatal_and_explain_the_scope_needed(monkeypatch):
    monkeypatch.delenv("AZURE_DEVOPS_EXT_PAT", raising=False)
    monkeypatch.delenv("SYSTEM_ACCESSTOKEN", raising=False)
    provider = AzureDevOpsScrumProvider(organization="c", project="p")

    async def no_az():
        return None

    provider._az_token = no_az
    ok, why = await provider.available()
    assert ok is False
    assert "AZURE_DEVOPS_EXT_PAT" in why and "stores no token" in why


def test_a_pat_is_sent_as_basic_auth_with_an_empty_username(monkeypatch):
    import asyncio
    import base64
    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "s3cret")
    provider = AzureDevOpsScrumProvider(organization="c", project="p")
    header = asyncio.run(provider._auth_header())
    assert header.startswith("Basic ")
    assert base64.b64decode(header.split()[1]).decode() == ":s3cret"


class _Response:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def test_auth_failures_are_fatal_and_transient_ones_are_not():
    provider = AzureDevOpsScrumProvider(organization="c", project="p")
    for status in (401, 403):
        with pytest.raises(ScrumProviderError) as err:
            provider._decode(_Response(status), "u")
        assert err.value.fatal and "scopes" in str(err.value)

    with pytest.raises(ScrumProviderError) as err:
        provider._decode(_Response(503), "u")
    assert err.value.fatal is False           # retrying next tick can help


def test_a_sign_in_page_returned_with_a_200_is_treated_as_an_auth_failure():
    """ADO redirects unauthenticated browsers to a login page — with status 200."""
    provider = AzureDevOpsScrumProvider(organization="c", project="p")
    with pytest.raises(ScrumProviderError) as err:
        provider._decode(_Response(200, None, "<html>Sign in</html>"), "u")
    assert err.value.fatal and "sign-in" in str(err.value)


def test_a_wrong_project_name_says_so_rather_than_retrying_forever():
    provider = AzureDevOpsScrumProvider(organization="c", project="typo")
    with pytest.raises(ScrumProviderError) as err:
        provider._decode(_Response(404), "https://dev.azure.com/c/typo/_apis/x")
    assert err.value.fatal and "organization/project/team" in str(err.value)


# ── html stripping ──────────────────────────────────────────────────────────
def test_html_stripping_handles_what_ado_actually_stores():
    assert _strip_html("<div>a<br>b</div>") == "a\nb"
    assert _strip_html("<ul><li>one</li><li>two</li></ul>") == "- one\n- two"
    assert _strip_html("R&amp;D &lt;tag&gt; &quot;q&quot;") == 'R&D <tag> "q"'
    assert _strip_html("") == ""
    assert _strip_html("plain text") == "plain text"
