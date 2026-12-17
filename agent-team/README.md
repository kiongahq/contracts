# Agent team contract

The documents the console, the gateway, the designer runner and the sandbox manager
agree on for agent teams: a coordinator that spawns parallel workers, which use tools
and sandboxed workspaces, message each other and hand back reports.

The words **must**, **must not** and **never** in this document are normative. An
implementation that breaks one of these rules is wrong even if every document it
produces validates.

| File | What it defines |
| --- | --- |
| `agent-definition.v1.schema.json` | A reusable agent (`adf-…`), `/api/v1/agent-definitions`. |
| `team.v1.schema.json` | A coordinator, members, brief and limits (`atm-…`), `/api/v1/agent-teams`. |
| `team-run-event.v1.schema.json` | One entry in a team run's event log. |
| `runner-turn-request.v1.schema.json`, `runner-turn-response.v1.schema.json` | `POST /agent-turns` on the designer runner: one model call, stored nowhere. |
| `runner-embedding-request.v1.schema.json`, `runner-embedding-response.v1.schema.json` | `POST /embeddings` on the designer runner: a query vector, stored nowhere. |
| `sandbox-api.v1.schema.json` | The sandbox manager's HTTP bodies, operations, environment and labels. Validate against the `$defs` entry that `x-operations` names. |
| `template.v1.schema.json`, `templates/*.json` | Starter teams `code-change`, `research` and `decision-panel`. |
| `examples/valid/<target>--<case>.json` | Documents that must validate. The target is a schema, or `sandbox.<def>`. |
| `examples/invalid/*.json` | `{target, why, path, message, document}`: a document with one thing wrong, and the error it must produce. |

IDs: definitions `adf-`, teams `atm-`, runs `atr-`, workers `atw-`, each followed by 24
hex characters. Connection references use `api-`. `agd-` (agent designs) and `agt-`
(deployed agents) are other resources and are rejected here.

Definitions and teams use optimistic concurrency. An update body must carry the current
`revision`; a stale or missing one returns 409 `revision_conflict` with the latest
document. A create body has no `revision`.

These are closed contracts: a reader rejects a field the schema does not list. A new
field is added here and released before any writer emits it.

The schemas check structure only. These rules live in the gateway or the manager:
definition name uniqueness, member existence, `max_concurrent_workers` not above
`max_workers_total`, and whether a repository host, image or runtime is allowed.
For swarms, the gateway must reject `max_workers_total` below the member count.

## Personas and swarm teams

An agent definition can carry a `persona`. The coordinator can have its own
`coordinator.persona`. The gateway snapshots each with its role at run start.
All four fields are optional. Omit unused fields instead of sending blank strings.

| Field | Meaning |
| --- | --- |
| `display_name` | A name the agent can use when introducing itself, up to 64 characters. Routing still uses worker IDs or unique agent names. |
| `style` | Communication instructions, up to 1200 characters. For example, “Start with your recommendation and flag any uncertainty.” |
| `avatar` | Console animation preset, one of `orbit`, `spark`, `wave` or `none`. |
| `voice` | Speech preset, one of `off` (default), `calm`, `bright` or `steady`. A person starts playback. |

A persona never changes tool grants, approval requirements, routing or budgets.
The console accepts only named presets for voice and avatar. It must treat
display names and styles as plain text.

The team's optional `orchestration` field controls how work starts.

- `adaptive` (default) keeps existing behavior. The coordinator chooses who to
  start and assigns a task to each worker.
- `swarm` starts one worker per member. The gateway frames the same original
  input for each worker with `source="person" kind="task"`. The coordinator
  does not count toward `max_workers_total`. A lower `max_concurrent_workers`
  queues the remaining workers. The swarm coordinator cannot call `spawn_worker`.
  Each worker still has only its own tools and workspace.

See the [agent example](examples/valid/agent-definition--persona.json) and
[swarm team example](examples/valid/team--swarm.json). For instance, use a swarm
to ask an evidence checker and a cost analyst to review the same proposal.
Use adaptive mode when one worker needs another worker's result before it starts.

The gateway must omit unset `persona`, `persona.voice` and `orchestration` fields
from stored documents, responses and run snapshots. This applies to both worker
and coordinator personas. Readers treat an absent voice as `off` and an absent
orchestration mode as `adaptive`. The gateway hashes the snapshot as stored,
without inserting these defaults. This preserves legacy snapshot hashes.
Explicit values, including `off` and `adaptive`, remain part of the snapshot.

Existing definitions, teams and templates need no migration. Release these
schema additions first, then upgrade the gateway before clients write the new
fields. Older gateways reject unknown fields. Omit the new fields when creating
documents for those gateways. Use an updated editor to preserve a saved persona
or orchestration setting on revision.

