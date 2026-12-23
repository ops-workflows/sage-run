"""Layer 1 — provisioner scan registers agent rows."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

pytestmark = pytest.mark.service

from gateway.provisioner import run_provisioner_scan  # noqa: E402
from shared.lib.models import Agent, Schedule  # noqa: E402


@pytest.mark.asyncio
async def test_provisioner_registers_platform_test_plugin(
    db_session,
    fixture_workflows_dir: Path,
) -> None:
    from shared.lib.config import settings

    with patch.object(settings, "workflow_repo_paths", str(fixture_workflows_dir)):
        await run_provisioner_scan()

    agents = (await db_session.execute(select(Agent))).scalars().all()
    by_name = {a.name: a for a in agents}
    assert "platform-test" in by_name
    agent = by_name["platform-test"]
    assert agent.provisioned is True
    assert agent.config.get("name") == "platform-test"

    schedules = (await db_session.execute(select(Schedule).where(Schedule.agent_id == agent.id))).scalars().all()
    assert any(s.name == "test-daily" for s in schedules)


@pytest.mark.asyncio
async def test_provisioner_idempotent_on_unchanged_config(
    db_session,
    fixture_workflows_dir: Path,
) -> None:
    from shared.lib.config import settings

    with patch.object(settings, "workflow_repo_paths", str(fixture_workflows_dir)):
        await run_provisioner_scan()
        await run_provisioner_scan()

    agents = (await db_session.execute(select(Agent).where(Agent.name == "platform-test"))).scalars().all()
    assert len(agents) == 1
    schedules = (await db_session.execute(select(Schedule).where(Schedule.agent_id == agents[0].id))).scalars().all()
    assert any(schedule.name == "test-daily" for schedule in schedules)


@pytest.mark.asyncio
async def test_provisioner_preserves_operator_schedule_settings(db_session) -> None:
    config = {
        "name": "schedule-overrides",
        "schedules": [
            {"name": "default-on", "cron": "0 1 * * *", "prompt": "original"},
            {"name": "default-off", "cron": "0 1 * * *", "prompt": "original", "enabled": False},
        ],
    }
    with patch("gateway.provisioner._scan_workflows") as scan:
        scan.return_value = [("workflows/schedule-overrides", config, json.dumps(config))]
        await run_provisioner_scan()
        schedules = {schedule.name: schedule for schedule in (await db_session.scalars(select(Schedule))).all()}
        default_on, default_off = schedules["default-on"], schedules["default-off"]
        assert (default_on.enabled, default_off.enabled) == (True, False)

        default_on.enabled, default_off.enabled = False, True
        await db_session.commit()
        await run_provisioner_scan()
        await db_session.refresh(default_on)
        await db_session.refresh(default_off)
        assert (default_on.enabled, default_off.enabled) == (False, True)

        config["schedules"][0].update(cron="0 2 * * *", prompt="updated")
        scan.return_value = [("workflows/schedule-overrides", config, json.dumps(config))]
        await run_provisioner_scan()
        await db_session.refresh(default_on)
        await db_session.refresh(default_off)
        assert (default_on.enabled, default_off.enabled) == (False, True)
        assert (default_on.cron, default_on.prompt) == ("0 2 * * *", "updated")
