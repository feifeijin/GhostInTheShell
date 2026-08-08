# Running a sprint from Azure DevOps

ShellMate reads your ADO iteration and executes it. It **never** writes your work
items' state, title, priority or scope — the only write it makes is a comment, and
even that is opt-in.

## Setup

### 1. A token, or your `az` login

ShellMate stores no credential of its own. It uses, in order:

1. `AZURE_DEVOPS_EXT_PAT` — the same variable the `az devops` CLI reads;
2. `SYSTEM_ACCESSTOKEN` — if you are running inside an ADO pipeline;
3. `az account get-access-token` — if you are signed in with `az login`.

A personal access token needs **Work Items (Read)**. Add **Work Items (Read & Write)**
only if you want the status comments.

```bash
export AZURE_DEVOPS_EXT_PAT="..."      # keep it out of your shell history
```

### 2. Point ShellMate at the project

`~/.config/shellmate/config.toml`:

```toml
[scrum]
provider = "azure_devops"
mode = "team"                 # almost certainly, if this is a shared ADO project
max_concurrent_tasks = 2
```

and the environment:

```bash
export AZURE_DEVOPS_ORG="contoso"
export AZURE_DEVOPS_PROJECT="Web"
export AZURE_DEVOPS_TEAM="Web Team"       # optional; scopes the iteration lookup
```

### Azure DevOps Server (on-prem)

```bash
export AZURE_DEVOPS_URL="https://tfs.corp.local/tfs"
export AZURE_DEVOPS_ORG="DefaultCollection"
```

Self-signed certificates are common on-prem. TLS verification is on by default and
disabling it is an explicit per-provider setting, never a global environment variable
— so it cannot be switched off for the cloud by accident.

## How your board maps

| Azure DevOps | ShellMate |
|---|---|
| Current iteration for the team | the sprint |
| Top-level work items in it | tasks |
| Child work items (`Hierarchy-Forward`) | subtasks, ordered by `StackRank` |
| `Microsoft.VSTS.Common.Priority` (1–4) | priority — 1 runs first (unset ⇒ 2) |
| `Microsoft.VSTS.Common.AcceptanceCriteria` | given to both the developer and the reviewer |
| `System.Description` | the task description (HTML is stripped to prose) |
| `System.State` | Agile, Scrum and CMMI vocabularies are all recognised |

A state name your organisation invented ("Awaiting Sign-off") is treated as
**workable** rather than refused. Refusing to run work because a company renamed a
column would be obnoxious; if you want ShellMate to skip something, move it out of
the iteration or set it to a Done/Removed state.

## What ShellMate writes back

Nothing, unless you turn it on:

```toml
[scrum]
report_status = true
```

Even then, it posts a **comment** — "ShellMate: in review · PR: <url>" — and nothing
else. It does not move the card.

That was a deliberate narrowing during implementation. The plan allowed a state
write-back, and building it made the problem obvious: moving a work item to *Active*
is a claim about your team's board that a human may have deliberately not made, and
undoing it is manual. A comment says the same thing and takes nothing away from
anyone.

## Team Mode is the default assumption here

If this ADO project has colleagues in it, use `mode = "team"`. ShellMate will:

- implement the technical parts of review comments and push fixes;
- **draft** replies to your reviewers and never send them;
- refuse to merge, under any configuration.

See [SPRINTS.md](SPRINTS.md) for the day-to-day workflow and
[adr/0012-human-boundary.md](adr/0012-human-boundary.md) for why.

## Status: what is proven and what is not

| | |
|---|---|
| ✅ | `AzureDevOpsScrumProvider` — iterations, work items, ordered children, acceptance criteria, three state vocabularies, on-prem URLs, auth discovery, error classification |
| ✅ | passes the same `ScrumProvider` contract suite as the file provider, unchanged |
| ⬜ | **never run against a real Azure DevOps organisation** |
| ⬜ | `AzureDevOpsVcsProvider` — pull requests still go through GitHub |

The adapter is tested against recorded payloads, which proves the mapping and the
failure handling but not the API surface. The first real run is the interesting one;
expect to find at least one field that ADO returns differently than documented.

Generalising the contract suite for a second provider already found one design flaw:
it required `sprint.goal`, which ADO iterations do not have. Requiring a field only
one tracker has is a contract written for one tracker — the requirement was dropped
rather than faked.
