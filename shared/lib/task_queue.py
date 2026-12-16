"""Postgres-backed task queue using SELECT FOR UPDATE SKIP LOCKED.

Shared by Gateway (producer), Session Manager (consumer), and Connectors (producer).
Inspired by OpenClaw's reliable queue pattern.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, literal, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.lib.models import Agent, Approval, Session, SessionEvent, Task, TaskEvent
from shared.lib.schedule_state import schedule_state_token_digest
from shared.lib.workflow_paths import find_workflow_package

logger = logging.getLogger(__name__)

RUNNABLE_STATUSES = ("resume_pending", "queued")
WAITING_STATUSES = ("waiting_approval", "waiting_user_input")
TERMINAL_STATUSES = ("succeeded", "failed", "lost", "timed_out")
ACTIVE_STATUSES = ("queued", "running", "resume_pending", *WAITING_STATUSES)
MAX_RECORDED_DUPLICATES = 50


def wait_started_updates(task: Task | None, now: datetime) -> dict:
    """Start the human-wait clock unless a wait is already open."""
    if task is not None and task.wait_started is not None:
        return {}
    return {"wait_started": now}


def wait_finished_updates(task: Task | None, now: datetime) -> dict:
    """Close an open human wait and add it to the task's accumulated wait time."""
    if task is None or task.wait_started is None:
        return {}
    elapsed = max(0.0, (now - task.wait_started).total_seconds())
    return {"wait_started": None, "waited_sec": float(task.waited_sec or 0) + elapsed}


def active_runtime_sec(task: Task, started_at: datetime, now: datetime) -> float:
    """Session time excluding approval and clarification waits."""
    waited = float(task.waited_sec or 0)
    if task.wait_started is not None:
        waited += max(0.0, (now - task.wait_started).total_seconds())
    return max(0.0, (now - started_at).total_seconds() - waited)


# SQL forms of the helpers above, for updates that do not load the task row.
_CLOSE_WAIT_SQL = {
    "waited_sec": Task.waited_sec + func.coalesce(func.extract("epoch", func.now() - Task.wait_started), 0),
    "wait_started": None,
}


def _message_channel_from_config(config: dict | None) -> str:
    messaging = config.get("messaging") if isinstance(config, dict) else None
    channels = messaging.get("channels") if isinstance(messaging, dict) else None
    if not isinstance(channels, list):
        return ""
    return next((str(channel).strip() for channel in channels if str(channel).strip()), "")


async def _workflow_default_message_channel(session: AsyncSession, workflow: str) -> str:
    """Return the first workflow channel from provisioned config or local YAML."""
    result = await session.execute(select(Agent.config).where(Agent.name == workflow))
    workflow_channel = _message_channel_from_config(result.scalar_one_or_none())
    if workflow_channel:
        return workflow_channel

    package = find_workflow_package(workflow)
    return _message_channel_from_config(package.config if package else None)


async def _normalize_message_route(
    session: AsyncSession,
    workflow: str,
    message_channel: str | None,
    message_thread: str | None,
    metadata: dict | None,
) -> tuple[str | None, dict]:
    """Use the workflow channel unless an incoming message thread owns the reply route."""
    normalized_metadata = dict(metadata or {})
    if message_thread:
        return message_channel, normalized_metadata

    workflow_channel = await _workflow_default_message_channel(session, workflow)
    if not workflow_channel or workflow_channel == message_channel:
        return message_channel, normalized_metadata

    for key in ("channel_id", "team_id", "team_name", "team_domain"):
        normalized_metadata.pop(key, None)
    return workflow_channel, normalized_metadata


