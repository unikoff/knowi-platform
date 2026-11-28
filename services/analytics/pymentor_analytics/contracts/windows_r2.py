"""Authoritative window contributions after the old source is drained."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import Field, ValidationError, field_serializer, model_validator
from pydantic_core import PydanticCustomError

from .v2 import AwareTime, Contract
from .windows_v1 import (
    AckCode, AckStatus, ConfirmedWindow, Hash, MAX_KEYS, SnapshotIdentity,
    Versioned, WindowItemAck, WindowSnapshot, WindowState, WindowStat, Writer, canonical_stats,
    confirmation_matches, snapshot_digest, window_bounds,
)


ACCEPT_OWNED_AGE = timedelta(days=7)


def iso_ms(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class OwnershipRequest(Writer):
    protocol_version: Literal[1]
    ownership: Literal["claim", "renew", "probe"]


class WindowOwnership(Writer):
    valid_from: AwareTime
    valid_until: AwareTime
    current: bool

    @property
    def server_epoch(self) -> int:
        return self.writer_generation

    @field_serializer("valid_from", "valid_until", when_used="json")
    def serialize_bound(self, value: datetime) -> str:
        return iso_ms(value)


class OwnershipClock(Contract):
    ownership_server_time: AwareTime

    @field_serializer("ownership_server_time", when_used="json")
    def serialize_clock(self, value: datetime) -> str:
        return iso_ms(value)


class WindowOwnershipGrant(WindowOwnership, OwnershipClock):
    """A lease and a sample from the same database clock that checks activity."""


class OwnedWindowSnapshot(WindowSnapshot):
    active_from: AwareTime
    active_through: AwareTime

    @model_validator(mode="after")
    def valid_envelope(self):
        start, end = window_bounds(self)
        if not start <= self.active_from < self.active_through <= end:
            raise PydanticCustomError("outside_ownership", "activity envelope outside the window")
        if any(value.microsecond % 1000 for value in (self.active_from, self.active_through)):
            raise PydanticCustomError("outside_ownership", "activity envelope must use millisecond precision")
        if timedelta(milliseconds=sum(row.active_ms for row in self.stats)) > (
            self.active_through - self.active_from
        ):
            raise PydanticCustomError("outside_ownership", "time cannot exceed the envelope")
        return self

    @field_serializer("active_from", "active_through", when_used="json")
    def serialize_bound(self, value: datetime) -> str:
        return iso_ms(value)


class OwnedWindowAck(SnapshotIdentity):
    index: Annotated[int, Field(ge=0, lt=MAX_KEYS)]
    payload_hash: Hash | None
    status: AckStatus
    code: AckCode
    confirmed: ConfirmedWindow | None = None
    confirmed_contribution: ConfirmedWindow | None = None

    @model_validator(mode="after")
    def exact_contribution(self):
        if self.status in {"committed", "duplicate"}:
            identity = self.model_copy(update={"confirmed": self.confirmed_contribution})
            if not confirmation_matches(identity) or (self.confirmed is not None and not confirmation_matches(self)):
                raise ValueError("authoritative ACK must confirm the exact contribution")
        elif self.confirmed_contribution is not None or self.confirmed is not None:
            raise ValueError("unconfirmed ownership cannot carry an ACK")
        return self


class OwnedWindowBatchAck(Versioned):
    items: Annotated[tuple[OwnedWindowAck | WindowItemAck, ...], Field(min_length=1, max_length=MAX_KEYS)]


class OwnershipLost(Exception):
    """This identity cannot acquire or renew authoritative ownership."""


@dataclass(frozen=True, slots=True)
class OwnedTransition:
    state: WindowState
    status: AckStatus
    code: AckCode
    contribution: ConfirmedWindow | None = None


def contribution_receipt(snapshot: OwnedWindowSnapshot, *, revision: int, valid_from: datetime) -> ConfirmedWindow:
    return ConfirmedWindow(
        writer_id=snapshot.writer_id, writer_generation=snapshot.writer_generation,
        server_epoch=snapshot.server_epoch, seq=snapshot.seq, payload_hash=snapshot_digest(snapshot),
        revision=revision, stats=canonical_stats(snapshot.stats), client_final=snapshot.client_final,
        rebase_at=valid_from,
    )


def receive_owned_snapshot(
    current: WindowState, snapshot: OwnedWindowSnapshot, *, owner: WindowOwnership, now: datetime,
    prior_contribution: tuple[WindowStat, ...] = (),
    prior_envelope: tuple[datetime, datetime] | None = None,
) -> OwnedTransition:
    """Combine a monotonic contribution with the confirmed base within its server bounds."""
    previous = current.confirmed
    same_epoch = prior_envelope is not None
    if not (owner.current and (snapshot.writer_id, snapshot.writer_generation, snapshot.server_epoch)
            == (owner.writer_id, owner.writer_generation, owner.server_epoch)):
        return OwnedTransition(current, "stale", "stale_epoch")
    if not owner.valid_from <= snapshot.active_from < snapshot.active_through <= owner.valid_until:
        return OwnedTransition(current, "rejected", "outside_ownership")
    if snapshot.active_through > now:
        return OwnedTransition(current, "rejected", "future_clock")
    if same_epoch:
        if previous.seq is None or snapshot.seq <= previous.seq:
            return OwnedTransition(current, "stale", "stale_seq")
        if previous.client_final:
            return OwnedTransition(current, "stale", "finalized")
        if snapshot.active_from > prior_envelope[0] or snapshot.active_through < prior_envelope[1]:
            return OwnedTransition(current, "conflict", "non_monotonic")
        if any(snapshot.catalog_versions.get(course) != version for course, version in current.catalog_versions):
            return OwnedTransition(current, "conflict", "catalog_conflict")

    old = {row.context: row.active_ms for row in prior_contribution}
    new = {row.context: row.active_ms for row in snapshot.stats}
    if any(new.get(context, 0) < active_ms for context, active_ms in old.items()):
        return OwnedTransition(current, "conflict", "non_monotonic")
    totals = {row.context: row.active_ms for row in previous.stats} if previous else {}
    for context, active_ms in new.items():
        totals[context] = totals.get(context, 0) + active_ms - old.get(context, 0)
    try:
        stats = canonical_stats(tuple(
            WindowStat(tool_id=tool, course_id=course or None, lesson_id=lesson or None, active_ms=active_ms)
            for (tool, course, lesson), active_ms in sorted(totals.items())
        ))
    except (ValidationError, PydanticCustomError):
        return OwnedTransition(current, "rejected", "window_budget_exceeded")
    revision = previous.revision + (previous.stats != stats) if previous else 1
    receipt = contribution_receipt(snapshot, revision=revision, valid_from=owner.valid_from)
    confirmed = receipt.model_copy(update={"stats": stats})
    phase = "verified" if now >= window_bounds(snapshot)[1] else "accumulating"
    state = replace(current, confirmed=confirmed, state=phase, change_generation=current.change_generation + 1,
                    catalog_versions=tuple(sorted(snapshot.catalog_versions.items())))
    return OwnedTransition(state, "committed", "committed", receipt)


def build_owned_ack(index: int, snapshot: OwnedWindowSnapshot, result: OwnedTransition) -> OwnedWindowAck:
    identity = snapshot.model_dump(include=set(SnapshotIdentity.model_fields))
    aggregate = result.state.confirmed
    contribution = result.contribution
    if (contribution is None or aggregate is None
            or (aggregate.server_epoch, aggregate.seq, aggregate.payload_hash) != (
                contribution.server_epoch, contribution.seq, contribution.payload_hash)
            or not {row.context for row in aggregate.stats} <= {row.context for row in snapshot.stats}):
        aggregate = None
    return OwnedWindowAck(
        **identity, index=index, payload_hash=snapshot_digest(snapshot), status=result.status,
        code=result.code, confirmed=aggregate, confirmed_contribution=contribution,
    )
