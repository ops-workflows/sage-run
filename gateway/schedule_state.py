"""Authenticated access to scheduler-owned state."""

import json
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import update
from starlette.responses import JSONResponse

from shared.lib import db
from shared.lib.models import Schedule
from shared.lib.schedule_state import SCHEDULE_STATE_MAX_BYTES, SCHEDULE_STATE_PATH, resolve_schedule_attempt

router = APIRouter()


class ScheduleStateReplacement(BaseModel):
    expected_revision: int = Field(strict=True, ge=0, le=2**63 - 1)
    state: dict[str, Any]
    continue_now: bool = Field(default=False, strict=True)


@router.get(SCHEDULE_STATE_PATH)
async def get_schedule_state(request: Request):
    async with db.async_session_factory() as session:
        attempt = await resolve_schedule_attempt(session, request.headers)
    if attempt is None:
        return JSONResponse({"status": "unauthorized"}, status_code=403)
    return JSONResponse(
        {"status": "ok", "schedule_name": attempt.schedule_name, "revision": attempt.revision, "state": attempt.state},
        headers={"Cache-Control": "no-store"},
    )


@router.put(SCHEDULE_STATE_PATH)
async def replace_schedule_state(body: ScheduleStateReplacement, request: Request):
    async with db.async_session_factory.begin() as session:
        attempt = await resolve_schedule_attempt(session, request.headers, lock=True)
        if attempt is None:
            return JSONResponse({"status": "unauthorized"}, status_code=403)
        try:
            encoded = json.dumps(body.state, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
            # JSONB cannot represent NUL, but the literal text '\\u0000' is valid.
            if "\\u0000" in encoded.replace("\\\\", ""):
                raise ValueError("JSONB cannot represent NUL")
            size = len(encoded.encode("utf-8"))
        except (ValueError, RecursionError):
            return JSONResponse({"status": "invalid_state"}, status_code=422)
        if size > SCHEDULE_STATE_MAX_BYTES:
            return JSONResponse({"status": "state_too_large", "max_bytes": SCHEDULE_STATE_MAX_BYTES}, status_code=413)
        revision = await session.scalar(
            update(Schedule)
            .where(Schedule.id == attempt.schedule_id, Schedule.state_revision == body.expected_revision)
            .values(
                state=body.state,
                state_revision=Schedule.state_revision + 1,
                # The scheduler queues one follow-up attempt after this one ends; a later write can withdraw it.
                continuation_requested=body.continue_now,
            )
            .returning(Schedule.state_revision)
        )
        if revision is None:
            return JSONResponse({"status": "conflict", "revision": attempt.revision}, status_code=409)
    return JSONResponse({"status": "ok", "revision": revision})
