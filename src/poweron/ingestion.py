from __future__ import annotations

import asyncio
import json
import re
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

import httpx
from aiogram.exceptions import TelegramRetryAfter
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.orm.exc import StaleDataError

from src.config import settings
from src.database.engine import async_session
from src.database.errors import TRANSIENT_DATABASE_EXCEPTIONS
from src.database.models import (
    NotificationDelivery,
    PowerOnSourceState,
    ProcessedScheduleEvent,
    User,
)
from src.database.source_state import source_authority_transaction
from src.domain_time import utc_now
from src.logger import setup_logger
from src.poweron.service import GROUP_UNAVAILABLE_MESSAGE, PowerService, ScheduleFetchResult
from src.poweron.utils import format_date_ua

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import date

    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.poweron.schemas import ScheduleMember
    from src.poweron.service import UsableScheduleEvent

logger = setup_logger(__name__, settings.LOG_LEVEL)

MAX_ERROR_LENGTH = 500
BOT_TOKEN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:bot)?[0-9]+:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
EXPECTED_PERSISTENCE_EXCEPTIONS: tuple[type[SQLAlchemyError], ...] = (
    *TRANSIENT_DATABASE_EXCEPTIONS,
    StaleDataError,
)
STALE_CACHE_LOCK_TIMEOUT_SECONDS = 2.0
COLD_START_LOCK_TIMEOUT_SECONDS = 10.0
SCHEDULE_UNAVAILABLE_MESSAGE = "⚠️ **Графік тимчасово недоступний. Спробуйте пізніше.**"
RESOLUTION_EXCEPTIONS = (
    *EXPECTED_PERSISTENCE_EXCEPTIONS,
    httpx.HTTPError,
    json.JSONDecodeError,
    ValidationError,
)


