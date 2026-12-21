"""Scheduler — APScheduler cron jobs from agent.yaml.

Reads cron definitions from agent.yaml schedules section and creates
tasks in the Postgres queue when cron fires.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from shared.lib.db import async_session_factory
from shared.lib.models import Agent, Schedule, Task
from shared.lib.task_queue import ACTIVE_STATUSES, create_task

logger = logging.getLogger(__name__)

_scheduler: AsyncIOScheduler | None = None
CONTINUATION_JOB_ID = "schedule-continuations"
CONTINUATION_POLL_SEC = 15


def _job_id(agent_name: str, schedule_name: str) -> str:
    return f"{agent_name}:{schedule_name}"


def _resolve_schedule_channel(agent_config: dict[str, Any], schedule_name: str) -> str | None:
    schedules = agent_config.get("schedules", []) if isinstance(agent_config, dict) else []
    for sched in schedules:
        if not isinstance(sched, dict):
            continue
        if sched.get("name") == schedule_name and sched.get("message_channel"):
            return str(sched["message_channel"])

    messaging = {}
    if isinstance(agent_config, dict):
        messaging = agent_config.get("messaging") or {}
    channels = messaging.get("channels", []) if isinstance(messaging, dict) else []
    if not isinstance(channels, list):
        return None

    normalized_name = schedule_name.replace("_", "-")
    for channel in channels:
        if channel == normalized_name:
            return str(channel)

    return str(channels[0]) if channels else None


async def _schedule_job_handler(agent_name: str, schedule_name: str, prompt: str, message_channel: str | None) -> None:
    """Handler for a scheduled cron job — creates a task in the queue."""
    logger.info("Schedule fired: agent=%s schedule=%s", agent_name, schedule_name)

    async with async_session_factory() as session:
        result = await session.execute(
            select(Schedule, Agent.paused)
            .join(Agent, Schedule.agent_id == Agent.id)
            .where(Agent.name == agent_name, Schedule.name == schedule_name, Schedule.enabled == True)  # noqa: E712
            .with_for_update(of=Schedule)
        )
        schedule_row = result.one_or_none()
        if schedule_row is None:
            logger.warning("Skipped missing or disabled schedule: agent=%s schedule=%s", agent_name, schedule_name)
            return

        sched, agent_paused = schedule_row
        if agent_paused:
            logger.info("Skipped schedule for paused agent: agent=%s schedule=%s", agent_name, schedule_name)
            return

        # A cron fire starts a new continuation cycle and supersedes any pending follow-up.
        sched.continuation_requested = False
        sched.continuations = 0
        task = await create_task(
            session,
            workflow=agent_name,
            prompt=prompt,
            channel="schedule",
            message_channel=message_channel,
            schedule_id=sched.id,
            metadata={
                "schedule": schedule_name,
                "triggered_by": "scheduler",
            },
        )

        now = datetime.now(UTC)
        sched.last_run = now
        sched.next_run = _next_run_at(sched.cron, now)
        await session.commit()

    logger.info("Created scheduled task %s for %s/%s", task.id, agent_name, schedule_name)


def _max_continuations(agent_config: dict[str, Any], schedule_name: str) -> int:
    schedules = agent_config.get("schedules", []) if isinstance(agent_config, dict) else []
    for sched in schedules:
        if isinstance(sched, dict) and sched.get("name") == schedule_name:
            value = sched.get("max_continuations", 0)
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
    return 0


async def dispatch_schedule_continuations() -> None:
    """Queue one follow-up attempt for each schedule whose last state write asked to continue."""
    async with async_session_factory() as session:
        schedule_ids = (
            await session.scalars(select(Schedule.id).where(Schedule.continuation_requested.is_(True)))
        ).all()
    for schedule_id in schedule_ids:
        try:
            await _dispatch_continuation(schedule_id)
        except Exception:
            logger.exception("Failed to dispatch continuation for schedule %s", schedule_id)


async def _dispatch_continuation(schedule_id) -> None:
    async with async_session_factory() as session:
        row = (
            await session.execute(
                select(Schedule, Agent)
                .join(Agent, Schedule.agent_id == Agent.id)
                .where(Schedule.id == schedule_id, Schedule.continuation_requested.is_(True))
                .with_for_update(of=Schedule, skip_locked=True)
            )
        ).one_or_none()
        if row is None:
            return
        sched, agent = row
        # Wait until the requesting attempt (or any other live attempt of this schedule) has ended.
        if await session.scalar(
            select(Task.id)
            .where(Task.schedule_id == sched.id, Task.status.in_(ACTIVE_STATUSES), Task.archived_at.is_(None))
            .limit(1)
        ):
            return

        sched.continuation_requested = False
        limit = _max_continuations(agent.config or {}, sched.name)
        if not sched.enabled or agent.paused or sched.continuations >= limit:
            await session.commit()
            logger.warning(
                "Dropped continuation for %s/%s (enabled=%s paused=%s used=%d limit=%d)",
                agent.name,
                sched.name,
                sched.enabled,
                agent.paused,
                sched.continuations,
                limit,
            )
            return

        sched.continuations += 1
        workflow, schedule_name, number = agent.name, sched.name, sched.continuations
        task = await create_task(
            session,
            workflow=workflow,
            prompt=sched.prompt or "",
            channel="schedule",
            message_channel=_resolve_schedule_channel(agent.config or {}, schedule_name),
            schedule_id=sched.id,
            metadata={"schedule": schedule_name, "triggered_by": "continuation", "continuation": number},
        )
    logger.info("Created continuation %d task %s for %s/%s", number, task.id, workflow, schedule_name)


def _parse_cron(cron_str: str) -> CronTrigger:
    """Parse a cron string into an APScheduler CronTrigger.

    Supports standard 5-field cron: minute hour day_of_month month day_of_week
    """
    parts = cron_str.strip().strip('"').strip("'").split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5-field cron expression, got: {cron_str}")
    return CronTrigger(
        minute=parts[0],
        hour=parts[1],
        day=parts[2],
        month=parts[3],
        day_of_week=parts[4],
    )


def compute_next_run(cron_str: str) -> str | None:
    """Compute the next fire time from a cron expression. Returns ISO string or None."""
    try:
        next_fire = _next_run_at(cron_str)
        return next_fire.isoformat() if next_fire else None
    except Exception:
        return None


def _next_run_at(cron_str: str, after: datetime | None = None) -> datetime | None:
    """Return the next UTC fire time for a cron expression."""
    trigger = _parse_cron(cron_str)
    reference = after or datetime.now(UTC)
    return trigger.get_next_fire_time(None, reference)


async def _persist_next_runs() -> None:
    """Mirror in-memory APScheduler timing into persisted schedule status."""
    if _scheduler is None:
        return

    async with async_session_factory() as session:
        result = await session.execute(
            select(Schedule, Agent.name).join(Agent, Schedule.agent_id == Agent.id).where(Schedule.enabled == True)  # noqa: E712
        )
        for schedule, agent_name in result.all():
            job = _scheduler.get_job(_job_id(agent_name, schedule.name))
            schedule.next_run = job.next_run_time if job else None
        await session.commit()


async def start_scheduler() -> None:
    """Start the APScheduler and register cron jobs from all agents."""
    global _scheduler
    _scheduler = AsyncIOScheduler()

    async with async_session_factory() as session:
        result = await session.execute(
            select(Schedule, Agent.name, Agent.config)
            .join(Agent, Schedule.agent_id == Agent.id)
            .where(Schedule.enabled == True)  # noqa: E712
        )
        schedules = result.all()

    for sched, agent_name, agent_config in schedules:
        try:
            register_schedule_job(
                agent_name=agent_name,
                schedule_name=sched.name,
                cron=sched.cron,
                prompt=sched.prompt or "",
                agent_config=agent_config or {},
            )
        except Exception:
            logger.exception("Failed to register schedule %s/%s", agent_name, sched.name)

    _scheduler.add_job(
        dispatch_schedule_continuations,
        trigger=IntervalTrigger(seconds=CONTINUATION_POLL_SEC),
        id=CONTINUATION_JOB_ID,
        name="schedule continuations",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    await _persist_next_runs()
    logger.info("Scheduler started with %d job(s)", len(_scheduler.get_jobs()))


async def stop_scheduler() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Scheduler stopped")


async def reload_schedules() -> None:
    """Reconcile the running scheduler without cancelling in-flight handlers."""
    if _scheduler is None:
        raise RuntimeError("Cannot reload schedules before the scheduler has started")
    async with async_session_factory() as session:
        rows = (
            await session.execute(
                select(Schedule, Agent.name, Agent.config)
                .join(Agent, Schedule.agent_id == Agent.id)
                .where(Schedule.enabled == True)  # noqa: E712
            )
        ).all()
    for schedule, _, _ in rows:
        _parse_cron(schedule.cron)
    desired = {_job_id(name, schedule.name) for schedule, name, _ in rows} | {CONTINUATION_JOB_ID}
    for job in _scheduler.get_jobs():
        if job.id not in desired:
            _scheduler.remove_job(job.id)
    for schedule, name, config in rows:
        register_schedule_job(
            agent_name=name,
            schedule_name=schedule.name,
            cron=schedule.cron,
            prompt=schedule.prompt or "",
            agent_config=config or {},
        )
    await _persist_next_runs()


def register_schedule_job(
    *,
    agent_name: str,
    schedule_name: str,
    cron: str,
    prompt: str,
    agent_config: dict[str, Any],
) -> bool:
    if _scheduler is None:
        logger.warning("Scheduler not started; skipped registering %s/%s", agent_name, schedule_name)
        return False

    trigger = _parse_cron(cron)
    message_channel = _resolve_schedule_channel(agent_config or {}, schedule_name)
    _scheduler.add_job(
        _schedule_job_handler,
        trigger=trigger,
        args=[agent_name, schedule_name, prompt, message_channel],
        id=_job_id(agent_name, schedule_name),
        name=f"{agent_name}/{schedule_name}",
        replace_existing=True,
    )
    logger.info("Registered schedule: %s/%s (cron=%s)", agent_name, schedule_name, cron)
    return True


def unregister_schedule_job(*, agent_name: str, schedule_name: str) -> bool:
    if _scheduler is None:
        logger.warning("Scheduler not started; skipped unregistering %s/%s", agent_name, schedule_name)
        return False

    job = _scheduler.get_job(_job_id(agent_name, schedule_name))
    if job is None:
        return False

    _scheduler.remove_job(job.id)
    logger.info("Unregistered schedule: %s/%s", agent_name, schedule_name)
    return True