async def create_task(
    session: AsyncSession,
    *,
    workflow: str,
    prompt: str,
    channel: str | None = None,
    initiator: str | None = None,
    metadata: dict | None = None,
    message_channel: str | None = None,
    message_thread: str | None = None,
    dedupe_keys: Sequence[str] = (),
    schedule_id: uuid.UUID | None = None,
) -> Task:
    """Create a new queued task."""
    message_channel, metadata = await _normalize_message_route(
        session, workflow, message_channel, message_thread, metadata
    )
    task = Task(
        workflow=workflow,
        status="queued",
        prompt=prompt,
        task_metadata=metadata or {},
        channel=channel,
        initiator=initiator,
        message_channel=message_channel,
        message_thread=message_thread,
        dedupe_keys=list(dedupe_keys) or None,
        schedule_id=schedule_id,
    )
    session.add(task)
    await session.flush()

    event = TaskEvent(
        id=uuid.uuid4(),
        task_id=task.id,
        event_type="task_created",
        data={"workflow": workflow, "metadata": metadata},
    )
    session.add(event)
    await session.commit()
    logger.info("Created task %s for workflow %s", task.id, workflow)
    return task


@dataclass(frozen=True)
class DedupeCheck:
    """One duplicate policy: a task created with ``key`` within ``window_sec`` absorbs the new one."""

    key: str
    window_sec: int
    include_completed: bool = False
    action: str = "merge"


@dataclass(frozen=True)
class TaskSubmission:
    task: Task
    duplicate_of: DedupeCheck | None = None


def _advisory_lock_id(key: str) -> int:
    return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], byteorder="big", signed=True)


def _merge_duplicate_metadata(existing: dict, metadata: dict) -> dict:
    duplicates = [*existing.get("duplicate_alerts", []), metadata][-MAX_RECORDED_DUPLICATES:]
    transitions = list(existing.get("alert_state_transitions", []))
    envelope = metadata.get("alert_envelope")
    if isinstance(envelope, dict):
        transitions = [
            *transitions,
            {"state": str(envelope.get("state") or "unknown"), "message_id": str(metadata.get("message_id") or "")},
        ][-MAX_RECORDED_DUPLICATES:]
    return {
        **existing,
        "duplicate_alerts": duplicates,
        "alert_occurrence_count": int(existing.get("alert_occurrence_count", 1)) + 1,
        "alert_state_transitions": transitions,
    }


async def submit_task(
    session: AsyncSession,
    *,
    workflow: str,
    prompt: str,
    dedupe: Sequence[DedupeCheck],
    channel: str | None = None,
    initiator: str | None = None,
    metadata: dict | None = None,
    message_channel: str | None = None,
    message_thread: str | None = None,
) -> TaskSubmission:
    """Merge into the first recent task matching a duplicate check in order, or create a task carrying every key."""
    checks = [check for check in dedupe if check.key and check.window_sec > 0]
    for key in sorted({check.key for check in checks}):
        await session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": _advisory_lock_id(key)})

    now = datetime.now(UTC)
    for check in checks:
        query = select(Task).where(
            Task.dedupe_keys.contains([check.key]),
            Task.created >= now - timedelta(seconds=check.window_sec),
        )
        if not check.include_completed:
            query = query.where(Task.status.in_(ACTIVE_STATUSES))
        existing = await session.scalar(query.order_by(Task.created.desc()).limit(1))
        if existing is None:
            continue
        new_metadata = dict(metadata or {})
        existing.task_metadata = _merge_duplicate_metadata(dict(existing.task_metadata or {}), new_metadata)
        session.add(
            TaskEvent(
                task_id=existing.id,
                event_type="duplicate_merged",
                data={"dedupe_key": check.key, "action": check.action, "new_metadata": new_metadata},
            )
        )
        await session.commit()
        logger.info("Merged duplicate into task %s (action=%s)", existing.id, check.action)
        return TaskSubmission(task=existing, duplicate_of=check)

    task = await create_task(
        session,
        workflow=workflow,
        prompt=prompt,
        channel=channel,
        initiator=initiator,
        metadata=metadata,
        message_channel=message_channel,
        message_thread=message_thread,
        dedupe_keys=[check.key for check in checks],
    )
    return TaskSubmission(task=task)


