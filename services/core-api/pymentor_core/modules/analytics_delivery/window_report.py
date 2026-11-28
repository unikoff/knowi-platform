"""Validate the quarter-hour metadata returned across the Analytics boundary."""
from datetime import datetime, timedelta, timezone
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, BeforeValidator, StrictBool, model_validator

from pymentor_core.modules.identity.activity_policy import MOSCOW_TZ


def _timestamp(value):
    if not isinstance(value, (str, datetime)):
        raise ValueError("invalid Analytics timestamp")
    return value


WindowTimestamp = Annotated[AwareDatetime, BeforeValidator(_timestamp)]
WINDOW_FIELDS = frozenset({
    "effective_from_time", "effective_to_time", "current_slot_partial", "confirmed_as_of",
})
QUARTER = timedelta(minutes=15)


def _floor(value: datetime) -> datetime:
    local = value.astimezone(MOSCOW_TZ)
    return local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0).astimezone(timezone.utc)


class WindowReportMetadata(BaseModel):
    effective_from_time: WindowTimestamp | None = None
    effective_to_time: WindowTimestamp | None = None
    current_slot_partial: StrictBool | None = None
    confirmed_as_of: WindowTimestamp | None = None

    @model_validator(mode="after")
    def complete_window_metadata(self):
        supplied = self.model_fields_set & WINDOW_FIELDS
        if supplied and (supplied != WINDOW_FIELDS or any(getattr(self, key) is None for key in WINDOW_FIELDS)):
            raise ValueError("incomplete Analytics window period")
        return self

    def validated_window_metadata(self, start: datetime, end: datetime, *, required: bool = False) -> dict:
        if not self.model_fields_set & WINDOW_FIELDS:
            if required:
                raise ValueError("missing Analytics window period")
            return {}
        as_of = self.confirmed_as_of
        lower, last = _floor(start), _floor(end)
        upper = last if last == end else last + QUARTER
        effective_end = max(lower, min(upper, as_of))
        partial = lower < as_of < upper and _floor(as_of) != as_of
        if (any(value.utcoffset() != timedelta(0) for value in (self.effective_from_time, self.effective_to_time, as_of))
                or self.effective_from_time != lower or self.effective_to_time != effective_end
                or self.current_slot_partial != partial):
            raise ValueError("invalid Analytics window period")
        return self.model_dump(include=WINDOW_FIELDS, exclude_unset=True)


class RequestedWindowReportMetadata(WindowReportMetadata):
    from_time: WindowTimestamp | None = None
    to_time: WindowTimestamp | None = None

    @model_validator(mode="after")
    def complete_requested_period(self):
        supplied = self.model_fields_set & (WINDOW_FIELDS | {"from_time", "to_time"})
        if supplied and (self.from_time is None or self.to_time is None or not WINDOW_FIELDS <= supplied):
            raise ValueError("incomplete Analytics requested period")
        return self
