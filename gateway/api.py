"""Control-Plane API — serves data to the UI.

Provides endpoints for:
  - Agent listing and detail
  - Task queue overview
  - Session detail (event timeline replay)
  - Analytics (token usage, duration, tools)
  - Agent provisioning
"""

from __future__ import annotations

import ast
import asyncio
import io
import json
import logging
import re
import tarfile
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator
from session_manager.runtime_launchers import get_runtime_launcher
from sqlalchemy import delete, func, select, text, update

from gateway.approval_broker import get_runtime_approval
from gateway.plugin_dir import read_plugin_files
from gateway.scheduler import compute_next_run, register_schedule_job, unregister_schedule_job
from shared.lib.background_jobs import queue_background_job
from shared.lib.config import settings
from shared.lib.connector_state import MESSAGE_INGRESS_CONNECTOR_ID, connector_is_paused, set_connector_paused
from shared.lib.db import async_session_factory
from shared.lib.knowledge_source_scrubbing import compile_scrub_rules
from shared.lib.memory_catalog import load_workflow_banks
from shared.lib.message_bus import build_message_bus
from shared.lib.models import (
    Agent,
    Approval,
    BackgroundJobRun,
    ConnectorState,
    KnowledgeSource,
    KnowledgeSourceVersion,
    Schedule,
    Session,
    SessionEvent,
    Task,
)
from shared.lib.object_store import BUCKET_AGENT_MEMORY, download_bytes, list_objects
from shared.lib.platform_config import load_platform_config
from shared.lib.platform_secrets import (
    load_confluence_connections,
    load_connector_instances,
    load_github_app_connections,
    load_user_identity_config,
)
from shared.lib.task_queue import archive_task, count_tasks, list_task_filter_options, list_tasks
from shared.lib.trace_tree import SessionTraceResponse, build_trace_tree
from shared.lib.workflow_paths import (
    WorkflowPackage,
    configured_workflow_roots,
    discover_workflow_packages,
    find_workflow_package,
)

logger = logging.getLogger(__name__)
router = APIRouter()
REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "mcps"


# ─── Response Models ─────────────────────────────────────────────────


class AgentResponse(BaseModel):
    id: str
    name: str
    description: str | None
    version: str | None
    provisioned: bool
    paused: bool
    provisioned_at: str | None
    config: dict
    repo_path: str | None
    created: str
    updated: str


class TaskResponse(BaseModel):
    id: str
    workflow: str
    prompt: str
    status: str
    channel: str | None
    initiator: str | None
    metadata: dict
    message_channel: str | None
    message_thread: str | None
    tokens_used: int
    duration_sec: float | None
    error: str | None
    wait_reason: str | None
    wait_deadline: str | None
    archived_at: str | None
    created: str
    updated: str


class TaskListResponse(BaseModel):
    items: list[TaskResponse]
    total: int
    limit: int
    offset: int
    workflows: list[str]
    channels: list[str]


class UserInfoResponse(BaseModel):
    user_id: str = Field(serialization_alias="userId")
    groups: list[str]
    sign_out_url: str | None = Field(default=None, serialization_alias="signOutUrl")


class EncryptionKeyResponse(BaseModel):
    public_key: str
    environment: str


@router.get("/platform/encryption-key", response_model=EncryptionKeyResponse)
async def get_encryption_key() -> EncryptionKeyResponse:
    import pyrage

    from shared.lib.platform_config import selected_environment

    if (Path(settings.workflow_repo_local_path) / ".git/sage-run-deploy.lock.d").exists():
        raise HTTPException(status_code=409, detail="A checkout writer is active; retry encryption after it finishes")
    public_key = settings.age_public_key
    try:
        pyrage.x25519.Recipient.from_str(public_key)
    except pyrage.RecipientError:
        raise HTTPException(status_code=503, detail="Active configuration has no valid age public key") from None
    return EncryptionKeyResponse(public_key=public_key, environment=selected_environment() or "dev")


class AgentFilesResponse(BaseModel):
    agent_yaml: str
    files: dict[str, str]


class CreateTaskRequest(BaseModel):
    workflow: str
    prompt: str
    channel: str
    initiator: str | None = None
    metadata: dict[str, Any] | None = None
    message_channel: str | None = None
    message_thread: str | None = None


class MessageReplyResponse(BaseModel):
    message: str
    user_id: str = ""
    username: str = ""


class TaskMessageRequest(BaseModel):
    text: str


class TaskMessageResponse(BaseModel):
    post_id: str
    thread_id: str


class SessionDetailResponse(BaseModel):
    id: str
    task_id: str | None
    agent_id: str | None
    status: str
    started: str | None
    ended: str | None
    duration_sec: float | None
    tokens_input: int | None = None
    tokens_output: int | None = None
    cost_usd: float | None = None
    turns: int | None = None
    task: TaskResponse | None = None
    tools_used: list = Field(default_factory=list)
    subagents_used: list = Field(default_factory=list)
    error: str | None = None
    trace: SessionTraceResponse | None = None


class AnalyticsResponse(BaseModel):
    total_tasks: int
    succeeded: int
    failed: int
    avg_duration_sec: float | None
    total_tokens: int
    tasks_by_workflow: dict[str, int]
    tokens_by_workflow: dict[str, int]
    tasks_by_status: dict[str, int]
    daily_counts: list[dict]


class ScheduleResponse(BaseModel):
    id: str
    agent_name: str
    schedule_name: str
    cron_expression: str
    prompt: str
    enabled: bool
    last_run_at: str | None
    next_run_at: str | None
    created_at: str


class ScheduleUpdateRequest(BaseModel):
    enabled: bool


class TaskResetResponse(BaseModel):
    status: str
    task: TaskResponse


class TaskDeleteResponse(BaseModel):
    status: str
    task_id: str
    workflow: str
    container_removed: bool


class TaskArchiveResponse(BaseModel):
    status: str
    task: TaskResponse


class ApprovalItemResponse(BaseModel):
    id: str
    task_id: str
    workflow: str | None
    task_status: str | None
    approval_kind: str
    tool_name: str
    status: str
    request_preview: str | None
    reason: str | None
    resolved_by: str | None
    resolved_by_user_id: str | None
    requested_at: str
    resolved_at: str | None
    archived_at: str | None


class PlatformApprovalsResponse(BaseModel):
    counts_by_status: dict[str, int]
    items: list[ApprovalItemResponse]
    total: int
    limit: int
    offset: int


class RuntimeApprovalStatusResponse(BaseModel):
    task_id: str
    tool_name: str
    request_id: str
    status: str
    reason: str | None
    resolved_by: str | None
    resolved_by_user_id: str | None
    requested_at: str
    resolved_at: str | None


class McpToolResponse(BaseModel):
    name: str
    description: str
    read_only: bool
    open_world: bool


class McpServerResponse(BaseModel):
    id: str
    group: Literal["platform", "workflow"]
    name: str
    description: str
    usage_count: int
    used_by: list[str]
    tools: list[McpToolResponse]


class ConnectorResponse(BaseModel):
    id: str
    name: str
    summary: str
    description: str | None
    source_type: str
    source_label: str
    target_workflow: str | None
    target_channel: str | None
    tags: list[str]
    type: str
    paused: bool = True


class WorkflowRepoResponse(BaseModel):
    deployment_enabled: bool = False
    platform_version: str = ""
    source_url: str | None
    source_path: str | None
    source_mode: str
    default_ref: str | None
    pinned_ref: str | None
    last_synced_ref: str | None
    last_synced_commit: str | None
    last_synced_at: str | None
    last_sync_status: str | None
    last_sync_error: str | None
    discovered_workflows: list[str]
    bundle_errors: dict[str, str]


class WorkflowRepoVersionResponse(BaseModel):
    name: str
    commit_sha: str | None


class WorkflowRepoPinRequest(BaseModel):
    ref: str


class HindsightBankResponse(BaseModel):
    bank_id: str
    label: str
    kind: str
    workflows: list[str]
    listed_in_hindsight: bool


class AgentMemoryResponse(BaseModel):
    agent_name: str
    latest_key: str | None
    latest_updated_at: str | None
    version_count: int


class PlatformMemoriesResponse(BaseModel):
    hindsight_available: bool
    hindsight_banks: list[HindsightBankResponse]
    agent_memories: list[AgentMemoryResponse]


class BackgroundJobRunResponse(BaseModel):
    id: str
    job_type: str
    scope: str | None
    trigger: str | None
    knowledge_source_id: str | None
    knowledge_source_version_id: str | None
    status: str
    started_at: str
    heartbeat_at: str | None
    finished_at: str | None
    duration_sec: float | None
    summary: dict[str, Any]
    warnings: list[str]
    error: str | None


class PlatformBackgroundJobsResponse(BaseModel):
    items: list[BackgroundJobRunResponse]
    total: int
    limit: int
    offset: int


class KnowledgeSourceCommonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    canonical_alias: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    credential_ref: str = Field(min_length=1)
    sync_policy: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class KnowledgeSourceWriteRequest(KnowledgeSourceCommonRequest):
    source_kind: Literal["github"] = "github"
    index_kind: Literal["code_graph"] = "code_graph"
    repository: str
    default_ref: str = "main"
    include_paths: list[str] = Field(default_factory=list)
    exclude_paths: list[str] = Field(default_factory=list)


class ConfluenceSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    root_pages: list[str] | None = Field(default=None, min_length=1, max_length=100)
    root_page_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    include_descendants: bool = True
    body_format: Literal["storage"] = "storage"
    lexical_config: Literal["simple", "english"] = "simple"
    scrub_patterns: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("scrub_patterns")
    @classmethod
    def validate_scrub_patterns(cls, value: list[str]) -> list[str]:
        compile_scrub_rules(value)
        return [pattern for pattern in value if pattern.strip()]

    @model_validator(mode="after")
    def validate_roots(self):
        if (self.root_pages is None) == (self.root_page_ids is None):
            raise ValueError("Provide exactly one of root_pages or root_page_ids")
        if self.root_page_ids is not None and any(not re.fullmatch(r"[0-9]+", root) for root in self.root_page_ids):
            raise ValueError("root_page_ids must contain numeric page IDs")
        return self