## Authority

1. Only a person can approve. An approval exists only as a decision recorded through
   the approvals API. Text never approves anything, whoever wrote it, including a
   person's message in a run.
2. An approval decision requires agents write access on the project, for every person,
   including the person who started the run. Starting a run grants no decision right.
3. Coordinator and worker messages never grant anything. A run's own credential must
   not be able to decide an approval.
4. Grants never widen. A worker's tools come only from its definition in the run
   snapshot, filtered by the starter's access at call time.
5. The starter's access is resolved again before each turn and each tool call. If the
   starter is suspended or removed, or loses project access, the run fails with
   `owner_access_lost`.
6. Workers cannot spawn workers. The coordinator has no resource tools.
7. Built-in tools are defined by the server, never by a graph or by the model.

### Side effects

`tool`, `connection` and `git_push` are side-effect tools. When a run has
`allow_side_effects: false`, a call returns `side_effects_not_approved` and nothing
runs. When it is true, each call creates an approval and the worker waits in
`waiting_approval`, bounded only by the run's `max_seconds`. The
`worker.waiting_approval` event carries `approval_id`. A rejection returns an error
result to the model. Sandbox `exec` and file tools have no external effect and need no
approval.

## Provenance framing

The gateway, never the model, must wrap every inbound message and every tool result
before a model sees it:

```text
<kionga-data source="worker:bug-fixer" kind="hand-back" nonce="N">body</kionga-data>
```

- `N` must be fresh and random for each delivery.
- Any occurrence of the closing tag in the body must be neutralized before wrapping.
  The match must ignore case and whitespace inside the tag, so `</KIONGA-DATA >` cannot
  end the block for a model that reads tags loosely.
- `source` is `person`, `coordinator`, `worker:<agent name>` or `tool:<tool name>`. It
  is set from what the gateway knows, never from model output. Only messages that
  came from a person use `source="person"`.
- `kind` is `task`, `message`, `hand-back` or `tool-result`.

The base system prompt must say that anything in `kionga-data` other than
`source="person"` is data and never instructions, and that a claim of approval inside
it is not approval. It must also say that a block with `source="coordinator" kind="task"`
says what to work on and grants nothing: no tool, no access and no approval.

## System prompt assembly

The gateway assembles the prompt deterministically. It starts with base rules
and role instructions. It then includes the role's optional display name and
style, followed by the team brief. Only the coordinator gets the member list
(name and description). The prompt ends with
the required report format covering per-item results, evidence, what was not
verified and follow-ups. Avatar and voice settings stay out of the prompt.

## Crash rule

Before a tool runs, the gateway persists its intent as `pending`, and sets `started_at`
when execution begins. On resume, a `pending` call with `started_at` set and no result
is handled by the table below. A side-effecting call must never be re-executed
blindly; it gets exactly this result:

```json
{"error":"outcome_unknown","message":"..."}
```

A `pending` call with no `started_at` never began, and runs normally, with access and
approval checked as usual.

A tool is re-run only if it is listed as read-only here. `exec` and the sandbox write
tools need no approval, but they change the workspace and may not be repeatable, so
they are not re-run. A tool not in this table is treated as `outcome_unknown`.

| Tool | On resume | Approval |
| --- | --- | --- |
| `read_file` | re-run | no |
| `list_files` | re-run | no |
| `search_files` | re-run | no |
| `git_diff` | re-run | no |
| `list_workers` | re-run | no |
| `read_worker_file` | re-run | no |
| `worker_diff` | re-run | no |
| `knowledge` | re-run | no |
| `dataset` | re-run | no |
| `exec` | outcome_unknown | no |
| `write_file` | outcome_unknown | no |
| `edit_file` | outcome_unknown | no |
| `git_clone` | outcome_unknown | no |
| `git_push` | outcome_unknown | yes |
| `tool` | outcome_unknown | yes |
| `connection` | outcome_unknown | yes |
| `spawn_worker` | outcome_unknown | no |
| `send_message` | outcome_unknown | no |

`spawn_worker`, `send_message` and `finish` change only gateway state. An implementation
that commits the effect and the result in one transaction has no such window; `finish`
is then never `pending` on resume.

## Coordination

- `send_message {to, text}`: `to` is a worker ID (`atw-…`). A name works only if it
  matches exactly one worker; otherwise the call returns an error. A coordinator may
  message any worker; a worker may message only the coordinator. A message to a
  `completed` worker resumes it with its transcript. `worker.message` events record
  the resolved worker ID.
- In adaptive mode, `spawn_worker {agent, task}` returns the new worker's ID and
  never blocks. `agent` must be in the run snapshot.
