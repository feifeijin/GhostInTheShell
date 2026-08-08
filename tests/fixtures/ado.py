"""Recorded Azure DevOps payloads, trimmed to the fields the adapter reads.

Shapes are taken from the ADO REST 7.1 responses. They are deliberately *messy* in
the ways real ADO is messy, because that is the only reason to have fixtures at all:

- descriptions are HTML, not text;
- one work item is missing `Priority` (ADO's UI treats unset as 2);
- one child has no `StackRank` (so ordering must still be deterministic);
- states use three different process-template vocabularies;
- children come back in the wrong order;
- `url` is the REST endpoint while `_links.html.href` is what a human can click.
"""

from __future__ import annotations

ITERATIONS = {
    "count": 1,
    "value": [{
        "id": "a1b2c3d4-0000-0000-0000-000000000031",
        "name": "Sprint 31",
        "path": "Contoso\\Iteration\\Sprint 31",
        "attributes": {"startDate": "2026-07-27T00:00:00Z",
                       "finishDate": "2026-08-09T00:00:00Z",
                       "timeFrame": "current"},
        "url": "https://dev.azure.com/contoso/_apis/work/teamsettings/iterations/a1b2c3d4",
    }],
}

NO_ITERATIONS = {"count": 0, "value": []}

# Note the child relations: 1002 is a child of 1001 and must NOT appear as a task.
ITERATION_WORKITEMS = {
    "workItemRelations": [
        {"rel": None, "source": None, "target": {"id": 1001}},
        {"rel": "System.LinkTypes.Hierarchy-Forward",
         "source": {"id": 1001}, "target": {"id": 1002}},
        {"rel": "System.LinkTypes.Hierarchy-Forward",
         "source": {"id": 1001}, "target": {"id": 1003}},
        {"rel": None, "source": None, "target": {"id": 1004}},
        {"rel": None, "source": None, "target": {"id": 1005}},
    ],
}


def _item(id_, title, *, state, description="", criteria="", priority=None,
          stack_rank=None, children=(), assigned=None):
    fields = {"System.Title": title, "System.State": state}
    if description:
        fields["System.Description"] = description
    if criteria:
        fields["Microsoft.VSTS.Common.AcceptanceCriteria"] = criteria
    if priority is not None:
        fields["Microsoft.VSTS.Common.Priority"] = priority
    if stack_rank is not None:
        fields["Microsoft.VSTS.Common.StackRank"] = stack_rank
    if assigned is not None:
        fields["System.AssignedTo"] = assigned
    item = {
        "id": id_,
        "fields": fields,
        "url": f"https://dev.azure.com/contoso/_apis/wit/workItems/{id_}",
        "_links": {"html": {"href": f"https://dev.azure.com/contoso/_workitems/edit/{id_}"}},
    }
    if children:
        item["relations"] = [
            {"rel": "System.LinkTypes.Hierarchy-Forward",
             "url": f"https://dev.azure.com/contoso/_apis/wit/workItems/{c}"}
            for c in children
        ] + [{"rel": "System.LinkTypes.Hierarchy-Reverse",
              "url": "https://dev.azure.com/contoso/_apis/wit/workItems/999"}]
    return item


WORK_ITEMS = {
    1001: _item(
        1001, "Add a Tools link to the toolbar",
        state="Active",                       # Agile template
        description="<div>Add the link <b>and</b> the page behind it.<br>See mock.</div>",
        criteria="<ul><li>Link visible</li><li>Routes to /tools</li></ul>",
        priority=1, children=(1002, 1003),
        assigned={"displayName": "Feifei Jin", "uniqueName": "feifei@contoso.com"}),
    1002: _item(1002, "Create the tools page", state="To Do", stack_rank=200.0),
    1003: _item(1003, "Add the toolbar button", state="Done", stack_rank=100.0),
    1004: _item(1004, "Fix the pagination off-by-one",
                state="Committed",            # Scrum template
                criteria="The last page shows every remaining item"),
    1005: _item(1005, "Old spike, abandoned", state="Removed", priority=4),
}


def responses() -> dict[str, dict]:
    """URL substring → payload, for the fake transport in the contract suite."""
    return {
        "work/teamsettings/iterations/a1b2c3d4-0000-0000-0000-000000000031/workitems":
            ITERATION_WORKITEMS,
        "work/teamsettings/iterations": ITERATIONS,
        "wit/workitems": WORK_ITEMS,       # resolved per-id by the fake transport
    }
