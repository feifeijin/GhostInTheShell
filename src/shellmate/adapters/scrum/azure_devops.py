"""Azure DevOps as a ScrumProvider — the enterprise validation target (Phase K).

The point of this adapter is not Azure DevOps. It is proving that `ScrumProvider`
survives contact with a system nobody designed it for: ADO has iterations rather than
sprints, work items rather than tasks, a four-level priority scale, hierarchy links
instead of a subtask list, and half a dozen state names per process template.

If the port needed widening to fit ADO, the port was wrong. It did not.

**Credentials (ARCHITECTURE.md §15.1).** This adapter stores nothing. It uses, in
order: `AZURE_DEVOPS_EXT_PAT` (the variable the `az devops` CLI itself reads), then
`System.AccessToken` if running inside a pipeline, then `az account get-access-token`.
If none works, `available()` says so in words a person can act on.

**On-prem and self-hosted.** `base_url` is configurable, because Azure DevOps Server
lives at `https://tfs.corp.local/tfs/DefaultCollection` and an adapter that hardcodes
`dev.azure.com` is useless to exactly the customers this phase targets.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
from typing import Any

from shellmate.core.scrum import (
    ScrumProviderError,
    SprintRef,
    SprintState,
    SubtaskRef,
    TaskProviderState,
    TaskRef,
)

log = logging.getLogger(__name__)

CLOUD_BASE = "https://dev.azure.com"
API_VERSION = "7.1"

#: ADO state names vary by process template (Agile, Scrum, CMMI) and can be
#: customised per project. Mapping by lowercase name covers the three built-ins;
#: anything unrecognised becomes UNKNOWN, which `is_executable()` treats as workable.
#: That is the right default — refusing to run a task because a company renamed a
#: column would be obnoxious.
_STATES = {
    "new": TaskProviderState.NEW,
    "proposed": TaskProviderState.NEW,
    "to do": TaskProviderState.READY,
    "approved": TaskProviderState.READY,
    "ready": TaskProviderState.READY,
    "open": TaskProviderState.READY,
    "active": TaskProviderState.IN_PROGRESS,
    "in progress": TaskProviderState.IN_PROGRESS,
    "committed": TaskProviderState.IN_PROGRESS,
    "doing": TaskProviderState.IN_PROGRESS,
    "resolved": TaskProviderState.DONE,
    "closed": TaskProviderState.DONE,
    "done": TaskProviderState.DONE,
    "completed": TaskProviderState.DONE,
    "removed": TaskProviderState.REMOVED,
    "cut": TaskProviderState.REMOVED,
}

TITLE = "System.Title"
DESCRIPTION = "System.Description"
STATE = "System.State"
CRITERIA = "Microsoft.VSTS.Common.AcceptanceCriteria"
PRIORITY = "Microsoft.VSTS.Common.Priority"
STACK_RANK = "Microsoft.VSTS.Common.StackRank"
ASSIGNED = "System.AssignedTo"
CHILD_LINK = "System.LinkTypes.Hierarchy-Forward"


def _state(value: Any) -> TaskProviderState:
    return _STATES.get(str(value or "").strip().lower(), TaskProviderState.UNKNOWN)


def _strip_html(text: str) -> str:
    """ADO stores descriptions as HTML. Agents read prose.

    Deliberately crude — a full HTML parser would be a dependency and a security
    surface for something whose only job is to stop `<div>` appearing in a prompt.
    """
    import re
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", text or "", flags=re.I)
    text = re.sub(r"<li[^>]*>", "- ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    for entity, char in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
                         ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        text = text.replace(entity, char)
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


class AzureDevOpsScrumProvider:
    name = "azure_devops"

    def __init__(self, organization: str = "", project: str = "", team: str = "",
                 base_url: str = CLOUD_BASE, verify_tls: bool = True,
                 timeout_s: float = 30.0) -> None:
        self.organization = organization or os.environ.get("AZURE_DEVOPS_ORG", "")
        self.project = project or os.environ.get("AZURE_DEVOPS_PROJECT", "")
        self.team = team or os.environ.get("AZURE_DEVOPS_TEAM", "")
        self.base_url = (base_url or os.environ.get("AZURE_DEVOPS_URL")
                         or CLOUD_BASE).rstrip("/")
        # Self-signed certificates are normal on Azure DevOps Server. Opting out is
        # explicit and per-provider rather than a global env var, so it cannot be
        # switched on by accident for the cloud.
        self.verify_tls = verify_tls
        self.timeout_s = timeout_s
        self._token: tuple[str, str] | None = None   # (scheme, value)

    # -- URLs --------------------------------------------------------------
    def _project_url(self, path: str) -> str:
        return f"{self.base_url}/{self.organization}/{self.project}/_apis/{path}"

    def _team_url(self, path: str) -> str:
        scope = f"{self.project}/{self.team}" if self.team else self.project
        return f"{self.base_url}/{self.organization}/{scope}/_apis/{path}"

    # -- auth --------------------------------------------------------------
    async def _auth_header(self) -> str:
        if self._token is None:
            self._token = await self._discover_token()
        scheme, value = self._token
        return f"{scheme} {value}"

    async def _discover_token(self) -> tuple[str, str]:
        pat = (os.environ.get("AZURE_DEVOPS_EXT_PAT")
               or os.environ.get("SYSTEM_ACCESSTOKEN"))
        if pat:
            # ADO's basic auth wants an empty username and the PAT as the password.
            encoded = base64.b64encode(f":{pat}".encode()).decode()
            return "Basic", encoded
        token = await self._az_token()
        if token:
            return "Bearer", token
        raise ScrumProviderError(
            "no Azure DevOps credentials: set AZURE_DEVOPS_EXT_PAT to a personal "
            "access token with Work Items (read), or run `az login`. ShellMate "
            "stores no token of its own.",
            fatal=True, error_class="scrum_auth")

    async def _az_token(self) -> str | None:
        if shutil.which("az") is None:
            return None
        proc = await asyncio.create_subprocess_exec(
            "az", "account", "get-access-token", "--resource",
            "499b84ac-1321-427f-aa17-267ca6975798",  # the Azure DevOps resource id
            "-o", "json",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return None
        try:
            return str(json.loads(out).get("accessToken") or "") or None
        except json.JSONDecodeError:
            return None

    # -- HTTP --------------------------------------------------------------
    async def _get(self, url: str, params: dict[str, Any] | None = None) -> dict:
        """The single network seam. Tests replace this with recorded fixtures."""
        import httpx

        query = {"api-version": API_VERSION, **(params or {})}
        headers = {"Authorization": await self._auth_header(),
                   "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s,
                                         verify=self.verify_tls) as client:
                response = await client.get(url, params=query, headers=headers)
        except httpx.HTTPError as exc:
            raise ScrumProviderError(f"Azure DevOps unreachable: {exc}",
                                     error_class="scrum_unreachable") from exc
        return self._decode(response, url)

    def _decode(self, response: Any, url: str) -> dict:
        if response.status_code in (401, 403):
            raise ScrumProviderError(
                f"Azure DevOps rejected the credentials ({response.status_code}). "
                f"Check the PAT's scopes: Work Items (read) is the minimum.",
                fatal=True, error_class="scrum_auth")
        if response.status_code == 404:
            raise ScrumProviderError(
                f"not found: {url} — check organization/project/team names",
                fatal=True, error_class="scrum_not_found")
        if response.status_code >= 400:
            raise ScrumProviderError(
                f"Azure DevOps returned {response.status_code} for {url}",
                error_class="scrum_http_error")
        try:
            return response.json()
        except ValueError as exc:
            # An HTML login page with a 200 is ADO's way of saying "not authenticated".
            raise ScrumProviderError(
                "Azure DevOps returned a non-JSON response — this usually means the "
                "request was redirected to a sign-in page; check authentication",
                fatal=True, error_class="scrum_auth") from exc

    # -- reads -------------------------------------------------------------
    async def available(self) -> tuple[bool, str]:
        if not self.organization or not self.project:
            return False, ("azure_devops needs an organization and project — set "
                           "AZURE_DEVOPS_ORG and AZURE_DEVOPS_PROJECT, or configure "
                           "them in shellmate.toml")
        try:
            await self._auth_header()
        except ScrumProviderError as exc:
            return False, str(exc)
        return True, f"{self.base_url}/{self.organization}/{self.project}"

    async def get_active_sprint(self, project_ref: str) -> SprintRef | None:
        """The team's current iteration. `project_ref` is ignored — the sprint is
        identified by the ADO team, not by the local repository path."""
        data = await self._get(
            self._team_url("work/teamsettings/iterations"),
            {"$timeframe": "current"})
        iterations = data.get("value") or []
        if not iterations:
            return None
        it = iterations[0]
        attrs = it.get("attributes") or {}
        return SprintRef(
            id=str(it.get("id") or ""),
            name=str(it.get("name") or "iteration"),
            # ADO iterations have no goal field. Rather than invent one, we leave it
            # empty; the Task's own acceptance criteria carry the intent.
            goal="",
            state=self._sprint_state(attrs.get("timeFrame")),
            starts_at=_parse_dt(attrs.get("startDate")),
            ends_at=_parse_dt(attrs.get("finishDate")),
            url=str(it.get("url") or ""),
            raw={"path": it.get("path"), **it})

    @staticmethod
    def _sprint_state(timeframe: Any) -> SprintState:
        return {"current": SprintState.ACTIVE, "future": SprintState.FUTURE,
                "past": SprintState.CLOSED}.get(str(timeframe or "").lower(),
                                                SprintState.UNKNOWN)

    async def list_tasks(self, sprint: SprintRef) -> list[TaskRef]:
        """Every work item in the iteration, including done and removed ones.

        The orchestrator needs to see disappearance, not just presence, so filtering
        here would break drift detection (PLAN-v0.2 §6.2).
        """
        listing = await self._get(
            self._team_url(f"work/teamsettings/iterations/{sprint.id}/workitems"))
        ids = [str(rel.get("target", {}).get("id"))
               for rel in (listing.get("workItemRelations") or [])
               # A relation with no source is a top-level item; children come back
               # with their parent as source and are fetched as subtasks instead.
               if rel.get("source") is None and rel.get("target")]
        items = await self._work_items(ids)
        return [self._task(item, sprint) for item in items]

    async def _work_items(self, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        # ADO caps a batch at 200 ids.
        for chunk in (ids[i:i + 200] for i in range(0, len(ids), 200)):
            if not chunk:
                continue
            data = await self._get(self._project_url("wit/workitems"),
                                   {"ids": ",".join(chunk), "$expand": "relations"})
            out.extend(data.get("value") or [])
        return out

    def _task(self, item: dict, sprint: SprintRef) -> TaskRef:
        fields = item.get("fields") or {}
        assigned = fields.get(ASSIGNED) or {}
        return TaskRef(
            id=str(item.get("id") or ""),
            sprint_id=sprint.id,
            title=str(fields.get(TITLE) or f"Work item {item.get('id')}"),
            description=_strip_html(str(fields.get(DESCRIPTION) or "")),
            acceptance_criteria=_strip_html(str(fields.get(CRITERIA) or "")),
            # ADO priority is 1..4 with 1 highest, which is already our convention
            # (lower dispatches first). Unset means 2 in ADO's own UI.
            priority=int(fields.get(PRIORITY) or 2),
            state=_state(fields.get(STATE)),
            assignee=str(assigned.get("displayName") or "") if isinstance(assigned, dict)
            else str(assigned or ""),
            url=_browser_url(item),
            raw=item)

    async def list_subtasks(self, task: TaskRef) -> list[SubtaskRef]:
        """Child work items, ordered by the human's backlog order.

        ADO expresses order as `StackRank` (a float, ascending). Where it is missing
        we fall back to the id, which at least makes execution reproducible.
        """
        relations = (task.raw or {}).get("relations") or []
        child_ids = [str(rel.get("url", "").rsplit("/", 1)[-1])
                     for rel in relations if rel.get("rel") == CHILD_LINK]
        child_ids = [cid for cid in child_ids if cid.isdigit()]
        if not child_ids:
            return []

        items = await self._work_items(child_ids)
        ranked = sorted(
            items,
            key=lambda i: (float((i.get("fields") or {}).get(STACK_RANK) or 1e12),
                           int(i.get("id") or 0)))
        return [
            SubtaskRef(
                id=str(item.get("id") or ""), task_id=task.id, order=order,
                title=str((item.get("fields") or {}).get(TITLE) or ""),
                description=_strip_html(
                    str((item.get("fields") or {}).get(DESCRIPTION) or "")),
                state=_state((item.get("fields") or {}).get(STATE)),
                url=_browser_url(item), raw=item)
            for order, item in enumerate(ranked, 1)]

    # -- the one write -----------------------------------------------------
    async def report_status(self, task: TaskRef, status: str, note: str = "",
                            links: dict[str, str] | None = None) -> None:
        """Post a comment. **Never** changes state, title, priority or scope.

        The plan allowed an optional state write-back. Building it, that looked like
        a mistake: moving a work item to "Active" is a claim about the team's board
        that a human may have deliberately not made, and undoing it is manual. A
        comment says the same thing and takes nothing away from anyone.
        """
        body = [f"**ShellMate:** {status}"]
        if note:
            body.append(note)
        for label, url in (links or {}).items():
            body.append(f"{label}: {url}")
        await self._post(
            self._project_url(f"wit/workItems/{task.id}/comments"),
            {"text": "<br>".join(body)},
            api_version="7.1-preview.3")

    async def _post(self, url: str, payload: dict,
                    api_version: str = API_VERSION) -> dict:
        import httpx

        headers = {"Authorization": await self._auth_header(),
                   "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s,
                                         verify=self.verify_tls) as client:
                response = await client.post(url, params={"api-version": api_version},
                                             headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ScrumProviderError(f"Azure DevOps unreachable: {exc}",
                                     error_class="scrum_unreachable") from exc
        return self._decode(response, url)


def _browser_url(item: dict) -> str:
    """The link a human can click, not the API URL.

    `_links.html.href` is the browser URL; `url` is the REST endpoint. Putting the
    latter in a demo brief would send a reader to a wall of JSON.
    """
    html = ((item.get("_links") or {}).get("html") or {}).get("href")
    return str(html or item.get("url") or "")


def _parse_dt(value: Any):
    from datetime import datetime
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
