# MCP Servers

## Kubernetes deployment model

Each enabled MCP runs in its **own Deployment/Pod and Service**. Platform and
workflow-owned servers share the release's platform MCP **image**, not one
container. The operator derives the topology from merged platform config.

Core servers are included automatically; opt-in integrations come from
`mcps.enabled`. Repo-owned servers are discovered as
`mcps/<directory>/mcp_<id>.py` exposing an ASGI `app`, with underscores in the
module name mapped to hyphens in the server ID. Add the ID to `mcps.enabled`
and reference `http://mcp-<id>:<port>/mcp` from workflow `.mcp.json` files; all
references for an ID must agree on one port.

The source is imported from the mounted checkout using `PYTHONPATH`. No
standalone/combined image build or `pip install requirements.txt` runs at
deployment time: dependencies must already be available in the platform image.
Custom dependencies/images are not a fully automated workflow-MCP feature.

Put integration URLs/credentials in named `connections`, select them in
`agent.yaml`, and expand credentials into `.mcp.json` headers per request.
See [Configuration](configuration.md#connections). Adding/removing servers or
changing source/config requires CLI deployment today, not just UI Sync.

MCP servers are how a workflow's agent reaches read/write capability against
external systems, plus the platform's own communication and memory.

Servers are grouped by whether the platform needs them to operate:

- **`core/`** — required for baseline functionality and enabled for every
  instance: `message`, `memory`, `knowledge`, `platform`.
- **`integrations/`** — optional, external-system servers a workflow opts into:
  `salesforce`, `jira`, `splunk`, `cloudwatch`, `gcp-logging`, `github`.

A deployment turns servers on in `platform-config.yaml`, and a workflow
references the ones it uses in its `.mcp.json`:

The control-plane MCP catalog separates platform servers from workflow-repository
servers under `mcps/*/mcp_*.py`. Core servers are always listed; optional platform
integrations and workflow servers are listed only when enabled in
`mcps.enabled`. The catalog includes synchronous and asynchronous tools and the
workflows that reference each server in `.mcp.json`.

```yaml
mcps:
  enabled:
    - message        # core
    - memory         # core
    - platform       # core
    - salesforce     # optional integration
  config:
    salesforce:
      api_version: v60.0
      # ...per-server policy, see below
```

Every server is an HTTP MCP endpoint. Per-request credentials and context
(Splunk base URL, AWS region, ...) travel as headers set in the workflow's
`.mcp.json`, expanded from `${VAR}` at bundle/runtime time.
`mcps.config.<server_id>` in `platform-config.yaml` is for server-wide settings
and policy, not per-request credentials.

## Core servers (`mcps/core/`)

### `message` — human communication

No `mcps.config` fields. Resolves channel/thread/team from request headers
injected by the runtime (`x-message-channel`, `x-message-channel-id`,
`x-message-thread-id`, `x-message-team-id`, `x-message-team-name`,
`x-task-id`).

| Tool | Purpose |
| --- | --- |
| `post_message` | Post a markdown message to a channel/thread. |
| `handoff_task` | Post a visible handoff message and enqueue a task for another workflow. |
| `post_rca_summary` | Post a structured root-cause-analysis summary. |

### `memory` — long-term memory (backed by Hindsight)

No `mcps.config` fields. Bank selection comes from `platform-config.yaml`'s
`memory.banks` (per-workflow, per-kind); falls back to `BANK_INCIDENT_RCA` /
`BANK_WORKFLOW_LEARNING` defaults (`shared/lib/memory_catalog.py`). Backed by
the [Hindsight](https://hindsight.vectorize.io) service today (`HINDSIGHT_URL`);
the server id is `memory` so the backend can change without a workflow-facing
rename.

| Tool | Purpose |
| --- | --- |
| `retain_incident` | Store a durable RCA or learning note. |
| `recall_similar` | Semantic recall of similar past incidents. |
| `reflect_patterns` | Synthesize patterns across stored incidents. |
| `recall_for_digest` | Recall recent raw incidents for a digest. |

### `knowledge` — immutable source grounding

Hybrid search and source-grant enforcement are implemented and locally tested.
Verify endpoint configuration and an authorized tenant sync before rollout;
this is not a live-provider certification.

No workflow-supplied credentials or repository URLs are accepted. The workflow
must send `X-Task-Workflow`; retrieval uses only promoted Knowledge Source
snapshots when that workflow declares the `knowledge` server in its own
`.mcp.json` and its source grants allow access. One source registry supports
GitHub `code_graph` and Confluence `hybrid_vector` indexes. Sources remain
unavailable until their initial immutable version is successfully indexed and
promoted. Graph snapshots are hydrated locally; hybrid snapshots are read from
PostgreSQL. Calls from `online-alerts-investigator` are capped at 20
per task using `X-Task-Id`; later calls fail fast so the workflow can return its
bounded `not_grounded` result instead of consuming the session timeout.

The Splunk MCP caps `online-alerts-investigator` at five provider calls per
task. The workflow uses the first call to retrieve the finalized alert job,
then spends up to four evidence-driven pivots on its observed failure signature,
endpoint or operation, and request/session correlation. Two identical SID
retrieval attempts are permitted when the first returns missing/404; a third is
not. The cap is a ceiling, not a target.

| Tool | Purpose |
| --- | --- |
| `list_sources` | List authorized source aliases, capabilities, readiness, and promoted versions. |
| `search_knowledge` | Retrieve bounded Confluence chunks using pgvector dense search plus PostgreSQL full-text search fused with RRF; default limit 6. Requires `hybrid_search`. |
| `query_graph` | Run Graphify's ranked natural-language query with bounded BFS or DFS traversal and no raw-source fallback. |
| `get_graph_diff` | Compare two retained code graph versions. Supply both exact SHAs and `head_version_id` from `list_sources`. Use `view: "paths"` for sorted, deduplicated affected source paths, `total_paths`, and a count of changes without a source path. The default `details` view returns added/removed nodes and relationships with source anchors. Pages can be shorter than `limit`; follow `next_offset` with the same snapshots and view until it is null. Neither view is a Git file diff. An unavailable or incompatible baseline is an error. |
| `explain_node` | Resolve a node ID, repository path, or precise label with Graphify ambiguity handling and return its bounded connections. |
| `shortest_path` | Resolve two concepts and return Graphify's deterministic directed path; optionally retry undirected for structural proximity. |
| `get_graph_overview` | Return graph size and high-degree nodes for source orientation. |
| `get_symbol` | Verify one graph candidate and provenance by its exact ID. |
| `get_neighbors` | Verify bounded graph relationships for one exact candidate. |
| `find_paths` | Verify bounded paths between two exact graph candidates. |
| `get_source_excerpt` | Read a bounded, commit-pinned source excerpt. |
| `search_symbols` | Secondary exact graph lookup for a provider-known identifier after graph retrieval misses. |
| `search_source` | Secondary literal lookup for an exact provider-known source string after graph retrieval misses. |

Graph tools remain available for `code_graph` sources and reject hybrid-only
sources. `list_sources` advertises source/index kind and capabilities; use it
before choosing a retrieval tool. Hybrid results include page and version
provenance, heading/hierarchy context, content, retrieval mode, and ranking
scores, not embeddings or credentials. PostgreSQL full-text ranking is not
BM25. Query embedding failure can return lexical fallback; optional reranking
is disabled by default and failures preserve RRF order.

When following up on a graph diff, pass `expected_version_id` to `query_graph`,
`search_source`, or `get_source_excerpt` to fail if the live snapshot has
changed. A diff measures graph structure, not changes to file contents.

Source credentials are instance-owned named connections, including Confluence
Cloud basic-auth email/API token references, not request headers. Both the
indexer and MCP use the same direct OpenAI-compatible embedding endpoint,
model, and explicit positive dimensions; they do not proxy embedding calls
through Hindsight. See [Configuration](configuration.md#knowledge-embeddings-and-retrieval)
for environment variables, typed config, and deployment precedence.

Confluence sources may select exact pages rather than descendants and apply
ordered `scrub_patterns` before body content enters persistence or either search
index. These rules do not scrub page titles, hierarchy names, or citation URLs.
Rule changes are applied on the next sync; prior successful versions remain
available until promotion and normal history pruning.

Add `knowledge.sources` in `agent.yaml` as well as the MCP declaration.
Compatibility mode (`KNOWLEDGE_REQUIRE_EXPLICIT_SOURCE_GRANTS=false`) allows
legacy all-source access only when the list is missing and emits a warning;
an explicit list always limits access and an empty list grants nothing.
After migrating every workflow to explicit aliases, enable strict mode on
both services. Missing lists then grant no access. Every source operation,
including listing and graph tools, must apply the same workflow authorization.
See [Workflow Authoring](workflow-authoring.md#knowledge-source-access) for
source-create and workflow examples. Deployment validation does not certify
provider relevance or latency.

### `platform` — platform self-service

No `mcps.config` fields. `propose_skill_update` uses `WORKFLOW_REPO_URL` and
the App selected by `github.workflow_repo_connection`, derives the GitHub API
origin and repository from that connection, and opens a PR only there. It accepts only
workflow-local instructions/skills and workflow-repo shared `skills/*/SKILL.md`;
platform-core files are read-only.

| Tool | Purpose |
| --- | --- |
| `create_workflow_task` | Enqueue a follow-up task in another workflow (internal handoff). |
| `propose_skill_update` | Open a GitHub PR proposing a new/updated skill or instructions file. |

## Integration servers (`mcps/integrations/`)

### `salesforce`

Read-only. Config lives under `mcps.config.salesforce`:

| Field | Default | Purpose |
| --- | --- | --- |
| `instance_url` | unset | Required HTTPS Salesforce My Domain origin for OAuth and API requests, e.g. `https://<my-domain>.my.salesforce.com`. |
| `api_version` | `v60.0` | Salesforce REST API version. |
| `max_query_limit` | `200` | Max records any query tool can return. |
| `max_query_fields` | `10` | Max fields any query tool can request. |
| `allowed_objects` | `[]` | Allowlist for `query_records`/`get_record`/`find_record`/`get_case_comments`. |
| `allowed_tooling_objects` | `[]` | Allowlist for `query_tooling_records` (e.g. `ApexClass`, `ValidationRule`). |
| `filter_required_objects` | `[]` | Objects that must have a filter to query (blocks unfiltered table scans). |
| `object_fields` | `{}` | Default field list per object, used when a tool call omits `fields`. |
| `tooling_object_fields` | `{}` | Default field list per tooling object. |

Send the Salesforce External Client App consumer key and secret as
`X-Salesforce-Client-Id` and `X-Salesforce-Client-Secret`. Enable the OAuth
client credentials flow and assign a least-privilege integration user with
API access. The MCP obtains an access token on the first tool call that
needs Salesforce, caches it per credential pair, and obtains a new one
on expiry or retries once if Salesforce rejects it with HTTP 401.

| Tool | Purpose |
| --- | --- |
| `resolve_record_reference` | Resolve an ambiguous id/name into a record id. |
| `describe_object` | Object metadata (fields, permissions, record types). |
| `describe_field` | Single field's metadata. |
| `list_object_fields` | List queryable fields for an object. |
| `find_validation_rules` | Find validation rules matching an error message. |
| `get_record` | Fetch one record by id. |
| `get_case_comments` | Fetch a Case's comments. |
| `query_records` | Filtered/sorted SOQL query. |
| `find_record` | Free-text search across records. |
| `query_tooling_records` | Query Tooling API metadata objects. |

### `jira`

No `mcps.config` fields. Auth/context via `x-jira-base-url`, `x-jira-project`,
`Authorization: Bearer <token>` headers.

| Tool | Purpose |
| --- | --- |
| `create_bug_ticket` | Create a Jira Bug issue through API v3. |

### `splunk`

Read-only. Auth via `Authorization: Bearer`, `x-splunk-token`, or
`x-splunk-username` + `x-splunk-password`. Username/password is exchanged for
`Authorization: Splunk` by default; set `mcps.config.splunk.session_cookie_name`
when the deployment instead requires the session key in a named cookie.
Credentials and `x-splunk-base-url` are supplied by each workflow's MCP request
headers. `search_logs` accepts text or SPL and defaults to the last 15 minutes
when no time window is supplied. Configure `max_results` and `max_query_chars`
under `mcps.config.splunk`;
`max_window_hours` defaults to 24. `get_search_results` accepts a Splunk search
job dispatch ID (`sid`) and retrieves its metadata and finalized results in one
tool call. `max_evidence_bytes` defaults to 65536 and bounds the complete
compact response.

| Tool | Purpose |
| --- | --- |
| `search_logs` | Search with text or SPL over an optional bounded window and return compact redacted evidence. |
| `get_search_results` | Retrieve metadata and compact results for one finalized Splunk search job `sid`. |

### `cloudwatch`

Read-only. Requires `x-aws-region`, `x-aws-account-id`,
`x-aws-access-key-id`, and `x-aws-secret-access-key` request headers. Temporary
credentials may additionally provide `x-aws-session-token`. Region and account are allowlisted under
`mcps.config.cloudwatch` using `allowed_regions` and `allowed_account_ids`.
Configure exact `allowed_log_groups`, optional `allowed_log_group_prefixes`,
optional `alarm_log_group_mappings`, and optional
`alarm_dimension_log_group_templates` under `mcps.config.cloudwatch`. Exact
alarm mappings take precedence. For unmapped metric alarms, dimension templates
may derive allowlisted log groups from trusted dimensions such as
`FunctionName: [/aws/lambda/{value}]` or
`ApiName: [/aws/apigateway/{value}]`; the MCP never guesses from an alarm name.
Deployment-specific names and mappings belong in the workflow repository;
the public MCP contains no production resource names. Configure
`max_results`, `max_query_chars`, and `max_window_hours`; `max_scan_bytes`
defaults to 536870912 and rejects completed
queries whose provider-reported scan exceeds that ceiling or omits scan
statistics. `max_evidence_bytes` defaults to 65536. Requests fail closed without
policy. The MCP constructs an isolated AWS SDK (`boto3`) session from each
workflow request. Times accept bounded ISO 8601 or relative values such as
`-1h`. Alarm tools accept the exact alarm ARN, an ARN using `alarm/`, an ARN
with an empty region or account, or a bare alarm name; missing parts are filled
from `x-aws-region` and `x-aws-account-id`, and an explicit mismatching account
is rejected. Inputs are validated before a task-scoped call budget is charged,
so rejected calls never consume it.

| Tool | Purpose |
| --- | --- |
| `search_logs` | Run a bounded CloudWatch Logs Insights query and return compact occurrence summaries. |
| `get_log_events` | Return compact evidence from one exact log stream. |
| `describe_log_groups` | Discover candidate log groups before a targeted query. |
| `get_alarm_log_groups` | Resolve a validated alarm ARN through an exact mapping or configured metric-dimension template. |
| `describe_alarm` | Retrieve projected current state and metric identity for a validated alarm ARN. |
| `get_alarm_history` | Retrieve bounded state transitions for a validated alarm ARN. |

### `gcp-logging`

Read-only Cloud Logging evidence for GCP Cloud Monitoring alerts. Requires
`x-gcp-project-id` and `x-gcp-service-account-b64` (a base64-encoded service
account JSON key) request headers, normally supplied from workflow `env` and
`secrets` in `.mcp.json`. The MCP signs a short-lived OAuth assertion with the
`logging.read` scope and always exchanges it at Google's fixed token endpoint;
the key's `token_uri` is ignored. Grant the service account
`roles/logging.viewer` on the project (plus `roles/logging.viewAccessor` when
logs are routed to a non-default bucket view).

Configure `allowed_projects`, `max_results` (default 200), `max_window_hours`
(default 24), and `max_evidence_bytes` (default 65536) under
`mcps.config.gcp-logging`. Requests fail closed for unlisted projects. Tools
read Cloud Run application logs (`stderr`/`stdout`) with structured
`jsonPayload` fields rather than Cloud Logging `severity` or request logs:
applications that log JSON to stderr are recorded at `DEFAULT` severity, and
request logs carry only the status, not the failure reason. Tools build typed
Logging filters; there is no free-form filter input. Only `caller`, `level`,
`event`, `method`, `path`, `status`, `attempt`, `retryCount`, `message`, and
`error` are projected. Identity, client, query, session, and response-body
fields are dropped, IDs are collapsed, and shared redaction applies. Results
are grouped by service, caller, event, level, method, path template, status,
and normalized error. Times accept ISO 8601 with a timezone or relative
values such as `-1h`; future end times are clamped to now. The
`online-alerts-investigator` workflow has a five-call task budget, charged
only after input validation.

| Tool | Purpose |
| --- | --- |
| `search_app_errors` | Group application entries with `jsonPayload.error`, optionally for one service, one `jsonPayload.event` marker, error level only, or one exact error substring. |
| `search_cloud_run_5xx` | Group application entries with `jsonPayload.status` 500 or higher, optionally for one service or path prefix. |

### `github`

Supports read-only repository investigation plus explicitly enabled issue
creation and updates on GitHub.com and allowlisted GitHub Enterprise origins.
Platform config owns only host and response bounds: `allowed_hosts`,
`max_results` (maximum 50), `max_excerpt_lines` (maximum 500), and
`max_file_bytes` (maximum 5 MiB) under `mcps.config.github`. Requests fail
closed when no host allowlist is configured.

Each workflow supplies `x-github-repositories`, a bounded JSON map from stable
repository aliases to a named platform GitHub connection, owner, repository,
allowed paths, and optional `issue_write` boolean. The server mints its own
short-lived installation token. Repository identity and path/write scope remain
workflow-owned policy and are never tool arguments; App keys remain platform
secrets.

For example, a workflow can pass this JSON through its `.mcp.json`
`X-GitHub-Repositories` header while the named connection definitions and keys
remain in platform config:

```json
{
  "public-docs": {
    "connection": "github-public",
    "owner": "example",
    "repo": "public-docs",
    "allowed_paths": ["docs"],
    "issue_write": false
  },
  "online": {
    "connection": "github-enterprise",
    "owner": "example-org",
    "repo": "online",
    "allowed_paths": ["src", "deploy"],
    "issue_write": true
  }
}
```

Source excerpts require an exact 40-character commit SHA. Issue and pull
request searches are separate so issue-only matches are not conflated with PR
merge state. A zero result means only that the submitted bounded query found
no match.

| Tool | Purpose |
| --- | --- |
| `get_repository` | Return bounded metadata for one configured repository alias. |
| `resolve_commit` | Resolve a branch, tag, or commit ref to an immutable SHA. |
| `search_code` | Return bounded path candidates within the repository path allowlist. |
| `get_file_excerpt` | Return a bounded UTF-8 excerpt at an exact commit SHA. |
| `search_issues` | Search issues only by bounded query, state, and optional labels. |
| `get_issue` | Return bounded current issue details and recent comments. |
| `search_pull_requests` | Search PRs separately and return authoritative merge status. |
| `create_issue` | Create a bounded issue when the repository alias sets `issue_write: true`. |
| `update_issue` | Update title, body, state, or labels when the alias sets `issue_write: true`. |

### Shared evidence preprocessing

Splunk and CloudWatch parse structured fields, normalize volatile identifiers,
group equivalent messages, report occurrence counts and first/last timestamps,
retain small samples, truncate stacks, and enforce a serialized response budget
before evidence reaches the model. Shared built-in
redaction covers email addresses, UUIDs, 12-digit account values, common ID
labels, Finnish personal identity codes, and grouped 16-digit payment-card
values. Add deployment-specific trusted regexes under
`mcps.config.evidence.redaction_patterns`:

```yaml
mcps:
  config:
    evidence:
      redaction_patterns:
        - pattern: 'customer-[A-Z0-9]+'
          replacement: '<customer>'
```

Correlation remains provider/query specific: skills should select known
request, session, invocation, or trace fields and use bounded `stats`/`dedup`
queries. The platform does not attempt a generic cross-log correlation engine.

## Shared helpers (`mcps/common.py`)

- `bootstrap_platform_env()` — loads `platform-config.yaml` config + decrypted
  secrets into the process environment at server startup.
- `get_env(name, default="")` — plain env lookup.
- `extract_bearer_token(headers)` — parses `Authorization: Bearer <token>`.
- `require_header(headers, name, description)` — raises if a required header
  is missing.
- `validate_base_url(value, header_name)` — validates an HTTP(S) origin with
  no path/query/fragment.

## Adding a new server

For platform-owned servers, put `mcp_<name>.py` into `core/` or `integrations/`,
register it in the platform operator's MCP catalog and chart values, add it to
`mcps.enabled` in `platform-config.yaml`, and
reference it from a workflow's `.mcp.json` (see
[Workflow authoring](workflow-authoring.md)). Keep servers stateless —
authenticate each request from caller-supplied headers — so they stay
reusable across workflows.

For instance-specific servers, use the checkout discovery contract above
instead of modifying the platform catalog or building a combined image.

Third-party SaaS MCP servers can be referenced directly by URL from a
workflow's `.mcp.json` without adding anything here:

```json
{
  "mcpServers": {
    "sentry": { "type": "http", "url": "https://mcp.sentry.dev/mcp" }
  }
}
```