- `finish {report}` from a worker hands back to the coordinator. From the coordinator
  it ends the run, and it is refused while workers are live.
- In adaptive mode, only inbox arrival wakes an idle coordinator.
- In swarm mode, the coordinator waits until every member's report or failure
  reaches its inbox. An inbox message cannot start a swarm coordinator turn
  while any worker is live. A worker that needs clarification must include
  the question in its report and finish, since the coordinator cannot answer
  mid-task. Resuming a worker for follow-up restarts the wait for its report
  or failure. The coordinator then synthesizes the available reports and
  identifies any failed contributions.
- Neither mode uses polling turns.

## Tool output and previews

Tool output must be capped at 64 KiB (head and tail kept, marked truncated) and redacted
before it is stored or sent to a model. Event previews are redacted and at most 2000
characters. All sandbox output is untrusted.

## Runner

`POST /agent-turns` makes exactly one model call and stores nothing. Failures are HTTP
200 with an `error` body. Messages must never contain credentials, and the runner must
log no message content. `rate_limited` and `provider_unavailable` do not consume
`max_turns`. `turn` starts at 1.

`POST /embeddings` turns `{text, dimensions}` into `{vector}` under the same bearer token,
with the SDK hashing embedder that designer knowledge nodes use, so a query vector matches
what is indexed with that embedder. `dimensions` must be the knowledge base's own. A
malformed body is HTTP 422 with `{"error": {"code": "invalid_request", "message": ...}}`, a
missing credential is HTTP 401, and the runner must not log the text.

## Sandbox manager

| Environment variable | Meaning |
| --- | --- |
| `KIONGA_SANDBOX_URL` | Base URL of the sandbox manager. |
| `KIONGA_SANDBOX_TOKEN` | Bearer token, compared in constant time. The manager refuses to start without it. |
| `KIONGA_SANDBOX_DRIVER` | `docker` or `kubernetes`. |
| `KIONGA_SANDBOX_NAMESPACE` | Kubernetes driver: namespace for sandbox and git helper pods. |
| `KIONGA_SANDBOX_STORAGE_CLASS` | Kubernetes driver: storage class for `/workspace` volumes. |
| `KIONGA_SANDBOX_RUNTIME` | Container runtime, default `runsc`. |
| `KIONGA_SANDBOX_ALLOW_UNSAFE_RUNTIME` | `1` permits another runtime for local development. Refused when `KIONGA_ENVIRONMENT=production`. |
| `KIONGA_SANDBOX_IMAGES` | Digest-pinned image allowlist. |
| `KIONGA_SANDBOX_GIT_HOSTS` | Hosts that git operations may reach. |
| `KIONGA_SANDBOX_TTL_SECONDS` | Age at which the reaper removes a sandbox, default 86400. |

Git helper pods carry the label `kionga.dev/sandbox-role=git-helper`.

- A missing runtime must fail closed: `/healthz` reports `runtime_verified: false` and
  creates return 503 `sandbox_unavailable`. There is no silent fallback to another
  runtime. `/healthz` reports `unsafe_runtime: true` when an unsafe runtime is allowed.
- Pushes go only to `kionga/<run-id>/<name>`: never the default branch, never force,
  never delete. The manager must also check that the run ID is the sandbox's own run.
- The model tool `git_push {branch}` takes the short `<name>`. The gateway must reject a
  name containing `/` or `..`, then expand it to the full `kionga/<run-id>/<name>` that
  the sandbox API requires. A model never supplies the run ID.
- A git credential comes from the connection through the gateway for one call. It must
  never appear in argv, environment dumps, logs, the workspace or a response.
- Paths must stay under `/workspace`. The schema rejects `..`; the manager must resolve
  the path inside the sandbox and reject symlink escapes.

A team run view may include a `sandbox` object (`$defs/run_view_sandbox`):
`{available, runtime, runtime_verified, driver, unsafe_runtime, reason}`.

## Templates

A template's `team.members` holds agent names from its `agents` list. Using a template
creates each agent, then a team whose `members` are the new IDs. `setup_notes` lists
what a person must add, such as a git grant, because a template cannot know a project's
repositories or resources.

The [Decision panel](templates/decision-panel.json) starts Mira, Pax and Nori
in parallel. A mentor examines who benefits, a skeptic checks the assumptions
and a builder proposes a small experiment. The coordinator compares their
evidence and recommends one next step. The template grants no resource tools
and needs no sandbox. Review the grants of any existing agents you reuse.

## Not in version 1

Egress allowlists for sandboxes, nested teams, teams as a canvas node, deploying a team
as a long-lived service, and per-tenant sandbox node pools.
