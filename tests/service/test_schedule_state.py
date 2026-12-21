"""Schedule state uses durable rows and authenticated, per-attempt CAS."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select, text, update

from shared.lib.models import Agent, Schedule, Task
from shared.lib.schedule_state import (
    SCHEDULE_STATE_MAX_BYTES,
    SCHEDULE_STATE_PATH,
    SCHEDULE_STATE_TOKEN_HEADER,
    resolve_schedule_attempt,
)
from shared.lib.task_queue import (
    complete_task,
    create_task,
    dequeue_task,
    mark_task_resume_pending,
    mark_task_waiting,
)

pytestmark = pytest.mark.service


@pytest.mark.asyncio
async def test_schedule_state_persists_and_only_one_compare_and_swap_wins(db_session):
    from gateway.main import app
    from gateway.provisioner import _sync_schedules
    from gateway.scheduler import _schedule_job_handler

    agent = Agent(name="checkpoint-workflow", paused=False)
    db_session.add(agent)
    await db_session.flush()
    schedule = Schedule(agent_id=agent.id, name="daily", cron="0 0 * * *")
    db_session.add(schedule)
    await db_session.commit()

    await _schedule_job_handler(agent.name, schedule.name, "first", None)
    first = await dequeue_task(db_session)
    await db_session.refresh(schedule)
    last_run = schedule.last_run
    first_headers = {"X-Task-Id": str(first.id), SCHEDULE_STATE_TOKEN_HEADER: first.schedule_state_token}
    old_attempt = await resolve_schedule_attempt(db_session, first_headers)
    assert (old_attempt.workflow, old_attempt.schedule_name, old_attempt.revision) == (agent.name, schedule.name, 0)

    await _schedule_job_handler(agent.name, schedule.name, "overlap", None)
    second = await dequeue_task(db_session)
    second_headers = {"X-Task-Id": str(second.id), SCHEDULE_STATE_TOKEN_HEADER: second.schedule_state_token}
    await db_session.refresh(schedule)
    assert schedule.last_run >= last_run
    last_run = schedule.last_run

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        assert (await client.get(SCHEDULE_STATE_PATH, headers=first_headers)).json() == {
            "status": "ok",
            "schedule_name": "daily",
            "revision": 0,
            "state": {},
        }
        responses = await asyncio.gather(
            client.put(SCHEDULE_STATE_PATH, headers=first_headers, json={"expected_revision": 0, "state": {"a": 1}}),
            client.put(SCHEDULE_STATE_PATH, headers=second_headers, json={"expected_revision": 0, "state": {"b": 2}}),
        )
        assert sorted(response.status_code for response in responses) == [200, 409]
        assert sorted(response.json()["status"] for response in responses) == ["conflict", "ok"]
        assert all(response.json()["revision"] == 1 for response in responses)

        rejected = await client.put(
            SCHEDULE_STATE_PATH,
            headers=first_headers,
            json={"expected_revision": 1, "state": {"value": "é" * (SCHEDULE_STATE_MAX_BYTES // 2)}},
        )
        assert rejected.status_code == 413
        assert rejected.json()["status"] == "state_too_large"
        assert (
            await client.put(SCHEDULE_STATE_PATH, headers=first_headers, json={"expected_revision": 1, "state": []})
        ).status_code == 422
        assert (await client.get(SCHEDULE_STATE_PATH, headers=first_headers)).json()["revision"] == 1
        replacement = {"items": [{"cursor": 42}]}
        assert (
            await client.put(
                SCHEDULE_STATE_PATH, headers=first_headers, json={"expected_revision": 1, "state": replacement}
            )
        ).json() == {"status": "ok", "revision": 2}

        await _sync_schedules(db_session, agent.name, [{"name": schedule.name, "cron": "0 1 * * *", "prompt": "new"}])
        await db_session.commit()
        await db_session.refresh(schedule)
        assert schedule.last_run == last_run
        await _schedule_job_handler(agent.name, schedule.name, "later", None)
        later = await dequeue_task(db_session)
        later_headers = {"X-Task-Id": str(later.id), SCHEDULE_STATE_TOKEN_HEADER: later.schedule_state_token}
        assert (await client.get(SCHEDULE_STATE_PATH, headers=later_headers)).json() == {
            "status": "ok",
            "schedule_name": "daily",
            "revision": 2,
            "state": replacement,
        }

        await db_session.delete(schedule)
        await db_session.commit()
        assert (await client.get(SCHEDULE_STATE_PATH, headers=later_headers)).status_code == 403
        await db_session.refresh(later)
        assert later.schedule_id is None


@pytest.mark.asyncio
async def test_schedule_auth_rejects_spoofing_and_old_attempts(db_session):
    from gateway.main import app
    from gateway.scheduler import _schedule_job_handler

    agent = Agent(name="checkpoint-workflow", paused=False)
    db_session.add(agent)
    await db_session.flush()
    schedule = Schedule(agent_id=agent.id, name="daily", cron="0 0 * * *")
    db_session.add(schedule)
    await db_session.commit()
    await _schedule_job_handler(agent.name, schedule.name, "scheduled", None)
    scheduled = await dequeue_task(db_session)
    headers = {"X-Task-Id": str(scheduled.id), SCHEDULE_STATE_TOKEN_HEADER: scheduled.schedule_state_token}
    assert scheduled.schedule_state_token_digest != scheduled.schedule_state_token

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        handoff = await client.post(
            "/api/tasks",
            json={
                "workflow": agent.name,
                "channel": "schedule",
                "prompt": "Forged handoff",
                "schedule_id": str(schedule.id),
                "metadata": {"triggered_by": "scheduler", "schedule": schedule.name, "schedule_id": str(schedule.id)},
            },
        )
        assert handoff.status_code == 200
        regular = await dequeue_task(db_session)
        assert regular.schedule_id is None and regular.schedule_state_token is None
        for invalid_headers in (
            {"X-Task-Id": str(scheduled.id)},
            {**headers, "X-Task-Id": str(regular.id)},
            {**headers, SCHEDULE_STATE_TOKEN_HEADER: scheduled.schedule_state_token_digest},
        ):
            denied = await client.get(SCHEDULE_STATE_PATH, headers=invalid_headers)
            assert denied.status_code == 403 and denied.json() == {"status": "unauthorized"}
            assert (
                await client.put(
                    SCHEDULE_STATE_PATH, headers=invalid_headers, json={"expected_revision": 0, "state": {}}
                )
            ).status_code == 403

        scheduled.container_id = "live-runtime"
        await db_session.commit()
        await mark_task_waiting(db_session, scheduled.id, status="waiting_user_input", reason="ask")
        assert (await client.get(SCHEDULE_STATE_PATH, headers=headers)).status_code == 403
        await mark_task_resume_pending(db_session, scheduled.id, reason="answered")
        resumed = await dequeue_task(db_session)
        assert resumed.schedule_state_token is None
        assert (await client.get(SCHEDULE_STATE_PATH, headers=headers)).status_code == 200

        await complete_task(db_session, scheduled.id, status="failed")
        # A stale lifecycle event must not resurrect the finished runtime's capability.
        await mark_task_resume_pending(db_session, scheduled.id, reason="late resolution")
        await dequeue_task(db_session)
        assert (await client.get(SCHEDULE_STATE_PATH, headers=headers)).status_code == 403

        await complete_task(db_session, scheduled.id, status="failed")
        rerun = await client.post(f"/api/tasks/{scheduled.id}/rerun")
        assert rerun.status_code == 200
        retried = await dequeue_task(db_session)
        assert retried.id == scheduled.id
        assert retried.schedule_state_token != headers[SCHEDULE_STATE_TOKEN_HEADER]
        assert (await client.get(SCHEDULE_STATE_PATH, headers=headers)).status_code == 403
        headers[SCHEDULE_STATE_TOKEN_HEADER] = retried.schedule_state_token
        assert (await client.get(SCHEDULE_STATE_PATH, headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_continue_now_queues_one_bounded_follow_up_after_the_attempt_ends(db_session):
    from gateway.main import app
    from gateway.scheduler import _schedule_job_handler, dispatch_schedule_continuations

    agent = Agent(
        name="checkpoint-workflow",
        paused=False,
        config={"schedules": [{"name": "daily", "max_continuations": 1}]},
    )
    db_session.add(agent)
    await db_session.flush()
    schedule = Schedule(agent_id=agent.id, name="daily", cron="0 0 * * *", prompt="drain")
    db_session.add(schedule)
    await db_session.commit()

    async def follow_ups() -> list[Task]:
        rows = await db_session.scalars(
            select(Task).where(
                Task.schedule_id == schedule.id, Task.task_metadata["triggered_by"].astext == "continuation"
            )
        )
        return list(rows.all())

    async def write(task: Task, revision: int, continue_now: bool) -> None:
        headers = {"X-Task-Id": str(task.id), SCHEDULE_STATE_TOKEN_HEADER: task.schedule_state_token}
        body = {"expected_revision": revision, "state": {"pending": revision}, "continue_now": continue_now}
        response = await client.put(SCHEDULE_STATE_PATH, headers=headers, json=body)
        assert response.json() == {"status": "ok", "revision": revision + 1}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        await _schedule_job_handler(agent.name, schedule.name, "drain", None)
        first = await dequeue_task(db_session)
        await write(first, 0, True)
        await dispatch_schedule_continuations()
        assert await follow_ups() == []  # The requesting attempt is still running.

        await complete_task(db_session, first.id, status="timed_out")
        await dispatch_schedule_continuations()
        await dispatch_schedule_continuations()
        [follow_up] = await follow_ups()
        assert (follow_up.prompt, follow_up.channel, follow_up.task_metadata["continuation"]) == (
            "drain",
            "schedule",
            1,
        )

        second = await dequeue_task(db_session)
        assert second.id == follow_up.id and second.schedule_state_token
        await write(second, 1, True)
        await write(second, 2, False)  # A later write withdraws the request.
        await db_session.refresh(schedule)
        assert schedule.continuation_requested is False
        await write(second, 3, True)
        stale = await create_task(db_session, workflow=agent.name, prompt="archived", schedule_id=schedule.id)
        # An archived queued attempt never runs, so it must not block the continuation.
        await db_session.execute(update(Task).where(Task.id == stale.id).values(archived_at=datetime.now(UTC)))
        await db_session.commit()
        await complete_task(db_session, second.id)
        await dispatch_schedule_continuations()
        assert len(await follow_ups()) == 1  # max_continuations reached; the request is dropped.
        await db_session.refresh(schedule)
        assert (schedule.continuation_requested, schedule.continuations) == (False, 1)

        await _schedule_job_handler(agent.name, schedule.name, "drain", None)
        await db_session.refresh(schedule)
        assert schedule.continuations == 0


@pytest.mark.asyncio
async def test_bootstrap_upgrades_legacy_schedule_and_task_rows(async_engine, db_session):
    from shared.lib import db

    last_run = datetime.now(UTC)
    agent = Agent(name="legacy-workflow", paused=False)
    db_session.add(agent)
    await db_session.flush()
    schedule = Schedule(agent_id=agent.id, name="old", cron="0 0 * * *", last_run=last_run)
    task = Task(workflow=agent.name, prompt="old task", task_metadata={"schedule": "old"})
    db_session.add_all([schedule, task])
    await db_session.commit()
    async with async_engine.begin() as conn:
        await conn.execute(text("DROP TRIGGER tasks_revoke_schedule_state_token ON task_queue.tasks"))
        await conn.execute(
            text("ALTER TABLE task_queue.tasks DROP COLUMN schedule_id, DROP COLUMN schedule_state_token_digest")
        )
        await conn.execute(
            text(
                "ALTER TABLE control_plane.schedules DROP COLUMN state, DROP COLUMN state_revision, "
                "DROP COLUMN continuation_requested, DROP COLUMN continuations"
            )
        )

    db._schema_ready = False
    await db.ensure_runtime_schema()
    # Idempotence matters when different services upgrade the same database.
    db._schema_ready = False
    await db.ensure_runtime_schema()
    await db_session.refresh(schedule)
    await db_session.refresh(task)
    assert (schedule.state, schedule.state_revision, schedule.last_run) == ({}, 0, last_run)
    assert (schedule.continuation_requested, schedule.continuations) == (False, 0)
    assert task.schedule_id is None and task.schedule_state_token_digest is None
    await db_session.execute(update(Schedule).where(Schedule.id == schedule.id).values(state={"migration": True}))
    await db_session.commit()
    db._schema_ready = False
    await db.ensure_runtime_schema()
    assert (await db_session.scalar(select(Schedule.state).where(Schedule.id == schedule.id))) == {"migration": True}
