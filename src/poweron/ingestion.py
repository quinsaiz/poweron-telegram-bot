from __future__ import annotations

import asyncio
import re
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramRetryAfter
from sqlalchemy import delete, select
from sqlalchemy.orm.exc import StaleDataError

from src.config import settings
from src.database.engine import async_session
from src.database.errors import TRANSIENT_DATABASE_EXCEPTIONS
from src.database.models import NotificationDelivery, ProcessedScheduleEvent, User
from src.database.source_state import source_authority_transaction
from src.domain_time import utc_now
from src.logger import setup_logger
from src.poweron.service import PowerService, ScheduleFetchResult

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
class IngestionResult:
    status: IngestionStatus
    snapshots: tuple[UsableScheduleEvent, ...] = ()
    persisted_event_ids: tuple[str, ...] = ()
    ambiguous_date_groups: tuple[tuple[date, str], ...] = ()
    conflicting_event_ids: tuple[str, ...] = ()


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
        lock_timeout: float = 5.0,
    ) -> None:
        self.service = service or PowerService()
        self.session_factory = session_factory or async_session
        self.clock = clock
        self.lock_registry = lock_registry or group_lock_registry
        # Reserved for handler-specific bounded lock acquisition in Phase 3.
        self.lock_timeout = lock_timeout

    def _clock_now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Scheduler clock must return an aware datetime")
        return value.astimezone(UTC)

    async def load_users(self) -> list[User]:
        async with self.session_factory() as session:
            return list((await session.execute(select(User))).scalars().all())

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

        # poweron may rewrite the schedule behind the same event id.
        # A changed fingerprint is a new revision that users must see.
        # Legacy rows have no fingerprint and are treated as changed once,
        # so a revision made during the upgrade is not swallowed.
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
            existing.snapshot_hash = usable.snapshot_hash
            logger.info(
                "Schedule event id=%s was revised; queueing new deliveries",
                usable.event_id,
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
        ]

        try:
            async with source_authority_transaction(
                self.session_factory,
                city_id=city_id,
                group=group,
            ) as session:
                if session is None:
                    logger.info(
                        "Skipping stale schedule event id=%s for group=%s",
                        usable.event_id,
                        group,
                    )
                    return EventPersistenceResult.STALE_AUTHORITY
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
            return EventPersistenceResult.CREATED
        except EXPECTED_PERSISTENCE_EXCEPTIONS:
            logger.exception("Could not persist schedule event id=%s", usable.event_id)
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
                        logger.info(
                            "Skipping stale schedule cache for %s, group=%s",
                            date_graph,
                            group,
                        )
                        return
                    await self.service.upsert_schedule_cache(
                        session, date_graph, group, first, discovered_at
                    )
            except EXPECTED_PERSISTENCE_EXCEPTIONS:
                # Events and deliveries were committed first; one cache-key failure
                # cannot roll them back or prevent independent keys from refreshing.
                logger.exception(
                    "Could not refresh schedule cache for %s, group %s",
                    date_graph,
                    group,
                )

    async def fetch_and_ingest(
        self,
        *,
        group: str,
        city_id: int,
        date: datetime | None = None,
    ) -> IngestionResult:
        async with self.lock_registry.lock_for(group):
            fetch = (
                await self.service.fetch_schedule(group)
                if date is None
                else await self.service.fetch_schedule(group, date)
            )
            return await self._ingest_locked(fetch, group=group, city_id=city_id)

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
    ) -> tuple[list[str], list[PreparedEvent], bool, bool]:
        persisted_event_ids: list[str] = []
        cacheable: list[PreparedEvent] = []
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
                return persisted_event_ids, cacheable, persistence_failed, True
            if result is EventPersistenceResult.FAILED:
                persistence_failed = True
            elif result is EventPersistenceResult.CREATED:
                persisted_event_ids.append(prepared.usable.event_id)
                cacheable.append(prepared)
            elif result is EventPersistenceResult.EXISTING_COMPATIBLE:
                cacheable.append(prepared)
        return persisted_event_ids, cacheable, persistence_failed, False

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
            persistence_failed,
            stale_authority,
        ) = await self._persist_accepted(accepted, users, discovered_at, city_id, group)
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
        )