async def dequeue_task(
    session: AsyncSession,
    *,
    workflow: str | None = None,
    max_running: int | None = None,
    platform_max_running: int | None = None,
    workflow_limits: dict[str, int] | None = None,
    workflow_priorities: dict[str, int] | None = None,
) -> Task | None:
    """Dequeue the next queued task using SKIP LOCKED.

    ``max_running`` limits one selected workflow. ``platform_max_running``
    limits all running tasks. ``workflow_limits`` and ``workflow_priorities``
    select one eligible workflow task globally, ordered by resumptions, then
    priority, then FIFO order.
    """
    if platform_max_running is not None:
        if platform_max_running < 1:
            raise ValueError("platform_max_running must be at least 1")
        # Serialize the count-and-claim step across session-manager replicas.
        await session.execute(text("SELECT pg_advisory_xact_lock(8142301)"))
        running_count = await session.scalar(select(func.count()).select_from(Task).where(Task.status == "running"))
        if int(running_count or 0) >= platform_max_running:
            return None

    if max_running is not None:
        count_q = select(text("count(*)")).select_from(Task).where(Task.status == "running")
        if workflow:
            count_q = count_q.where(Task.workflow == workflow)
        result = await session.execute(count_q)
        running_count = result.scalar()
        if running_count >= max_running:
            return None

    if workflow_limits is not None and not workflow_limits:
        return None

    blocked_workflows: set[str] = set()
    while True:
        query = (
            select(Task)
            .where(Task.status.in_(RUNNABLE_STATUSES), Task.archived_at.is_(None))
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if workflow:
            query = query.where(Task.workflow == workflow)
        if workflow_limits:
            query = query.where(Task.workflow.in_(tuple(workflow_limits)))
        if blocked_workflows:
            query = query.where(Task.workflow.not_in(blocked_workflows))

        priority_order = case(workflow_priorities, value=Task.workflow, else_=1) if workflow_priorities else literal(1)
        query = query.order_by(
            case((Task.status == "resume_pending", 0), else_=1),
            priority_order,
            Task.created,
        )
        result = await session.execute(query)
        task = result.scalar_one_or_none()
        if task is None:
            return None

        workflow_limit = workflow_limits.get(task.workflow) if workflow_limits else None
        if workflow_limit is not None:
            workflow_running_count = await session.scalar(
                select(func.count()).select_from(Task).where(Task.status == "running", Task.workflow == task.workflow)
            )
            if int(workflow_running_count or 0) >= workflow_limit:
                blocked_workflows.add(task.workflow)
                continue

        prior_status = task.status
        starts_runtime = prior_status == "queued" or not task.container_id
        token = secrets.token_urlsafe(32) if starts_runtime and task.schedule_id else None
        if starts_runtime:
            task.schedule_state_token_digest = schedule_state_token_digest(token) if token else None
        now = datetime.now(UTC)
        for column, value in wait_finished_updates(task, now).items():
            setattr(task, column, value)
        task.status = "running"
        task.heartbeat = now
        task.wait_reason = None
        task.wait_deadline = None
        session.add(
            TaskEvent(
                task_id=task.id,
                event_type="task_resumed" if prior_status == "resume_pending" else "task_dequeued",
                data={"previous_status": prior_status, "workflow": task.workflow},
            )
        )
        await session.commit()
        task.schedule_state_token = token
        logger.info("Dequeued task %s (workflow=%s)", task.id, task.workflow)
        return task


async def heartbeat(session: AsyncSession, task_id: uuid.UUID) -> None:
    """Update heartbeat timestamp for a running task."""
    await session.execute(update(Task).where(Task.id == task_id).values(heartbeat=datetime.now(UTC)))
    await session.commit()


async def mark_task_waiting(
    session: AsyncSession,
    task_id: uuid.UUID,
    *,
    status: str,
    reason: str,
    deadline: datetime | None = None,
    event_type: str | None = None,
    data: dict | None = None,
) -> None:
    if status not in WAITING_STATUSES:
        raise ValueError(f"Unsupported waiting status: {status}")
    await session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status=status,
            wait_reason=reason,
            wait_deadline=deadline,
            wait_started=func.coalesce(Task.wait_started, func.now()),
            heartbeat=datetime.now(UTC),
        )
    )
    session.add(
        TaskEvent(
            task_id=task_id,
            event_type=event_type or f"{status}_started",
            data={"reason": reason, "deadline": deadline.isoformat() if deadline else None, **(data or {})},
        )
    )
    await session.commit()