class ConfluenceKnowledgeSourceWriteRequest(KnowledgeSourceCommonRequest):
    source_kind: Literal["confluence"]
    index_kind: Literal["hybrid_vector"]
    source_config: ConfluenceSourceConfig


def _legacy_source_kind(value: Any) -> Any:
    if isinstance(value, dict) and "source_kind" not in value:
        return {**value, "source_kind": "github"}
    return value


KnowledgeSourcePayload = Annotated[
    KnowledgeSourceWriteRequest | ConfluenceKnowledgeSourceWriteRequest,
    Field(discriminator="source_kind"),
    BeforeValidator(_legacy_source_kind),
]


class GitHubConnectionResponse(BaseModel):
    name: str
    web_base_url: str


class ConfluenceConnectionResponse(BaseModel):
    name: str
    base_url: str


class KnowledgeSourceVersionResponse(BaseModel):
    id: str
    source_revision: str | None
    index_kind: str
    indexer_version: str | None
    index_config_hash: str | None
    stats: dict[str, Any]
    commit_sha: str | None
    status: str
    graphify_version: str | None
    extraction_config_hash: str | None
    artifact_keys: dict[str, Any]
    artifact_checksums: dict[str, Any]
    file_count: int
    node_count: int
    edge_count: int
    warnings: list[Any]
    error: str | None
    started_at: str | None
    finished_at: str | None
    created_at: str


class KnowledgeSourceResponse(BaseModel):
    id: str
    canonical_alias: str
    display_name: str
    source_kind: str
    index_kind: str
    source_config: dict[str, Any]
    serving_suspended_at: str | None
    serving_suspension_reason: str | None
    repository_url: str | None
    default_ref: str | None
    include_paths: list[str]
    exclude_paths: list[str]
    credential_ref: str | None
    sync_policy: dict[str, Any]
    enabled: bool
    current_successful_version_id: str | None
    created_at: str
    updated_at: str


class HindsightMemoryEntryResponse(BaseModel):
    id: str
    content: str
    metadata: dict[str, Any]
    created_at: str | None


class HindsightDocumentResponse(BaseModel):
    id: str
    created_at: str | None
    updated_at: str | None
    text_length: int
    memory_unit_count: int
    tags: list[str]


class HindsightDirectiveResponse(BaseModel):
    id: str
    name: str
    content: str
    priority: int
    is_active: bool
    tags: list[str]


class HindsightMentalModelResponse(BaseModel):
    id: str
    name: str
    source_query: str | None
    content: str | None
    tags: list[str]
    last_refreshed_at: str | None
    is_stale: bool | None


class HindsightGraphNodeResponse(BaseModel):
    id: str
    label: str
    node_type: str


class HindsightGraphEdgeResponse(BaseModel):
    source: str
    target: str
    edge_type: str
    weight: float | None


class HindsightGraphPreviewResponse(BaseModel):
    nodes: list[HindsightGraphNodeResponse]
    edges: list[HindsightGraphEdgeResponse]
    table_rows: list[dict[str, Any]]
    total_units: int


class HindsightBankStatsResponse(BaseModel):
    total_nodes: int
    total_links: int
    total_documents: int
    total_observations: int
    pending_operations: int
    failed_operations: int
    nodes_by_fact_type: dict[str, int]
    links_by_link_type: dict[str, int]


class HindsightBankDetailResponse(BaseModel):
    bank_id: str
    listed_in_hindsight: bool
    warnings: list[str]
    stats: HindsightBankStatsResponse
    graph: HindsightGraphPreviewResponse | None
    entries: list[HindsightMemoryEntryResponse]


class AgentMemoryFileResponse(BaseModel):
    path: str
    size_bytes: int
    preview: str


class AgentMemoryDetailResponse(BaseModel):
    agent_name: str
    archive_key: str | None
    files: list[AgentMemoryFileResponse]


def _task_response(task: Task) -> TaskResponse:
    return TaskResponse(
        id=str(task.id),
        workflow=task.workflow,
        prompt=task.prompt,
        status=task.status,
        channel=task.channel,
        initiator=task.initiator,
        metadata=task.task_metadata,
        message_channel=task.message_channel,
        message_thread=task.message_thread,
        tokens_used=task.tokens_used,
        duration_sec=task.duration_sec,
        error=task.error,
        wait_reason=task.wait_reason,
        wait_deadline=task.wait_deadline.isoformat() if task.wait_deadline else None,
        archived_at=task.archived_at.isoformat() if task.archived_at else None,
        created=task.created.isoformat(),
        updated=task.updated.isoformat(),
    )


def _agent_response(agent: Agent) -> AgentResponse:
    return AgentResponse(
        id=str(agent.id),
        name=agent.name,
        description=agent.description,
        version=agent.version,
        provisioned=agent.provisioned,
        paused=agent.paused,
        provisioned_at=agent.provisioned_at.isoformat() if agent.provisioned_at else None,
        config=agent.config,
        repo_path=agent.repo_path,
        created=agent.created.isoformat(),
        updated=agent.updated.isoformat(),
    )


