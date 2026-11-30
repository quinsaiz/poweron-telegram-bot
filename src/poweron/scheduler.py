from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, assert_never, cast

import httpx
from aiogram import Bot  # noqa: TC002  # runtime scheduler annotation reflection
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from pydantic import ValidationError
from sqlalchemy import delete, or_, select, update

from src.config import settings
from src.database.engine import async_session
from src.database.errors import TRANSIENT_DATABASE_EXCEPTIONS
from src.database.models import NotificationDelivery, ScheduleCache, User
from src.database.source_state import source_state_write_transaction
from src.domain_time import utc_now
from src.logger import setup_logger
from src.poweron.groups import SourceIdentityError
from src.poweron.ingestion import (
    EXPECTED_PERSISTENCE_EXCEPTIONS,
    DeliveryStatus,
    EventPersistenceResult,
    PreparedEvent,
    ScheduleIngestionService,
    sanitize_error,
)
from src.poweron.service import PowerService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import date
    from typing import Any

    from sqlalchemy import CursorResult, Result
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.sql.elements import ColumnElement

    from src.poweron.schemas import ScheduleMember

logger = setup_logger(__name__, settings.LOG_LEVEL)

POLL_INTERVAL_SECONDS = settings.POWERON_POLL_INTERVAL_SECONDS
STARTUP_RETRY_INTERVAL_SECONDS = 60
MAX_TRANSIENT_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 3600
NOTIFICATIONS_DISABLED_FORBIDDEN = "telegram_forbidden"
NOTIFICATIONS_DISABLED_NOT_FOUND = "telegram_not_found"
NOTIFICATIONS_DISABLED_DELIVERY_ERROR = "notifications_disabled"


