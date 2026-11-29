"""Shared warming and freshness for official readings and prediction data."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

import httpx

from ..gateway import GATEWAY
from ..observability import note_cache
from ..single_flight import SingleFlight
from .calendar_service import CalendarService
from .economic_readings import BLS_SERIES, FRED_SERIES, EconomicReading, official_readings
from .models import Agency, CHICAGO, Event
from .polymarket import Polymarket

READING_TYPES = BLS_SERIES.keys() | FRED_SERIES.keys()


def _released(event: Event, now: datetime, today: date) -> bool:
    return event.scheduled_at_utc <= now if event.scheduled_at_utc else event.end_date < today


def latest_release(events: list[Event], event_type: str, now: datetime) -> tuple[str, datetime, int | None] | None:
    today = now.astimezone(CHICAGO).date()
    released = []
    for event in events:
        if event.status not in ("confirmed", "estimated") or (
            event.event_type != event_type
            and not (event_type == "FOMC decision" and event.event_type == "FOMC meeting")
        ):
            continue
        if _released(event, now, today):
            released.append(event)
    if not released:
        return None
    latest = max(released, key=lambda event: event.scheduled_at_utc or
                 datetime.combine(event.end_date, datetime.min.time(), CHICAGO))
    return (latest.id, latest.provider_updated_at or latest.scheduled_at_utc or
            datetime.combine(latest.end_date, datetime.min.time(), CHICAGO), latest.sequence)


@dataclass(frozen=True)
class ReadingSnapshot:
    readings: tuple[EconomicReading, ...]
    refreshed_at: datetime | None
    stale: bool = False


@dataclass(frozen=True)
class ReadingCache:
    snapshot: ReadingSnapshot
    marker: tuple[str, datetime, int | None] | None
    expires_at: datetime


class EconomicService:
    def __init__(self, calendar: CalendarService, polymarket: Polymarket, *,
                 readings: Callable[[str, date], Awaitable[list[EconomicReading]]] = official_readings,
                 ttl: timedelta = timedelta(hours=1)):
        self.calendar = calendar
        self.polymarket = polymarket
        self.fetch_readings = readings
        self.ttl = ttl
        self._readings: dict[str, ReadingCache] = {}
        self._flights: SingleFlight[str, ReadingSnapshot] = SingleFlight()

    async def reading(self, event_type: str, events: list[Event]) -> ReadingSnapshot:
        GATEWAY.require("series")
        if event_type not in READING_TYPES:
            return ReadingSnapshot((), None)
        now = self.calendar.clock()
        marker = latest_release(events, event_type, now)
        cached = self._readings.get(event_type)
        if cached and now < cached.expires_at and (marker is None or marker == cached.marker):
            self._note(event_type, cached.snapshot, cached.expires_at, "hit")
            return cached.snapshot

        async def refresh() -> ReadingSnapshot:
            try:
                values = await self.fetch_readings(event_type, now.astimezone(CHICAGO).date())
            except (OSError, ValueError, httpx.HTTPError):
                values = []
            finished = self.calendar.clock()
            if values:
                snapshot = ReadingSnapshot(tuple(values), finished)
                ttl = self.ttl
            else:
                snapshot = replace(cached.snapshot, stale=True) if cached else ReadingSnapshot((), None, stale=True)
                ttl = min(self.ttl, timedelta(minutes=5))
            self._readings[event_type] = ReadingCache(snapshot, marker, finished + ttl)
            return snapshot

        snapshot = await self._flights.run(event_type, refresh)
        # An overlapping caller may have started against the prior calendar revision.
        saved = self._readings[event_type]
        if marker is not None and saved.marker != marker:
            snapshot = replace(snapshot, stale=True)
        self._note(event_type, snapshot, saved.expires_at, "refreshed")
        return snapshot

    @staticmethod
    def _note(event_type, snapshot, expires, cache_state):
        # The event type is drawn from the fixed official series registry.
        resource = "readings_" + event_type.casefold().replace(" / ", "_").replace(" ", "_")
        note_cache(
            resource, "unavailable" if not snapshot.readings else "stale" if snapshot.stale else cache_state,
            checked_at=snapshot.refreshed_at,
            expires_at=None if snapshot.stale else expires,
            retry_at=expires if snapshot.stale else None,
            error_code="reading_refresh_failed" if snapshot.stale else None,
        )

    async def warm(self, stop: asyncio.Event) -> None:
        agencies = list(Agency)
        await self.calendar.refresh(agencies)
        if stop.is_set():
            return
        now = self.calendar.clock()
        today = now.astimezone(CHICAGO).date()
        events = self.calendar.events(today - timedelta(days=110), today + timedelta(days=60), agencies).events
        published = [topic for topic in sorted(READING_TYPES) if latest_release(events, topic, now)]
        upcoming = [event for event in events if not _released(event, now, today)]
        await self.polymarket.for_events(upcoming, today)
        for topic in published:
            if stop.is_set():
                return
            await self.reading(topic, events)

    async def close(self) -> None:
        await self._flights.close()
        await self.calendar.close()