async def mark_task_resume_pending(
    session: AsyncSession,
    task_id: uuid.UUID,
    *,
    reason: str,
    event_type: str = "wait_resolved",
    data: dict | None = None,
) -> None:
    await session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status="resume_pending",
            wait_reason=None,
            wait_deadline=None,
            heartbeat=datetime.now(UTC),
            **_CLOSE_WAIT_SQL,
        )
    )
    session.add(TaskEvent(task_id=task_id, event_type=event_type, data={"reason": reason, **(data or {})}))
    await session.commit()


async def mark_task_running(
    session: AsyncSession,
    task_id: uuid.UUID,
    *,
    reason: str = "resume_in_live_runtime",
    event_type: str = "task_running",
    data: dict | None = None,
) -> None:
    await session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status="running",
            wait_reason=None,
            wait_deadline=None,
            heartbeat=datetime.now(UTC),
            **_CLOSE_WAIT_SQL,
        )
    )
    session.add(TaskEvent(task_id=task_id, event_type=event_type, data={"reason": reason, **(data or {})}))
    await session.commit()


async def complete_task(
    session: AsyncSession,
    task_id: uuid.UUID,
    *,
    status: str = "succeeded",
    result: dict | None = None,
    tokens_used: int = 0,
    duration_sec: float | None = None,
    error: str | None = None,
) -> None:
    """Mark a task as completed (succeeded/failed)."""
    await session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status=status,
            result=result,
            tokens_used=tokens_used,
            duration_sec=duration_sec,
            error=error,
        )
    )
    event = TaskEvent(
        task_id=task_id,
        event_type=f"task_{status}",
        data={"result": result, "tokens_used": tokens_used, "duration_sec": duration_sec, "error": error},
    )
    session.add(event)
    await session.commit()
    logger.info("Task %s completed with status %s", task_id, status)


async def maintenance_sweep(
    session: AsyncSession,
    *,
    lost_timeout_sec: int = 300,
) -> list[uuid.UUID]:
    """Mark tasks as 'lost' if heartbeat expired.

    Borrowed from OpenClaw's lost-task detection pattern.
    Returns list of task IDs marked as lost.
    """
    cutoff = datetime.now(UTC) - timedelta(seconds=lost_timeout_sec)
    result = await session.execute(
        select(Task).where(
            Task.status == "running",
            Task.heartbeat < cutoff,
        )
    )
    lost_tasks = result.scalars().all()
    lost_ids = []

    for task in lost_tasks:
        task.status = "lost"
        task.error = f"Heartbeat expired (>{lost_timeout_sec}s without update)"
        event = TaskEvent(
            task_id=task.id,
            event_type="task_lost",
            data={
                "timeout_sec": lost_timeout_sec,
                "last_heartbeat": task.heartbeat.isoformat() if task.heartbeat else None,
            },
        )
        session.add(event)
        lost_ids.append(task.id)
        logger.warning("Task %s marked as lost (heartbeat expired)", task.id)

    if lost_ids:
        await session.commit()
    return lost_ids


async def waiting_timeout_sweep(session: AsyncSession) -> list[uuid.UUID]:
    now = datetime.now(UTC)
    result = await session.execute(
        select(Task).where(
            Task.status.in_(WAITING_STATUSES),
            Task.wait_deadline.isnot(None),
            Task.wait_deadline < now,
        )
    )
    expired = list(result.scalars().all())
    expired_ids: list[uuid.UUID] = []
    for task in expired:
        task.status = "timed_out"
        task.error = f"Waiting deadline expired for {task.wait_reason or task.status}"
        task.duration_sec = task.duration_sec
        session.add(
            TaskEvent(
                task_id=task.id,
                event_type="task_wait_timed_out",
                data={
                    "wait_reason": task.wait_reason,
                    "wait_deadline": task.wait_deadline.isoformat() if task.wait_deadline else None,
                },
            )
        )
        expired_ids.append(task.id)
    if expired_ids:
        await session.commit()
    return expired_ids


