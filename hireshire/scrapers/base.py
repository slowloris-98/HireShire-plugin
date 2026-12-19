from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Optional

from hireshire.models.job import Job


def end_of_day(value, cap: datetime) -> Optional[datetime]:
    """A `YYYY-MM-DD…` posting date read as the END of that UTC day, never after `cap`.

    Age gates compare instants (`updated_at >= cutoff`). Read as midnight, a job posted
    at 22:00 UTC and first seen by the 01:00 sweep would sit before that sweep's cutoff
    and be dropped — by that sweep and every later one. The day's end can only err
    towards keeping a job, by under a day. None when `value` is not a date."""
    try:
        day = datetime.strptime(str(value)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return min(day + timedelta(days=1) - timedelta(seconds=1), cap)


class AbstractScraper(ABC):
    source: str

    @abstractmethod
    async def fetch_all(self, board_token: str) -> list[Job]:
        """Fetch every open job for a company. Returns [] if not found on this platform."""
        ...
