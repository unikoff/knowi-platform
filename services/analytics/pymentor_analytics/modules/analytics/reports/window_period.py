"""Moscow quarter-hour selection shared by window-backed reports."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo


MOSCOW = ZoneInfo("Europe/Moscow")
QUARTER = timedelta(minutes=15)


def _floor(value: datetime) -> datetime:
    local = value.astimezone(MOSCOW)
    return local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0).astimezone(timezone.utc)


def _key(value: datetime) -> tuple[date, int]:
    local = value.astimezone(MOSCOW)
    return local.date(), local.hour * 4 + local.minute // 15 + 1


@dataclass(frozen=True)
class WindowPeriod:
    effective_from_time: datetime
    effective_to_time: datetime
    current_slot_partial: bool
    confirmed_as_of: datetime

    @property
    def first_key(self) -> tuple[date, int] | None:
        if self.effective_from_time < self.effective_to_time:
            return _key(self.effective_from_time)
        return None

    @property
    def last_key(self) -> tuple[date, int] | None:
        if self.effective_from_time < self.effective_to_time:
            return _key(self.effective_to_time - timedelta(microseconds=1))
        return None

    def as_dict(self) -> dict:
        return {
            "effective_from_time": self.effective_from_time,
            "effective_to_time": self.effective_to_time,
            "current_slot_partial": self.current_slot_partial,
            "confirmed_as_of": self.confirmed_as_of,
        }


def effective_window_period(from_time: datetime, to_time: datetime, confirmed_as_of: datetime) -> WindowPeriod:
    if any(value.utcoffset() is None for value in (from_time, to_time, confirmed_as_of)) or from_time >= to_time:
        raise ValueError("a positive, timezone-aware report period is required")
    start, last = _floor(from_time), _floor(to_time)
    nominal_end = last if last == to_time else last + QUARTER
    as_of = confirmed_as_of.astimezone(timezone.utc)
    end = max(start, min(nominal_end, as_of))
    current = start < as_of < nominal_end and _floor(as_of) != as_of
    return WindowPeriod(start, end, current, as_of)