class StartupGroupRefreshState(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    SUCCEEDED = "succeeded"
    TRANSIENT_FAILURE = "transient_failure"


@dataclass(frozen=True)
class DeliveryAttempt:
    id: int
    event_id: str
    chat_id: int
    message: str
    attempt_count: int
    created_at: datetime


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _sanitize_error(error: BaseException) -> str:
    return sanitize_error(error)


def _notifications_disabled_reason(error: BaseException) -> str:
    if isinstance(error, TelegramNotFound):
        return NOTIFICATIONS_DISABLED_NOT_FOUND
    return NOTIFICATIONS_DISABLED_FORBIDDEN


def _retry_delay(attempt_count: int) -> int:
    return int(min(BASE_BACKOFF_SECONDS * 2 ** max(0, attempt_count - 1), MAX_BACKOFF_SECONDS))


def _delivery_identity_conditions(attempt: DeliveryAttempt) -> tuple[ColumnElement[bool], ...]:
    return (
        NotificationDelivery.id == attempt.id,
        NotificationDelivery.event_id == attempt.event_id,
        NotificationDelivery.chat_id == attempt.chat_id,
        NotificationDelivery.status == DeliveryStatus.PENDING.value,
        NotificationDelivery.created_at == attempt.created_at,
        NotificationDelivery.message == attempt.message,
    )


def _affected_rows(result: Result[Any]) -> int:
    return cast("CursorResult[Any]", result).rowcount


class ScheduleScheduler:
    def __init__(
        self,
        bot: Bot,
        *,
        service: PowerService | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        clock: Callable[[], datetime] = utc_now,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        retry_interval: float = STARTUP_RETRY_INTERVAL_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        ingestion: ScheduleIngestionService | None = None,
        delivery_wakeup: asyncio.Event | None = None,
    ) -> None:
        self.bot = bot
        self.service = service or (ingestion.service if ingestion is not None else PowerService())
        self.session_factory = session_factory or (
            ingestion.session_factory if ingestion is not None else async_session
        )
        self.clock = clock
        self.poll_interval = poll_interval
        self.retry_interval = retry_interval
        self.sleep = sleep
        self.ingestion = ingestion or ScheduleIngestionService(
            service=self.service,
            session_factory=self.session_factory,
            clock=lambda: self.clock(),
        )
        self.delivery_wakeup = delivery_wakeup if delivery_wakeup is not None else asyncio.Event()
        self._discovery_lock = asyncio.Lock()
        self._delivery_lock = asyncio.Lock()
        self._last_known_group: str | None = None

    def _clock_now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Scheduler clock must return an aware datetime")
        return value.astimezone(UTC)

    async def _load_users(self) -> list[User]:
        return await self.ingestion.load_users()

    async def _terminalize_pending_deliveries(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        last_error: str,
        completed_at: datetime,
    ) -> int:
        result = await session.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.chat_id == chat_id,
                NotificationDelivery.status == DeliveryStatus.PENDING.value,
            )
            .values(
                status=DeliveryStatus.TERMINAL.value,
                updated_at=completed_at,
                last_error=last_error,
                next_attempt_at=None,
            )
        )
        return _affected_rows(result)

    async def _disable_user_notifications(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        reason: str,
        error: BaseException,
        disabled_at: datetime,
    ) -> None:
        disabled_at = _as_utc(disabled_at)
        await session.execute(
            update(User)
            .where(User.chat_id == chat_id)
            .values(
                notifications_enabled=False,
                notifications_disabled_reason=reason,
                notifications_disabled_at=disabled_at,
            )
        )
        terminated = await self._terminalize_pending_deliveries(
            session,
            chat_id=chat_id,
            last_error=_sanitize_error(error),
            completed_at=disabled_at,
        )
        logger.info(
            "Disabled notifications for reason=%s; terminated %d pending deliveries",
            reason,
            terminated,
        )

    async def _clear_stale_group_data(self, old_group: str, city_id: int) -> None:
        try:
            async with source_state_write_transaction(self.session_factory) as session:
                await session.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.recipient_group == old_group,
                        NotificationDelivery.status == DeliveryStatus.PENDING.value,
                    )
                )
                await session.execute(delete(ScheduleCache).where(ScheduleCache.group == old_group))
            logger.info("Cleared stale group data for old group=%s city_id=%s", old_group, city_id)
        except EXPECTED_PERSISTENCE_EXCEPTIONS:
            logger.exception("Could not clear stale group data for old group=%s", old_group)

    async def _notify_group_change(self, old_group: str, new_group: str) -> None:
        users = await self._load_users()
        if not users:
            return
        message = (
            f"⚠️ **Увага! Ваша група змінилась**\n\n"
            f"🏘 Стара група: **{old_group}**\n"
            f"🏘 Нова група: **{new_group}**\n\n"
            f"📬 Сповіщення про графіки тепер надходитимуть для групи **{new_group}**."
        )
        for user in users:
            try:
                await self.bot.send_message(user.chat_id, message, parse_mode="Markdown")
            except asyncio.CancelledError:
                raise
            except (TelegramForbiddenError, TelegramNotFound) as error:
                try:
                    async with self.session_factory() as session, session.begin():
                        await self._disable_user_notifications(
                            session,
                            chat_id=user.chat_id,
                            reason=_notifications_disabled_reason(error),
                            error=error,
                            disabled_at=self._clock_now(),
                        )
                except Exception:
                    logger.exception("Could not disable notifications for chat_id=%s", user.chat_id)
            except Exception:
                logger.exception(
                    "Could not send group-change notification to chat_id=%s", user.chat_id
                )

    async def discover_events(self) -> int:
        async with self._discovery_lock:
            city_id = settings.POWERON_CITY_ID
            refresh = await self.service.group_resolver.ensure_group()
            if refresh is None:
                logger.warning("Skipping schedule discovery: poweron group is unavailable")
                return 0
            group = str(refresh)
            old_group = None
            if getattr(refresh, "group_changed", False):
                old_group = getattr(refresh, "previous_group", None)
            pending = None
            if hasattr(self.service.group_resolver, "consume_group_change"):
                pending = self.service.group_resolver.consume_group_change()
            if old_group is None and pending is not None:
                old_group = pending[0]
            if (
                old_group is None
                and self._last_known_group is not None
                and self._last_known_group != group
            ):
                old_group = self._last_known_group
            self._last_known_group = group
            if old_group is not None:
                logger.info(
                    "Group changed from %s to %s — clearing stale data and notifying users",
                    old_group,
                    group,
                )
                await self._clear_stale_group_data(old_group, city_id)
                await self._notify_group_change(old_group, group)
            try:
                result = await self.ingestion.fetch_and_ingest(
                    group=group,
                    city_id=city_id,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, json.JSONDecodeError, ValidationError) as error:
                logger.warning(
                    "poweron schedule discovery is unavailable: %s",
                    type(error).__name__,
                )
                return 0
            return len(result.persisted_event_ids)

    def _prepare_event(
        self,
        event: ScheduleMember,
        group: str,
        relevant_dates: frozenset[date],
        discovered_at: datetime,
    ) -> PreparedEvent | None:
        return self.ingestion.prepare_event(event, group, relevant_dates, discovered_at)

    async def _persist_event(
        self,
        prepared: PreparedEvent,
        users: list[User],
        discovered_at: datetime,
        city_id: int,
        group: str,
    ) -> EventPersistenceResult:
        return await self.ingestion.persist_event(
            prepared,
            users,
            discovered_at,
            city_id,
            group,
        )

    async def _refresh_cache(
        self,
        accepted: list[PreparedEvent],
        discovered_at: datetime,
        city_id: int,
        expected_group: str,
        *,
        blocked_date_groups: frozenset[tuple[date, str]] = frozenset(),
    ) -> None:
        await self.ingestion.refresh_cache(
            accepted,
            discovered_at,
            city_id,
            expected_group,
            blocked_date_groups=blocked_date_groups,
        )

    async def _due_delivery_ids(self, now: datetime) -> list[int]:
        now = _as_utc(now)
        async with self.session_factory() as session:
            result = await session.execute(
                select(NotificationDelivery.id)
                .where(
                    NotificationDelivery.status == DeliveryStatus.PENDING.value,
                    or_(
                        NotificationDelivery.next_attempt_at.is_(None),
                        NotificationDelivery.next_attempt_at <= now,
                    ),
                )
                .order_by(NotificationDelivery.next_attempt_at, NotificationDelivery.id)
            )
            return list(result.scalars().all())

    async def _load_due_delivery(self, delivery_id: int, now: datetime) -> DeliveryAttempt | None:
        now = _as_utc(now)
        async with self.session_factory() as session:
            delivery = await session.get(NotificationDelivery, delivery_id)
            if (
                delivery is None
                or delivery.status != DeliveryStatus.PENDING.value
                or (
                    delivery.next_attempt_at is not None and _as_utc(delivery.next_attempt_at) > now
                )
            ):
                return None
            notifications_enabled = await session.scalar(
                select(User.notifications_enabled).where(User.chat_id == delivery.chat_id)
            )
            if notifications_enabled is not True:
                terminated = await self._terminalize_pending_deliveries(
                    session,
                    chat_id=delivery.chat_id,
                    last_error=NOTIFICATIONS_DISABLED_DELIVERY_ERROR,
                    completed_at=now,
                )
                await session.commit()
                logger.info(
                    "Skipping delivery id=%s for chat_id=%s with notifications disabled; "
                    "terminated %d pending deliveries",
                    delivery.id,
                    delivery.chat_id,
                    terminated,
                )
                return None
            return DeliveryAttempt(
                id=delivery.id,
                event_id=delivery.event_id,
                chat_id=delivery.chat_id,
                message=delivery.message,
                attempt_count=delivery.attempt_count,
                created_at=delivery.created_at,
            )

    async def _record_success(self, attempt: DeliveryAttempt, completed_at: datetime) -> None:
        completed_at = _as_utc(completed_at)
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(NotificationDelivery)
                .where(*_delivery_identity_conditions(attempt))
                .values(
                    status=DeliveryStatus.SENT.value,
                    attempt_count=attempt.attempt_count + 1,
                    updated_at=completed_at,
                    sent_at=completed_at,
                    last_error=None,
                    next_attempt_at=None,
                )
            )
            if _affected_rows(result) != 1:
                logger.warning(
                    "Ignoring success for replaced or removed delivery id=%s event_id=%s chat_id=%s",
                    attempt.id,
                    attempt.event_id,
                    attempt.chat_id,
                )

    async def _record_transient_failure(
        self,
        attempt: DeliveryAttempt,
        error: BaseException,
        completed_at: datetime,
        *,
        retry_after: float | None = None,
    ) -> None:
        completed_at = _as_utc(completed_at)
        flood_controlled = retry_after is not None
        new_attempt_count = attempt.attempt_count if flood_controlled else attempt.attempt_count + 1
        # DeliveryAttempt.attempt_count / NotificationDelivery.attempt_count tracks
        # counted send attempts, excluding Telegram flood-control responses.
        # TelegramRetryAfter does not increment the counter and only updates next_attempt_at.
        # Successful sends and terminal failures also increment the counter.
        exhausted = not flood_controlled and new_attempt_count >= MAX_TRANSIENT_ATTEMPTS
        delay = (
            max(0.0, retry_after) if flood_controlled else float(_retry_delay(new_attempt_count))
        )
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(NotificationDelivery)
                .where(*_delivery_identity_conditions(attempt))
                .values(
                    status=(
                        DeliveryStatus.EXHAUSTED.value
                        if exhausted
                        else DeliveryStatus.PENDING.value
                    ),
                    attempt_count=new_attempt_count,
                    next_attempt_at=(
                        None if exhausted else completed_at + timedelta(seconds=delay)
                    ),
                    updated_at=completed_at,
                    last_error=_sanitize_error(error),
                )
            )
            if _affected_rows(result) != 1:
                logger.warning(
                    "Ignoring transient failure for replaced or removed delivery "
                    "id=%s event_id=%s chat_id=%s",
                    attempt.id,
                    attempt.event_id,
                    attempt.chat_id,
                )

    async def _record_terminal_failure(
        self,
        attempt: DeliveryAttempt,
        error: BaseException,
        completed_at: datetime,
    ) -> None:
        completed_at = _as_utc(completed_at)
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                update(NotificationDelivery)
                .where(*_delivery_identity_conditions(attempt))
                .values(
                    status=DeliveryStatus.TERMINAL.value,
                    attempt_count=attempt.attempt_count + 1,
                    updated_at=completed_at,
                    last_error=_sanitize_error(error),
                    next_attempt_at=None,
                )
            )
            if _affected_rows(result) != 1:
                logger.warning(
                    "Ignoring terminal failure for replaced or removed delivery "
                    "id=%s event_id=%s chat_id=%s",
                    attempt.id,
                    attempt.event_id,
                    attempt.chat_id,
                )
                return
            await self._disable_user_notifications(
                session,
                chat_id=attempt.chat_id,
                reason=_notifications_disabled_reason(error),
                error=error,
                disabled_at=completed_at,
            )

    async def _deliver_one(self, delivery_id: int) -> bool:
        attempt = await self._load_due_delivery(delivery_id, self._clock_now())
        if attempt is None:
            return False

        try:
            await self.bot.send_message(attempt.chat_id, attempt.message, parse_mode="Markdown")
        except asyncio.CancelledError:
            raise
        except TelegramRetryAfter as error:
            await self._record_transient_failure(
                attempt, error, self._clock_now(), retry_after=float(error.retry_after)
            )
        except (TelegramForbiddenError, TelegramNotFound) as error:
            await self._record_terminal_failure(attempt, error, self._clock_now())
        except (TelegramAPIError, ClientDecodeError) as error:
            await self._record_transient_failure(attempt, error, self._clock_now())
        except Exception:
            logger.exception(
                "Unexpected local error while sending delivery id=%s; delivery remains pending",
                attempt.id,
            )
        else:
            await self._record_success(attempt, self._clock_now())
            return True
        return False

    async def process_due_deliveries(self) -> int:
        async with self._delivery_lock:
            delivery_ids = await self._due_delivery_ids(self._clock_now())
            sent = 0
            for delivery_id in delivery_ids:
                try:
                    sent += await self._deliver_one(delivery_id)
                except asyncio.CancelledError:
                    raise
                except TRANSIENT_DATABASE_EXCEPTIONS:
                    logger.exception("Could not update delivery id=%s", delivery_id)
            return sent

    async def _run_phase(self, name: str, phase: Callable[[], Awaitable[object]]) -> bool:
        try:
            await phase()
        except asyncio.CancelledError:
            raise
        except SourceIdentityError:
            raise
        except TRANSIENT_DATABASE_EXCEPTIONS:
            logger.exception("%s failed; scheduler will retry", name)
            return False
        return True

    async def _scan_due_deliveries(self, name: str) -> bool:
        self.delivery_wakeup.clear()
        return await self._run_phase(name, self.process_due_deliveries)

    async def _wait_for_wakeup_or_timeout(self, timeout_seconds: float) -> bool:
        async def wait_for_timeout() -> None:
            await self.sleep(timeout_seconds)

        wake_task = asyncio.create_task(self.delivery_wakeup.wait())
        timeout_task = asyncio.create_task(wait_for_timeout())
        tasks = (wake_task, timeout_task)
        try:
            done, _ = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if wake_task in done:
                wake_task.result()
                return True
            timeout_task.result()
            return False
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _wait_for_retry_or_wakeup(self, phase_name: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.retry_interval
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            woke_up = await self._wait_for_wakeup_or_timeout(remaining)
            if not woke_up:
                return
            await self._scan_due_deliveries(phase_name)

    async def _confirm_source_identity(self) -> bool:
        try:
            await self.service.group_resolver.ensure_source_identity()
        except asyncio.CancelledError:
            raise
        except SourceIdentityError:
            raise
        except TRANSIENT_DATABASE_EXCEPTIONS:
            logger.exception("poweron source identity check failed; scheduler will retry")
            return False
        return True

    async def _complete_startup_phases(
        self,
        refresh_state: StartupGroupRefreshState,
        delivery_scanned: bool,
    ) -> tuple[bool, bool]:
        if refresh_state is StartupGroupRefreshState.TRANSIENT_FAILURE:
            if not delivery_scanned:
                await self._scan_due_deliveries("Startup delivery scan")
                delivery_scanned = True
            await self._wait_for_retry_or_wakeup("Startup wakeup delivery scan")
            return False, delivery_scanned
        if refresh_state is StartupGroupRefreshState.NOT_ATTEMPTED:
            refresh_succeeded = await self._run_phase(
                "Startup group refresh",
                self.service.group_resolver.ensure_group,
            )
            if not delivery_scanned:
                await self._scan_due_deliveries("Startup delivery scan")
                delivery_scanned = True
            if not refresh_succeeded:
                await self._wait_for_retry_or_wakeup("Startup wakeup delivery scan")
                return False, delivery_scanned
        elif refresh_state is not StartupGroupRefreshState.SUCCEEDED:
            assert_never(refresh_state)
        if not delivery_scanned:
            await self._scan_due_deliveries("Startup delivery scan")
            delivery_scanned = True
        return True, delivery_scanned

    async def _wait_for_poll_interval(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.poll_interval
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            woke_up = await self._wait_for_wakeup_or_timeout(remaining)
            if not woke_up:
                return
            logger.debug("New notification deliveries detected; waking outbox worker")
            await self._scan_due_deliveries("Wakeup delivery scan")

    async def run(
        self,
        startup_group_refresh_state: StartupGroupRefreshState = (
            StartupGroupRefreshState.NOT_ATTEMPTED
        ),
    ) -> None:
        identity_confirmed = False
        startup_phases_complete = False
        startup_delivery_scanned = False
        while True:
            if not identity_confirmed:
                identity_confirmed = await self._confirm_source_identity()
                if not identity_confirmed:
                    await self._wait_for_retry_or_wakeup("Identity retry delivery scan")
                    continue
            if not startup_phases_complete:
                (
                    startup_phases_complete,
                    startup_delivery_scanned,
                ) = await self._complete_startup_phases(
                    startup_group_refresh_state,
                    startup_delivery_scanned,
                )
                startup_group_refresh_state = StartupGroupRefreshState.NOT_ATTEMPTED
                if not startup_phases_complete:
                    continue
            logger.debug("Checking for schedule updates...")
            await self._run_phase("Schedule discovery", self.discover_events)
            await self._scan_due_deliveries("Post-discovery delivery scan")
            await self._wait_for_poll_interval()


async def check_updates_loop(
    bot: Bot,
    *,
    startup_group_refresh_state: StartupGroupRefreshState = (
        StartupGroupRefreshState.NOT_ATTEMPTED
    ),
    ingestion: ScheduleIngestionService | None = None,
    delivery_wakeup: asyncio.Event | None = None,
) -> None:
    await ScheduleScheduler(
        bot,
        ingestion=ingestion,
        delivery_wakeup=delivery_wakeup,
    ).run(startup_group_refresh_state)