def _stop_and_remove_task_container(container_id: str | None) -> bool:
    if not container_id:
        return False

    try:
        return get_runtime_launcher().cancel(runtime_id=container_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to remove task runtime: {exc}") from exc


def _humanize_identifier(value: str) -> str:
    return value.replace("-", " ").replace("_", " ").strip().title()


def _short_docstring(value: str | None, default: str) -> str:
    if not value:
        return default
    return value.strip().splitlines()[0].strip()


def _mcp_usage_map(packages: list[WorkflowPackage]) -> dict[str, list[str]]:
    usage: defaultdict[str, list[str]] = defaultdict(list)
    for package in packages:
        config_path = package.path / ".mcp.json"
        if not config_path.exists():
            continue
        try:
            config = json.loads(config_path.read_text())
        except json.JSONDecodeError:
            continue

        servers = config.get("mcpServers") or {}
        if not isinstance(servers, dict):
            continue

        for server_id in servers:
            usage[server_id].append(package.name)

    return {server_id: sorted(workflows) for server_id, workflows in usage.items()}


def _enabled_catalog_ids(section_name: str) -> set[str] | None:
    platform_file = settings.platform_config_file
    if not platform_file:
        return None
    path = Path(platform_file)
    if not path.exists():
        return None
    try:
        data = load_platform_config(path)
    except ValueError:
        logger.warning("Failed to parse platform config catalog section from %s", path)
        return None
    section = data.get(section_name) or {}
    if not isinstance(section, dict) or "enabled" not in section:
        return None
    enabled = section.get("enabled")
    if enabled is None:
        return set()
    if not isinstance(enabled, list):
        logger.warning("Ignoring non-list %s.enabled in %s", section_name, path)
        return None
    return {str(item).strip() for item in enabled if str(item).strip()}


def _read_mcp_catalog() -> list[McpServerResponse]:
    roots = configured_workflow_roots()
    usage = _mcp_usage_map(discover_workflow_packages(roots))
    enabled_ids = _enabled_catalog_ids("mcps")
    core_ids = {"message", "memory", "platform", "knowledge"}
    source_paths = dict.fromkeys(MCP_DIR.glob("*/mcp_*.py"), "platform")
    for root in roots:
        if (root / "agent.yaml").exists():
            root = root.parent
        if root.name == "workflows" and any(root.glob("*/agent.yaml")):
            root = root.parent
        source_paths.update(dict.fromkeys((root / "mcps").glob("*/mcp_*.py"), "workflow"))
    servers: list[McpServerResponse] = []

    for path, group in sorted(source_paths.items()):
        module = ast.parse(path.read_text(), filename=str(path))
        server_id = path.stem.removeprefix("mcp_").replace("_", "-")
        if enabled_ids is not None and server_id not in enabled_ids | core_ids:
            continue
        server_name = _humanize_identifier(server_id)

        for node in module.body:
            if not isinstance(node, ast.Assign):
                continue
            if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                continue
            if node.targets[0].id != "mcp":
                continue
            if isinstance(node.value, ast.Call) and node.value.args:
                first_arg = node.value.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    server_name = first_arg.value
                break

        tools: list[McpToolResponse] = []
        for node in module.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue

            read_only = False
            open_world = False
            exposed = False
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                if not isinstance(decorator.func, ast.Attribute):
                    continue
                if decorator.func.attr != "tool":
                    continue
                if not isinstance(decorator.func.value, ast.Name) or decorator.func.value.id != "mcp":
                    continue

                exposed = True
                for keyword in decorator.keywords:
                    if keyword.arg != "annotations" or not isinstance(keyword.value, ast.Dict):
                        continue
                    for key_node, value_node in zip(keyword.value.keys, keyword.value.values, strict=False):
                        if not isinstance(key_node, ast.Constant) or not isinstance(key_node.value, str):
                            continue
                        if not isinstance(value_node, ast.Constant) or not isinstance(value_node.value, bool):
                            continue
                        if key_node.value == "readOnlyHint":
                            read_only = value_node.value
                        if key_node.value == "openWorldHint":
                            open_world = value_node.value

            if not exposed:
                continue

            tools.append(
                McpToolResponse(
                    name=node.name,
                    description=_short_docstring(ast.get_docstring(node), _humanize_identifier(node.name)),
                    read_only=read_only,
                    open_world=open_world,
                )
            )

        module_description = _short_docstring(ast.get_docstring(module), f"{server_name} tool surface")
        used_by = usage.get(server_id, [])
        servers.append(
            McpServerResponse(
                id=server_id,
                group=group,
                name=server_name,
                description=module_description,
                usage_count=len(used_by),
                used_by=used_by,
                tools=tools,
            )
        )

    return servers


def _connector_source_label(config: dict[str, Any]) -> str:
    metadata = config.get("metadata") or {}
    if isinstance(metadata, dict) and metadata.get("source_label"):
        return str(metadata["source_label"])

    source = config.get("source") or {}
    if isinstance(source, dict):
        if source.get("subscription"):
            return f"Pub/Sub subscription {source['subscription']}"
        if source.get("table"):
            return f"ServiceNow {source['table']} table"
        if source.get("payload"):
            return str(source["payload"])

    return _humanize_identifier(str(config.get("name") or "connector"))


def _read_connectors_catalog() -> list[ConnectorResponse]:
    platform_file = settings.platform_config_file
    if not platform_file:
        return []
    instances = load_connector_instances(platform_file)
    enabled_ids = _enabled_catalog_ids("connectors")

    connectors: list[ConnectorResponse] = []
    for instance_id, config in sorted(instances.items()):
        if enabled_ids is not None and instance_id not in enabled_ids:
            continue

        metadata = config.get("metadata") or {}
        tags = metadata.get("tags") if isinstance(metadata, dict) else None
        tag_values = [str(tag) for tag in tags] if isinstance(tags, list) else []
        description = str(config.get("description") or "") or None
        summary = (
            str(metadata.get("summary"))
            if isinstance(metadata, dict) and metadata.get("summary")
            else (description or f"{_humanize_identifier(instance_id)} integration")
        )
        source = config.get("source") or {}
        target = config.get("target") or {}
        metadata_display_name = metadata.get("display_name") if isinstance(metadata, dict) else None
        display_name = config.get("display_name") or metadata_display_name

        connectors.append(
            ConnectorResponse(
                id=instance_id,
                name=str(display_name or instance_id),
                summary=summary,
                description=description,
                source_type=str(source.get("type") or "unknown"),
                source_label=_connector_source_label(config),
                target_workflow=str(target.get("workflow") or "") or None,
                target_channel=str(target.get("message_channel") or "") or None,
                tags=tag_values,
                type=str(config.get("type") or source.get("type") or "unknown"),
            )
        )

    if settings.message_bus.provider and settings.message_bus.api_url:
        connectors.append(
            ConnectorResponse(
                id=MESSAGE_INGRESS_CONNECTOR_ID,
                name=f"{settings.message_bus.provider.title()} messaging",
                summary="Platform-owned message listener and interactive action ingress",
                description=None,
                source_type=settings.message_bus.provider,
                source_label=settings.message_bus.api_url,
                target_workflow=None,
                target_channel=settings.message_bus.team_name or None,
                tags=["platform", "messaging"],
                type="message-ingress",
            )
        )

    return connectors


async def _connectors_with_state() -> list[ConnectorResponse]:
    connectors = _read_connectors_catalog()
    if not connectors:
        return []
    connector_ids = [connector.id for connector in connectors]
    async with async_session_factory() as session:
        states = list(
            (
                await session.execute(select(ConnectorState).where(ConnectorState.connector_id.in_(connector_ids)))
            ).scalars()
        )
    paused_by_id = {state.connector_id: state.paused for state in states}
    return [connector.model_copy(update={"paused": paused_by_id.get(connector.id, True)}) for connector in connectors]


async def _hindsight_request_json_async(
    method: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> tuple[Any | None, str | None]:
    url = f"{settings.hindsight_url}{endpoint}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(method, url, params=params, json=json_body)
            response.raise_for_status()
            return response.json(), None
    except ValueError as exc:
        logger.warning("Hindsight returned invalid JSON for %s %s: %s", method, url, exc)
        return None, f"{method} {endpoint} returned invalid JSON"
    except httpx.HTTPStatusError as exc:
        logger.warning("Hindsight returned HTTP %s for %s %s", exc.response.status_code, method, url)
        return None, f"{method} {endpoint} returned HTTP {exc.response.status_code}"
    except httpx.HTTPError as exc:
        logger.warning("Hindsight request failed for %s %s: %s", method, url, exc)
        return None, f"{method} {endpoint} failed"


async def _list_hindsight_banks_async() -> tuple[set[str], list[str]]:
    payload, error = await _hindsight_request_json_async("GET", "/v1/default/banks", timeout=5.0)
    if error:
        return set(), [error]

    banks = payload.get("banks") if isinstance(payload, dict) else None
    if not isinstance(banks, list):
        return set(), ["GET /v1/default/banks returned an unexpected payload"]

    bank_ids = {
        str(item.get("bank_id") or "").strip()
        for item in banks
        if isinstance(item, dict) and str(item.get("bank_id") or "").strip()
    }
    return bank_ids, []


def _hindsight_banks_catalog(live_bank_ids: set[str] | None = None) -> list[HindsightBankResponse]:
    grouped: dict[tuple[str, str], set[str]] = {}

    for kind, mapping in load_workflow_banks().items():
        for workflow, bank_id in mapping.items():
            grouped.setdefault((bank_id, kind), set()).add(workflow)

    banks: list[HindsightBankResponse] = []
    for (bank_id, kind), workflows in sorted(grouped.items(), key=lambda item: (item[0][1], item[0][0])):
        banks.append(
            HindsightBankResponse(
                bank_id=bank_id,
                label=_humanize_identifier(bank_id),
                kind=kind,
                workflows=sorted(workflows),
                listed_in_hindsight=bank_id in (live_bank_ids or set()),
            )
        )

    return banks


async def _hindsight_available_async() -> bool:
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(f"{settings.hindsight_url}/health")
            response.raise_for_status()
            return True
    except httpx.HTTPError:
        return False


def _extract_hindsight_entries(payload: Any, limit: int) -> list[HindsightMemoryEntryResponse]:
    candidates: list[Any] = []
    if isinstance(payload, dict):
        for key in ("items", "memories", "results", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                candidates.extend(value)
    elif isinstance(payload, list):
        candidates.extend(payload)

    entries: list[HindsightMemoryEntryResponse] = []
    for idx, item in enumerate(candidates):
        if len(entries) >= limit:
            break
        if isinstance(item, dict):
            content = (
                str(item.get("content") or item.get("text") or item.get("memory") or item.get("summary") or "")
            ).strip()
            raw_metadata = item.get("metadata")
            metadata: dict[str, Any] = (
                {str(key): value for key, value in raw_metadata.items()} if isinstance(raw_metadata, dict) else {}
            )
            for key in ("type", "context", "entities", "document_id", "tags"):
                value = item.get(key)
                if value not in (None, "", [], {}):
                    metadata[key] = value
            created = (
                item.get("date")
                or item.get("mentioned_at")
                or item.get("created_at")
                or item.get("timestamp")
                or item.get("updated_at")
            )
            entry_id = str(item.get("id") or item.get("memory_id") or f"entry-{idx + 1}")
        else:
            content = str(item).strip()
            metadata = {}
            created = None
            entry_id = f"entry-{idx + 1}"

        if not content:
            continue
        entries.append(
            HindsightMemoryEntryResponse(
                id=entry_id,
                content=content,
                metadata=metadata,
                created_at=str(created) if created else None,
            )
        )
    return entries


async def _fetch_hindsight_entries_async(
    bank_id: str, limit: int
) -> tuple[list[HindsightMemoryEntryResponse], list[str]]:
    payload, error = await _hindsight_request_json_async(
        "GET",
        f"/v1/default/banks/{bank_id}/memories/list",
        params={"limit": limit, "offset": 0},
    )
    if error:
        return [], [error]
    return _extract_hindsight_entries(payload, limit), []


async def _fetch_hindsight_stats_async(bank_id: str) -> tuple[HindsightBankStatsResponse, list[str]]:
    payload, error = await _hindsight_request_json_async("GET", f"/v1/default/banks/{bank_id}/stats")
    empty = HindsightBankStatsResponse(
        total_nodes=0,
        total_links=0,
        total_documents=0,
        total_observations=0,
        pending_operations=0,
        failed_operations=0,
        nodes_by_fact_type={},
        links_by_link_type={},
    )
    if error:
        return empty, [error]
    if not isinstance(payload, dict):
        return empty, [f"GET /v1/default/banks/{bank_id}/stats returned an unexpected payload"]
    return (
        HindsightBankStatsResponse(
            total_nodes=int(payload.get("total_nodes") or 0),
            total_links=int(payload.get("total_links") or 0),
            total_documents=int(payload.get("total_documents") or 0),
            total_observations=int(payload.get("total_observations") or 0),
            pending_operations=int(payload.get("pending_operations") or 0),
            failed_operations=int(payload.get("failed_operations") or 0),
            nodes_by_fact_type={
                str(key): int(value) for key, value in (payload.get("nodes_by_fact_type") or {}).items()
            },
            links_by_link_type={
                str(key): int(value) for key, value in (payload.get("links_by_link_type") or {}).items()
            },
        ),
        [],
    )


async def _fetch_hindsight_graph_async(
    bank_id: str, limit: int
) -> tuple[HindsightGraphPreviewResponse | None, list[str]]:
    payload, error = await _hindsight_request_json_async(
        "GET",
        f"/v1/default/banks/{bank_id}/graph",
        params={"limit": limit},
    )
    if error:
        return None, [error]
    if not isinstance(payload, dict):
        return None, [f"GET /v1/default/banks/{bank_id}/graph returned an unexpected payload"]

    raw_nodes_value = payload.get("nodes")
    raw_edges_value = payload.get("edges")
    table_rows_value = payload.get("table_rows")
    raw_nodes: list[Any] = raw_nodes_value if isinstance(raw_nodes_value, list) else []
    raw_edges: list[Any] = raw_edges_value if isinstance(raw_edges_value, list) else []
    table_rows: list[Any] = table_rows_value if isinstance(table_rows_value, list) else []

    nodes: list[HindsightGraphNodeResponse] = []
    for idx, node in enumerate(raw_nodes):
        if not isinstance(node, dict):
            continue
        nodes.append(
            HindsightGraphNodeResponse(
                id=str(node.get("id") or f"node-{idx + 1}"),
                label=str(node.get("label") or node.get("text") or node.get("id") or f"Node {idx + 1}"),
                node_type=str(node.get("type") or "memory"),
            )
        )

    edges: list[HindsightGraphEdgeResponse] = []
    for edge in raw_edges:
        if not isinstance(edge, dict):
            continue
        source = edge.get("from") or edge.get("source")
        target = edge.get("to") or edge.get("target")
        if not source or not target:
            continue
        weight = edge.get("weight")
        edges.append(
            HindsightGraphEdgeResponse(
                source=str(source),
                target=str(target),
                edge_type=str(edge.get("type") or "link"),
                weight=float(weight) if isinstance(weight, (int, float)) else None,
            )
        )

    return (
        HindsightGraphPreviewResponse(
            nodes=nodes,
            edges=edges,
            table_rows=[row for row in table_rows if isinstance(row, dict)][: min(limit, 12)],
            total_units=int(payload.get("total_units") or 0),
        ),
        [],
    )


def _is_text_memory_file(path: str) -> bool:
    suffix = Path(path).suffix.lower()
    return suffix in {".md", ".txt", ".json", ".yaml", ".yml", ".log", ".cfg", ".conf"}


def _preview_agent_memory_files(
    archive_bytes: bytes, *, max_files: int, max_preview_chars: int
) -> list[AgentMemoryFileResponse]:
    files: list[AgentMemoryFileResponse] = []
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            if len(files) >= max_files:
                break
            if not member.isfile() or member.size <= 0:
                continue
            if not _is_text_memory_file(member.name):
                continue

            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            raw = extracted.read(min(member.size, 128 * 1024))
            preview = raw.decode("utf-8", errors="replace").strip()
            if not preview:
                continue

            files.append(
                AgentMemoryFileResponse(
                    path=member.name,
                    size_bytes=int(member.size),
                    preview=preview[:max_preview_chars],
                )
            )

    return files


def _agent_memories_catalog() -> list[AgentMemoryResponse]:
    try:
        objects = list_objects(BUCKET_AGENT_MEMORY)
    except Exception:
        logger.exception("Failed to list agent memory objects")
        return []

    grouped: dict[str, dict[str, Any]] = {}
    for item in objects:
        key = item.key
        if not key or "/" not in key:
            continue
        agent_name = key.split("/", 1)[0]
        item_last_modified = item.last_modified
        entry = grouped.setdefault(
            agent_name,
            {
                "latest_key": None,
                "latest_updated_at": None,
                "latest_updated_at_dt": None,
                "version_count": 0,
            },
        )
        entry["version_count"] += 1
        item_updated = item_last_modified.isoformat() if item_last_modified else None
        previous_last_modified = entry["latest_updated_at_dt"]
        is_newer = bool(
            item_last_modified and (previous_last_modified is None or item_last_modified > previous_last_modified)
        )
        if key.endswith("/latest.tar.gz") or previous_last_modified is None or is_newer:
            entry["latest_key"] = key
            entry["latest_updated_at"] = item_updated
            entry["latest_updated_at_dt"] = item_last_modified

    return [
        AgentMemoryResponse(
            agent_name=agent_name,
            latest_key=data["latest_key"],
            latest_updated_at=data["latest_updated_at"],
            version_count=int(data["version_count"]),
        )
        for agent_name, data in sorted(grouped.items())
    ]


def _background_job_run_response(run: BackgroundJobRun) -> BackgroundJobRunResponse:
    return BackgroundJobRunResponse(
        id=str(run.id),
        job_type=run.job_type,
        scope=run.scope,
        trigger=run.trigger,
        knowledge_source_id=str(run.knowledge_source_id) if run.knowledge_source_id else None,
        knowledge_source_version_id=(str(run.knowledge_source_version_id) if run.knowledge_source_version_id else None),
        status=run.status,
        started_at=run.started_at.isoformat(),
        heartbeat_at=run.heartbeat_at.isoformat() if run.heartbeat_at else None,
        finished_at=run.finished_at.isoformat() if run.finished_at else None,
        duration_sec=run.duration_sec,
        summary=run.summary or {},
        warnings=[str(item) for item in (run.warnings or [])],
        error=run.error,
    )


def _knowledge_source_version_response(version: KnowledgeSourceVersion) -> KnowledgeSourceVersionResponse:
    return KnowledgeSourceVersionResponse(
        id=str(version.id),
        source_revision=version.source_revision or version.commit_sha,
        index_kind=version.index_kind,
        indexer_version=version.indexer_version or version.graphify_version,
        index_config_hash=version.index_config_hash or version.extraction_config_hash,
        stats=version.stats or {},
        commit_sha=version.commit_sha,
        status=version.status,
        graphify_version=version.graphify_version,
        extraction_config_hash=version.extraction_config_hash,
        artifact_keys=version.artifact_keys or {},
        artifact_checksums=version.artifact_checksums or {},
        file_count=version.file_count,
        node_count=version.node_count,
        edge_count=version.edge_count,
        warnings=version.warnings or [],
        error=version.error,
        started_at=version.started_at.isoformat() if version.started_at else None,
        finished_at=version.finished_at.isoformat() if version.finished_at else None,
        created_at=version.created_at.isoformat(),
    )


async def _knowledge_source_response(session, source: KnowledgeSource) -> KnowledgeSourceResponse:
    return KnowledgeSourceResponse(
        id=str(source.id),
        canonical_alias=source.canonical_alias,
        display_name=source.display_name or source.canonical_alias,
        source_kind=source.source_kind,
        index_kind=source.index_kind,
        source_config=source.source_config or {},
        serving_suspended_at=source.serving_suspended_at.isoformat() if source.serving_suspended_at else None,
        serving_suspension_reason=source.serving_suspension_reason,
        repository_url=source.repository_url,
        default_ref=source.default_ref,
        include_paths=source.include_paths or [],
        exclude_paths=source.exclude_paths or [],
        credential_ref=source.credential_ref,
        sync_policy=source.sync_policy or {},
        enabled=source.enabled,
        current_successful_version_id=(
            str(source.current_successful_version_id) if source.current_successful_version_id else None
        ),
        created_at=source.created_at.isoformat(),
        updated_at=source.updated_at.isoformat(),
    )


def _confluence_root_page_id(root: str, base_url: str) -> str:
    root = root.strip()
    if re.fullmatch(r"[0-9]+", root):
        return root
    try:
        parsed = urlsplit(root)
        base = urlsplit(base_url)
        if (
            (parsed.scheme, parsed.netloc.lower()) != (base.scheme, base.netloc.lower())
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or "\\" in root
            or any(ord(char) < 32 for char in root)
        ):
            raise ValueError
        relative_path = parsed.path.removeprefix(base.path.rstrip("/"))
        if parsed.path != base.path.rstrip("/") + relative_path:
            raise ValueError
        page_match = re.fullmatch(r"/spaces/[^/]+/pages/([0-9]+)(?:/[^/]*)?", relative_path)
        if page_match and not parsed.query:
            return page_match.group(1)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if relative_path == "/pages/viewpage.action" and set(query) == {"pageId"}:
            ids = query["pageId"]
            if len(ids) == 1 and re.fullmatch(r"[0-9]+", ids[0]):
                return ids[0]
    except ValueError:
        pass
    raise HTTPException(
        status_code=422,
        detail=(
            "Root pages must be numeric IDs or Confluence page URLs "
            "on the selected connection's exact origin and base path"
        ),
    )


def _validated_knowledge_source_values(payload: KnowledgeSourcePayload) -> dict[str, Any]:
    if payload.sync_policy:
        interval_sec = payload.sync_policy.get("interval_sec")
        if set(payload.sync_policy) != {"interval_sec"} or type(interval_sec) is not int or interval_sec <= 0:
            raise HTTPException(status_code=422, detail="sync_policy supports only a positive integer interval_sec")
    display_name = payload.display_name.strip() if payload.display_name is not None else None
    if display_name == "":
        raise HTTPException(status_code=422, detail="display_name cannot be blank")
    common = {
        "source_kind": payload.source_kind,
        "index_kind": payload.index_kind,
        "display_name": display_name,
        "sync_policy": payload.sync_policy,
        "enabled": payload.enabled,
    }
    platform_file = settings.platform_config_file
    if isinstance(payload, ConfluenceKnowledgeSourceWriteRequest):
        try:
            connection = load_confluence_connections(platform_file).get(payload.credential_ref.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="Confluence connection configuration is invalid; contact the platform administrator",
            ) from exc
        if connection is None:
            raise HTTPException(status_code=422, detail="credential_ref must name a configured Confluence connection")
        config = payload.source_config
        roots = config.root_pages if config.root_pages is not None else config.root_page_ids
        root_ids = set()
        root_urls = {}
        for root in roots:
            page_id = _confluence_root_page_id(root, connection.base_url)
            root_ids.add(page_id)
            if root.strip() != page_id:
                root_urls[page_id] = root.strip()
        return {
            **common,
            "canonical_alias": payload.canonical_alias,
            "credential_ref": connection.name,
            "repository_url": None,
            "default_ref": None,
            "include_paths": [],
            "exclude_paths": [],
            "source_config": {
                "root_page_ids": sorted(root_ids),
                **({"root_page_urls": root_urls} if root_urls else {}),
                "include_descendants": config.include_descendants,
                "body_format": "storage",
                "lexical_config": config.lexical_config,
                "scrub_patterns": config.scrub_patterns,
            },
        }
    connections = load_github_app_connections(platform_file)
    connection = connections.get(payload.credential_ref.strip())
    if connection is None or not connection.web_base_url:
        raise HTTPException(status_code=422, detail="credential_ref must name a configured GitHub connection")
    repository = payload.repository.strip().strip("/")
    repository_parts = repository.split("/")
    if len(repository_parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in repository_parts):
        raise HTTPException(status_code=422, detail="repository must use the format organization/repository")
    repository_url = f"{connection.web_base_url}/{repository}.git"
    values = {
        **common,
        "canonical_alias": payload.canonical_alias or repository_parts[-1],
        "repository_url": repository_url,
        "default_ref": payload.default_ref.strip(),
        "credential_ref": connection.name,
    }
    if not values["default_ref"]:
        raise HTTPException(status_code=422, detail="Knowledge Source default_ref is required")
    for pattern in [*payload.include_paths, *payload.exclude_paths]:
        path = Path(pattern)
        if not pattern or "\\" in pattern or path.is_absolute() or ".." in path.parts:
            raise HTTPException(status_code=422, detail="Path scopes must be safe repository-relative glob patterns")
    values.update(
        include_paths=payload.include_paths,
        exclude_paths=payload.exclude_paths,
        source_config={
            "repository_url": repository_url,
            "default_ref": values["default_ref"],
            "include_paths": payload.include_paths,
            "exclude_paths": payload.exclude_paths,
        },
    )
    return values


# ─── Agents ──────────────────────────────────────────────────────────


@router.get("/user-info", response_model=UserInfoResponse, response_model_exclude_none=True)
async def get_user_info(request: Request) -> UserInfoResponse:
    user_id = request.headers.get("x-user-id", "").strip()
    if not user_id:
        raise HTTPException(status_code=404, detail="User identity is unavailable")

    external_groups = [group.strip() for group in request.headers.get("x-user-groups", "").split(",") if group.strip()]
    groups, sign_out_url = load_user_identity_config(settings.platform_config_file, external_groups)
    return UserInfoResponse(user_id=user_id, groups=groups, sign_out_url=sign_out_url)


@router.get("/agents", response_model=list[AgentResponse])
async def list_agents(provisioned: bool | None = None):
    async with async_session_factory() as session:
        query = select(Agent).order_by(Agent.name)
        if provisioned is None:
            query = query.where(Agent.provisioned.is_(True))
        else:
            query = query.where(Agent.provisioned == provisioned)
        result = await session.execute(query)
        agents = result.scalars().all()

    return [_agent_response(a) for a in agents]


@router.get("/agents/{name}", response_model=AgentResponse)
async def get_agent(name: str):
    async with async_session_factory() as session:
        result = await session.execute(select(Agent).where(Agent.name == name, Agent.provisioned.is_(True)))
        agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    return _agent_response(agent)


def _load_agent_yaml(agent_name: str) -> tuple[dict, str]:
    """Load agent.yaml from configured workflow roots. Returns (config, file_path)."""
    package = find_workflow_package(agent_name)
    if package is not None:
        return package.config, str(package.agent_yaml_path)

    raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")


@router.get("/agents/{name}/files", response_model=AgentFilesResponse)
async def get_agent_files(name: str):
    _, path = _load_agent_yaml(name)
    plugin_dir = Path(path).parent
    files = read_plugin_files(plugin_dir)
    agent_yaml = files.pop("agent.yaml", Path(path).read_text())
    return AgentFilesResponse(agent_yaml=agent_yaml, files=files)


@router.post("/agents/{name}/provision")
async def provision_agent(name: str):
    async with async_session_factory() as session:
        result = await session.execute(select(Agent).where(Agent.name == name))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
        agent.provisioned = True
        agent.provisioned_at = datetime.now(UTC)
        await session.commit()
    return {"status": "provisioned", "agent": name}


@router.post("/agents/{name}/pause", response_model=AgentResponse)
async def pause_agent(name: str):
    async with async_session_factory() as session:
        result = await session.execute(select(Agent).where(Agent.name == name, Agent.provisioned.is_(True)))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")

        agent.paused = True
        agent.updated = datetime.now(UTC)
        await session.commit()
        await session.refresh(agent)

    return _agent_response(agent)


@router.post("/agents/{name}/resume", response_model=AgentResponse)
async def resume_agent(name: str):
    async with async_session_factory() as session:
        result = await session.execute(select(Agent).where(Agent.name == name, Agent.provisioned.is_(True)))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")

        agent.paused = False
        agent.updated = datetime.now(UTC)
        await session.commit()
        await session.refresh(agent)

    return _agent_response(agent)


@router.get("/schedules", response_model=list[ScheduleResponse])
async def list_schedules():
    async with async_session_factory() as session:
        result = await session.execute(
            select(Schedule, Agent)
            .join(Agent, Schedule.agent_id == Agent.id)
            .where(Agent.provisioned.is_(True))
            .order_by(Agent.name, Schedule.name)
        )
        rows = result.all()
        responses: list[ScheduleResponse] = []
        for schedule, agent in rows:
            last_run = schedule.last_run
            if last_run is None:
                last_run_result = await session.execute(
                    select(func.max(Task.created)).where(
                        Task.workflow == agent.name,
                        Task.task_metadata["schedule"].astext == schedule.name,
                        Task.task_metadata["triggered_by"].astext == "scheduler",
                    )
                )
                last_run = last_run_result.scalar_one_or_none()

            responses.append(
                ScheduleResponse(
                    id=str(schedule.id),
                    agent_name=agent.name,
                    schedule_name=schedule.name,
                    cron_expression=schedule.cron,
                    prompt=schedule.prompt or "",
                    enabled=schedule.enabled,
                    last_run_at=last_run.isoformat() if last_run else None,
                    next_run_at=(
                        schedule.next_run.isoformat() if schedule.next_run else compute_next_run(schedule.cron)
                    ),
                    created_at=schedule.created.isoformat(),
                )
            )

    return responses


@router.put("/schedules/{schedule_id}", response_model=ScheduleResponse)
async def update_schedule(schedule_id: str, body: ScheduleUpdateRequest):
    schedule_uuid = uuid.UUID(schedule_id)

    async with async_session_factory() as session:
        result = await session.execute(
            select(Schedule, Agent)
            .join(Agent, Schedule.agent_id == Agent.id)
            .where(Schedule.id == schedule_uuid, Agent.provisioned.is_(True))
        )
        row = result.one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Schedule not found")

        schedule, agent = row
        schedule.enabled = body.enabled
        schedule.next_run = (
            datetime.fromisoformat(next_run) if body.enabled and (next_run := compute_next_run(schedule.cron)) else None
        )
        await session.commit()
        await session.refresh(schedule)

    if body.enabled:
        register_schedule_job(
            agent_name=agent.name,
            schedule_name=schedule.name,
            cron=schedule.cron,
            prompt=schedule.prompt or "",
            agent_config=agent.config or {},
        )
    else:
        unregister_schedule_job(agent_name=agent.name, schedule_name=schedule.name)

    return ScheduleResponse(
        id=str(schedule.id),
        agent_name=agent.name,
        schedule_name=schedule.name,
        cron_expression=schedule.cron,
        prompt=schedule.prompt or "",
        enabled=schedule.enabled,
        last_run_at=schedule.last_run.isoformat() if schedule.last_run else None,
        next_run_at=schedule.next_run.isoformat() if schedule.next_run else None,
        created_at=schedule.created.isoformat(),
    )


# ─── Tasks ───────────────────────────────────────────────────────────


@router.get("/tasks", response_model=TaskListResponse)
async def list_tasks_api(
    workflow: list[str] = Query(default=[]),
    status: str | None = None,
    channel: list[str] = Query(default=[]),
    search: str | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    include_archived: bool = False,
    sort_by: str = "created",
    sort_dir: str = "desc",
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
):
    try:
        parsed_created_after = datetime.fromisoformat(created_after) if created_after else None
        parsed_created_before = datetime.fromisoformat(created_before) if created_before else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="created_after/created_before must be ISO datetimes") from exc
    async with async_session_factory() as session:
        tasks = await list_tasks(
            session,
            workflow=workflow,
            status=status,
            channel=channel,
            search=search,
            created_after=parsed_created_after,
            created_before=parsed_created_before,
            include_archived=include_archived,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
        )
        total = await count_tasks(
            session,
            workflow=workflow,
            status=status,
            channel=channel,
            search=search,
            created_after=parsed_created_after,
            created_before=parsed_created_before,
            include_archived=include_archived,
        )
        workflows, channels = await list_task_filter_options(
            session,
            status=status,
            include_archived=include_archived,
        )

    return TaskListResponse(
        items=[_task_response(t) for t in tasks],
        total=total,
        limit=limit,
        offset=offset,
        workflows=workflows,
        channels=channels,
    )


@router.get("/tasks/{task_id}", response_model=TaskResponse)
async def get_task_api(task_id: str):
    async with async_session_factory() as session:
        result = await session.execute(select(Task).where(Task.id == uuid.UUID(task_id)))
        task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return _task_response(task)


@router.post("/tasks", response_model=TaskResponse)
async def create_task_api(body: CreateTaskRequest):
    from shared.lib.task_queue import create_task

    async with async_session_factory() as session:
        task = await create_task(
            session,
            workflow=body.workflow,
            prompt=body.prompt,
            channel=body.channel,
            initiator=body.initiator,
            metadata=body.metadata,
            message_channel=body.message_channel,
            message_thread=body.message_thread,
        )

    return _task_response(task)


@router.get("/tasks/{task_id}/message-reply", response_model=MessageReplyResponse | None)
async def get_message_reply(task_id: str, after_ms: int = 0):
    """Return the first WebSocket-ingested human reply after a question prompt."""
    after = datetime.fromtimestamp(after_ms / 1000, UTC) if after_ms > 0 else datetime.fromtimestamp(0, UTC)
    async with async_session_factory() as session:
        event = await session.scalar(
            select(SessionEvent)
            .where(
                SessionEvent.task_id == uuid.UUID(task_id),
                SessionEvent.event_type == "user_question_reply",
                SessionEvent.timestamp > after,
            )
            .order_by(SessionEvent.timestamp.asc())
            .limit(1)
        )
    if event is None or not isinstance(event.data, dict):
        return None
    return MessageReplyResponse(
        message=str(event.data.get("message") or ""),
        user_id=str(event.data.get("user_id") or ""),
        username=str(event.data.get("username") or ""),
    )


@router.post("/tasks/{task_id}/message", response_model=TaskMessageResponse)
async def post_task_message(task_id: str, body: TaskMessageRequest):
    """Post a runtime message through the gateway-owned configured provider."""
    async with async_session_factory.begin() as session:
        task = await session.get(Task, uuid.UUID(task_id), with_for_update=True)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")

        metadata = task.task_metadata if isinstance(task.task_metadata, dict) else {}
        thread_id = task.message_thread or ""

        async with httpx.AsyncClient(timeout=30.0) as client:

            async def client_factory() -> httpx.AsyncClient:
                return client

            message_bus = build_message_bus(
                provider=settings.message_bus.provider,
                client_factory=client_factory,
                api_url=settings.message_bus.api_url,
                bot_token=settings.message_bus.bot_token,
                channel_id=str(metadata.get("channel_id") or ""),
                channel_name=task.message_channel or "",
                team_id=str(metadata.get("team_id") or ""),
                team_name=str(
                    metadata.get("team_domain") or metadata.get("team_name") or settings.message_bus.team_name
                ),
                get_thread_id=lambda: thread_id,
                set_thread_id=lambda _thread_id: None,
            )
            posted = await message_bus.post_to_thread(body.text)

        if posted is None or not posted.thread_id:
            detail = getattr(message_bus, "last_error", "") or "Message provider did not return a thread"
            raise HTTPException(status_code=503, detail=detail)
        if not thread_id:
            task.message_thread = posted.thread_id
    return TaskMessageResponse(post_id=posted.id, thread_id=posted.thread_id)


@router.post("/tasks/{task_id}/rerun", response_model=TaskResetResponse)
async def rerun_task_api(task_id: str):
    task_uuid = uuid.UUID(task_id)
    rerunnable_statuses = {"failed", "lost", "timed_out"}

    async with async_session_factory() as session:
        result = await session.execute(select(Task).where(Task.id == task_uuid))
        task = result.scalar_one_or_none()

        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.status not in rerunnable_statuses:
            raise HTTPException(
                status_code=409,
                detail=f"Only {', '.join(sorted(rerunnable_statuses))} tasks can be rerun",
            )

        await session.execute(delete(SessionEvent).where(SessionEvent.task_id == task_uuid))
        await session.execute(delete(Session).where(Session.task_id == task_uuid))

        await session.execute(
            update(Task)
            .where(Task.id == task_uuid)
            .values(
                status="queued",
                session_id=None,
                container_id=None,
                heartbeat=None,
                result=None,
                tokens_used=0,
                duration_sec=None,
                error=None,
                updated=datetime.now(UTC),
            )
        )

        await session.commit()
        await session.refresh(task)

    return TaskResetResponse(
        status="queued",
        task=_task_response(task),
    )


@router.delete("/tasks/{task_id}", response_model=TaskDeleteResponse)
async def delete_task_api(task_id: str):
    task_uuid = uuid.UUID(task_id)

    async with async_session_factory() as session:
        result = await session.execute(select(Task).where(Task.id == task_uuid))
        task = result.scalar_one_or_none()

        if not task:
            raise HTTPException(status_code=404, detail="Task not found")

        workflow = task.workflow
        container_id = task.container_id

    container_removed = _stop_and_remove_task_container(container_id)

    async with async_session_factory() as session:
        await session.execute(delete(SessionEvent).where(SessionEvent.task_id == task_uuid))
        await session.execute(delete(Session).where(Session.task_id == task_uuid))
        await session.execute(delete(Task).where(Task.id == task_uuid))
        await session.commit()

    return TaskDeleteResponse(
        status="deleted",
        task_id=task_id,
        workflow=workflow,
        container_removed=container_removed,
    )


@router.post("/tasks/{task_id}/archive", response_model=TaskArchiveResponse)
async def archive_task_api(task_id: str):
    task_uuid = uuid.UUID(task_id)
    async with async_session_factory() as session:
        task = await session.get(Task, task_uuid)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        await archive_task(session, task_uuid, archived=True)
        await session.refresh(task)
    return TaskArchiveResponse(status="archived", task=_task_response(task))


@router.post("/tasks/{task_id}/unarchive", response_model=TaskArchiveResponse)
async def unarchive_task_api(task_id: str):
    task_uuid = uuid.UUID(task_id)
    async with async_session_factory() as session:
        task = await session.get(Task, task_uuid)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        await archive_task(session, task_uuid, archived=False)
        await session.refresh(task)
    return TaskArchiveResponse(status="active", task=_task_response(task))


# ─── Sessions ────────────────────────────────────────────────────────


@router.get("/sessions/{task_id}", response_model=SessionDetailResponse)
async def get_session_detail(task_id: str):
    task_uuid = uuid.UUID(task_id)
    async with async_session_factory() as session:
        task_result = await session.execute(select(Task).where(Task.id == task_uuid))
        task = task_result.scalar_one_or_none()

        # Get session
        sess_result = await session.execute(select(Session).where(Session.task_id == task_uuid))
        sess = sess_result.scalar_one_or_none()

        # Get events
        events_result = await session.execute(
            select(SessionEvent).where(SessionEvent.task_id == task_uuid).order_by(SessionEvent.timestamp)
        )
        events = events_result.scalars().all()

    if not sess and not events:
        raise HTTPException(status_code=404, detail="Session not found")

    raw_events = [
        {
            "id": str(e.id),
            "event_type": e.event_type,
            "timestamp": e.timestamp.isoformat(),
            "data": e.data,
        }
        for e in events
    ]
    trace = build_trace_tree(raw_events, full_prompt=task.prompt if task else None)

    # Build response even when Session record is missing (e.g. task ran
    # outside the session manager but events were still collected).
    return SessionDetailResponse(
        id=str(sess.id) if sess else str(task_uuid),
        task_id=str(sess.task_id) if sess and sess.task_id else str(task_uuid),
        agent_id=str(sess.agent_id) if sess and sess.agent_id else None,
        status=sess.status if sess else (task.status if task else "unknown"),
        started=(
            sess.started.isoformat() if sess and sess.started else (events[0].timestamp.isoformat() if events else None)
        ),
        ended=sess.ended.isoformat() if sess and sess.ended else (events[-1].timestamp.isoformat() if events else None),
        duration_sec=sess.duration_sec if sess else (task.duration_sec if task else None),
        tokens_input=sess.tokens_input if sess else None,
        tokens_output=sess.tokens_output if sess else None,
        cost_usd=sess.cost_usd if sess else None,
        turns=sess.turns if sess else None,
        task=(_task_response(task) if task else None),
        tools_used=sess.tools_used if sess else [],
        subagents_used=sess.subagents_used if sess else [],
        error=sess.error if sess else (task.error if task else None),
        trace=trace,
    )


# ─── Analytics ───────────────────────────────────────────────────────


@router.get("/analytics", response_model=AnalyticsResponse)
async def get_analytics(
    days: int = Query(default=7, le=90),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
):
    if start_date and end_date:
        cutoff = datetime.fromisoformat(start_date).replace(tzinfo=UTC)
        end_dt = datetime.fromisoformat(end_date).replace(tzinfo=UTC, hour=23, minute=59, second=59)
    else:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        end_dt = datetime.now(UTC)

    async with async_session_factory() as db:
        date_filter = [Task.created >= cutoff, Task.created <= end_dt]

        # Total counts
        total = await db.execute(select(func.count(Task.id)).where(*date_filter))
        total_count = total.scalar() or 0

        succeeded = await db.execute(select(func.count(Task.id)).where(Task.status == "succeeded", *date_filter))
        succeeded_count = succeeded.scalar() or 0

        failed = await db.execute(select(func.count(Task.id)).where(Task.status == "failed", *date_filter))
        failed_count = failed.scalar() or 0

        # Average duration
        avg_dur = await db.execute(
            select(func.avg(Task.duration_sec)).where(*date_filter, Task.duration_sec.isnot(None))
        )
        avg_duration = avg_dur.scalar()

        # Total tokens
        total_tok = await db.execute(select(func.sum(Task.tokens_used)).where(*date_filter))
        total_tokens = total_tok.scalar() or 0

        # By workflow
        wf_result = await db.execute(
            select(Task.workflow, func.count(Task.id)).where(*date_filter).group_by(Task.workflow)
        )
        by_workflow = {row[0]: row[1] for row in wf_result}

        # Tokens by workflow
        tok_wf_result = await db.execute(
            select(Task.workflow, func.coalesce(func.sum(Task.tokens_used), 0))
            .where(*date_filter)
            .group_by(Task.workflow)
        )
        tokens_by_workflow = {row[0]: row[1] for row in tok_wf_result}

        # By status
        st_result = await db.execute(select(Task.status, func.count(Task.id)).where(*date_filter).group_by(Task.status))
        by_status = {row[0]: row[1] for row in st_result}

        # Daily counts
        daily_result = await db.execute(
            text("""
                SELECT date_trunc('day', created)::date as day, count(*)
                FROM task_queue.tasks
                WHERE created >= :cutoff AND created <= :end_dt
                GROUP BY day ORDER BY day
            """),
            {"cutoff": cutoff, "end_dt": end_dt},
        )
        daily_counts = [{"date": str(row[0]), "count": row[1]} for row in daily_result]

    return AnalyticsResponse(
        total_tasks=total_count,
        succeeded=succeeded_count,
        failed=failed_count,
        avg_duration_sec=round(avg_duration, 2) if avg_duration else None,
        total_tokens=total_tokens,
        tasks_by_workflow=by_workflow,
        tokens_by_workflow=tokens_by_workflow,
        tasks_by_status=by_status,
        daily_counts=daily_counts,
    )


@router.get("/platform/approvals", response_model=PlatformApprovalsResponse)
async def get_platform_approvals(
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
    include_archived: bool = False,
):
    async with async_session_factory() as session:
        counts_query = select(Approval.status, func.count(Approval.id)).group_by(Approval.status)
        approvals_query = select(Approval, Task.status).join(Task, Task.id == Approval.task_id)
        total_query = select(func.count(Approval.id))
        if not include_archived:
            counts_query = counts_query.where(Approval.archived_at.is_(None))
            approvals_query = approvals_query.where(Approval.archived_at.is_(None))
            total_query = total_query.where(Approval.archived_at.is_(None))
        counts_result = await session.execute(counts_query)
        approvals_result = await session.execute(
            approvals_query.order_by(Approval.requested_at.desc()).limit(limit).offset(offset)
        )
        total = int((await session.execute(total_query)).scalar() or 0)

    counts = {row[0]: row[1] for row in counts_result}
    items = [
        ApprovalItemResponse(
            id=str(approval.id),
            task_id=str(approval.task_id),
            workflow=approval.workflow,
            task_status=task_status,
            approval_kind=approval.approval_kind,
            tool_name=approval.tool_name,
            status=approval.status,
            request_preview=approval.request_preview,
            reason=approval.reason,
            resolved_by=(approval.approval_metadata or {}).get("approval_result", {}).get("approved_by"),
            resolved_by_user_id=(approval.approval_metadata or {})
            .get("approval_result", {})
            .get("approved_by_user_id"),
            requested_at=approval.requested_at.isoformat(),
            resolved_at=approval.resolved_at.isoformat() if approval.resolved_at else None,
            archived_at=approval.archived_at.isoformat() if approval.archived_at else None,
        )
        for approval, task_status in approvals_result.all()
    ]
    return PlatformApprovalsResponse(counts_by_status=counts, items=items, total=total, limit=limit, offset=offset)


@router.get("/runtime/approvals/status", response_model=RuntimeApprovalStatusResponse)
async def get_runtime_approval_status(task_id: str, tool_name: str, request_id: str):
    try:
        task_uuid = uuid.UUID(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid task_id") from exc

    async with async_session_factory() as session:
        approval = await get_runtime_approval(
            session,
            task_id=task_uuid,
            tool_name=tool_name,
            request_id=request_id,
        )
        if approval is None:
            raise HTTPException(status_code=404, detail="Approval not found")

    approval_result = (approval.approval_metadata or {}).get("approval_result", {})
    return RuntimeApprovalStatusResponse(
        task_id=str(approval.task_id),
        tool_name=approval.tool_name,
        request_id=request_id,
        status=approval.status,
        reason=approval.reason,
        resolved_by=approval_result.get("approved_by"),
        resolved_by_user_id=approval_result.get("approved_by_user_id"),
        requested_at=approval.requested_at.isoformat(),
        resolved_at=approval.resolved_at.isoformat() if approval.resolved_at else None,
    )


@router.get("/platform/mcp", response_model=list[McpServerResponse])
async def get_platform_mcp_catalog():
    return _read_mcp_catalog()


@router.get("/platform/connectors", response_model=list[ConnectorResponse])
async def get_platform_connectors():
    return await _connectors_with_state()


async def _set_platform_connector_paused(
    connector_id: str,
    *,
    paused: bool,
    request: Request,
) -> ConnectorResponse:
    connector = next((item for item in _read_connectors_catalog() if item.id == connector_id), None)
    if connector is None:
        raise HTTPException(status_code=404, detail="Connector not found")

    ingress = None
    previously_paused = True
    if connector_id == MESSAGE_INGRESS_CONNECTOR_ID:
        ingress = getattr(request.app.state, "message_ingress", None)
        if ingress is None:
            raise HTTPException(status_code=503, detail="Message ingress is unavailable")
        async with async_session_factory() as session:
            previously_paused = await connector_is_paused(session, connector_id)
        if paused:
            await ingress.pause()
        else:
            await ingress.resume()

    try:
        async with async_session_factory() as session:
            state = await set_connector_paused(session, connector_id, paused=paused)
    except Exception:
        if ingress is not None and previously_paused != paused:
            try:
                if previously_paused:
                    await ingress.pause()
                else:
                    await ingress.resume()
            except Exception:
                logger.exception("Failed to restore message ingress after connector state persistence failed")
        raise
    return connector.model_copy(update={"paused": state.paused})


@router.post("/platform/connectors/{connector_id}/pause", response_model=ConnectorResponse)
async def pause_platform_connector(connector_id: str, request: Request):
    return await _set_platform_connector_paused(connector_id, paused=True, request=request)


@router.post("/platform/connectors/{connector_id}/resume", response_model=ConnectorResponse)
async def resume_platform_connector(connector_id: str, request: Request):
    return await _set_platform_connector_paused(connector_id, paused=False, request=request)


async def _fetch_github_tags(repo_url: str) -> list[WorkflowRepoVersionResponse]:
    """List released tags through the workflow repository's GitHub App connection."""
    from shared.lib.github_app import (
        GitHubAppError,
        github_app_connection,
        github_installation_token,
        github_repository_coordinates,
    )
    from shared.lib.platform_secrets import load_workflow_repo_github_connection

    platform_config_file = settings.platform_config_file
    connection_name = load_workflow_repo_github_connection(platform_config_file)
    if not connection_name:
        return []

    try:
        connection = github_app_connection(
            connection_name,
            platform_config_file=platform_config_file,
            age_identity=settings.age_identity or None,
        )
        owner, repo = github_repository_coordinates(repo_url, connection)
        token = github_installation_token(
            connection_name,
            platform_config_file=platform_config_file,
            age_identity=settings.age_identity or None,
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{connection.api_base_url}/repos/{owner}/{repo}/tags",
                headers=headers,
            )
            response.raise_for_status()
            tags = response.json()
    except (GitHubAppError, httpx.HTTPError):
        logger.exception("Failed to list workflow repo tags from GitHub")
        return []

    if not isinstance(tags, list):
        return []
    return [
        WorkflowRepoVersionResponse(name=str(tag["name"]), commit_sha=(tag.get("commit") or {}).get("sha"))
        for tag in tags
        if isinstance(tag, dict) and tag.get("name")
    ]


def _workflow_repo_response(state: Any | None) -> WorkflowRepoResponse:
    from importlib.metadata import version

    source_is_remote = settings.workflow_repo_source.strip().lower() != "local"
    remote_source_url = settings.workflow_repo_url.strip() or None
    return WorkflowRepoResponse(
        deployment_enabled=settings.workflow_repo_managed,
        platform_version=version("sage-run"),
        source_url=remote_source_url if source_is_remote else None,
        source_path=None if source_is_remote else settings.workflow_repo_display_path.strip() or None,
        source_mode="remote" if source_is_remote else "local",
        default_ref=settings.workflow_repo_ref.strip() or None,
        pinned_ref=state.pinned_ref if state else None,
        last_synced_ref=state.last_synced_ref if state else None,
        last_synced_commit=state.last_synced_commit if state else None,
        last_synced_at=state.last_synced_at.isoformat() if state and state.last_synced_at else None,
        last_sync_status=state.last_sync_status if state else None,
        last_sync_error=state.last_sync_error if state else None,
        discovered_workflows=list(state.discovered_workflows) if state else [],
        bundle_errors=dict(state.bundle_errors) if state else {},
    )


@router.get("/platform/workflow-repo", response_model=WorkflowRepoResponse)
async def get_workflow_repo_status():
    from shared.lib.workflow_repo_sync import get_workflow_repo_state

    async with async_session_factory() as session:
        state = await get_workflow_repo_state(session)
    return _workflow_repo_response(state)


@router.post("/platform/workflow-repo/sync", response_model=WorkflowRepoResponse)
async def trigger_workflow_repo_sync():
    if settings.workflow_repo_managed:
        raise HTTPException(410, "Sync was replaced by deployment Jobs; use Deploy now")
    from gateway.provisioner import run_provisioner_scan
    from shared.lib.workflow_repo_sync import sync_workflow_repo

    async with async_session_factory() as session:
        result = await sync_workflow_repo(session)
    if result.status == "ok":
        await run_provisioner_scan()
    return await get_workflow_repo_status()


@router.post("/platform/workflow-repo/pin", response_model=WorkflowRepoResponse)
async def pin_workflow_repo_version(payload: WorkflowRepoPinRequest):
    if settings.workflow_repo_managed:
        raise HTTPException(410, "Pin was replaced by the deployment ref; use Deploy now")
    from shared.lib.workflow_repo_sync import pin_workflow_repo_ref

    ref = payload.ref.strip()
    if not ref:
        raise HTTPException(status_code=400, detail="ref must not be empty")

    async with async_session_factory() as session:
        await pin_workflow_repo_ref(session, ref)
    return await get_workflow_repo_status()


@router.get("/platform/workflow-repo/versions", response_model=list[WorkflowRepoVersionResponse])
async def list_workflow_repo_versions():
    repo_url = settings.workflow_repo_url.strip()
    if not repo_url:
        return []
    return await _fetch_github_tags(repo_url)


@router.get("/platform/memories", response_model=PlatformMemoriesResponse)
async def get_platform_memories():
    (live_bank_ids, _), hindsight_available, agent_memories = await asyncio.gather(
        _list_hindsight_banks_async(),
        _hindsight_available_async(),
        asyncio.to_thread(_agent_memories_catalog),
    )
    return PlatformMemoriesResponse(
        hindsight_available=hindsight_available,
        hindsight_banks=_hindsight_banks_catalog(live_bank_ids),
        agent_memories=agent_memories,
    )


@router.get("/platform/background-jobs", response_model=PlatformBackgroundJobsResponse)
async def get_platform_background_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    job_type: str | None = None,
    status: str | None = None,
    trigger: str | None = None,
    knowledge_source_id: uuid.UUID | None = None,
    started_after: datetime | None = None,
    started_before: datetime | None = None,
):
    filters = []
    if job_type:
        filters.append(BackgroundJobRun.job_type == job_type)
    if status:
        filters.append(BackgroundJobRun.status == status)
    if trigger:
        filters.append(BackgroundJobRun.trigger == trigger)
    if knowledge_source_id:
        filters.append(BackgroundJobRun.knowledge_source_id == knowledge_source_id)
    if started_after:
        filters.append(BackgroundJobRun.started_at >= started_after)
    if started_before:
        filters.append(BackgroundJobRun.started_at <= started_before)
    async with async_session_factory() as session:
        total = int(
            (await session.execute(select(func.count()).select_from(BackgroundJobRun).where(*filters))).scalar_one()
        )
        result = await session.execute(
            select(BackgroundJobRun)
            .where(*filters)
            .order_by(BackgroundJobRun.started_at.desc(), BackgroundJobRun.id.desc())
            .limit(limit)
            .offset(offset)
        )
        runs = result.scalars().all()

    return PlatformBackgroundJobsResponse(
        items=[_background_job_run_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/platform/background-jobs/{run_id}", response_model=BackgroundJobRunResponse)
async def get_platform_background_job(run_id: uuid.UUID):
    async with async_session_factory() as session:
        run = await session.get(BackgroundJobRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Background job not found")
        return _background_job_run_response(run)


@router.get("/platform/knowledge-sources", response_model=list[KnowledgeSourceResponse])
async def list_knowledge_sources():
    async with async_session_factory() as session:
        sources = list(
            (await session.execute(select(KnowledgeSource).order_by(KnowledgeSource.canonical_alias))).scalars()
        )
        return [await _knowledge_source_response(session, source) for source in sources]


@router.get("/platform/knowledge-sources/github-connections", response_model=list[GitHubConnectionResponse])
async def list_knowledge_source_github_connections():
    platform_file = settings.platform_config_file
    connections = load_github_app_connections(platform_file)
    return [
        GitHubConnectionResponse(name=connection.name, web_base_url=connection.web_base_url)
        for connection in sorted(connections.values(), key=lambda item: item.name)
        if connection.web_base_url
    ]


@router.get("/platform/knowledge-sources/confluence-connections", response_model=list[ConfluenceConnectionResponse])
async def list_knowledge_source_confluence_connections():
    connections = load_confluence_connections(settings.platform_config_file)
    return [
        ConfluenceConnectionResponse(name=connection.name, base_url=connection.base_url)
        for connection in sorted(connections.values(), key=lambda item: item.name)
    ]


@router.post("/platform/knowledge-sources", response_model=KnowledgeSourceResponse, status_code=201)
async def create_knowledge_source(payload: KnowledgeSourcePayload):
    values = _validated_knowledge_source_values(payload)
    if not values["canonical_alias"]:
        raise HTTPException(status_code=422, detail="canonical_alias is required for a new Confluence source")
    values["display_name"] = values["display_name"] or values["canonical_alias"]
    async with async_session_factory() as session:
        source = KnowledgeSource(**values)
        session.add(source)
        try:
            await session.flush()
            await session.commit()
        except HTTPException:
            await session.rollback()
            raise
        except Exception as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Knowledge Source alias already exists") from exc
        await session.refresh(source)
        return await _knowledge_source_response(session, source)


@router.get("/platform/knowledge-sources/{source_id}", response_model=KnowledgeSourceResponse)
async def get_knowledge_source(source_id: uuid.UUID):
    async with async_session_factory() as session:
        source = await session.get(KnowledgeSource, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Knowledge Source not found")
        return await _knowledge_source_response(session, source)


@router.put("/platform/knowledge-sources/{source_id}", response_model=KnowledgeSourceResponse)
async def update_knowledge_source(source_id: uuid.UUID, payload: KnowledgeSourcePayload):
    values = _validated_knowledge_source_values(payload)
    async with async_session_factory() as session:
        source = await session.scalar(select(KnowledgeSource).where(KnowledgeSource.id == source_id).with_for_update())
        if source is None:
            raise HTTPException(status_code=404, detail="Knowledge Source not found")
        if (values["source_kind"], values["index_kind"]) != (source.source_kind, source.index_kind):
            raise HTTPException(status_code=422, detail="Source and index kinds are immutable; create a new source")
        if payload.canonical_alias is not None and payload.canonical_alias != source.canonical_alias:
            raise HTTPException(status_code=422, detail="canonical_alias is immutable; create a new source")
        values["canonical_alias"] = source.canonical_alias
        values["display_name"] = values["display_name"] or source.display_name or source.canonical_alias
        if (
            isinstance(payload, ConfluenceKnowledgeSourceWriteRequest)
            and payload.source_config.root_page_ids is not None
            and values["credential_ref"] == source.credential_ref
        ):
            previous_urls = (source.source_config or {}).get("root_page_urls", {})
            root_urls = {
                page_id: previous_urls[page_id]
                for page_id in values["source_config"]["root_page_ids"]
                if page_id in previous_urls
            }
            if root_urls:
                values["source_config"]["root_page_urls"] = root_urls
        sensitive_change = values["credential_ref"] != source.credential_ref or (
            values["source_config"].get("root_page_ids") != (source.source_config or {}).get("root_page_ids")
            if source.source_kind == "confluence"
            else values["source_config"] != source.source_config
        )
        if sensitive_change:
            active_run = await session.scalar(
                select(BackgroundJobRun.id)
                .where(
                    BackgroundJobRun.job_type == "knowledge_source_sync",
                    BackgroundJobRun.knowledge_source_id == source.id,
                    BackgroundJobRun.status.in_(("queued", "running")),
                )
                .limit(1)
            )
            if active_run is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Wait for the active sync to finish before changing roots, repository scopes, or connection",
                )
            source.serving_suspended_at = datetime.now(UTC)
            source.serving_suspension_reason = (
                "Source roots, scope, or connection changed; queue a successful sync to resume serving"
            )
        for field_name, value in values.items():
            setattr(source, field_name, value)
        source.updated_at = datetime.now(UTC)
        try:
            await session.commit()
        except HTTPException:
            await session.rollback()
            raise
        except Exception as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Knowledge Source alias already exists") from exc
        await session.refresh(source)
        return await _knowledge_source_response(session, source)


@router.post("/platform/knowledge-sources/{source_id}/sync", response_model=BackgroundJobRunResponse, status_code=202)
async def queue_knowledge_source_sync(source_id: uuid.UUID):
    async with async_session_factory() as session:
        source = await session.scalar(select(KnowledgeSource).where(KnowledgeSource.id == source_id).with_for_update())
        if source is None:
            raise HTTPException(status_code=404, detail="Knowledge Source not found")
        if not source.enabled:
            raise HTTPException(status_code=409, detail="Knowledge Source is disabled")
        active_run_id = await session.scalar(
            select(BackgroundJobRun.id)
            .where(
                BackgroundJobRun.job_type == "knowledge_source_sync",
                BackgroundJobRun.knowledge_source_id == source.id,
                BackgroundJobRun.status.in_(("queued", "running")),
            )
            .limit(1)
        )
        if active_run_id is not None:
            raise HTTPException(status_code=409, detail=f"Knowledge Source sync is already active: {active_run_id}")
        run = await queue_background_job(
            session,
            job_type="knowledge_source_sync",
            scope=source.canonical_alias,
            trigger="manual",
            knowledge_source_id=source.id,
            summary={"phase": "queued"},
        )
        return _background_job_run_response(run)


@router.get(
    "/platform/knowledge-sources/{source_id}/versions",
    response_model=list[KnowledgeSourceVersionResponse],
)
async def list_knowledge_source_versions(source_id: uuid.UUID, limit: int = Query(default=20, ge=1, le=100)):
    async with async_session_factory() as session:
        if await session.get(KnowledgeSource, source_id) is None:
            raise HTTPException(status_code=404, detail="Knowledge Source not found")
        versions = list(
            (
                await session.execute(
                    select(KnowledgeSourceVersion)
                    .where(
                        KnowledgeSourceVersion.source_id == source_id,
                        KnowledgeSourceVersion.status == "succeeded",
                    )
                    .order_by(KnowledgeSourceVersion.created_at.desc(), KnowledgeSourceVersion.id.desc())
                    .limit(limit)
                )
            ).scalars()
        )
        return [_knowledge_source_version_response(version) for version in versions]


@router.get("/platform/memories/hindsight/{bank_id}", response_model=HindsightBankDetailResponse)
async def get_hindsight_bank_entries(bank_id: str, limit: int = Query(default=12, ge=1, le=50)):
    (
        (live_bank_ids, bank_errors),
        (entries, entry_errors),
        (stats, stats_errors),
        (graph, graph_errors),
    ) = await asyncio.gather(
        _list_hindsight_banks_async(),
        _fetch_hindsight_entries_async(bank_id, limit),
        _fetch_hindsight_stats_async(bank_id),
        _fetch_hindsight_graph_async(bank_id, min(limit * 2, 24)),
    )

    warnings = [
        *bank_errors,
        *entry_errors,
        *stats_errors,
        *graph_errors,
    ]
    listed_in_hindsight = bank_id in live_bank_ids
    if not listed_in_hindsight:
        warnings.append("This bank is not currently returned by Hindsight list_banks on the connected instance.")
    if not entries and stats.total_nodes == 0 and stats.total_documents == 0:
        warnings.append("Hindsight returned no live memories or graph data for this bank.")

    return HindsightBankDetailResponse(
        bank_id=bank_id,
        listed_in_hindsight=listed_in_hindsight,
        warnings=list(dict.fromkeys(warnings)),
        stats=stats,
        graph=graph,
        entries=entries,
    )


@router.get("/platform/memories/agents/{agent_name}", response_model=AgentMemoryDetailResponse)
async def get_agent_memory_detail(
    agent_name: str,
    max_files: int = Query(default=12, ge=1, le=40),
    preview_chars: int = Query(default=1500, ge=300, le=6000),
):
    catalog = {item.agent_name: item for item in _agent_memories_catalog()}
    target = catalog.get(agent_name)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Agent memory for '{agent_name}' not found")
    if not target.latest_key:
        return AgentMemoryDetailResponse(agent_name=agent_name, archive_key=None, files=[])

    try:
        archive_bytes = download_bytes(BUCKET_AGENT_MEMORY, target.latest_key)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to read memory archive: {exc}") from exc
    if archive_bytes is None:
        raise HTTPException(status_code=404, detail=f"Memory archive '{target.latest_key}' not found")

    try:
        files = _preview_agent_memory_files(
            archive_bytes,
            max_files=max_files,
            max_preview_chars=preview_chars,
        )
    except tarfile.TarError as exc:
        raise HTTPException(status_code=502, detail=f"Invalid memory archive format: {exc}") from exc

    return AgentMemoryDetailResponse(
        agent_name=agent_name,
        archive_key=target.latest_key,
        files=files,
    )
