"""Wire contract for schedule state scoped to a running task attempt."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

SCHEDULE_STATE_PATH = "/api/runtime/schedule-state"
SCHEDULE_STATE_TOKEN_HEADER = "X-Schedule-Token"  # noqa: S105
SCHEDULE_STATE_TOKEN_ENV = "TASK_SCHEDULE_TOKEN"  # noqa: S105
SCHEDULE_STATE_SNAPSHOT_ENV = "SAGE_RUN_SCHEDULE_STATE_SNAPSHOT"
SCHEDULE_STATE_MAX_BYTES = 64 * 1024
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class ScheduleAttempt:
    task_id: uuid.UUID
    schedule_id: uuid.UUID
    workflow: str
    schedule_name: str
    revision: int
    state: dict


def schedule_state_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


async def resolve_schedule_attempt(
    session: AsyncSession, headers: Mapping[str, str], *, lock: bool = False
) -> ScheduleAttempt | None:
    """Resolve DB-owned identity; writers can hold the schedule and attempt until commit."""
    from sqlalchemy import select

    from shared.lib.models import Agent, Schedule, Task

    normalized = {name.lower(): value for name, value in headers.items()}
    token = normalized.get(SCHEDULE_STATE_TOKEN_HEADER.lower(), "")
    if not _TOKEN_PATTERN.fullmatch(token):
        return None
    try:
        task_id = uuid.UUID(normalized.get("x-task-id", ""))
    except ValueError:
        return None

    active_attempt = (
        Task.id == task_id,
        Task.status == "running",
        Task.archived_at.is_(None),
        Task.schedule_state_token_digest == schedule_state_token_digest(token),
    )
    query = (
        select(Schedule.id, Agent.name, Schedule.name, Schedule.state_revision, Schedule.state)
        .join(Task, Task.schedule_id == Schedule.id)
        .join(Agent, Agent.id == Schedule.agent_id)
        .where(*active_attempt, Task.workflow == Agent.name)
    )
    if lock:
        # Match schedule deletion's lock order (schedule first, then its referencing tasks).
        query = query.with_for_update(of=Schedule, key_share=True)
    row = (await session.execute(query)).one_or_none()
    if row is None:
        return None
    schedule_id, workflow, schedule_name, revision, state = row
    if lock and not await session.scalar(
        select(Task.id)
        .where(*active_attempt, Task.schedule_id == schedule_id, Task.workflow == workflow)
        .with_for_update(read=True)
    ):
        return None
    return ScheduleAttempt(task_id, schedule_id, workflow, schedule_name, revision, state)
