"""Forward an authorized presence-only observation to the private Collector."""
from __future__ import annotations

import asyncio
from datetime import date
from hashlib import sha256
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from pymentor_core.adapters.analytics_http.http import request as http_request
from pymentor_core.app.analytics_windows_gateway import (
    BATCH_PATH, DEADLINE, _load_lessons, browser_token, error, json_body, token_claims,
)
from pymentor_core.modules.analytics_delivery import windows_grants as grants

PATH = "/api/analytics/windows/presence"
MAX_BODY = 2 * 1024
ROUTE_STATUSES = {204, 400, 401, 403, 404, 413, 429, 503}
router = APIRouter()


class PresenceObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    protocol_version: Literal[1]
    activity_date: Annotated[date, Field(ge=date(2015, 1, 1), le=date(2100, 12, 31))]
    slot_no: Annotated[int, Field(ge=1, le=96)]
    course_id: grants.Identifier | None
    lesson_id: grants.Identifier | None
    tool_id: grants.Identifier | None
    catalog_version: grants.Identifier | None

    @field_validator("protocol_version", mode="before")
    @classmethod
    def exact_protocol(cls, value):
        if type(value) is not int:
            raise ValueError("protocol version must be an integer")
        return value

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
        elif self.tool_id not in grants.TOOL_IDS or self.catalog_version is not None:
            raise ValueError("invalid tool context")
        return self


def observation(raw):
    try:
        grants.decode_json(raw)
        return PresenceObservation.model_validate_json(raw)
    except (UnicodeError, RecursionError, ValidationError, ValueError):
        raise grants.WindowHTTPError(400, "invalid_request", "Invalid presence observation") from None


@router.post(
    PATH, status_code=204, response_class=Response, operation_id="forwardActivityPresence",
    responses={code: {} for code in ROUTE_STATUSES - {204}},
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/json": {"schema": PresenceObservation.model_json_schema()},
    }}},
)
async def presence(request: Request):
    state = request.app.state
    config = state.analytics_windows_gateway
    if config["slots"].locked():
        return error(grants.WindowHTTPError(429, "rate_limited", "Window intake busy"))
    try:
        async with asyncio.timeout(DEADLINE), config["slots"]:
            deadline = time.monotonic() + DEADLINE
            token = browser_token(request)
            signer = state.analytics_grant_signer
            claims = token_claims(signer, token)
            principal, scope = await grants.current_scope(request, config["policy"])
            if claims["sub"] != principal.account_ref:
                raise grants.WindowHTTPError(403, "forbidden", "Access denied")
            raw = await json_body(request, MAX_BODY)
            item = observation(raw)
            denied = await run_in_threadpool(
                grants.activity_context_permission, item.course_id, item.lesson_id, item.tool_id, principal,
                set(scope.course_ids).intersection(claims["course_ids"]),
                {(row.tool_id, row.course_id) for row in scope.tool_scopes}, {}, load_lessons=_load_lessons,
            )
            if denied:
                raise grants.WindowHTTPError(403, "forbidden", "Access denied")
            proof = signer.attest_windows_request(
                subject=principal.account_ref, body_sha256=sha256(raw).hexdigest(),
                grant_sha256=sha256(token.encode("ascii")).hexdigest(), rejected=[None],
            )
            result = await http_request(
                "POST", config["endpoint"].removesuffix(BATCH_PATH) + PATH,
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                         grants.ATTESTATION_HEADER: proof},
                body=raw, deadline_seconds=deadline - time.monotonic(), max_bytes=MAX_BODY,
                verify=config["verify"], include_safe_headers=True,
            )
    except grants.WindowHTTPError as exc:
        return error(exc)
    except TimeoutError:
        result = None
    if result is None or result[0] not in ROUTE_STATUSES:
        return error(grants.WindowHTTPError(503, "unavailable", "Outcome unknown; retry the same presence"))
    headers = {"Cache-Control": "no-store", **result[2]}
    if result[0] == 204:
        return Response(status_code=204, headers=headers)
    return Response(result[1], status_code=result[0], media_type="application/json", headers=headers)
