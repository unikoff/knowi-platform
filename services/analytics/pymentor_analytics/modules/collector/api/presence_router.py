"""Durable, authorized presence observations with zero measured duration."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import ValidationError, model_validator
from sqlalchemy import text

from pymentor_analytics.adapters.auth.http import extract_bearer
from pymentor_analytics.contracts.auth_v1 import (
    AuthenticationError, AuthorizationError, FenceUnavailable, require_live_subject,
)
from pymentor_analytics.contracts.locking_v1 import subject_lock_key
from pymentor_analytics.contracts.privacy_v1 import PrivacyUnavailable
from pymentor_analytics.contracts.v2 import Identifier
from pymentor_analytics.contracts.windows_v1 import (
    ScopeToolIds, Versioned, WindowCoordinate, WindowError, validate_window_age,
)
from pymentor_analytics.modules.collector.api.windows_router import (
    InvalidEnvelope, TooLarge, error, gateway_proof, read_body,
)
from pymentor_analytics.modules.collector.ports import IntakeForbidden, IntakeOverloaded, IntakeUnavailable

PATH = "/api/analytics/windows/presence"
MAX_BODY = 2 * 1024
router = APIRouter()


class PresenceObservation(Versioned, WindowCoordinate):
    course_id: Identifier | None
    lesson_id: Identifier | None
    tool_id: Identifier | None
    catalog_version: Identifier | None

    @model_validator(mode="after")
    def valid_context(self):
        if self.course_id == "platform-tools":
            raise ValueError("synthetic course is forbidden")
        if self.tool_id is None:
            if self.course_id is None or self.catalog_version is None or self.lesson_id is not None:
                raise ValueError("course opening requires a published course")
        elif self.lesson_id is not None:
            if self.course_id is None or self.catalog_version is None or self.tool_id not in {"theory", "practice"}:
                raise ValueError("lesson presence requires an educational context")
        elif self.tool_id not in ScopeToolIds or self.catalog_version is not None:
            raise ValueError("invalid tool context")
        return self


async def record_presence(database, subject, item):
    guard = database.transaction_guard
    if guard is None:
        raise PrivacyUnavailable()
    async with database.transaction() as session:
        if (await session.execute(text("SELECT analytics.lock_student_activity_readiness()"))).scalar_one() is not True:
            raise PrivacyUnavailable()
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": subject_lock_key(subject)})
        await guard(session)
        deleted = (await session.execute(
            text("SELECT deleted FROM analytics.subject_fences WHERE subject_ref=:subject"),
            {"subject": subject},
        )).scalar_one_or_none()
        if deleted is True:
            raise IntakeForbidden()
        await session.execute(text("""SELECT analytics.record_student_activity_presence(
            :subject, :activity_date, :slot_no, :course_id, :lesson_id
        )"""), {"subject": subject, "activity_date": item.activity_date, "slot_no": item.slot_no,
                "course_id": item.course_id, "lesson_id": item.lesson_id})
        await guard(session)


@router.post(
    PATH, status_code=204, response_class=Response, operation_id="collectActivityPresence",
    responses={code: {"model": WindowError} for code in (400, 401, 403, 413, 429, 503)},
    openapi_extra={"security": [{"AnalyticsGrant": []}], "requestBody": {"required": True, "content": {
        "application/json": {"schema": PresenceObservation.model_json_schema()},
    }}},
)
async def presence(request: Request):
    state = request.app.state
    budget = state.windows_budget
    if budget.slots.locked():
        return error(429, "rate_limited", "Window intake busy", retry_after=1)
    try:
        timeout = min(9.0, state.settings.db_timeout_seconds)
        async with asyncio.timeout(timeout), budget.slots:
            deadline = time.monotonic() + timeout
            verifier = state.grant_verifier
            if not state.trust_manifest_validated or verifier is None:
                raise IntakeUnavailable()
            token = extract_bearer(request.scope["headers"])
            grant = verifier.verify_windows(token)
            received_at = datetime.now(timezone.utc)
            settings = state.settings
            if (received_at < settings.windows_t0
                    or not (settings.windows_all_eligible or str(grant.sub) in settings.windows_cohort)):
                raise AuthorizationError()
            raw = await read_body(request)
            if len(raw) > MAX_BODY:
                raise TooLarge()
            proof = gateway_proof(request, verifier, grant, token, raw)
            if len(proof.rejected) != 1:
                raise AuthenticationError()
            if proof.rejected[0] is not None:
                raise AuthorizationError()
            item = PresenceObservation.model_validate_json(raw)
            if validate_window_age(item, received_at) is not None:
                return error(400, "invalid_request", "Presence observation is outside the allowed clock window")
            if item.course_id is not None and item.course_id not in grant.course_ids:
                raise AuthorizationError()
            if item.tool_id is not None and item.lesson_id is None and not any(
                (scope.tool_id, scope.course_id) == (item.tool_id, item.course_id)
                for scope in grant.tool_scopes
            ):
                raise AuthorizationError()
            budget.admit(grant.sub)
            if state.windows_store is None:
                raise IntakeUnavailable()
            if await state.windows_probe.is_ready() is not True:
                raise PrivacyUnavailable()
            await require_live_subject(state.subject_fence, grant.sub)
            if item.catalog_version is not None and not await state.catalog.known(
                course_id=item.course_id, catalog_version=item.catalog_version, lesson_id=item.lesson_id, deadline=deadline,
            ):
                raise AuthorizationError()
            if time.time() >= min(grant.exp, proof.exp):
                raise AuthenticationError()
            await record_presence(state.windows_store.database, grant.sub, item)
    except AuthenticationError:
        return error(401, "unauthorized", "Invalid credential")
    except (AuthorizationError, IntakeForbidden):
        return error(403, "forbidden", "Access denied")
    except (FenceUnavailable, PrivacyUnavailable):
        return error(503, "privacy_unavailable", "Privacy unavailable")
    except (InvalidEnvelope, ValidationError):
        return error(400, "invalid_request", "Invalid presence observation")
    except TooLarge:
        return error(413, "too_large", "Presence observation too large")
    except IntakeOverloaded as exc:
        return error(429, "rate_limited", "Retry the same presence", retry_after=exc.retry_after)
    except Exception:
        return error(503, "unavailable", "Outcome unknown; retry the same presence")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