async def get_task(session: AsyncSession, task_id: uuid.UUID) -> Task | None:
    """Get a single task by ID."""
    result = await session.execute(select(Task).where(Task.id == task_id))
    return result.scalar_one_or_none()


async def list_tasks(
    session: AsyncSession,
    *,
    workflow: list[str] | None = None,
    status: str | None = None,
    channel: list[str] | None = None,
    search: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    include_archived: bool = False,
    sort_by: str = "created",
    sort_dir: str = "desc",
    limit: int = 50,
    offset: int = 0,
) -> list[Task]:
    """List tasks with optional filters."""
    sort_columns = {
        "created": Task.created,
        "updated": Task.updated,
        "status": Task.status,
        "workflow": Task.workflow,
    }
    sort_column = sort_columns.get(sort_by, Task.created)
    order_by = sort_column.asc() if sort_dir.lower() == "asc" else sort_column.desc()
    query = select(Task).order_by(order_by).limit(limit).offset(offset)
    if not include_archived:
        query = query.where(Task.archived_at.is_(None))
    if workflow:
        query = query.where(Task.workflow.in_(workflow))
    if status:
        query = query.where(Task.status == status)
    if channel:
        query = query.where(Task.channel.in_(channel))
    if created_after:
        query = query.where(Task.created >= created_after)
    if created_before:
        query = query.where(Task.created <= created_before)
    if search:
        pattern = f"%{search}%"
        query = query.where(or_(Task.prompt.ilike(pattern), Task.workflow.ilike(pattern), Task.error.ilike(pattern)))
    result = await session.execute(query)
    return list(result.scalars().all())


async def count_tasks(
    session: AsyncSession,
    *,
    workflow: list[str] | None = None,
    status: str | None = None,
    channel: list[str] | None = None,
    search: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    include_archived: bool = False,
) -> int:
    query = select(func.count(Task.id))
    if not include_archived:
        query = query.where(Task.archived_at.is_(None))
    if workflow:
        query = query.where(Task.workflow.in_(workflow))
    if status:
        query = query.where(Task.status == status)
    if channel:
        query = query.where(Task.channel.in_(channel))
    if created_after:
        query = query.where(Task.created >= created_after)
    if created_before:
        query = query.where(Task.created <= created_before)
    if search:
        pattern = f"%{search}%"
        query = query.where(or_(Task.prompt.ilike(pattern), Task.workflow.ilike(pattern), Task.error.ilike(pattern)))
    return int((await session.execute(query)).scalar() or 0)


async def list_task_filter_options(
    session: AsyncSession,
    *,
    status: str | None = None,
    include_archived: bool = False,
) -> tuple[list[str], list[str]]:
    workflow_query = select(Task.workflow).distinct().order_by(Task.workflow)
    channel_query = select(Task.channel).where(Task.channel.is_not(None)).distinct().order_by(Task.channel)
    if not include_archived:
        workflow_query = workflow_query.where(Task.archived_at.is_(None))
        channel_query = channel_query.where(Task.archived_at.is_(None))
    if status:
        workflow_query = workflow_query.where(Task.status == status)
        channel_query = channel_query.where(Task.status == status)

    workflows = list((await session.execute(workflow_query)).scalars())
    channels = list((await session.execute(channel_query)).scalars())
    return workflows, channels


async def archive_task(session: AsyncSession, task_id: uuid.UUID, *, archived: bool = True) -> None:
    archived_at = datetime.now(UTC) if archived else None
    await session.execute(update(Task).where(Task.id == task_id).values(archived_at=archived_at))
    await session.execute(update(Session).where(Session.task_id == task_id).values(archived_at=archived_at))
    await session.execute(update(Approval).where(Approval.task_id == task_id).values(archived_at=archived_at))
    await session.execute(update(TaskEvent).where(TaskEvent.task_id == task_id).values(archived_at=archived_at))
    await session.execute(update(SessionEvent).where(SessionEvent.task_id == task_id).values(archived_at=archived_at))
    session.add(
        TaskEvent(
            task_id=task_id,
            event_type="task_archived" if archived else "task_unarchived",
            data={"archived_at": archived_at.isoformat() if archived_at else None},
        )
    )
    await session.commit()
