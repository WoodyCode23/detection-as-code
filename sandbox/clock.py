"""Time as an object, so window and politeness logic can be tested with a fake clock."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta


class SystemClock:
    def now(self) -> datetime:
        return datetime.now()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


class FakeClock:
    """Starts at a fixed local time; sleep() advances it instantly."""

    def __init__(self, start: datetime):
        self._now = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._now.timestamp()

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._now += timedelta(seconds=max(0.0, seconds))

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


@dataclass(frozen=True)
class TimeWindow:
    """A daily window like "23:00-07:00" in local time. Windows may cross midnight."""

    start_min: int
    end_min: int

    @classmethod
    def parse(cls, text: str) -> TimeWindow:
        try:
            a, b = text.split("-")
            (h1, m1), (h2, m2) = (map(int, a.split(":")), map(int, b.split(":")))
        except ValueError:
            raise ValueError(f"bad time window {text!r}; expected HH:MM-HH:MM") from None
        if not (0 <= h1 < 24 and 0 <= h2 < 24 and 0 <= m1 < 60 and 0 <= m2 < 60):
            raise ValueError(f"bad time window {text!r}")
        return cls(h1 * 60 + m1, h2 * 60 + m2)

    def contains(self, when: datetime) -> bool:
        m = when.hour * 60 + when.minute
        if self.start_min == self.end_min:
            return True
        if self.start_min < self.end_min:
            return self.start_min <= m < self.end_min
        return m >= self.start_min or m < self.end_min

    def seconds_until_end(self, when: datetime) -> float:
        """Seconds until this window next closes (0 if we are outside it)."""
        if not self.contains(when):
            return 0.0
        return self._until(when, self.end_min)

    def seconds_until_start(self, when: datetime) -> float:
        """Seconds until this window next opens (0 if we are inside it)."""
        if self.contains(when):
            return 0.0
        return self._until(when, self.start_min)

    @staticmethod
    def _until(when: datetime, minute_of_day: int) -> float:
        target = when.replace(hour=minute_of_day // 60, minute=minute_of_day % 60, second=0, microsecond=0)
        if target <= when:
            target += timedelta(days=1)
        return (target - when).total_seconds()


def next_time_of_day(when: datetime, text: str) -> datetime:
    """The next local occurrence of HH:MM strictly after `when` (used by `worker --until`)."""
    try:
        h, m = (int(x) for x in text.split(":"))
        target = when.replace(hour=h, minute=m, second=0, microsecond=0)
    except ValueError:
        raise ValueError(f"bad time {text!r}; expected HH:MM") from None
    if target <= when:
        target += timedelta(days=1)
    return target


def parse_windows(items: list[str] | None) -> list[TimeWindow]:
    return [TimeWindow.parse(i) for i in (items or [])]
