from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx
from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage
from poweron_live_fixtures import (
    LIVE_DATE_GRAPH,
    LIVE_EVENT_DATE,
    LIVE_EVENT_ID,
    LIVE_GROUP,
    LIVE_SUBGROUP,
    LIVE_SUBGROUP_DATE_GRAPH,
    LIVE_SUBGROUP_EVENT_DATE,
    LIVE_SUBGROUP_EVENT_ID,
    live_collection,
    live_half_hour_times,
    live_subgroup_collection,
)
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import (
    ArgumentError,
    IntegrityError,
    InterfaceError,
    InvalidRequestError,
    OperationalError,
    PendingRollbackError,
    ProgrammingError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.session import SessionTransaction
from sqlalchemy.pool import NullPool

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

TEST_BOT_TOKEN = "123:test-only-token"
TOKEN_SHAPED_SECRET = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"

with patch.dict(
    os.environ,
    {
        "BOT_TOKEN": TEST_BOT_TOKEN,
        "POWERON_CITY_ID": "21005",
        "POWERON_API_URL": "https://api-poweron.toe.com.ua/api",
    },
):
    from src.config import settings
    from src.database import source_state as source_state_module
    from src.database.engine import configure_sqlite_foreign_keys
    from src.database.models import (
        Base,
        NotificationDelivery,
        PowerOnSourceState,
        ProcessedScheduleEvent,
        ScheduleCache,
        User,
    )
    from src.poweron import scheduler as scheduler_module
    from src.poweron.groups import GroupRefreshResult, PowerOnGroupResolver, SourceIdentityError
    from src.poweron.ingestion import (
        EventPersistenceResult,
        PreparedEvent,
        ScheduleIngestionService,
    )
    from src.poweron.scheduler import (
        STARTUP_RETRY_INTERVAL_SECONDS,
        DeliveryStatus,
        ScheduleScheduler,
        StartupGroupRefreshState,
        _sanitize_error,
    )
    from src.poweron.schemas import ScheduleResponse
    from src.poweron.service import PowerService, ScheduleFetchResult
    from src.telegram import handlers


class SchedulerOutboxTests(unittest.IsolatedAsyncioTestCase):
    event_date = date(2026, 9, 22)
    date_graph = "2026-09-22T00:00:00+03:00"

    def mocked_bot(self) -> tuple[Bot, AsyncMock]:
        bot = Bot(TEST_BOT_TOKEN)
        self.addAsyncCleanup(bot.session.close)
        send_message = AsyncMock(return_value=object())
        send_patch = patch.object(bot, "send_message", send_message)
        send_patch.start()
        self.addCleanup(send_patch.stop)
        return bot, send_message

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "outbox.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.path}", poolclass=NullPool)
        configure_sqlite_foreign_keys(self.engine)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.now = datetime(2026, 9, 22, 9, 0, 0, tzinfo=UTC)
        async with self.session() as session, session.begin():
            session.add(
                PowerOnSourceState(
                    id=1,
                    city_id=21005,
                    group="3.2",
                    last_refresh_attempt_at=self.now,
                    last_successful_refresh_at=self.now,
                )
            )
        self.addAsyncCleanup(self.engine.dispose)
        self.bot, self.send_message_mock = self.mocked_bot()
        self.resolver = PowerOnGroupResolver(session_factory=self.session)
        self.ensure_group_mock = AsyncMock(
            return_value=GroupRefreshResult(group="3.2", previous_group="3.2")
        )
        group_patch = patch.object(self.resolver, "ensure_group", self.ensure_group_mock)
        group_patch.start()
        self.addCleanup(group_patch.stop)
        self.ensure_source_identity_mock = AsyncMock()
        identity_patch = patch.object(
            self.resolver, "ensure_source_identity", self.ensure_source_identity_mock
        )
        identity_patch.start()
        self.addCleanup(identity_patch.stop)
        self.service = PowerService(resolver=self.resolver)
        self.fetch_schedule_mock = AsyncMock()
        fetch_patch = patch.object(self.service, "fetch_schedule", self.fetch_schedule_mock)
        fetch_patch.start()
        self.addCleanup(fetch_patch.stop)
        self.scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )

    def response(
        self,
        *events: dict[str, object],
        dates: frozenset[date] | None = None,
    ) -> ScheduleFetchResult:
        schedule = ScheduleResponse.model_validate({"hydra:member": list(events)})
        return ScheduleFetchResult(schedule, dates or frozenset((self.event_date,)))

    @staticmethod
    def telegram_network_error(message: str = "network unavailable") -> TelegramNetworkError:
        return TelegramNetworkError(method=SendMessage(chat_id=10, text="test"), message=message)

    @staticmethod
    def aware(value: datetime | None) -> datetime | None:
        if value is None or value.tzinfo is not None:
            return value
        return value.replace(tzinfo=UTC)

    def event(
        self,
        event_id: int | str,
        groups: dict[str, dict[str, str]] | None = None,
        *,
        date_graph: str | None = date_graph,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "id": event_id,
            "dataJson": {
                group: {"times": times}
                for group, times in (groups or {"3.2": {"00:00": "0"}}).items()
            },
        }
        if date_graph is not None:
            result["dateGraph"] = date_graph
        return result

    def prepared_event(self, event_id: int | str) -> PreparedEvent:
        fetch = self.response(self.event(event_id))
        self.assertIsNotNone(fetch.response)
        assert fetch.response is not None
        prepared = self.scheduler.ingestion.prepare_event(
            fetch.response.events[0],
            "3.2",
            fetch.relevant_dates,
            self.now,
        )
        self.assertIsNotNone(prepared)
        assert prepared is not None
        return prepared

    async def add_users(self, *users: tuple[int, str]) -> None:
        if users:
            self.ensure_group_mock.return_value = GroupRefreshResult(
                group=users[0][1],
                previous_group=users[0][1],
            )
        async with self.session() as session, session.begin():
            if users:
                state = await session.get(PowerOnSourceState, 1)
                assert state is not None
                state.group = users[0][1]
            session.add_all(User(chat_id=chat_id) for chat_id, _group in users)

    async def set_authoritative_group(self, group: str) -> None:
        async with self.session() as session, session.begin():
            state = await session.get(PowerOnSourceState, 1)
            assert state is not None
            state.group = group

    def real_resolver_returning(self, group: str) -> PowerOnGroupResolver:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.params["cityId"], "21005")
            return httpx.Response(
                200,
                json={"buildingGroups": [{"chergGpv": group}]},
                headers={"Content-Type": "application/json"},
            )

        return PowerOnGroupResolver(
            session_factory=self.session,
            clock=lambda: self.now + timedelta(hours=1),
            transport=httpx.MockTransport(handler),
        )

    async def events(self) -> list[ProcessedScheduleEvent]:
        async with self.session() as session:
            result = await session.execute(
                select(ProcessedScheduleEvent).order_by(ProcessedScheduleEvent.event_id)
            )
            return list(result.scalars().all())

    async def deliveries(self) -> list[NotificationDelivery]:
        async with self.session() as session:
            result = await session.execute(
                select(NotificationDelivery).order_by(NotificationDelivery.id)
            )
            return list(result.scalars().all())

    async def user(self, chat_id: int = 10) -> User | None:
        async with self.session() as session:
            return await session.scalar(select(User).where(User.chat_id == chat_id))

    async def caches(self) -> list[ScheduleCache]:
        async with self.session() as session:
            result = await session.execute(
                select(ScheduleCache).order_by(ScheduleCache.date_graph, ScheduleCache.group)
            )
            return list(result.scalars().all())

    async def add_cache(self, group: str = "3.2", times: dict[str, str] | None = None) -> None:
        async with self.session() as session, session.begin():
            session.add(
                ScheduleCache(
                    date_graph=self.event_date.isoformat(),
                    group=group,
                    times_json=json.dumps(times or {"00:00": "10"}),
                    updated_at=self.now,
                )
            )

    async def seed_delivery(
        self,
        *,
        event_id: int | str = 1,
        chat_id: int = 10,
        attempt_count: int = 0,
        status: str = DeliveryStatus.PENDING.value,
        next_attempt_at: datetime | None = None,
        add_user: bool = True,
    ) -> None:
        async with self.session() as session, session.begin():
            stored_event_id = str(event_id)
            if await session.get(ProcessedScheduleEvent, stored_event_id) is None:
                session.add(
                    ProcessedScheduleEvent(
                        event_id=stored_event_id,
                        date_graph=self.date_graph,
                        created_at=self.now,
                    )
                )
                await session.flush()
            if add_user:
                session.add(User(chat_id=chat_id))
            session.add(
                NotificationDelivery(
                    event_id=stored_event_id,
                    chat_id=chat_id,
                    recipient_group="3.2",
                    event_date=self.event_date.isoformat(),
                    message=f"message-{chat_id}",
                    status=status,
                    attempt_count=attempt_count,
                    next_attempt_at=next_attempt_at,
                    created_at=self.now,
                    updated_at=self.now,
                    sent_at=self.now if status == DeliveryStatus.SENT.value else None,
                    last_error=None,
                )
            )

    async def test_empty_response_creates_nothing(self) -> None:
        self.fetch_schedule_mock.return_value = self.response()

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])

    async def test_default_poll_and_retry_intervals(self) -> None:
        self.assertEqual(self.scheduler.poll_interval, settings.POWERON_POLL_INTERVAL_SECONDS)
        self.assertEqual(self.scheduler.retry_interval, STARTUP_RETRY_INTERVAL_SECONDS)
        self.assertEqual(STARTUP_RETRY_INTERVAL_SECONDS, 60)

    async def test_expected_poweron_failures_retry_only_on_next_iteration(self) -> None:
        await self.add_cache(times={"00:00": "10"})
        await self.seed_delivery(event_id="existing")
        request = httpx.Request("GET", "https://example.test/api/a_gpv_g")
        response = httpx.Response(503, request=request)
        try:
            ScheduleResponse.model_validate({"hydra:member": None})
        except ValidationError as error:
            schema_error = error
        else:  # pragma: no cover - the schema must reject this fixture
            self.fail("invalid schedule fixture was accepted")

        failures = (
            httpx.ReadTimeout("fake-secret-timeout", request=request),
            httpx.ConnectError("fake-secret-transport", request=request),
            httpx.HTTPStatusError(
                "fake-secret-status",
                request=request,
                response=response,
            ),
            json.JSONDecodeError("fake-secret-json", "not-json", 0),
            schema_error,
        )
        original_events = [event.event_id for event in await self.events()]
        original_deliveries = [
            (delivery.event_id, delivery.status, delivery.attempt_count, delivery.message)
            for delivery in await self.deliveries()
        ]
        original_caches = [
            (cache.date_graph, cache.group, cache.times_json) for cache in await self.caches()
        ]

        for failure in failures:
            with self.subTest(exception=type(failure).__name__):
                self.fetch_schedule_mock.reset_mock(side_effect=True)
                self.fetch_schedule_mock.side_effect = [failure, asyncio.CancelledError()]
                self.ensure_source_identity_mock.reset_mock(side_effect=True)
                self.ensure_source_identity_mock.return_value = None
                delivery_scan = AsyncMock(return_value=0)
                normal_wait = AsyncMock(return_value=None)

                with (
                    patch.object(self.scheduler, "process_due_deliveries", delivery_scan),
                    patch.object(self.scheduler, "sleep", normal_wait),
                    self.assertLogs("src.poweron.scheduler", level="WARNING") as logs,
                    self.assertRaises(asyncio.CancelledError),
                ):
                    await self.scheduler.run(StartupGroupRefreshState.SUCCEEDED)

                self.assertEqual(self.fetch_schedule_mock.await_count, 2)
                normal_wait.assert_awaited_once()
                wait_args = normal_wait.await_args
                assert wait_args is not None
                self.assertAlmostEqual(
                    wait_args.args[0],
                    self.scheduler.poll_interval,
                    delta=0.01,
                )
                self.assertNotIn("fake-secret", "\n".join(logs.output))
                self.assertEqual([event.event_id for event in await self.events()], original_events)
                self.assertEqual(
                    [
                        (
                            delivery.event_id,
                            delivery.status,
                            delivery.attempt_count,
                            delivery.message,
                        )
                        for delivery in await self.deliveries()
                    ],
                    original_deliveries,
                )
                self.assertEqual(
                    [
                        (cache.date_graph, cache.group, cache.times_json)
                        for cache in await self.caches()
                    ],
                    original_caches,
                )

    async def test_discovery_does_not_misclassify_database_or_local_failures(self) -> None:
        failures = (
            OperationalError("fetch", {}, Exception("database unavailable")),
            RuntimeError("local bug"),
        )
        for failure in failures:
            with self.subTest(exception=type(failure).__name__):
                self.fetch_schedule_mock.reset_mock(side_effect=True)
                self.fetch_schedule_mock.side_effect = failure
                with self.assertRaises(type(failure)):
                    await self.scheduler.discover_events()

    async def test_naive_scheduler_clock_is_rejected(self) -> None:
        self.scheduler.clock = lambda: datetime(2026, 4, 10, 12, 0)

        with self.assertRaisesRegex(ValueError, "Scheduler clock must return an aware datetime"):
            await self.scheduler.process_due_deliveries()

    async def test_sqlite_foreign_key_rejects_orphan_delivery(self) -> None:
        with self.assertRaises(IntegrityError):
            async with self.session() as session, session.begin():
                session.add(
                    NotificationDelivery(
                        event_id=999,
                        chat_id=10,
                        recipient_group="3.2",
                        event_date=self.event_date.isoformat(),
                        message="orphan",
                        status=DeliveryStatus.PENDING.value,
                        attempt_count=0,
                        next_attempt_at=self.now,
                        created_at=self.now,
                        updated_at=self.now,
                        sent_at=None,
                        last_error=None,
                    )
                )

    async def test_missing_date_creates_nothing(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1, date_graph=None))

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])

    async def test_discovery_requests_only_the_effective_group(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        self.assertEqual(await self.scheduler.discover_events(), 1)

        self.fetch_schedule_mock.assert_awaited_once_with("3.2")

    async def test_group_change_while_fetch_is_in_flight_rejects_stale_persistence(self) -> None:
        await self.add_users((10, "3.2"))
        await self.seed_delivery(event_id="pending-before-change", add_user=False)
        fetch_started = asyncio.Event()
        release_fetch = asyncio.Event()

        async def fetch(group: str) -> ScheduleFetchResult:
            self.assertEqual(group, "3.2")
            fetch_started.set()
            await release_fetch.wait()
            return self.response(self.event("stale-a"))

        self.fetch_schedule_mock.side_effect = fetch
        discovery = asyncio.create_task(self.scheduler.discover_events())
        await fetch_started.wait()
        res = await self.real_resolver_returning("4.1").ensure_group()
        assert res is not None
        self.assertEqual(res.group, "4.1")
        release_fetch.set()

        self.assertEqual(await discovery, 0)
        self.assertEqual(
            [event.event_id for event in await self.events()],
            ["pending-before-change"],
        )
        self.assertEqual(await self.caches(), [])
        before = (await self.deliveries())[0]
        self.assertEqual(before.recipient_group, "3.2")
        self.assertEqual(before.message, "message-10")

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        delivered = (await self.deliveries())[0]
        self.assertEqual(delivered.status, DeliveryStatus.SENT.value)
        self.assertEqual(delivered.recipient_group, "3.2")
        self.assertEqual(delivered.message, "message-10")

        self.ensure_group_mock.return_value = GroupRefreshResult(group="4.1", previous_group="4.1")
        self.fetch_schedule_mock.side_effect = None
        self.fetch_schedule_mock.return_value = self.response(
            self.event("current-b", {"4.1": {"00:00": "1"}})
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(
            {event.event_id for event in await self.events()},
            {"pending-before-change", "current-b"},
        )
        self.assertEqual({cache.group for cache in await self.caches()}, {"4.1"})
        self.assertEqual(
            {delivery.recipient_group for delivery in await self.deliveries()},
            {"3.2", "4.1"},
        )

    async def test_event_write_rejects_lost_group_authority(self) -> None:
        await self.add_users((10, "3.2"))
        users = await self.scheduler._load_users()
        prepared = self.prepared_event("stale-event")
        result = await self.real_resolver_returning("4.1").ensure_group()
        assert result is not None
        self.assertEqual(result.group, "4.1")

        res = await self.scheduler.ingestion.persist_event(
            prepared,
            users,
            self.now,
            21005,
            "3.2",
        )

        self.assertIs(res, EventPersistenceResult.STALE_AUTHORITY)
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])

    async def test_cache_write_rejects_lost_group_authority(self) -> None:
        prepared = self.prepared_event("stale-cache")
        result = await self.real_resolver_returning("4.1").ensure_group()
        assert result is not None
        self.assertEqual(result.group, "4.1")
        await self.scheduler.ingestion.refresh_cache([prepared], self.now, 21005, "3.2")

        self.assertEqual(await self.caches(), [])

    async def _observe_authority_transaction_serialization(
        self,
        write: Callable[[], Awaitable[object]],
    ) -> object:
        authority_read = asyncio.Event()
        release_authoritative_write = asyncio.Event()
        group_update_waiting = asyncio.Event()
        commit_order: list[str] = []
        a_task: asyncio.Future[object] | None = None
        b_task: asyncio.Task[object] | None = None
        original_get = AsyncSession.get
        original_commit = AsyncSession.commit

        class ObservedLock:
            def __init__(self) -> None:
                self._lock = asyncio.Lock()

            async def __aenter__(self) -> None:
                if asyncio.current_task() is b_task:
                    group_update_waiting.set()
                await self._lock.acquire()

            async def __aexit__(self, *_args: object) -> None:
                self._lock.release()

        async def gated_get(
            session: AsyncSession,
            entity: object,
            ident: object,
            *args: object,
            **kwargs: object,
        ) -> object:
            result = await original_get(session, entity, ident, *args, **kwargs)  # type: ignore[arg-type, func-returns-value]
            if asyncio.current_task() is a_task and entity is PowerOnSourceState:
                authority_read.set()
                await release_authoritative_write.wait()
            return result

        async def observed_commit(session: AsyncSession) -> None:
            current = asyncio.current_task()
            commits_group_b = any(
                isinstance(value, PowerOnSourceState) and value.group == "4.1"
                for value in session.dirty
            )
            await original_commit(session)
            if current is a_task:
                commit_order.append("A")
            elif current is b_task and commits_group_b:
                commit_order.append("B")

        resolver = self.real_resolver_returning("4.1")
        observed_lock = ObservedLock()
        with (
            patch.object(source_state_module, "_source_write_lock", observed_lock),
            patch.object(AsyncSession, "get", gated_get),
            patch.object(AsyncSession, "commit", observed_commit),
        ):
            a_task = asyncio.ensure_future(write())
            try:
                await asyncio.wait_for(authority_read.wait(), timeout=2.0)
                b_task = asyncio.create_task(resolver.ensure_group())
                await asyncio.wait_for(group_update_waiting.wait(), timeout=2.0)
                self.assertFalse(b_task.done())
                self.assertEqual(commit_order, [])
            finally:
                release_authoritative_write.set()

            a_result = await asyncio.wait_for(a_task, timeout=2.0)
            b_result = await asyncio.wait_for(b_task, timeout=2.0)
            assert b_result is not None
            self.assertEqual(b_result.group, "4.1")
            self.assertEqual(commit_order, ["A", "B"])

        async with self.session() as session:
            state = await session.get(PowerOnSourceState, 1)
            assert state is not None
            self.assertEqual(state.group, "4.1")
        return a_result

    async def test_event_authority_guard_commits_before_waiting_group_update(self) -> None:
        await self.add_users((10, "3.2"))
        prepared = self.prepared_event("guarded-event")
        users = await self.scheduler._load_users()

        result = await self._observe_authority_transaction_serialization(
            lambda: self.scheduler.ingestion.persist_event(
                prepared,
                users,
                self.now,
                21005,
                "3.2",
            )
        )

        self.assertIs(result, EventPersistenceResult.CREATED)
        self.assertEqual([row.event_id for row in await self.events()], ["guarded-event"])
        self.assertEqual([row.recipient_group for row in await self.deliveries()], ["3.2"])

    async def test_cache_authority_guard_commits_before_waiting_group_update(self) -> None:
        prepared = self.prepared_event("guarded-cache")

        await self._observe_authority_transaction_serialization(
            lambda: self.scheduler.ingestion.refresh_cache([prepared], self.now, 21005, "3.2")
        )

        self.assertEqual([row.group for row in await self.caches()], ["3.2"])

    async def test_cold_group_unavailability_skips_discovery(self) -> None:
        self.ensure_group_mock.return_value = None

        self.assertEqual(await self.scheduler.discover_events(), 0)

        self.fetch_schedule_mock.assert_not_awaited()

    async def test_date_relevance_uses_the_wire_calendar_date(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, date_graph="2026-09-22T00:00:00+00:00")
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual((await self.deliveries())[0].event_date, "2026-09-22")

    async def test_live_z_event_creates_outbox_delivery_cache_and_notification(self) -> None:
        self.now = datetime(2026, 4, 10, 9, 0, tzinfo=UTC)
        await self.add_users((10, LIVE_GROUP))
        schedule = ScheduleResponse.model_validate(live_collection())
        self.fetch_schedule_mock.return_value = ScheduleFetchResult(
            schedule,
            frozenset((LIVE_EVENT_DATE,)),
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)

        event = (await self.events())[0]
        self.assertEqual(event.event_id, str(LIVE_EVENT_ID))
        self.assertEqual(event.date_graph, LIVE_DATE_GRAPH)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.recipient_group, LIVE_GROUP)
        self.assertEqual(delivery.event_date, LIVE_EVENT_DATE.isoformat())
        self.assertIn("🔔 **ОПУБЛІКОВАНО ОНОВЛЕННЯ!**", delivery.message)
        self.assertIn(f"Група: **{LIVE_GROUP}**", delivery.message)
        self.assertIn("⚡️ **Зараз:**", delivery.message)
        cache = (await self.caches())[0]
        self.assertEqual(cache.date_graph, LIVE_EVENT_DATE.isoformat())
        self.assertEqual(cache.group, LIVE_GROUP)
        self.assertEqual(json.loads(cache.times_json), live_half_hour_times())

    async def test_missing_subscribed_group_creates_no_event_or_delivery(self) -> None:
        await self.add_users((10, "4.1"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])

    async def test_malformed_time_or_status_creates_nothing(self) -> None:
        await self.add_users((10, "3.2"))
        invalid_schedules = ({"24:00": "0"}, {"00:00": "unknown"})
        for index, times in enumerate(invalid_schedules, start=1):
            with self.subTest(times=times):
                self.fetch_schedule_mock.return_value = self.response(
                    self.event(index, {"3.2": times})
                )
                self.assertEqual(await self.scheduler.discover_events(), 0)

        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])

    async def test_every_distinct_usable_event_is_processed(self) -> None:
        await self.add_users((10, "3.2"))
        event_dates = tuple(self.event_date + timedelta(days=offset) for offset in range(3))
        self.fetch_schedule_mock.return_value = self.response(
            *(
                self.event(
                    event_id,
                    {"3.2": {"00:00": status}},
                    date_graph=f"{event_date.isoformat()}T00:00:00+03:00",
                )
                for event_id, event_date, status in zip(
                    (10, 4, 77), event_dates, ("0", "1", "10"), strict=True
                )
            ),
            dates=frozenset(event_dates),
        )

        self.assertEqual(await self.scheduler.discover_events(), 3)
        self.assertEqual({event.event_id for event in await self.events()}, {"10", "4", "77"})
        self.assertEqual(len(await self.deliveries()), 3)
        self.assertEqual(
            {cache.date_graph for cache in await self.caches()},
            {event_date.isoformat() for event_date in event_dates},
        )

    async def test_incomplete_member_does_not_hide_usable_sibling(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            {"id": "invalid", "dataJson": []}, self.event(8)
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual([event.event_id for event in await self.events()], ["8"])

    async def test_identical_contents_use_deterministic_canonical_id_regardless_of_order(
        self,
    ) -> None:
        await self.add_users((10, "3.2"))
        responses = (
            (
                self.event("event-z"),
                self.event("event-a"),
                self.event("event-m"),
                self.event("event-a"),
            ),
            (
                self.event("event-m"),
                self.event("event-a"),
                self.event("event-z"),
            ),
        )
        observed_event_ids: list[list[str]] = []

        for events in responses:
            async with self.session() as session, session.begin():
                await session.execute(delete(NotificationDelivery))
                await session.execute(delete(ProcessedScheduleEvent))
                await session.execute(delete(ScheduleCache))
            self.fetch_schedule_mock.return_value = self.response(*events)
            await self.scheduler.discover_events()
            observed_event_ids.append([event.event_id for event in await self.events()])

        self.assertEqual(observed_event_ids, [["event-a"], ["event-a"]])
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(len(await self.caches()), 1)

    async def test_malformed_duplicate_before_valid_duplicate_uses_valid_member(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, date_graph=None), self.event(1)
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_valid_duplicate_before_malformed_duplicate_uses_valid_member(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1), self.event(1, date_graph="2026-W39-2")
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_identical_valid_duplicates_are_processed_once(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1), self.event(1))

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_conflicting_valid_duplicates_are_skipped_atomically(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}}),
            self.event(1, {"3.2": {"00:00": "1"}}),
        )

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(await self.caches(), [])

    async def test_duplicate_poll_creates_no_duplicate_rows(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_two_users_get_independent_deliveries(self) -> None:
        await self.add_users((10, "3.2"), (20, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        await self.scheduler.discover_events()

        rows = await self.deliveries()
        self.assertEqual({row.chat_id for row in rows}, {10, 20})
        self.assertEqual({row.status for row in rows}, {DeliveryStatus.PENDING.value})

    async def test_all_users_receive_the_shared_immutable_group_snapshot(self) -> None:
        await self.add_users((10, "3.2"), (20, "4.1"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}, "4.1": {"00:00": "1"}})
        )

        await self.scheduler.discover_events()

        rows = await self.deliveries()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row.recipient_group for row in rows}, {"3.2"})
        self.assertTrue(all("Група: **3.2**" in row.message for row in rows))
        self.assertTrue(all("🟢 Є світло" in row.message for row in rows))
        self.assertTrue(all("Група: **4.1**" not in row.message for row in rows))

    async def test_accepted_discovery_refreshes_existing_cache(self) -> None:
        await self.add_users((10, "3.2"))
        await self.add_cache(times={"00:00": "10"})
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )

        await self.scheduler.discover_events()

        cache = (await self.caches())[0]
        self.assertEqual(json.loads(cache.times_json), {"00:00": "1"})

    async def test_persistence_results_cover_each_exclusive_state(self) -> None:
        await self.add_users((10, "3.2"))
        users = await self.scheduler._load_users()
        prepared = self.prepared_event(101)

        self.assertIs(
            await self.scheduler.ingestion.persist_event(prepared, users, self.now, 21005, "3.2"),
            EventPersistenceResult.CREATED,
        )
        self.assertIs(
            await self.scheduler.ingestion.persist_event(prepared, users, self.now, 21005, "3.2"),
            EventPersistenceResult.EXISTING_COMPATIBLE,
        )

        async with self.session() as session:
            stored = await session.get(ProcessedScheduleEvent, "101")
            self.assertIsNotNone(stored)
            assert stored is not None
            stored.date_graph = "2026-09-21T00:00:00+03:00"
            await session.commit()

        self.assertIs(
            await self.scheduler.ingestion.persist_event(prepared, users, self.now, 21005, "3.2"),
            EventPersistenceResult.EXISTING_INCOMPATIBLE,
        )

        failed_prepared = self.prepared_event(102)

        async def fail_commit(_session: AsyncSession) -> None:
            raise OperationalError("COMMIT", {}, Exception("simulated"))

        with patch.object(AsyncSession, "commit", fail_commit):
            self.assertIs(
                await self.scheduler.ingestion.persist_event(
                    failed_prepared, users, self.now, 21005, "3.2"
                ),
                EventPersistenceResult.FAILED,
            )

    async def test_discovery_caches_only_the_authoritative_group(self) -> None:
        await self.add_users((10, "3.2"), (20, "4.1"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}, "4.1": {"00:00": "1"}})
        )

        await self.scheduler.discover_events()

        self.assertEqual(
            {row.group: json.loads(row.times_json) for row in await self.caches()},
            {"3.2": {"00:00": "0"}},
        )

    async def test_invalid_discovery_schedule_does_not_overwrite_cache(self) -> None:
        await self.add_users((10, "3.2"), (20, "4.1"))
        await self.add_cache(group="4.1", times={"00:00": "0"})
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}, "4.1": {"24:00": "1"}})
        )

        await self.scheduler.discover_events()

        self.assertEqual(
            {row.group: json.loads(row.times_json) for row in await self.caches()},
            {"3.2": {"00:00": "1"}, "4.1": {"00:00": "0"}},
        )

    async def test_immediate_cache_lookup_sees_discovered_schedule(self) -> None:
        await self.add_users((10, "3.2"))
        await self.add_cache(times={"00:00": "10"})
        self.now = datetime.now(UTC)
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )
        await self.scheduler.discover_events()

        with patch("src.poweron.service.async_session", self.session):
            times, _ = await self.service.get_schedule_from_cache("2026-09-22", "3.2")

        self.assertEqual(times, {"00:00": "1"})

    async def test_notification_and_cache_share_the_accepted_snapshot(self) -> None:
        await self.add_users((10, "3.2"))
        times = {"00:00": "1", "12:30": "10"}
        self.fetch_schedule_mock.return_value = self.response(self.event(1, {"3.2": times}))

        await self.scheduler.discover_events()

        delivery = (await self.deliveries())[0]
        cache = (await self.caches())[0]
        self.assertEqual(json.loads(cache.times_json), times)
        self.assertIn("🔴 Немає світла", delivery.message)
        self.assertIn("🟡 Перемикання", delivery.message)

    async def test_processed_event_with_identical_snapshot_refreshes_cache_without_delivery(
        self,
    ) -> None:
        await self.add_users((10, "3.2"))
        times = {"00:00": "1"}
        self.fetch_schedule_mock.return_value = self.response(self.event(1, {"3.2": times}))
        await self.scheduler.discover_events()
        original_delivery = (await self.deliveries())[0]
        original_snapshot = (
            original_delivery.recipient_group,
            original_delivery.event_date,
            original_delivery.message,
        )
        async with self.session() as session, session.begin():
            cache = (await session.execute(select(ScheduleCache))).scalar_one()
            cache.times_json = json.dumps({"00:00": "0"})
            cache.updated_at = self.now
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )

        self.assertEqual(await self.scheduler.discover_events(), 0)

        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(
            (deliveries[0].recipient_group, deliveries[0].event_date, deliveries[0].message),
            original_snapshot,
        )
        self.assertEqual(json.loads((await self.caches())[0].times_json), times)

    async def test_same_event_id_with_changed_snapshot_queues_new_delivery(self) -> None:
        await self.add_users((10, "3.2"))
        old_times = {"00:00": "0"}
        new_times = {"00:00": "1"}
        self.fetch_schedule_mock.return_value = self.response(self.event(1, {"3.2": old_times}))
        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)

        old_delivery = (await self.deliveries())[0]
        old_hash = (await self.events())[0].snapshot_hash
        self.assertEqual(old_delivery.status, DeliveryStatus.SENT.value)
        self.assertIsNotNone(old_hash)
        self.assertIn("🟢 Є світло", old_delivery.message)

        self.fetch_schedule_mock.return_value = self.response(self.event(1, {"3.2": new_times}))
        self.assertEqual(await self.scheduler.discover_events(), 1)

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)
        self.assertIn("🔴 Немає світла", delivery.message)
        revised_hash = (await self.events())[0].snapshot_hash
        self.assertIsNotNone(revised_hash)
        self.assertNotEqual(revised_hash, old_hash)
        self.assertEqual(json.loads((await self.caches())[0].times_json), new_times)

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.SENT.value)

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_revision_replaces_delivery_batch_for_all_current_subscribers(self) -> None:
        await self.add_users((10, "3.2"), (20, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}})
        )
        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(await self.scheduler.process_due_deliveries(), 2)
        async with self.session() as session, session.begin():
            session.add(User(chat_id=30))

        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )
        self.assertEqual(await self.scheduler.discover_events(), 1)

        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 3)
        self.assertEqual({delivery.chat_id for delivery in deliveries}, {10, 20, 30})
        self.assertEqual(
            {delivery.status for delivery in deliveries},
            {DeliveryStatus.PENDING.value},
        )
        self.assertEqual({delivery.attempt_count for delivery in deliveries}, {0})
        self.assertTrue(all("🔴 Немає світла" in delivery.message for delivery in deliveries))

    async def test_identical_event_with_reordered_times_is_not_a_revision(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0", "00:30": "1"}})
        )
        self.assertEqual(await self.scheduler.discover_events(), 1)

        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:30": "1", "00:00": "0"}})
        )

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_legacy_event_without_snapshot_hash_is_notified_once(self) -> None:
        await self.add_users((10, "3.2"))
        await self.seed_delivery(event_id=1, add_user=False)
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)

        event = (await self.events())[0]
        self.assertIsNotNone(event.snapshot_hash)
        delivery = (await self.deliveries())[0]
        self.assertNotEqual(delivery.message, "message-10")
        self.assertIn("🔴 Немає світла", delivery.message)
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)

        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_persistence_failure_does_not_attempt_cache_upsert(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        async def fail_commit(_session: AsyncSession) -> None:
            raise OperationalError("COMMIT", {}, Exception("simulated"))

        with (
            patch.object(AsyncSession, "commit", fail_commit),
            patch.object(self.service, "upsert_schedule_cache", new_callable=AsyncMock) as upsert,
        ):
            self.assertEqual(await self.scheduler.discover_events(), 0)

        upsert.assert_not_awaited()
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(await self.caches(), [])

    async def test_event_and_delivery_rows_roll_back_together_on_flush_failure(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        async def fail_flush(_session: AsyncSession) -> None:
            raise OperationalError("INSERT", {}, Exception("simulated"))

        with patch.object(AsyncSession, "flush", fail_flush):
            self.assertEqual(await self.scheduler.discover_events(), 0)

        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(await self.caches(), [])

    async def test_uncertain_commit_does_not_advance_cache(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))
        original_commit = AsyncSession.commit

        async def commit_then_fail(session: AsyncSession) -> None:
            await original_commit(session)
            raise OperationalError("COMMIT", {}, Exception("outcome unknown"))

        with (
            patch.object(AsyncSession, "commit", commit_then_fail),
            patch.object(self.service, "upsert_schedule_cache", new_callable=AsyncMock) as upsert,
        ):
            self.assertEqual(await self.scheduler.discover_events(), 0)

        upsert.assert_not_awaited()
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(await self.caches(), [])

    async def test_failed_event_is_retried_on_later_poll(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))
        original_commit = AsyncSession.commit
        commit_calls = 0

        async def fail_once(session: AsyncSession) -> None:
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                raise OperationalError("COMMIT", {}, Exception("simulated"))
            await original_commit(session)

        with patch.object(AsyncSession, "commit", fail_once):
            self.assertEqual(await self.scheduler.discover_events(), 0)
            self.assertEqual(await self.scheduler.discover_events(), 1)

        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(len(await self.caches()), 1)

    async def test_failed_event_does_not_block_independent_event(self) -> None:
        await self.add_users((10, "3.2"))
        failed_date = self.event_date
        successful_date = failed_date + timedelta(days=1)
        self.fetch_schedule_mock.return_value = self.response(
            self.event(
                1,
                {"3.2": {"00:00": "0"}},
                date_graph=f"{failed_date.isoformat()}T00:00:00+03:00",
            ),
            self.event(
                2,
                {"3.2": {"00:00": "1"}},
                date_graph=f"{successful_date.isoformat()}T00:00:00+03:00",
            ),
            dates=frozenset((failed_date, successful_date)),
        )
        original_commit = AsyncSession.commit
        commit_calls = 0

        async def fail_first(session: AsyncSession) -> None:
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                raise OperationalError("COMMIT", {}, Exception("simulated"))
            await original_commit(session)

        with patch.object(AsyncSession, "commit", fail_first):
            self.assertEqual(await self.scheduler.discover_events(), 1)

        self.assertEqual([event.event_id for event in await self.events()], ["2"])
        self.assertEqual([row.event_id for row in await self.deliveries()], ["2"])
        cache = (await self.caches())[0]
        self.assertEqual(cache.date_graph, successful_date.isoformat())
        self.assertEqual(json.loads(cache.times_json), {"00:00": "1"})

    async def test_incompatible_existing_event_does_not_refresh_cache(self) -> None:
        await self.add_users((10, "3.2"))
        await self.add_cache(times={"00:00": "10"})
        async with self.session() as session, session.begin():
            session.add(
                ProcessedScheduleEvent(
                    event_id="1",
                    date_graph="2026-09-21T00:00:00+03:00",
                    created_at=self.now,
                )
            )
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )

        with patch.object(self.service, "upsert_schedule_cache", new_callable=AsyncMock) as upsert:
            self.assertEqual(await self.scheduler.discover_events(), 0)

        upsert.assert_not_awaited()
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(json.loads((await self.caches())[0].times_json), {"00:00": "10"})

    async def test_incompatible_existing_event_preserves_existing_state(self) -> None:
        await self.add_users((10, "3.2"))
        await self.seed_delivery(
            event_id=1,
            add_user=False,
            status=DeliveryStatus.SENT.value,
        )
        async with self.session() as session, session.begin():
            event = await session.get(ProcessedScheduleEvent, "1")
            assert event is not None
            event.date_graph = "2026-09-21T00:00:00+03:00"
            event.snapshot_hash = "existing-hash"
            delivery = (
                await session.execute(
                    select(NotificationDelivery).where(NotificationDelivery.event_id == "1")
                )
            ).scalar_one()
            delivery.message = "existing-message"
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )

        self.assertEqual(await self.scheduler.discover_events(), 0)

        async with self.session() as session:
            event = await session.get(ProcessedScheduleEvent, "1")
            assert event is not None
            delivery = (
                await session.execute(
                    select(NotificationDelivery).where(NotificationDelivery.event_id == "1")
                )
            ).scalar_one()
        self.assertEqual(event.date_graph, "2026-09-21T00:00:00+03:00")
        self.assertEqual(event.snapshot_hash, "existing-hash")
        self.assertEqual(delivery.message, "existing-message")
        self.assertEqual(delivery.status, DeliveryStatus.SENT.value)
        self.assertEqual(await self.caches(), [])

    async def test_authoritative_cache_write_failure_does_not_lose_durable_outbox(self) -> None:
        await self.add_users((10, "3.2"), (20, "4.1"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}, "4.1": {"00:00": "1"}})
        )
        original_upsert = self.service.upsert_schedule_cache

        async def fail_one_cache(
            session: AsyncSession,
            date_graph: str,
            group: str,
            times: dict[str, str],
            updated_at: datetime,
        ) -> None:
            if group == "3.2":
                raise OperationalError("cache upsert", {}, Exception("simulated"))
            await original_upsert(session, date_graph, group, times, updated_at)

        with patch.object(self.service, "upsert_schedule_cache", side_effect=fail_one_cache):
            self.assertEqual(await self.scheduler.discover_events(), 1)

        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 2)
        self.assertEqual(await self.caches(), [])

    async def test_valid_event_without_subscribers_is_recorded_once(self) -> None:
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(await self.deliveries(), [])

    async def test_subscriber_added_after_event_without_deliveries_is_backfilled(self) -> None:
        self.fetch_schedule_mock.return_value = self.response(self.event(1))
        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(await self.deliveries(), [])

        await self.add_users((10, "3.2"))

        self.assertEqual(await self.scheduler.discover_events(), 1)
        deliveries = await self.deliveries()
        self.assertEqual([delivery.chat_id for delivery in deliveries], [10])
        self.assertEqual(len(await self.events()), 1)

    async def test_existing_delivery_rows_prevent_later_subscriber_backfill(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))
        self.assertEqual(await self.scheduler.discover_events(), 1)
        async with self.session() as session, session.begin():
            session.add(User(chat_id=20))

        self.assertEqual(await self.scheduler.discover_events(), 0)

        deliveries = await self.deliveries()
        self.assertEqual([delivery.chat_id for delivery in deliveries], [10])
        async with self.session() as session:
            user = (
                await session.execute(select(User).where(User.chat_id == 20))
            ).scalar_one_or_none()
        self.assertIsNotNone(user)

    async def test_success_is_recorded_only_after_send_returns(self) -> None:
        await self.seed_delivery()
        observed_statuses: list[str] = []

        async def send(*_args: object, **_kwargs: object) -> object:
            observed_statuses.append((await self.deliveries())[0].status)
            return object()

        self.send_message_mock.side_effect = send

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)

        delivery = (await self.deliveries())[0]
        self.assertEqual(observed_statuses, [DeliveryStatus.PENDING.value])
        self.assertEqual(delivery.status, DeliveryStatus.SENT.value)
        self.assertEqual(delivery.attempt_count, 1)
        self.assertEqual(self.aware(delivery.sent_at), self.now)
        self.assertIsNone(delivery.next_attempt_at)

    async def test_due_delivery_load_retries_only_transient_database_failures(self) -> None:
        await self.seed_delivery()
        transient = OperationalError("load", {}, Exception("temporarily unavailable"))

        with (
            patch.object(self.scheduler, "_load_due_delivery", side_effect=transient),
            self.assertLogs("src.poweron.scheduler", level="ERROR") as logs,
        ):
            self.assertEqual(await self.scheduler.process_due_deliveries(), 0)

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)
        self.assertIn("Could not update delivery", "\n".join(logs.output))

        fatal = IntegrityError("load", {}, Exception("integrity"))
        with (
            patch.object(self.scheduler, "_load_due_delivery", side_effect=fatal),
            self.assertRaises(IntegrityError),
        ):
            await self.scheduler.process_due_deliveries()

    async def test_success_persistence_retries_only_transient_database_failures(self) -> None:
        await self.seed_delivery()
        transient = OperationalError("success", {}, Exception("temporarily unavailable"))

        with (
            patch.object(self.scheduler, "_record_success", side_effect=transient),
            self.assertLogs("src.poweron.scheduler", level="ERROR"),
        ):
            self.assertEqual(await self.scheduler.process_due_deliveries(), 0)

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)

        fatal = ProgrammingError("success", {}, Exception("programming"))
        with (
            patch.object(self.scheduler, "_record_success", side_effect=fatal),
            self.assertRaises(ProgrammingError),
        ):
            await self.scheduler.process_due_deliveries()

    async def test_retry_persistence_retries_only_transient_database_failures(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = self.telegram_network_error()
        transient = InterfaceError("retry", {}, Exception("connection unavailable"))

        with (
            patch.object(self.scheduler, "_record_transient_failure", side_effect=transient),
            self.assertLogs("src.poweron.scheduler", level="ERROR"),
        ):
            self.assertEqual(await self.scheduler.process_due_deliveries(), 0)

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)

        fatal = InvalidRequestError("invalid session state")
        with (
            patch.object(self.scheduler, "_record_transient_failure", side_effect=fatal),
            self.assertRaises(InvalidRequestError),
        ):
            await self.scheduler.process_due_deliveries()

    async def test_terminal_persistence_retries_only_transient_database_failures(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=10, text="test"), message="bot was blocked"
        )
        transient = OperationalError("terminal", {}, Exception("temporarily unavailable"))

        with (
            patch.object(self.scheduler, "_record_terminal_failure", side_effect=transient),
            self.assertLogs("src.poweron.scheduler", level="ERROR"),
        ):
            self.assertEqual(await self.scheduler.process_due_deliveries(), 0)

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)
        async with self.session() as session:
            user = await session.scalar(select(User).where(User.chat_id == 10))
            self.assertIsNotNone(user)

        fatal = PendingRollbackError("pending rollback")
        with (
            patch.object(self.scheduler, "_record_terminal_failure", side_effect=fatal),
            self.assertRaises(PendingRollbackError),
        ):
            await self.scheduler.process_due_deliveries()

    async def test_fatal_delivery_persistence_failure_stops_startup_phase(self) -> None:
        await self.seed_delivery()
        discovery = AsyncMock(return_value=0)
        fatal = ArgumentError("invalid delivery statement")

        with (
            patch.object(self.scheduler, "_load_due_delivery", side_effect=fatal),
            patch.object(self.scheduler, "discover_events", discovery),
            self.assertRaises(ArgumentError),
        ):
            await self.scheduler.run(StartupGroupRefreshState.SUCCEEDED)

        discovery.assert_not_awaited()

    async def test_one_failure_does_not_prevent_later_success(self) -> None:
        await self.seed_delivery(event_id=1, chat_id=10)
        await self.seed_delivery(event_id=2, chat_id=20)

        async def send(chat_id: int, *_args: object, **_kwargs: object) -> object:
            if chat_id == 10:
                raise self.telegram_network_error()
            return object()

        self.send_message_mock.side_effect = send

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)

        rows = {row.chat_id: row for row in await self.deliveries()}
        self.assertEqual(rows[10].status, DeliveryStatus.PENDING.value)
        self.assertEqual(rows[10].attempt_count, 1)
        self.assertEqual(rows[20].status, DeliveryStatus.SENT.value)
        self.assertIsNone(rows[20].next_attempt_at)

    async def test_retry_after_schedules_retry_without_blocking_later_user(self) -> None:
        await self.seed_delivery(event_id=1, chat_id=10)
        await self.seed_delivery(event_id=2, chat_id=20)

        async def send(chat_id: int, *_args: object, **_kwargs: object) -> object:
            if chat_id == 10:
                raise TelegramRetryAfter(
                    method=SendMessage(chat_id=chat_id, text="test"),
                    message="rate limited",
                    retry_after=37,
                )
            return object()

        self.send_message_mock.side_effect = send

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)

        rows = {row.chat_id: row for row in await self.deliveries()}
        self.assertEqual(rows[10].status, DeliveryStatus.PENDING.value)
        self.assertEqual(rows[10].attempt_count, 0)
        self.assertEqual(self.aware(rows[10].next_attempt_at), self.now + timedelta(seconds=37))
        self.assertEqual(rows[20].status, DeliveryStatus.SENT.value)

    async def test_transient_failure_retries_only_after_next_attempt_at(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = [
            self.telegram_network_error("temporary"),
            object(),
        ]

        await self.scheduler.process_due_deliveries()
        await self.scheduler.process_due_deliveries()
        self.assertEqual(self.send_message_mock.await_count, 1)

        self.now += timedelta(seconds=60)
        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.SENT.value)
        self.assertEqual(delivery.attempt_count, 2)
        self.assertIsNone(delivery.last_error)

    async def test_transient_failures_use_exponential_backoff_until_exhausted(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = self.telegram_network_error("still unavailable")

        for attempt, delay in enumerate((60, 120, 240, 480), start=1):
            with self.subTest(attempt=attempt):
                self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
                delivery = (await self.deliveries())[0]
                self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
                self.assertEqual(delivery.attempt_count, attempt)
                self.assertEqual(
                    self.aware(delivery.next_attempt_at),
                    self.now + timedelta(seconds=delay),
                )
                self.now += timedelta(seconds=delay)

        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.EXHAUSTED.value)
        self.assertEqual(delivery.attempt_count, 5)
        self.assertIsNone(delivery.next_attempt_at)

    async def test_four_transient_failures_then_success(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = [
            *(self.telegram_network_error("temporary") for _ in range(4)),
            object(),
        ]

        for delay in (60, 120, 240, 480):
            self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
            self.now += timedelta(seconds=delay)

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.SENT.value)
        self.assertEqual(delivery.attempt_count, 5)
        self.assertEqual(self.aware(delivery.sent_at), self.now)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNone(delivery.last_error)

    async def test_fifth_transient_attempt_becomes_exhausted(self) -> None:
        await self.seed_delivery(attempt_count=4)
        self.send_message_mock.side_effect = self.telegram_network_error("still unavailable")

        await self.scheduler.process_due_deliveries()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.EXHAUSTED.value)
        self.assertEqual(delivery.attempt_count, 5)
        self.assertIn("TelegramNetworkError", delivery.last_error or "")
        self.assertIsNone(delivery.next_attempt_at)

    async def test_last_error_is_bounded_and_redacts_bot_token(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = self.telegram_network_error(
            f"request bot{TOKEN_SHAPED_SECRET} failed upstream {'x' * 1000}"
        )

        await self.scheduler.process_due_deliveries()

        last_error = (await self.deliveries())[0].last_error or ""
        self.assertLessEqual(len(last_error), 500)
        self.assertNotIn(TOKEN_SHAPED_SECRET, last_error)
        self.assertIn("request [redacted-bot-token] failed upstream", last_error)

    def test_sanitize_error_redacts_embedded_and_url_bot_tokens(self) -> None:
        error = RuntimeError(
            f"first {TOKEN_SHAPED_SECRET}; URL "
            f"https://api.telegram.org/bot987654321:{'z' * 30}/sendMessage failed"
        )
        original = str(error)

        sanitized = _sanitize_error(error)

        self.assertEqual(sanitized.count("[redacted-bot-token]"), 2)
        self.assertIn("first", sanitized)
        self.assertIn("/sendMessage failed", sanitized)
        self.assertNotIn(TOKEN_SHAPED_SECRET, sanitized)
        self.assertEqual(str(error), original)

    def test_sanitize_error_preserves_ordinary_colon_messages(self) -> None:
        sanitized = _sanitize_error(RuntimeError("status: failure; reference 123:short"))

        self.assertIn("status: failure", sanitized)
        self.assertIn("123:short", sanitized)

    def test_sanitize_error_truncates_without_unwrapping_configured_secret(self) -> None:
        with patch("pydantic.SecretStr.get_secret_value", side_effect=AssertionError):
            sanitized = _sanitize_error(
                RuntimeError(f"prefix {TOKEN_SHAPED_SECRET} suffix {'x' * 1000}")
            )

        self.assertLessEqual(len(sanitized), 500)
        self.assertIn("[redacted-bot-token]", sanitized)
        self.assertNotIn(TOKEN_SHAPED_SECRET, sanitized)

    async def test_unexpected_local_exception_does_not_count_or_schedule_attempt(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = RuntimeError("local serialization bug")

        with self.assertLogs("src.poweron.scheduler", level="ERROR") as logs:
            await self.scheduler.process_due_deliveries()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIsNone(delivery.last_error)
        self.assertIn("Unexpected local error", "\n".join(logs.output))

    async def test_terminal_telegram_error_disables_notifications_without_removing_user(
        self,
    ) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=10, text="test"),
            message="bot was blocked",
        )

        await self.scheduler.process_due_deliveries()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.TERMINAL.value)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIn("TelegramForbiddenError", delivery.last_error or "")
        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertFalse(user.notifications_enabled)
        self.assertEqual(user.notifications_disabled_reason, "telegram_forbidden")
        self.assertEqual(self.aware(user.notifications_disabled_at), self.now)

    async def test_telegram_not_found_disables_notifications_without_removing_user(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = TelegramNotFound(
            method=SendMessage(chat_id=10, text="test"),
            message="user not found",
        )

        await self.scheduler.process_due_deliveries()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.TERMINAL.value)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertIn("TelegramNotFound", delivery.last_error or "")
        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertFalse(user.notifications_enabled)
        self.assertEqual(user.notifications_disabled_reason, "telegram_not_found")
        self.assertEqual(self.aware(user.notifications_disabled_at), self.now)

    async def test_group_change_telegram_error_disables_only_failed_recipient(self) -> None:
        await self.add_users((10, "3.2"), (20, "3.2"))
        await self.seed_delivery(event_id=1, chat_id=10, add_user=False)
        await self.seed_delivery(event_id=2, chat_id=20, add_user=False)

        async def send(chat_id: int, *_args: object, **_kwargs: object) -> object:
            if chat_id == 10:
                raise TelegramForbiddenError(
                    method=SendMessage(chat_id=chat_id, text="test"),
                    message="bot was blocked",
                )
            return object()

        self.send_message_mock.side_effect = send

        await self.scheduler._notify_group_change("3.2", "4.1")

        failed_user = await self.user(10)
        healthy_user = await self.user(20)
        self.assertIsNotNone(failed_user)
        self.assertIsNotNone(healthy_user)
        assert failed_user is not None
        assert healthy_user is not None
        self.assertFalse(failed_user.notifications_enabled)
        self.assertEqual(failed_user.notifications_disabled_reason, "telegram_forbidden")
        self.assertTrue(healthy_user.notifications_enabled)
        self.assertIsNone(healthy_user.notifications_disabled_reason)

        rows = {row.chat_id: row for row in await self.deliveries()}
        self.assertEqual(rows[10].status, DeliveryStatus.TERMINAL.value)
        self.assertIsNone(rows[10].next_attempt_at)
        self.assertEqual(rows[20].status, DeliveryStatus.PENDING.value)

    async def test_inactive_user_receives_no_new_delivery(self) -> None:
        await self.add_users((10, "3.2"), (20, "3.2"))
        async with self.session() as session, session.begin():
            user = await session.scalar(select(User).where(User.chat_id == 20))
            assert user is not None
            user.notifications_enabled = False
        self.fetch_schedule_mock.return_value = self.response(self.event(1))

        self.assertEqual(await self.scheduler.discover_events(), 1)

        self.assertEqual([delivery.chat_id for delivery in await self.deliveries()], [10])

    async def test_stale_user_snapshot_cannot_create_delivery_after_disable(self) -> None:
        await self.add_users((10, "3.2"), (20, "3.2"))
        stale_users = await self.scheduler._load_users()
        self.assertEqual({user.chat_id for user in stale_users}, {10, 20})
        prepared = self.prepared_event("race-event")

        async with self.session() as session, session.begin():
            user = await session.scalar(select(User).where(User.chat_id == 10))
            assert user is not None
            user.notifications_enabled = False
            user.notifications_disabled_reason = "telegram_forbidden"

        result = await self.scheduler.ingestion.persist_event(
            prepared,
            stale_users,
            self.now,
            21005,
            "3.2",
        )

        self.assertIs(result, EventPersistenceResult.CREATED)
        self.assertEqual([event.event_id for event in await self.events()], ["race-event"])
        self.assertEqual([delivery.chat_id for delivery in await self.deliveries()], [20])

    async def test_stale_delivery_terminal_failure_does_not_disable_user(self) -> None:
        await self.seed_delivery()
        attempt = await self.scheduler._load_due_delivery(1, self.now)
        self.assertIsNotNone(attempt)
        assert attempt is not None
        async with self.session() as session, session.begin():
            await session.execute(
                delete(NotificationDelivery).where(NotificationDelivery.id == attempt.id)
            )
            session.add(
                NotificationDelivery(
                    event_id=attempt.event_id,
                    chat_id=attempt.chat_id,
                    recipient_group="3.2",
                    event_date=self.event_date.isoformat(),
                    message="replacement",
                    status=DeliveryStatus.PENDING.value,
                    attempt_count=0,
                    next_attempt_at=None,
                    created_at=self.now,
                    updated_at=self.now,
                    sent_at=None,
                    last_error=None,
                )
            )

        await self.scheduler._record_terminal_failure(
            attempt,
            TelegramForbiddenError(
                method=SendMessage(chat_id=attempt.chat_id, text="test"),
                message="bot was blocked",
            ),
            self.now,
        )

        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertTrue(user.notifications_enabled)
        self.assertIsNone(user.notifications_disabled_reason)
        replacement = (await self.deliveries())[0]
        self.assertEqual(replacement.message, "replacement")
        self.assertEqual(replacement.status, DeliveryStatus.PENDING.value)

    async def test_retry_after_does_not_disable_user(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = TelegramRetryAfter(
            method=SendMessage(chat_id=10, text="test"),
            message="rate limited",
            retry_after=37,
        )

        await self.scheduler.process_due_deliveries()

        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertTrue(user.notifications_enabled)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)

    async def test_transient_telegram_api_error_does_not_disable_user(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = self.telegram_network_error("temporary")

        await self.scheduler.process_due_deliveries()

        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertTrue(user.notifications_enabled)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 1)

    async def test_client_decode_error_does_not_disable_user(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = ClientDecodeError(
            "decode failed",
            ValueError("bad payload"),
            {"unexpected": "data"},
        )

        await self.scheduler.process_due_deliveries()

        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertTrue(user.notifications_enabled)
        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 1)

    async def test_terminal_failure_for_one_user_does_not_block_other_user(self) -> None:
        await self.seed_delivery(event_id=1, chat_id=10)
        await self.seed_delivery(event_id=2, chat_id=20)

        async def send(chat_id: int, *_args: object, **_kwargs: object) -> object:
            if chat_id == 10:
                raise TelegramForbiddenError(
                    method=SendMessage(chat_id=chat_id, text="test"),
                    message="bot was blocked",
                )
            return object()

        self.send_message_mock.side_effect = send

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)

        rows = {row.chat_id: row for row in await self.deliveries()}
        self.assertEqual(rows[10].status, DeliveryStatus.TERMINAL.value)
        self.assertEqual(rows[20].status, DeliveryStatus.SENT.value)

    async def test_terminal_failure_terminates_all_pending_deliveries_for_the_chat(self) -> None:
        await self.seed_delivery(event_id=1, chat_id=10)
        await self.seed_delivery(event_id=2, chat_id=10, add_user=False)
        self.send_message_mock.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=10, text="test"),
            message="bot was blocked",
        )

        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)

        deliveries = await self.deliveries()
        self.assertEqual(
            {delivery.status for delivery in deliveries}, {DeliveryStatus.TERMINAL.value}
        )
        self.assertTrue(all(delivery.next_attempt_at is None for delivery in deliveries))
        self.assertTrue(all(delivery.last_error for delivery in deliveries))

        self.send_message_mock.reset_mock()
        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        self.send_message_mock.assert_not_awaited()

    async def test_disable_notifications_preserves_sent_and_exhausted_deliveries(self) -> None:
        await self.seed_delivery(event_id=1, chat_id=10)
        await self.seed_delivery(
            event_id=2,
            chat_id=10,
            add_user=False,
            status=DeliveryStatus.SENT.value,
        )
        await self.seed_delivery(
            event_id=3,
            chat_id=10,
            add_user=False,
            status=DeliveryStatus.EXHAUSTED.value,
        )
        self.send_message_mock.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=10, text="test"),
            message="bot was blocked",
        )

        await self.scheduler.process_due_deliveries()

        rows = {delivery.event_id: delivery for delivery in await self.deliveries()}
        self.assertEqual(rows["1"].status, DeliveryStatus.TERMINAL.value)
        self.assertEqual(rows["2"].status, DeliveryStatus.SENT.value)
        self.assertEqual(rows["3"].status, DeliveryStatus.EXHAUSTED.value)

    async def test_terminal_failure_transaction_rolls_back_user_and_deliveries(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=10, text="test"),
            message="bot was blocked",
        )

        def fail_commit(_transaction: SessionTransaction) -> None:
            raise OperationalError("COMMIT", {}, Exception("simulated"))

        with (
            patch.object(SessionTransaction, "commit", fail_commit),
            self.assertLogs("src.poweron.scheduler", level="ERROR"),
        ):
            self.assertEqual(await self.scheduler.process_due_deliveries(), 0)

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)
        user = await self.user(10)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertTrue(user.notifications_enabled)
        self.assertIsNone(user.notifications_disabled_reason)

    async def test_arbitrary_bad_request_is_recoverable_not_terminal(self) -> None:
        await self.seed_delivery()
        self.send_message_mock.side_effect = TelegramBadRequest(
            method=SendMessage(chat_id=10, text="test"),
            message="temporary malformed response",
        )

        await self.scheduler.process_due_deliveries()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 1)
        self.assertIsNotNone(delivery.next_attempt_at)
        async with self.session() as session:
            self.assertIsNotNone(
                (await session.execute(select(User).where(User.chat_id == 10))).scalar_one_or_none()
            )

    async def test_cancellation_leaves_delivery_recoverable(self) -> None:
        await self.seed_delivery()
        started = asyncio.Event()

        async def send(*_args: object, **_kwargs: object) -> object:
            started.set()
            await asyncio.Event().wait()
            return object()

        self.send_message_mock.side_effect = send
        task = asyncio.create_task(self.scheduler.process_due_deliveries())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.PENDING.value)
        self.assertEqual(delivery.attempt_count, 0)

    async def test_null_next_attempt_is_immediately_due(self) -> None:
        await self.seed_delivery(next_attempt_at=None)

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        self.send_message_mock.assert_awaited_once()

    async def test_future_next_attempt_is_not_due(self) -> None:
        await self.seed_delivery(next_attempt_at=self.now + timedelta(minutes=1))

        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        self.send_message_mock.assert_not_awaited()

    async def test_restart_resumes_pending_delivery(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(self.event(1))
        await self.scheduler.discover_events()

        restarted_bot, restarted_send_message = self.mocked_bot()
        restarted = ScheduleScheduler(
            restarted_bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )

        self.assertEqual(await restarted.process_due_deliveries(), 1)
        restarted_send_message.assert_awaited_once()
        self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.SENT.value)

    async def test_run_processes_pending_before_discovering_new_events(self) -> None:
        await self.seed_delivery()

        async def fetch(_group: str) -> ScheduleFetchResult:
            self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.SENT.value)
            raise asyncio.CancelledError

        self.fetch_schedule_mock.side_effect = fetch

        with self.assertRaises(asyncio.CancelledError):
            await self.scheduler.run()
        self.send_message_mock.assert_awaited_once()

    async def test_run_retries_transient_identity_read_before_any_phase(self) -> None:
        delivery = AsyncMock(return_value=0)
        discovery = AsyncMock(side_effect=asyncio.CancelledError)

        async def controlled_wait(_delay: float) -> None:
            delivery.assert_not_awaited()
            discovery.assert_not_awaited()

        self.ensure_source_identity_mock.side_effect = [
            OperationalError("identity read", {}, Exception("simulated")),
            None,
        ]
        self.scheduler.sleep = AsyncMock(side_effect=controlled_wait)

        with (
            patch.object(self.scheduler, "process_due_deliveries", delivery),
            patch.object(self.scheduler, "discover_events", discovery),
            self.assertLogs("src.poweron.scheduler", level="ERROR") as logs,
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.run()

        self.assertEqual(self.ensure_source_identity_mock.await_count, 2)
        self.scheduler.sleep.assert_awaited_once()
        wait_args = self.scheduler.sleep.await_args
        assert wait_args is not None
        self.assertAlmostEqual(
            wait_args.args[0],
            self.scheduler.retry_interval,
            delta=0.01,
        )
        delivery.assert_awaited_once_with()
        discovery.assert_awaited_once_with()
        self.assertIn("source identity check failed", "\n".join(logs.output))

    async def test_run_treats_source_identity_mismatch_as_fatal(self) -> None:
        delivery = AsyncMock(return_value=0)
        discovery = AsyncMock(return_value=0)
        self.ensure_source_identity_mock.side_effect = SourceIdentityError("city mismatch")

        with (
            patch.object(self.scheduler, "process_due_deliveries", delivery),
            patch.object(self.scheduler, "discover_events", discovery),
            self.assertRaisesRegex(SourceIdentityError, "city mismatch"),
        ):
            await self.scheduler.run()

        delivery.assert_not_awaited()
        discovery.assert_not_awaited()

    async def test_run_retries_interface_identity_failure(self) -> None:
        delivery = AsyncMock(return_value=0)
        discovery = AsyncMock(side_effect=asyncio.CancelledError)
        self.ensure_source_identity_mock.side_effect = [
            InterfaceError("identity connection", {}, Exception("simulated")),
            None,
        ]
        self.scheduler.sleep = AsyncMock(return_value=None)

        with (
            patch.object(self.scheduler, "process_due_deliveries", delivery),
            patch.object(self.scheduler, "discover_events", discovery),
            self.assertLogs("src.poweron.scheduler", level="ERROR"),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.run()

        self.assertEqual(self.ensure_source_identity_mock.await_count, 2)
        self.scheduler.sleep.assert_awaited_once()
        wait_args = self.scheduler.sleep.await_args
        assert wait_args is not None
        self.assertAlmostEqual(
            wait_args.args[0],
            self.scheduler.retry_interval,
            delta=0.01,
        )
        delivery.assert_awaited_once_with()
        discovery.assert_awaited_once_with()

    async def test_run_propagates_nontransient_sqlalchemy_identity_failures(self) -> None:
        failures = (
            InvalidRequestError("invalid request"),
            ArgumentError("invalid argument"),
            PendingRollbackError("pending rollback"),
            IntegrityError("identity", {}, Exception("integrity")),
            ProgrammingError("identity", {}, Exception("programming")),
        )

        for failure in failures:
            with self.subTest(exception=type(failure).__name__):
                delivery = AsyncMock(return_value=0)
                discovery = AsyncMock(return_value=0)
                self.ensure_source_identity_mock.reset_mock(side_effect=True)
                self.ensure_source_identity_mock.side_effect = failure

                with (
                    patch.object(self.scheduler, "process_due_deliveries", delivery),
                    patch.object(self.scheduler, "discover_events", discovery),
                    self.assertRaises(type(failure)),
                ):
                    await self.scheduler.run()

                delivery.assert_not_awaited()
                discovery.assert_not_awaited()

    async def test_run_propagates_identity_check_cancellation_before_any_phase(self) -> None:
        delivery = AsyncMock(return_value=0)
        discovery = AsyncMock(return_value=0)
        self.ensure_source_identity_mock.side_effect = asyncio.CancelledError

        with (
            patch.object(self.scheduler, "process_due_deliveries", delivery),
            patch.object(self.scheduler, "discover_events", discovery),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.run()

        delivery.assert_not_awaited()
        discovery.assert_not_awaited()

    async def test_group_unavailability_still_processes_existing_pending_delivery(self) -> None:
        await self.seed_delivery()
        self.ensure_group_mock.return_value = None
        self.scheduler.sleep = AsyncMock(side_effect=asyncio.CancelledError)

        with self.assertRaises(asyncio.CancelledError):
            await self.scheduler.run()

        self.send_message_mock.assert_awaited_once()
        self.fetch_schedule_mock.assert_not_awaited()
        self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.SENT.value)

    async def test_transient_startup_refresh_waits_before_retry_and_preserves_delivery(
        self,
    ) -> None:
        await self.seed_delivery()
        wait_started = asyncio.Event()
        release_wait = asyncio.Event()
        discovery = AsyncMock(side_effect=asyncio.CancelledError)
        self.ensure_group_mock.side_effect = [
            OperationalError("group state", {}, Exception("simulated")),
            GroupRefreshResult(group="3.2", previous_group="3.2"),
        ]

        async def controlled_wait(delay: float) -> None:
            self.assertAlmostEqual(
                delay,
                self.scheduler.retry_interval,
                delta=0.01,
            )
            wait_started.set()
            await release_wait.wait()

        self.scheduler.sleep = controlled_wait
        with (
            patch.object(self.scheduler, "discover_events", discovery),
            self.assertLogs("src.poweron.scheduler", level="ERROR") as logs,
        ):
            task = asyncio.create_task(self.scheduler.run())
            await wait_started.wait()
            self.assertEqual(self.ensure_group_mock.await_count, 1)
            self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.SENT.value)
            discovery.assert_not_awaited()
            release_wait.set()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(self.ensure_group_mock.await_count, 2)
        discovery.assert_awaited_once_with()
        self.assertIn("Startup group refresh failed", "\n".join(logs.output))

    async def test_run_uses_retry_interval_for_startup_and_poll_interval_for_main_loop(
        self,
    ) -> None:
        scan = AsyncMock(return_value=0)
        discovery = AsyncMock(return_value=0)
        delays: list[float] = []

        async def controlled_sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 2:
                raise asyncio.CancelledError

        self.ensure_group_mock.side_effect = [
            OperationalError("group state", {}, Exception("simulated")),
            GroupRefreshResult(group="3.2", previous_group="3.2"),
        ]
        with (
            patch.object(self.scheduler, "process_due_deliveries", scan),
            patch.object(self.scheduler, "discover_events", discovery),
            patch.object(self.scheduler, "sleep", controlled_sleep),
            self.assertLogs("src.poweron.scheduler", level="ERROR"),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.run()

        self.assertEqual(len(delays), 2)
        self.assertAlmostEqual(
            delays[0],
            self.scheduler.retry_interval,
            delta=0.01,
        )
        self.assertAlmostEqual(
            delays[1],
            self.scheduler.poll_interval,
            delta=0.01,
        )
        self.assertEqual(scan.await_count, 2)
        discovery.assert_awaited_once_with()

    async def test_cancellation_during_startup_retry_wait_propagates(self) -> None:
        wait_started = asyncio.Event()
        self.ensure_group_mock.side_effect = OperationalError(
            "group state", {}, Exception("simulated")
        )

        async def controlled_wait(_delay: float) -> None:
            wait_started.set()
            await asyncio.Event().wait()

        self.scheduler.sleep = controlled_wait
        with self.assertLogs("src.poweron.scheduler", level="ERROR"):
            task = asyncio.create_task(self.scheduler.run())
            await wait_started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=0.2)

        self.assertEqual(self.ensure_group_mock.await_count, 1)

    async def test_fatal_startup_phase_failures_escape_before_later_phases(self) -> None:
        failures = (
            IntegrityError("startup", {}, Exception("integrity")),
            ProgrammingError("startup", {}, Exception("programming")),
            InvalidRequestError("invalid request"),
            ArgumentError("invalid argument"),
            PendingRollbackError("pending rollback"),
            RuntimeError("unexpected local failure"),
        )

        for failure in failures:
            with self.subTest(exception=type(failure).__name__):
                delivery = AsyncMock(return_value=0)
                discovery = AsyncMock(return_value=0)
                self.ensure_group_mock.reset_mock(side_effect=True)
                self.ensure_group_mock.side_effect = failure

                with (
                    patch.object(self.scheduler, "process_due_deliveries", delivery),
                    patch.object(self.scheduler, "discover_events", discovery),
                    self.assertRaises(type(failure)),
                ):
                    await self.scheduler.run()

                delivery.assert_not_awaited()
                discovery.assert_not_awaited()

    async def test_startup_scan_failure_is_retried_without_stopping_scheduler(self) -> None:
        scan = AsyncMock(
            side_effect=[
                OperationalError("due scan", {}, Exception("simulated")),
                None,
                None,
            ]
        )
        discovery = AsyncMock(return_value=0)
        controlled_sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])

        with (
            patch.object(self.scheduler, "process_due_deliveries", scan),
            patch.object(self.scheduler, "discover_events", discovery),
            patch.object(self.scheduler, "sleep", controlled_sleep),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.run()

        self.assertEqual(scan.await_count, 3)
        self.assertEqual(discovery.await_count, 2)

    async def test_post_discovery_scan_failure_does_not_stop_scheduler(self) -> None:
        scan = AsyncMock(
            side_effect=[
                None,
                OperationalError("due scan", {}, Exception("simulated")),
                None,
            ]
        )
        discovery = AsyncMock(return_value=0)
        controlled_sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])

        with (
            patch.object(self.scheduler, "process_due_deliveries", scan),
            patch.object(self.scheduler, "discover_events", discovery),
            patch.object(self.scheduler, "sleep", controlled_sleep),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.run()

        self.assertEqual(scan.await_count, 3)
        self.assertEqual(discovery.await_count, 2)

    async def test_unexpected_discovery_failure_is_fatal(self) -> None:
        scan = AsyncMock(return_value=0)
        discovery = AsyncMock(side_effect=RuntimeError("bad payload"))
        controlled_sleep = AsyncMock()

        with (
            patch.object(self.scheduler, "process_due_deliveries", scan),
            patch.object(self.scheduler, "discover_events", discovery),
            patch.object(self.scheduler, "sleep", controlled_sleep),
            self.assertRaisesRegex(RuntimeError, "bad payload"),
        ):
            await self.scheduler.run()

        discovery.assert_awaited_once_with()
        scan.assert_awaited_once_with()
        controlled_sleep.assert_not_awaited()

    async def test_run_propagates_cancellation_from_active_phase_promptly(self) -> None:
        started = asyncio.Event()

        async def discovery() -> int:
            started.set()
            await asyncio.Event().wait()
            return 0

        with (
            patch.object(self.scheduler, "process_due_deliveries", AsyncMock(return_value=0)),
            patch.object(self.scheduler, "discover_events", side_effect=discovery),
        ):
            task = asyncio.create_task(self.scheduler.run())
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=0.2)

    async def test_already_sent_delivery_is_not_resent(self) -> None:
        await self.seed_delivery(status=DeliveryStatus.SENT.value)

        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        self.send_message_mock.assert_not_awaited()

    async def test_pending_delivery_for_disabled_user_is_not_sent_and_becomes_terminal(
        self,
    ) -> None:
        await self.seed_delivery()
        async with self.session() as session, session.begin():
            user = await session.scalar(select(User).where(User.chat_id == 10))
            assert user is not None
            user.notifications_enabled = False
            user.notifications_disabled_reason = "telegram_forbidden"

        self.assertIsNone(await self.scheduler._load_due_delivery(1, self.now))
        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        self.send_message_mock.assert_not_awaited()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.TERMINAL.value)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertEqual(delivery.last_error, "notifications_disabled")

    async def test_pending_delivery_for_missing_user_is_not_sent_and_becomes_terminal(
        self,
    ) -> None:
        await self.seed_delivery(add_user=False)
        self.assertIsNone(await self.user(10))

        self.assertIsNone(await self.scheduler._load_due_delivery(1, self.now))
        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        self.send_message_mock.assert_not_awaited()

        delivery = (await self.deliveries())[0]
        self.assertEqual(delivery.status, DeliveryStatus.TERMINAL.value)
        self.assertIsNone(delivery.next_attempt_at)
        self.assertEqual(delivery.last_error, "notifications_disabled")

    async def test_crash_after_telegram_success_before_commit_can_duplicate(self) -> None:
        await self.seed_delivery()
        with (
            patch.object(
                self.scheduler,
                "_record_success",
                new=AsyncMock(side_effect=asyncio.CancelledError),
            ),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.scheduler.process_due_deliveries()

        self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.PENDING.value)
        restarted_bot, restarted_send_message = self.mocked_bot()
        restarted = ScheduleScheduler(
            restarted_bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )
        await restarted.process_due_deliveries()
        self.assertEqual(self.send_message_mock.await_count, 1)
        self.assertEqual(restarted_send_message.await_count, 1)

    async def test_no_database_transaction_is_open_during_telegram_io(self) -> None:
        await self.seed_delivery()
        opened_sessions: list[AsyncSession] = []
        original_call = async_sessionmaker.__call__

        def tracked_session(factory: async_sessionmaker[AsyncSession]) -> AsyncSession:
            session = original_call(factory)
            opened_sessions.append(session)
            return session

        scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )

        async def send(*_args: object, **_kwargs: object) -> object:
            self.assertTrue(opened_sessions)
            self.assertTrue(all(not session.in_transaction() for session in opened_sessions))
            return object()

        self.send_message_mock.side_effect = send

        with patch.object(async_sessionmaker, "__call__", tracked_session):
            await scheduler.process_due_deliveries()

    async def test_overlapping_delivery_loops_do_not_deliberately_send_twice(self) -> None:
        await self.seed_delivery()
        release = asyncio.Event()

        async def send(*_args: object, **_kwargs: object) -> object:
            release.set()
            await asyncio.sleep(0)
            return object()

        self.send_message_mock.side_effect = send
        first = asyncio.create_task(self.scheduler.process_due_deliveries())
        await release.wait()
        second = asyncio.create_task(self.scheduler.process_due_deliveries())
        await asyncio.gather(first, second)

        self.assertEqual(self.send_message_mock.await_count, 1)

    async def test_group_change_clears_stale_data_notifies_users_and_persists_new_schedule(
        self,
    ) -> None:
        await self.add_users((10, "3.2"), (20, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}})
        )
        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(len(await self.deliveries()), 2)
        self.assertEqual({d.recipient_group for d in await self.deliveries()}, {"3.2"})
        self.assertEqual({c.group for c in await self.caches()}, {"3.2"})

        await self.set_authoritative_group("4.1")
        self.ensure_group_mock.return_value = GroupRefreshResult(group="4.1", previous_group="3.2")
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"4.1": {"00:00": "1"}})
        )

        persisted = await self.scheduler.discover_events()
        self.assertEqual(persisted, 1)

        self.assertEqual(self.send_message_mock.await_count, 2)
        sent_texts = [call.args[1] for call in self.send_message_mock.await_args_list]
        for text in sent_texts:
            self.assertIn("Ваша група змінилась", text)
            self.assertIn("3.2", text)
            self.assertIn("4.1", text)

        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 2)
        self.assertEqual({d.recipient_group for d in deliveries}, {"4.1"})
        self.assertEqual({d.chat_id for d in deliveries}, {10, 20})

        caches = await self.caches()
        self.assertEqual(len(caches), 1)
        self.assertEqual(caches[0].group, "4.1")
        self.assertEqual(json.loads(caches[0].times_json), {"00:00": "1"})

    async def test_main_to_subgroup_transition_replaces_deliveries_without_duplicates(
        self,
    ) -> None:
        await self.add_users((10, "4.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(
                LIVE_SUBGROUP_EVENT_ID,
                {"4.2": {"00:00": "0"}},
                date_graph=LIVE_SUBGROUP_DATE_GRAPH,
            ),
            dates=frozenset((LIVE_SUBGROUP_EVENT_DATE,)),
        )
        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        self.assertEqual({d.recipient_group for d in await self.deliveries()}, {"4.2"})
        self.assertEqual({c.group for c in await self.caches()}, {"4.2"})
        sends_before_transition = self.send_message_mock.await_count

        await self.set_authoritative_group(LIVE_SUBGROUP)
        self.ensure_group_mock.return_value = GroupRefreshResult(
            group=LIVE_SUBGROUP,
            previous_group="4.2",
        )
        self.fetch_schedule_mock.return_value = ScheduleFetchResult(
            ScheduleResponse.model_validate(live_subgroup_collection()),
            frozenset((LIVE_SUBGROUP_EVENT_DATE,)),
        )

        self.assertEqual(await self.scheduler.discover_events(), 1)

        group_change_messages = [
            call
            for call in self.send_message_mock.await_args_list
            if "Ваша група змінилась" in call.args[1]
        ]
        self.assertEqual(len(group_change_messages), 1)
        self.assertIn("4.2", group_change_messages[0].args[1])
        self.assertIn(LIVE_SUBGROUP, group_change_messages[0].args[1])

        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].recipient_group, LIVE_SUBGROUP)
        self.assertEqual(deliveries[0].event_id, str(LIVE_SUBGROUP_EVENT_ID))
        self.assertEqual(deliveries[0].status, DeliveryStatus.PENDING.value)
        self.assertEqual({c.group for c in await self.caches()}, {LIVE_SUBGROUP})

        self.assertEqual(await self.scheduler.process_due_deliveries(), 1)
        self.assertEqual(self.send_message_mock.await_count, sends_before_transition + 2)
        schedule_messages = [
            call
            for call in self.send_message_mock.await_args_list
            if "ОПУБЛІКОВАНО ОНОВЛЕННЯ" in call.args[1]
        ]
        self.assertEqual(len(schedule_messages), 2)
        self.assertIn(f"Група: **{LIVE_SUBGROUP}**", schedule_messages[-1].args[1])

        self.ensure_group_mock.return_value = GroupRefreshResult(
            group=LIVE_SUBGROUP,
            previous_group=LIVE_SUBGROUP,
        )
        self.assertEqual(await self.scheduler.discover_events(), 0)
        self.assertEqual(await self.scheduler.process_due_deliveries(), 0)
        self.assertEqual(self.send_message_mock.await_count, sends_before_transition + 2)

    async def test_group_change_detected_via_database_stale_deliveries(self) -> None:
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "0"}})
        )
        self.assertEqual(await self.scheduler.discover_events(), 1)
        self.assertEqual(len(await self.deliveries()), 1)

        await self.set_authoritative_group("4.1")
        self.ensure_group_mock.return_value = GroupRefreshResult(group="4.1", previous_group="3.2")
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"4.1": {"00:00": "1"}})
        )

        persisted = await self.scheduler.discover_events()
        self.assertEqual(persisted, 1)

        self.assertEqual(self.send_message_mock.await_count, 1)
        assert self.send_message_mock.await_args is not None
        self.assertIn("Ваша група змінилась", self.send_message_mock.await_args[0][1])

        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].recipient_group, "4.1")

    async def test_handler_resolved_group_change_is_delivered_exactly_once_by_scheduler(
        self,
    ) -> None:
        await self.add_users((10, "3.2"))
        resolver = self.real_resolver_returning("4.1")
        service = PowerService(resolver=resolver)
        fetch = AsyncMock(return_value=self.response(self.event(1, {"4.1": {"00:00": "1"}})))
        scheduler = ScheduleScheduler(
            self.bot,
            service=service,
            session_factory=self.session,
            clock=lambda: self.now,
        )
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=10),
            answer=AsyncMock(),
        )

        with (
            patch.object(service, "fetch_schedule", fetch),
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=service),
        ):
            await handlers.cmd_start(message)
            self.assertIn("4.1", message.answer.await_args.args[0])

            self.assertEqual(await scheduler.discover_events(), 1)
            group_change_messages = [
                call
                for call in self.send_message_mock.await_args_list
                if "Ваша група змінилась" in call.args[1]
            ]
            self.assertEqual(len(group_change_messages), 1)
            self.assertIn("3.2", group_change_messages[0].args[1])
            self.assertIn("4.1", group_change_messages[0].args[1])

            deliveries = await self.deliveries()
            self.assertEqual(len(deliveries), 1)
            self.assertEqual(deliveries[0].recipient_group, "4.1")
            self.assertEqual(deliveries[0].status, DeliveryStatus.PENDING.value)

            self.assertEqual(await scheduler.process_due_deliveries(), 1)
            self.assertEqual(self.send_message_mock.await_count, 2)
            self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.SENT.value)
            schedule_messages = [
                call
                for call in self.send_message_mock.await_args_list
                if "ОПУБЛІКОВАНО ОНОВЛЕННЯ" in call.args[1]
            ]
            self.assertEqual(len(schedule_messages), 1)

            self.assertEqual(await scheduler.discover_events(), 0)
            self.assertEqual(self.send_message_mock.await_count, 2)

    async def test_wait_for_wakeup_or_timeout_reports_an_existing_signal(self) -> None:
        self.scheduler.sleep = AsyncMock(return_value=None)
        self.scheduler.delivery_wakeup.set()

        woke_up = await self.scheduler._wait_for_wakeup_or_timeout(30)

        self.assertTrue(woke_up)
        self.assertTrue(self.scheduler.delivery_wakeup.is_set())

    async def test_wait_for_wakeup_or_timeout_reports_a_timeout(self) -> None:
        self.scheduler.sleep = AsyncMock(return_value=None)
        self.scheduler.delivery_wakeup.clear()

        woke_up = await self.scheduler._wait_for_wakeup_or_timeout(30)

        self.assertFalse(woke_up)
        self.assertFalse(self.scheduler.delivery_wakeup.is_set())

    async def test_wait_for_wakeup_or_timeout_cleans_up_after_timeout(self) -> None:
        self.scheduler.sleep = AsyncMock(return_value=None)
        self.scheduler.delivery_wakeup.clear()
        pending_before = asyncio.all_tasks()

        woke_up = await self.scheduler._wait_for_wakeup_or_timeout(30)

        self.assertFalse(woke_up)
        self.assertEqual(asyncio.all_tasks() - pending_before, set())

    async def test_wait_for_wakeup_or_timeout_cleans_up_after_wakeup(self) -> None:
        async def wait_forever(_timeout: float) -> None:
            await asyncio.Event().wait()

        self.scheduler.sleep = wait_forever
        self.scheduler.delivery_wakeup.set()
        pending_before = asyncio.all_tasks()

        woke_up = await self.scheduler._wait_for_wakeup_or_timeout(30)

        self.assertTrue(woke_up)
        self.assertEqual(asyncio.all_tasks() - pending_before, set())

    async def test_wait_for_wakeup_or_timeout_cleans_up_after_cancellation(self) -> None:
        started = asyncio.Event()

        async def wait_forever(_timeout: float) -> None:
            started.set()
            await asyncio.Event().wait()

        self.scheduler.sleep = wait_forever
        self.scheduler.delivery_wakeup.clear()
        pending_before = asyncio.all_tasks()
        task = asyncio.create_task(self.scheduler._wait_for_wakeup_or_timeout(30))
        await started.wait()
        child_tasks = asyncio.all_tasks() - pending_before - {task}
        self.assertTrue(child_tasks)
        self.assertTrue(any(not child.done() for child in child_tasks))

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertTrue(all(child.done() for child in child_tasks))
        self.assertEqual(asyncio.all_tasks() - pending_before, set())

    async def test_poll_interval_keeps_absolute_deadline_across_wakeups(self) -> None:
        self.scheduler.poll_interval = 10
        current = [100.0]
        fake_loop = SimpleNamespace(time=lambda: current[0])
        remaining: list[float] = []
        scan = AsyncMock(return_value=0)

        async def wake_up(timeout_seconds: float) -> bool:
            remaining.append(timeout_seconds)
            current[0] += 4
            return len(remaining) < 3

        with (
            patch.object(scheduler_module.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(
                self.scheduler,
                "_wait_for_wakeup_or_timeout",
                side_effect=wake_up,
            ),
            patch.object(self.scheduler, "process_due_deliveries", scan),
        ):
            await self.scheduler._wait_for_poll_interval()

        self.assertEqual(remaining, [10, 6, 2])
        self.assertEqual(scan.await_count, 2)

    async def test_retry_wait_keeps_absolute_deadline_across_wakeups(self) -> None:
        self.scheduler.retry_interval = 60
        current = [100.0]
        fake_loop = SimpleNamespace(time=lambda: current[0])
        remaining: list[float] = []
        scan = AsyncMock(return_value=True)

        async def wake_up(timeout_seconds: float) -> bool:
            remaining.append(timeout_seconds)
            current[0] += 20
            return len(remaining) < 3

        with (
            patch.object(scheduler_module.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(
                self.scheduler,
                "_wait_for_wakeup_or_timeout",
                side_effect=wake_up,
            ),
            patch.object(self.scheduler, "_scan_due_deliveries", scan),
        ):
            await self.scheduler._wait_for_retry_or_wakeup("Retry wakeup delivery scan")

        self.assertEqual(remaining, [60, 40, 20])
        self.assertEqual(scan.await_count, 2)

    async def test_poll_interval_rescans_when_a_signal_arrives_during_a_scan(self) -> None:
        self.scheduler.poll_interval = 10
        self.scheduler.sleep = AsyncMock(return_value=None)
        self.scheduler.delivery_wakeup.set()
        scans: list[bool] = []

        async def process_due_deliveries() -> int:
            scans.append(True)
            if len(scans) == 1:
                self.scheduler.delivery_wakeup.set()
            return 0

        with patch.object(
            self.scheduler,
            "process_due_deliveries",
            side_effect=process_due_deliveries,
        ):
            await self.scheduler._wait_for_poll_interval()

        self.assertEqual(len(scans), 2)
        self.assertFalse(self.scheduler.delivery_wakeup.is_set())

    async def test_ingestion_callback_wakes_the_outbox_and_sends_new_delivery(self) -> None:
        wakeup = asyncio.Event()
        ingestion = ScheduleIngestionService(
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
            on_deliveries_created=wakeup.set,
        )
        scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
            ingestion=ingestion,
            delivery_wakeup=wakeup,
        )
        scheduler.poll_interval = 10
        scheduler.sleep = AsyncMock(return_value=None)
        await self.add_users((10, "3.2"))
        self.fetch_schedule_mock.return_value = self.response(
            self.event(1, {"3.2": {"00:00": "1"}})
        )

        result = await ingestion.fetch_and_ingest(group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "persisted")
        self.assertTrue(wakeup.is_set())
        self.assertEqual((await self.deliveries())[0].status, DeliveryStatus.PENDING.value)

        await scheduler._wait_for_poll_interval()

        self.assertFalse(wakeup.is_set())
        deliveries = await self.deliveries()
        self.assertEqual(deliveries[0].status, DeliveryStatus.SENT.value)
        self.send_message_mock.assert_awaited_once()