class GroupLockRegistry:
    def __init__(self) -> None:
        self._locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
        ] = weakref.WeakKeyDictionary()

    def lock_for(self, group: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = self._locks.get(loop)
        if locks is None:
            locks = {}
            self._locks[loop] = locks
        lock = locks.get(group)
        if lock is None:
            lock = asyncio.Lock()
            locks[group] = lock
        return lock


group_lock_registry = GroupLockRegistry()


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    EXHAUSTED = "exhausted"
    TERMINAL = "terminal"


class EventPersistenceResult(StrEnum):
    CREATED = "created"
    EXISTING_COMPATIBLE = "existing_compatible"
    EXISTING_INCOMPATIBLE = "existing_incompatible"
    FAILED = "failed"
    STALE_AUTHORITY = "stale_authority"


class IngestionStatus(StrEnum):
    PERSISTED = "persisted"
    UNCHANGED = "unchanged"
    CONFLICT = "conflict"
    STALE_AUTHORITY = "stale_authority"
    PERSISTENCE_FAILED = "persistence_failed"


@dataclass(frozen=True)
class PreparedEvent:
    usable: UsableScheduleEvent
    messages: dict[str, str]


@dataclass(frozen=True)
class ProcessedEventMetadata:
    date_graph: str
    snapshot_hash: str | None


@dataclass(frozen=True)
class ReconciliationResult:
    accepted: tuple[PreparedEvent, ...] = ()
    ambiguous_date_groups: tuple[tuple[date, str], ...] = ()
    conflicting_event_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SnapshotPersistenceOutcome:
    snapshot: UsableScheduleEvent
    result: EventPersistenceResult


SAFE_RENDER_RESULTS = frozenset(
    {
        EventPersistenceResult.CREATED,
        EventPersistenceResult.EXISTING_COMPATIBLE,
        EventPersistenceResult.FAILED,
    }
)


@dataclass(frozen=True)
class IngestionResult:
    status: IngestionStatus
    snapshots: tuple[UsableScheduleEvent, ...] = ()
    persisted_event_ids: tuple[str, ...] = ()
    ambiguous_date_groups: tuple[tuple[date, str], ...] = ()
    conflicting_event_ids: tuple[str, ...] = ()
    snapshot_outcomes: tuple[SnapshotPersistenceOutcome, ...] = ()


class ScheduleSource(StrEnum):
    FRESH_CACHE = "fresh_cache"
    FETCHED = "fetched"
    STALE_CACHE = "stale_cache"
    UNAVAILABLE = "unavailable"
    NO_SCHEDULE = "no_schedule"


@dataclass(frozen=True)
class CachedSchedule:
    times: dict[str, str]
    updated_at: datetime


@dataclass(frozen=True)
class UserScheduleResolution:
    ok: bool
    text: str
    source: ScheduleSource
    group: str | None = None
    event_date: date | None = None
    status: IngestionStatus | None = None


def sanitize_error(error: BaseException) -> str:
    if isinstance(error, TelegramRetryAfter):
        return f"TelegramRetryAfter: retry after {error.retry_after}s"

    description = " ".join(str(error).split())
    description = BOT_TOKEN_PATTERN.sub("[redacted-bot-token]", description)
    result = f"{type(error).__name__}: {description}" if description else type(error).__name__
    return result[:MAX_ERROR_LENGTH]


class ScheduleIngestionService:
    def __init__(
        self,
        *,
        service: PowerService | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        clock: Callable[[], datetime] = utc_now,
        lock_registry: GroupLockRegistry | None = None,
        lock_timeout: float | None = None,
        stale_cache_lock_timeout: float = STALE_CACHE_LOCK_TIMEOUT_SECONDS,
        cold_start_lock_timeout: float = COLD_START_LOCK_TIMEOUT_SECONDS,
        on_deliveries_created: Callable[[], None] | None = None,
    ) -> None:
        self.service = service or PowerService()
        self.session_factory = session_factory or async_session
        self.clock = clock
        self.on_deliveries_created = on_deliveries_created
        self.lock_registry = lock_registry or group_lock_registry
        self.stale_cache_lock_timeout = (
            lock_timeout if lock_timeout is not None else stale_cache_lock_timeout
        )
        self.cold_start_lock_timeout = (
            lock_timeout if lock_timeout is not None else cold_start_lock_timeout
        )

    def _clock_now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Scheduler clock must return an aware datetime")
        return value.astimezone(UTC)

    async def _read_cache(
        self,
        date_str: str,
        group: str,
        *,
        allow_stale: bool,
    ) -> CachedSchedule | None:
        try:
            times, updated_at = await self.service.get_schedule_from_cache(
                date_str,
                group,
                allow_stale,
                session_factory=self.session_factory,
                now=self._clock_now(),
            )
        except EXPECTED_PERSISTENCE_EXCEPTIONS:
            logger.exception("Could not read schedule cache for %s, group %s", date_str, group)
            return None
        if times is None or updated_at is None:
            return None
        return CachedSchedule(times=times, updated_at=updated_at)

    async def _current_authority_group(self, city_id: int) -> str | None:
        try:
            async with self.session_factory() as session:
                state = await session.get(PowerOnSourceState, 1)
        except EXPECTED_PERSISTENCE_EXCEPTIONS:
            logger.exception("Could not verify poweron authority for city_id=%s", city_id)
            return None
        if state is None or state.city_id != city_id:
            return None
        return state.group

    async def _is_authoritative(self, group: str, city_id: int) -> bool:
        return await self._current_authority_group(city_id) == group

    @staticmethod
    async def _try_acquire_lock(lock: asyncio.Lock, wait_seconds: float) -> bool:
        if wait_seconds <= 0:
            if lock.locked():
                return False
            await lock.acquire()
            return True

        acquired = False
        try:
            async with asyncio.timeout(wait_seconds):
                await lock.acquire()
                acquired = True
        except TimeoutError:
            if acquired:
                lock.release()
            return False
        except BaseException:
            if acquired:
                lock.release()
            raise
        return acquired

    def _render(
        self,
        times: dict[str, str],
        group: str,
        event_date: date,
        updated_at: datetime,
    ) -> str:
        return self.service.render_schedule_caption(
            times,
            group,
            event_date,
            updated_at,
            now=self._clock_now(),
        )

    def _cached_resolution(
        self,
        cached: CachedSchedule,
        group: str,
        event_date: date,
        source: ScheduleSource,
        *,
        status: IngestionStatus | None = None,
    ) -> UserScheduleResolution:
        return UserScheduleResolution(
            ok=True,
            text=self._render(cached.times, group, event_date, cached.updated_at),
            source=source,
            group=group,
            event_date=event_date,
            status=status,
        )

    @staticmethod
    def _no_schedule_resolution(
        requested_at: datetime,
        event_date: date,
        *,
        status: IngestionStatus | None = None,
    ) -> UserScheduleResolution:
        return UserScheduleResolution(
            ok=False,
            text=f"❌ **Графіка на {format_date_ua(requested_at)} ще немає**",
            source=ScheduleSource.NO_SCHEDULE,
            event_date=event_date,
            status=status,
        )

    @staticmethod
    def _unavailable_resolution(
        event_date: date,
        *,
        group: str | None = None,
        status: IngestionStatus | None = None,
    ) -> UserScheduleResolution:
        return UserScheduleResolution(
            ok=False,
            text=SCHEDULE_UNAVAILABLE_MESSAGE,
            source=ScheduleSource.UNAVAILABLE,
            group=group,
            event_date=event_date,
            status=status,
        )

    @staticmethod
    def _snapshot_for(
        result: IngestionResult,
        event_date: date,
        group: str,
    ) -> UsableScheduleEvent | None:
        if result.status is IngestionStatus.STALE_AUTHORITY:
            return None
        if (event_date, group) in result.ambiguous_date_groups:
            return None
        candidates = [
            outcome.snapshot
            for outcome in result.snapshot_outcomes
            if outcome.result in SAFE_RENDER_RESULTS
            and outcome.snapshot.event_date == event_date
            and group in outcome.snapshot.group_times
        ]
        if not candidates:
            return None
        first = candidates[0]
        if any(
            candidate.group_times[group] != first.group_times[group] for candidate in candidates[1:]
        ):
            logger.warning(
                "Refusing to render conflicting fetched schedules for date=%s group=%s",
                event_date,
                group,
            )
            return None
        return first

    async def _fresh_cache_resolution(
        self,
        fresh: CachedSchedule,
        group: str,
        city_id: int,
        event_date: date,
        *,
        status: IngestionStatus | None = None,
    ) -> UserScheduleResolution:
        if not await self._is_authoritative(group, city_id):
            return self._unavailable_resolution(event_date, group=group, status=status)
        return self._cached_resolution(
            fresh,
            group,
            event_date,
            ScheduleSource.FRESH_CACHE,
            status=status,
        )

    async def _stale_fallback(
        self,
        stale: CachedSchedule | None,
        group: str,
        city_id: int,
        requested_at: datetime,
        event_date: date,
        *,
        status: IngestionStatus | None = None,
    ) -> UserScheduleResolution:
        if not await self._is_authoritative(group, city_id):
            return self._unavailable_resolution(event_date, group=group, status=status)
        if stale is None:
            return self._no_schedule_resolution(requested_at, event_date, status=status)
        return self._cached_resolution(
            stale,
            group,
            event_date,
            ScheduleSource.STALE_CACHE,
            status=status,
        )

    async def _resolve_ingestion_result(
        self,
        result: IngestionResult,
        stale: CachedSchedule | None,
        group: str,
        city_id: int,
        requested_at: datetime,
        event_date: date,
        date_str: str,
    ) -> UserScheduleResolution:
        if result.status is IngestionStatus.STALE_AUTHORITY:
            return self._unavailable_resolution(
                event_date,
                group=group,
                status=result.status,
            )

        fresh = await self._read_cache(date_str, group, allow_stale=False)
        if fresh is not None:
            return await self._fresh_cache_resolution(
                fresh,
                group,
                city_id,
                event_date,
                status=result.status,
            )

        snapshot = self._snapshot_for(result, event_date, group)
        if snapshot is not None:
            if not await self._is_authoritative(group, city_id):
                return self._unavailable_resolution(
                    event_date,
                    group=group,
                    status=result.status,
                )
            return UserScheduleResolution(
                ok=True,
                text=self._render(
                    snapshot.group_times[group],
                    group,
                    event_date,
                    self._clock_now(),
                ),
                source=ScheduleSource.FETCHED,
                group=group,
                event_date=event_date,
                status=result.status,
            )

        return await self._stale_fallback(
            stale,
            group,
            city_id,
            requested_at,
            event_date,
            status=result.status,
        )

    async def _resolve_under_lock(
        self,
        *,
        group: str,
        city_id: int,
        requested_at: datetime,
        event_date: date,
        date_str: str,
        stale: CachedSchedule | None,
    ) -> UserScheduleResolution:
        if not await self._is_authoritative(group, city_id):
            return self._unavailable_resolution(event_date, group=group)

        fresh = await self._read_cache(date_str, group, allow_stale=False)
        if fresh is not None:
            return await self._fresh_cache_resolution(fresh, group, city_id, event_date)

        try:
            result = await self._fetch_and_ingest_locked(
                group=group,
                city_id=city_id,
                date=requested_at,
            )
        except asyncio.CancelledError:
            raise
        except RESOLUTION_EXCEPTIONS:
            logger.exception("Could not fetch schedule for %s, group %s", date_str, group)
            return await self._stale_fallback(
                stale,
                group,
                city_id,
                requested_at,
                event_date,
            )

        return await self._resolve_ingestion_result(
            result,
            stale,
            group,
            city_id,
            requested_at,
            event_date,
            date_str,
        )

    async def resolve_for_user(self, chat_id: int, date: datetime) -> UserScheduleResolution:
        del chat_id
        event_date = date.date()
        date_str = event_date.isoformat()
        city_id = settings.POWERON_CITY_ID

        try:
            refresh = await self.service.group_resolver.ensure_group()
        except asyncio.CancelledError:
            raise
        except EXPECTED_PERSISTENCE_EXCEPTIONS:
            logger.exception("Could not resolve poweron group for schedule request")
            return self._unavailable_resolution(event_date)

        if refresh is None:
            return UserScheduleResolution(
                ok=False,
                text=GROUP_UNAVAILABLE_MESSAGE,
                source=ScheduleSource.UNAVAILABLE,
                event_date=event_date,
            )

        group = str(refresh)
        if not await self._is_authoritative(group, city_id):
            logger.warning(
                "Resolved group %s is no longer authoritative; refusing schedule request",
                group,
            )
            return self._unavailable_resolution(event_date, group=group)

        fresh = await self._read_cache(date_str, group, allow_stale=False)
        if fresh is not None:
            return await self._fresh_cache_resolution(fresh, group, city_id, event_date)

        stale = await self._read_cache(date_str, group, allow_stale=True)
        timeout = (
            self.stale_cache_lock_timeout if stale is not None else self.cold_start_lock_timeout
        )
        lock = self.lock_registry.lock_for(group)
        acquired = await self._try_acquire_lock(lock, timeout)
        if not acquired:
            fresh = await self._read_cache(date_str, group, allow_stale=False)
            if fresh is not None:
                return await self._fresh_cache_resolution(fresh, group, city_id, event_date)
            if stale is None:
                return self._unavailable_resolution(event_date, group=group)
            return await self._stale_fallback(
                stale,
                group,
                city_id,
                date,
                event_date,
            )

        try:
            return await self._resolve_under_lock(
                group=group,
                city_id=city_id,
                requested_at=date,
                event_date=event_date,
                date_str=date_str,
                stale=stale,
            )
        finally:
            lock.release()

    async def load_users(self) -> list[User]:
        async with self.session_factory() as session:
            result = await session.execute(select(User).where(User.notifications_enabled.is_(True)))
            return list(result.scalars().all())

    def prepare_event(
        self,
        event: ScheduleMember,
        group: str,
        relevant_dates: frozenset[date],
        discovered_at: datetime,
    ) -> PreparedEvent | None:
        usable = self.service.usable_event(event, {group}, relevant_dates)
        if usable is None:
            event_date = self.service.parse_event_date(event.date_graph)
            if event_date is not None and event_date not in relevant_dates:
                logger.debug(
                    "Skipping schedule event id=%s: date %s is outside relevant dates",
                    event.id,
                    event_date,
                )
            else:
                logger.warning(
                    "Ignoring unusable schedule event id=%s date_graph=%s group_present=%s",
                    event.id,
                    event.date_graph,
                    isinstance(event.data_json, dict) and group in event.data_json,
                )
            return None

        messages: dict[str, str] = {}
        for event_group, times in usable.group_times.items():
            try:
                messages[event_group] = self.service.render_notification(
                    times,
                    event_group,
                    usable.event_date,
                    discovered_at,
                    now=discovered_at,
                )
            except (KeyError, TypeError, ValueError) as error:
                logger.warning(
                    "Could not render schedule event id=%s group=%s: %s",
                    event.id,
                    event_group,
                    sanitize_error(error),
                )

        if group not in messages:
            logger.warning("Ignoring unrenderable schedule event id=%s", event.id)
            return None
        return PreparedEvent(usable, messages)

    @staticmethod
    def snapshot_key(prepared: PreparedEvent) -> tuple[object, ...]:
        usable = prepared.usable
        return (
            usable.date_graph,
            usable.event_date.isoformat(),
            tuple(
                sorted(
                    (group, tuple(sorted(times.items())))
                    for group, times in usable.group_times.items()
                )
            ),
        )

    async def load_processed_event_metadata(
        self, event_ids: set[str]
    ) -> dict[str, ProcessedEventMetadata]:
        if not event_ids:
            return {}
        async with self.session_factory() as session:
            result = await session.execute(
                select(
                    ProcessedScheduleEvent.event_id,
                    ProcessedScheduleEvent.date_graph,
                    ProcessedScheduleEvent.snapshot_hash,
                ).where(ProcessedScheduleEvent.event_id.in_(event_ids))
            )
            return {
                event_id: ProcessedEventMetadata(date_graph, snapshot_hash)
                for event_id, date_graph, snapshot_hash in result.all()
            }

    @staticmethod
    def select_canonical_event(
        candidates: list[PreparedEvent],
        processed_event_metadata: Mapping[str, ProcessedEventMetadata],
    ) -> PreparedEvent:
        def priority(prepared: PreparedEvent) -> tuple[int, str]:
            event_id = prepared.usable.event_id
            existing = processed_event_metadata.get(event_id)
            if existing is None:
                rank = 2
            elif existing.date_graph != prepared.usable.date_graph:
                rank = 3
            elif existing.snapshot_hash == prepared.usable.snapshot_hash:
                rank = 0
            else:
                rank = 1
            return rank, event_id

        return min(candidates, key=priority)

    def _collect_representations(
        self,
        fetch: ScheduleFetchResult,
        group: str,
        discovered_at: datetime,
    ) -> tuple[list[str], dict[str, list[PreparedEvent]]]:
        representations: dict[str, list[PreparedEvent]] = {}
        event_ids: list[str] = []
        if fetch.response is None:
            return event_ids, representations
        for event in fetch.response.events:
            if event.id is None:
                logger.warning("Ignoring schedule event without a valid id")
                continue
            prepared = self.prepare_event(event, group, fetch.relevant_dates, discovered_at)
            if prepared is None:
                continue
            event_id = prepared.usable.event_id
            if event_id not in representations:
                event_ids.append(event_id)
                representations[event_id] = []
            representations[event_id].append(prepared)
        return event_ids, representations

    def _reject_conflicting_event_ids(
        self,
        event_ids: list[str],
        representations: dict[str, list[PreparedEvent]],
    ) -> tuple[list[PreparedEvent], set[tuple[date, str]], list[str]]:
        ambiguous: set[tuple[date, str]] = set()
        conflicting_event_ids: list[str] = []
        candidates: list[PreparedEvent] = []
        for event_id in event_ids:
            duplicates = representations[event_id]
            first = duplicates[0]
            first_key = self.snapshot_key(first)
            if any(self.snapshot_key(candidate) != first_key for candidate in duplicates[1:]):
                logger.warning("Ignoring conflicting schedule members for event id=%s", event_id)
                conflicting_event_ids.append(event_id)
                for candidate in duplicates:
                    for candidate_group in candidate.usable.group_times:
                        ambiguous.add((candidate.usable.event_date, candidate_group))
                continue
            candidates.append(first)
        return candidates, ambiguous, conflicting_event_ids

    @staticmethod
    def _group_by_date_and_group(
        candidates: list[PreparedEvent],
    ) -> dict[tuple[date, str], list[PreparedEvent]]:
        date_group_candidates: dict[tuple[date, str], list[PreparedEvent]] = {}
        for prepared in candidates:
            for candidate_group in prepared.usable.group_times:
                date_group_candidates.setdefault(
                    (prepared.usable.event_date, candidate_group), []
                ).append(prepared)
        return date_group_candidates

    def _accept_unambiguous_date_groups(
        self,
        date_group_candidates: dict[tuple[date, str], list[PreparedEvent]],
        processed_event_metadata: Mapping[str, ProcessedEventMetadata],
    ) -> tuple[dict[str, PreparedEvent], set[tuple[date, str]]]:
        accepted_by_id: dict[str, PreparedEvent] = {}
        ambiguous: set[tuple[date, str]] = set()
        for (event_date, candidate_group), group_candidates in date_group_candidates.items():
            first = group_candidates[0]
            first_key = self.snapshot_key(first)
            if any(self.snapshot_key(candidate) != first_key for candidate in group_candidates[1:]):
                logger.warning(
                    "Ignoring ambiguous schedule for date=%s group=%s",
                    event_date,
                    candidate_group,
                )
                ambiguous.add((event_date, candidate_group))
                continue
            canonical = self.select_canonical_event(group_candidates, processed_event_metadata)
            accepted_by_id.setdefault(canonical.usable.event_id, canonical)
        return accepted_by_id, ambiguous

    async def reconcile_events(
        self,
        fetch: ScheduleFetchResult,
        group: str,
        discovered_at: datetime,
    ) -> ReconciliationResult:
        event_ids, representations = self._collect_representations(fetch, group, discovered_at)
        processed_event_metadata = await self.load_processed_event_metadata(set(event_ids))
        candidates, ambiguous, conflicting_event_ids = self._reject_conflicting_event_ids(
            event_ids, representations
        )
        date_group_candidates = self._group_by_date_and_group(candidates)
        accepted_by_id, date_group_ambiguous = self._accept_unambiguous_date_groups(
            date_group_candidates, processed_event_metadata
        )
        ambiguous.update(date_group_ambiguous)
        accepted = tuple(
            prepared
            for prepared in accepted_by_id.values()
            if not any(
                (prepared.usable.event_date, candidate_group) in ambiguous
                for candidate_group in prepared.usable.group_times
            )
        )
        return ReconciliationResult(
            accepted=accepted,
            ambiguous_date_groups=tuple(sorted(ambiguous, key=lambda item: (item[0], item[1]))),
            conflicting_event_ids=tuple(conflicting_event_ids),
        )

    async def persist_existing_event(
        self,
        session: AsyncSession,
        existing: ProcessedScheduleEvent,
        usable: UsableScheduleEvent,
        recipient_group: str,
        deliveries: list[NotificationDelivery],
    ) -> EventPersistenceResult:
        if existing.date_graph != usable.date_graph:
            logger.warning(
                "Existing schedule event id=%s has incompatible dateGraph; cache unchanged",
                usable.event_id,
            )
            return EventPersistenceResult.EXISTING_INCOMPATIBLE

        snapshot_changed = existing.snapshot_hash != usable.snapshot_hash
        if not snapshot_changed:
            matching_delivery = await session.execute(
                select(NotificationDelivery.id)
                .where(
                    NotificationDelivery.event_id == usable.event_id,
                    NotificationDelivery.recipient_group == recipient_group,
                )
                .limit(1)
            )
            if matching_delivery.scalar_one_or_none() is not None:
                return EventPersistenceResult.EXISTING_COMPATIBLE

        if snapshot_changed:
            previous_hash = existing.snapshot_hash
            existing.snapshot_hash = usable.snapshot_hash
            logger.debug(
                "Schedule event id=%s date=%s was revised "
                "(hash %s -> %s, slots=%d); queueing new deliveries",
                usable.event_id,
                usable.event_date,
                (previous_hash or "legacy")[:12],
                usable.snapshot_hash[:12],
                len(usable.group_times.get(recipient_group, {})),
            )

        if deliveries:
            await session.execute(
                delete(NotificationDelivery).where(NotificationDelivery.event_id == usable.event_id)
            )
            session.add_all(deliveries)
            return EventPersistenceResult.CREATED

        if snapshot_changed:
            await session.execute(
                delete(NotificationDelivery).where(NotificationDelivery.event_id == usable.event_id)
            )
        return EventPersistenceResult.EXISTING_COMPATIBLE

    async def persist_event(
        self,
        prepared: PreparedEvent,
        users: list[User],
        discovered_at: datetime,
        city_id: int,
        group: str,
    ) -> EventPersistenceResult:
        usable = prepared.usable
        recipient_group, message = next(iter(prepared.messages.items()))
        requested_chat_ids = {user.chat_id for user in users}

        try:
            async with source_authority_transaction(
                self.session_factory,
                city_id=city_id,
                group=group,
            ) as session:
                if session is None:
                    logger.debug(
                        "Skipping stale schedule event id=%s for group=%s",
                        usable.event_id,
                        group,
                    )
                    return EventPersistenceResult.STALE_AUTHORITY
                enabled_chat_ids: set[int] = set()
                if requested_chat_ids:
                    enabled_chat_ids = set(
                        (
                            await session.execute(
                                select(User.chat_id).where(
                                    User.chat_id.in_(requested_chat_ids),
                                    User.notifications_enabled.is_(True),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                deliveries = [
                    NotificationDelivery(
                        event_id=usable.event_id,
                        chat_id=user.chat_id,
                        recipient_group=recipient_group,
                        event_date=usable.event_date.isoformat(),
                        message=message,
                        status=DeliveryStatus.PENDING.value,
                        attempt_count=0,
                        next_attempt_at=None,
                        created_at=discovered_at,
                        updated_at=discovered_at,
                        sent_at=None,
                        last_error=None,
                    )
                    for user in users
                    if user.chat_id in enabled_chat_ids
                ]
                existing = await session.get(ProcessedScheduleEvent, usable.event_id)
                if existing is not None:
                    return await self.persist_existing_event(
                        session,
                        existing,
                        usable,
                        recipient_group,
                        deliveries,
                    )
                session.add(
                    ProcessedScheduleEvent(
                        event_id=usable.event_id,
                        date_graph=usable.date_graph,
                        snapshot_hash=usable.snapshot_hash,
                        created_at=discovered_at,
                    )
                )
                await session.flush()
                session.add_all(deliveries)

            logger.debug(
                "Registered schedule event id=%s date=%s hash=%s slots=%d deliveries=%d",
                usable.event_id,
                usable.event_date,
                usable.snapshot_hash[:12],
                len(usable.group_times.get(group, {})),
                len(deliveries),
            )

            return EventPersistenceResult.CREATED
        except EXPECTED_PERSISTENCE_EXCEPTIONS:
            logger.exception(
                "Could not persist schedule event id=%s date=%s group=%s",
                usable.event_id,
                usable.event_date.isoformat(),
                group,
            )
            return EventPersistenceResult.FAILED

    async def refresh_cache(
        self,
        accepted: list[PreparedEvent],
        discovered_at: datetime,
        city_id: int,
        expected_group: str,
        *,
        blocked_date_groups: frozenset[tuple[date, str]] = frozenset(),
    ) -> None:
        candidates: dict[tuple[date, str], list[dict[str, str]]] = {}
        for prepared in accepted:
            for group, times in prepared.usable.group_times.items():
                candidates.setdefault((prepared.usable.event_date, group), []).append(times)

        for (event_date, group), schedules in candidates.items():
            if (event_date, group) in blocked_date_groups:
                logger.warning(
                    "Skipping ambiguous schedule cache for %s, group %s",
                    event_date.isoformat(),
                    group,
                )
                continue
            date_graph = event_date.isoformat()
            first = schedules[0]
            if any(schedule != first for schedule in schedules[1:]):
                logger.warning(
                    "Conflicting accepted schedules for %s, group %s; cache unchanged",
                    date_graph,
                    group,
                )
                continue
            try:
                async with source_authority_transaction(
                    self.session_factory,
                    city_id=city_id,
                    group=expected_group,
                ) as session:
                    if session is None:
                        logger.debug(
                            "Skipping stale schedule cache for %s, group=%s",
                            date_graph,
                            group,
                        )
                        return
                    await self.service.upsert_schedule_cache(
                        session, date_graph, group, first, discovered_at
                    )
            except EXPECTED_PERSISTENCE_EXCEPTIONS:
                logger.exception(
                    "Could not refresh schedule cache for %s, group %s",
                    date_graph,
                    group,
                )

    async def _fetch_and_ingest_locked(
        self,
        *,
        group: str,
        city_id: int,
        date: datetime | None = None,
    ) -> IngestionResult:
        fetch = (
            await self.service.fetch_schedule(group)
            if date is None
            else await self.service.fetch_schedule(group, date)
        )
        return await self._ingest_locked(fetch, group=group, city_id=city_id)

    async def fetch_and_ingest(
        self,
        *,
        group: str,
        city_id: int,
        date: datetime | None = None,
    ) -> IngestionResult:
        async with self.lock_registry.lock_for(group):
            return await self._fetch_and_ingest_locked(group=group, city_id=city_id, date=date)

    async def ingest(
        self,
        fetch: ScheduleFetchResult,
        *,
        group: str,
        city_id: int,
    ) -> IngestionResult:
        async with self.lock_registry.lock_for(group):
            return await self._ingest_locked(fetch, group=group, city_id=city_id)

    async def _persist_accepted(
        self,
        accepted: tuple[PreparedEvent, ...],
        users: list[User],
        discovered_at: datetime,
        city_id: int,
        group: str,
    ) -> tuple[list[str], list[PreparedEvent], list[SnapshotPersistenceOutcome], bool, bool]:
        persisted_event_ids: list[str] = []
        cacheable: list[PreparedEvent] = []
        outcomes: list[SnapshotPersistenceOutcome] = []
        persistence_failed = False
        for prepared in accepted:
            result = await self.persist_event(
                prepared,
                users,
                discovered_at,
                city_id,
                group,
            )
            if result is EventPersistenceResult.STALE_AUTHORITY:
                return persisted_event_ids, cacheable, outcomes, persistence_failed, True
            outcomes.append(SnapshotPersistenceOutcome(prepared.usable, result))
            if result is EventPersistenceResult.FAILED:
                persistence_failed = True
            elif result is EventPersistenceResult.CREATED:
                persisted_event_ids.append(prepared.usable.event_id)
                cacheable.append(prepared)
            elif result is EventPersistenceResult.EXISTING_COMPATIBLE:
                cacheable.append(prepared)
        return persisted_event_ids, cacheable, outcomes, persistence_failed, False

    @staticmethod
    def _ingestion_status(
        persisted_event_ids: list[str],
        persistence_failed: bool,
        ambiguous_date_groups: tuple[tuple[date, str], ...],
    ) -> IngestionStatus:
        if persistence_failed:
            return IngestionStatus.PERSISTENCE_FAILED
        if ambiguous_date_groups:
            return IngestionStatus.CONFLICT
        if persisted_event_ids:
            return IngestionStatus.PERSISTED
        return IngestionStatus.UNCHANGED

    def _notify_delivery_worker(
        self,
        users: list[User],
        persisted_event_ids: list[str],
    ) -> None:
        if not users or not persisted_event_ids:
            return

        if self.on_deliveries_created is not None:
            self.on_deliveries_created()

    async def _ingest_locked(
        self,
        fetch: ScheduleFetchResult,
        *,
        group: str,
        city_id: int,
    ) -> IngestionResult:
        if fetch.response is None or not fetch.response.events:
            logger.debug("The schedule is empty or unavailable.")
            return IngestionResult(status=IngestionStatus.UNCHANGED)
        users = await self.load_users()
        discovered_at = self._clock_now()
        reconciliation = await self.reconcile_events(fetch, group, discovered_at)
        accepted = reconciliation.accepted
        snapshots = tuple(prepared.usable for prepared in accepted)
        (
            persisted_event_ids,
            cacheable,
            outcomes,
            persistence_failed,
            stale_authority,
        ) = await self._persist_accepted(accepted, users, discovered_at, city_id, group)
        self._notify_delivery_worker(users, persisted_event_ids)
        if stale_authority:
            return IngestionResult(
                status=IngestionStatus.STALE_AUTHORITY,
                persisted_event_ids=tuple(persisted_event_ids),
                ambiguous_date_groups=reconciliation.ambiguous_date_groups,
                conflicting_event_ids=reconciliation.conflicting_event_ids,
            )
        await self.refresh_cache(
            cacheable,
            discovered_at,
            city_id,
            group,
            blocked_date_groups=frozenset(reconciliation.ambiguous_date_groups),
        )
        return IngestionResult(
            status=self._ingestion_status(
                persisted_event_ids,
                persistence_failed,
                reconciliation.ambiguous_date_groups,
            ),
            snapshots=snapshots,
            persisted_event_ids=tuple(persisted_event_ids),
            ambiguous_date_groups=reconciliation.ambiguous_date_groups,
            conflicting_event_ids=reconciliation.conflicting_event_ids,
            snapshot_outcomes=tuple(outcomes),
        )
