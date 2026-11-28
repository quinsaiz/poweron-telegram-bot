from __future__ import annotations

import asyncio
import importlib
import json
import os
import tempfile
import time
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

with patch.dict(
    os.environ,
    {
        "BOT_TOKEN": "123:test-only-token",
        "POWERON_CITY_ID": "21005",
        "POWERON_API_URL": "https://api-poweron.toe.com.ua/api",
    },
):
    from src.database.engine import configure_sqlite_foreign_keys
    from src.database.models import (
        Base,
        NotificationDelivery,
        PowerOnSourceState,
        ProcessedScheduleEvent,
        ScheduleCache,
        User,
    )
    from src.poweron import service as service_module
    from src.poweron.groups import GroupRefreshResult, PowerOnGroupResolver
    from src.poweron.scheduler import DeliveryStatus, ScheduleScheduler
    from src.poweron.schemas import ScheduleResponse
    from src.poweron.service import PowerService, ScheduleFetchResult

if TYPE_CHECKING:
    from src.poweron.ingestion import IngestionResult


def require_ingestion_module() -> object:
    try:
        return importlib.import_module("src.poweron.ingestion")
    except ModuleNotFoundError as error:
        if error.name == "src.poweron.ingestion":
            pytest.xfail(
                "Phase 1 target: src.poweron.ingestion.ScheduleIngestionService is not implemented"
            )
        raise


class ScheduleIngestionTargetTests(unittest.IsolatedAsyncioTestCase):
    event_date = date(2026, 9, 22)
    date_graph = "2026-09-22T00:00:00+03:00"

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "ingestion-target.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.path}",
            poolclass=NullPool,
        )
        configure_sqlite_foreign_keys(self.engine)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        self.now = datetime(2026, 9, 22, 9, 0, tzinfo=UTC)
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
        self.resolver = PowerOnGroupResolver(session_factory=self.session)
        self.ensure_group_mock = AsyncMock(
            return_value=GroupRefreshResult(group="3.2", previous_group="3.2")
        )
        group_patch = patch.object(self.resolver, "ensure_group", self.ensure_group_mock)
        group_patch.start()
        self.addCleanup(group_patch.stop)
        self.service = PowerService(resolver=self.resolver)
        self.fetch_schedule_mock = AsyncMock()
        fetch_patch = patch.object(self.service, "fetch_schedule", self.fetch_schedule_mock)
        fetch_patch.start()
        self.addCleanup(fetch_patch.stop)
        session_patch = patch.object(service_module, "async_session", self.session)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        self.bot = SimpleNamespace(send_message=AsyncMock())

    def make_ingestion(self, *, lock_timeout: float = 5.0) -> object:
        module = require_ingestion_module()
        return module.ScheduleIngestionService(
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
            lock_timeout=lock_timeout,
        )

    def response(
        self,
        *events: dict[str, object],
        dates: frozenset[date] | None = None,
    ) -> ScheduleFetchResult:
        schedule = ScheduleResponse.model_validate({"hydra:member": list(events)})
        return ScheduleFetchResult(schedule, dates or frozenset((self.event_date,)))

    def event(
        self,
        event_id: int | str,
        groups: dict[str, dict[str, str]] | None = None,
        *,
        date_graph: str | None = None,
    ) -> dict[str, object]:
        return {
            "id": event_id,
            "dateGraph": date_graph or self.date_graph,
            "dataJson": {
                group: {"times": times}
                for group, times in (groups or {"3.2": {"00:00": "0"}}).items()
            },
        }

    async def add_users(self, *chat_ids: int) -> None:
        async with self.session() as session, session.begin():
            session.add_all(User(chat_id=chat_id) for chat_id in chat_ids)

    async def set_authority(self, group: str) -> None:
        async with self.session() as session, session.begin():
            state = await session.get(PowerOnSourceState, 1)
            assert state is not None
            state.group = group

    async def seed_cache(self, times: dict[str, str], *, age_minutes: int = 31) -> None:
        async with self.session() as session, session.begin():
            session.add(
                ScheduleCache(
                    date_graph=self.event_date.isoformat(),
                    group="3.2",
                    times_json=json.dumps(times),
                    updated_at=self.now - timedelta(minutes=age_minutes),
                )
            )

    async def seed_delivery(self, *, event_id: str = "1", chat_id: int = 10) -> None:
        async with self.session() as session, session.begin():
            if await session.get(ProcessedScheduleEvent, event_id) is None:
                session.add(
                    ProcessedScheduleEvent(
                        event_id=event_id,
                        date_graph=self.date_graph,
                        created_at=self.now,
                    )
                )
                await session.flush()
            session.add(
                NotificationDelivery(
                    event_id=event_id,
                    chat_id=chat_id,
                    recipient_group="3.2",
                    event_date=self.event_date.isoformat(),
                    message="original",
                    status=DeliveryStatus.PENDING.value,
                    attempt_count=0,
                    next_attempt_at=None,
                    created_at=self.now,
                    updated_at=self.now,
                    sent_at=None,
                    last_error=None,
                )
            )

    async def replace_delivery_row(
        self,
        delivery_id: int,
        *,
        message: str = "replacement",
    ) -> NotificationDelivery:
        async with self.session() as session, session.begin():
            await session.execute(
                delete(NotificationDelivery).where(NotificationDelivery.id == delivery_id)
            )
            session.add(
                NotificationDelivery(
                    event_id="1",
                    chat_id=10,
                    recipient_group="3.2",
                    event_date=self.event_date.isoformat(),
                    message=message,
                    status=DeliveryStatus.PENDING.value,
                    attempt_count=0,
                    next_attempt_at=None,
                    created_at=self.now,
                    updated_at=self.now,
                    sent_at=None,
                    last_error=None,
                )
            )
        return (await self.deliveries())[0]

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

    async def caches(self) -> list[ScheduleCache]:
        async with self.session() as session:
            result = await session.execute(
                select(ScheduleCache).order_by(ScheduleCache.date_graph, ScheduleCache.group)
            )
            return list(result.scalars().all())

    async def test_handler_new_event_registers_event_and_deliveries(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10, 20)

        result = await ingestion.ingest(
            self.response(self.event(1)),
            group="3.2",
            city_id=21005,
        )

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual([event.event_id for event in await self.events()], ["1"])
        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 2)
        self.assertEqual({delivery.chat_id for delivery in deliveries}, {10, 20})
        self.assertEqual(len(result.snapshots), 1)

    async def test_unchanged_event_does_not_create_duplicate_deliveries(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch = self.response(self.event(1))

        first = await ingestion.ingest(fetch, group="3.2", city_id=21005)
        second = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(first.status.value, "persisted")
        self.assertEqual(second.status.value, "unchanged")
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_revised_event_replaces_the_delivery_batch(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        await ingestion.ingest(
            self.response(self.event(1, {"3.2": {"00:00": "0"}})),
            group="3.2",
            city_id=21005,
        )
        original_hash = (await self.events())[0].snapshot_hash

        result = await ingestion.ingest(
            self.response(self.event(1, {"3.2": {"00:00": "1"}})),
            group="3.2",
            city_id=21005,
        )

        self.assertEqual(result.status.value, "persisted")
        event = (await self.events())[0]
        self.assertNotEqual(event.snapshot_hash, original_hash)
        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0].status, DeliveryStatus.PENDING.value)
        self.assertEqual(deliveries[0].attempt_count, 0)
        self.assertIn("🔴 Немає світла", deliveries[0].message)

    async def test_identical_contents_under_multiple_ids_are_deduplicated(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch = self.response(
            self.event(1, {"3.2": {"00:00": "0"}}),
            self.event(2, {"3.2": {"00:00": "0"}}),
        )

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual(len(result.snapshots), 1)
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(len(await self.caches()), 1)

    async def test_conflicting_schedules_are_rejected_before_persistence(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch = self.response(
            self.event(1, {"3.2": {"00:00": "0"}}),
            self.event(2, {"3.2": {"00:00": "1"}}),
        )

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "conflict")
        self.assertEqual(result.snapshots, ())
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(await self.caches(), [])

    async def test_scheduler_and_handler_do_not_duplicate_deliveries(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch = self.response(self.event(1))
        self.fetch_schedule_mock.return_value = fetch
        scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )
        self.assertEqual(await scheduler.discover_events(), 1)

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "unchanged")
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_group_authority_change_prevents_stale_writes(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        await self.set_authority("4.1")

        result = await ingestion.ingest(
            self.response(self.event(1)),
            group="3.2",
            city_id=21005,
        )

        self.assertEqual(result.status.value, "stale_authority")
        self.assertEqual(result.snapshots, ())
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(await self.caches(), [])

    async def test_cache_is_not_updated_when_event_persistence_fails(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)

        async def fail_commit(_session: AsyncSession) -> None:
            raise OperationalError("COMMIT", {}, Exception("simulated"))

        with patch.object(AsyncSession, "commit", fail_commit):
            result = await ingestion.ingest(
                self.response(self.event(1)),
                group="3.2",
                city_id=21005,
            )

        self.assertEqual(result.status.value, "persistence_failed")
        self.assertEqual(await self.events(), [])
        self.assertEqual(await self.deliveries(), [])
        self.assertEqual(await self.caches(), [])

    async def test_handler_can_render_fetched_snapshot_after_persistence_failure(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)

        async def fail_commit(_session: AsyncSession) -> None:
            raise OperationalError("COMMIT", {}, Exception("simulated"))

        with patch.object(AsyncSession, "commit", fail_commit):
            result = await ingestion.ingest(
                self.response(self.event(1)),
                group="3.2",
                city_id=21005,
            )

        self.assertEqual(result.status.value, "persistence_failed")
        self.assertEqual(len(result.snapshots), 1)
        usable = result.snapshots[0]
        text = self.service.render_schedule_caption(
            usable.group_times["3.2"],
            "3.2",
            usable.event_date,
            self.now,
            now=self.now,
        )
        self.assertIn("📅 **Графік на 22 вересня**", text)
        self.assertIn("🏘 Група: **3.2**", text)
        self.assertIn("🟢 Є світло", text)

    async def test_concurrent_identical_ingestion_is_serialized_and_idempotent(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch = self.response(self.event(1))
        first_commit_started = asyncio.Event()
        release_first_commit = asyncio.Event()
        second_caller_started = asyncio.Event()
        original_commit = AsyncSession.commit
        commit_calls = 0

        async def gated_commit(session: AsyncSession) -> None:
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                first_commit_started.set()
                await release_first_commit.wait()
            await original_commit(session)

        async def run_second() -> IngestionResult:
            second_caller_started.set()
            return await ingestion.ingest(fetch, group="3.2", city_id=21005)

        with patch.object(AsyncSession, "commit", gated_commit):
            first = asyncio.create_task(ingestion.ingest(fetch, group="3.2", city_id=21005))
            await asyncio.wait_for(first_commit_started.wait(), timeout=2.0)
            second = asyncio.create_task(run_second())
            await asyncio.wait_for(second_caller_started.wait(), timeout=2.0)
            # The second caller is already suspended on the shared group lock.
            self.assertEqual(commit_calls, 1)
            self.assertFalse(second.done())
            release_first_commit.set()
            first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(first_result.status.value, "persisted")
        self.assertEqual(second_result.status.value, "unchanged")
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "Phase 3 target: handler lock-timeout fallback via resolve_for_user is not implemented"
        ),
    )
    async def test_stale_cache_is_returned_when_lock_acquisition_times_out(self) -> None:
        ingestion = self.make_ingestion(lock_timeout=0.05)
        await self.add_users(10)
        await self.seed_cache({"00:00": "0"})
        self.fetch_schedule_mock.return_value = self.response(self.event(2))
        first_commit_started = asyncio.Event()
        release_first_commit = asyncio.Event()
        original_commit = AsyncSession.commit
        commit_calls = 0

        async def gated_commit(session: AsyncSession) -> None:
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                first_commit_started.set()
                await release_first_commit.wait()
            await original_commit(session)

        with patch.object(AsyncSession, "commit", gated_commit):
            first = asyncio.create_task(
                ingestion.ingest(
                    self.response(self.event(1)),
                    group="3.2",
                    city_id=21005,
                )
            )
            await asyncio.wait_for(first_commit_started.wait(), timeout=2.0)
            try:
                resolution = await asyncio.wait_for(
                    ingestion.resolve_for_user(chat_id=10, date=self.now),
                    timeout=1.0,
                )
            finally:
                release_first_commit.set()
            await first

        self.assertTrue(resolution.ok)
        self.assertEqual(resolution.source.value, "stale_cache")
        self.assertIn("📅 **Графік на 22 вересня**", resolution.text)
        self.assertIn("🟢 Є світло", resolution.text)

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "Phase 3 target: handler lock-timeout fallback via resolve_for_user is not implemented"
        ),
    )
    async def test_cold_start_lock_timeout_is_bounded(self) -> None:
        ingestion = self.make_ingestion(lock_timeout=0.05)
        await self.add_users(10)
        self.fetch_schedule_mock.return_value = self.response(self.event(1))
        first_commit_started = asyncio.Event()
        release_first_commit = asyncio.Event()
        original_commit = AsyncSession.commit
        commit_calls = 0

        async def gated_commit(session: AsyncSession) -> None:
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                first_commit_started.set()
                await release_first_commit.wait()
            await original_commit(session)

        with patch.object(AsyncSession, "commit", gated_commit):
            first = asyncio.create_task(
                ingestion.ingest(
                    self.response(self.event(1)),
                    group="3.2",
                    city_id=21005,
                )
            )
            await asyncio.wait_for(first_commit_started.wait(), timeout=2.0)
            started_at = time.monotonic()
            try:
                resolution = await asyncio.wait_for(
                    ingestion.resolve_for_user(chat_id=10, date=self.now),
                    timeout=1.0,
                )
            finally:
                release_first_commit.set()
            elapsed = time.monotonic() - started_at
            await first

        self.assertFalse(resolution.ok)
        self.assertLess(elapsed, 0.5)

    async def test_inflight_delivery_cannot_update_replacement_delivery_row(self) -> None:
        await self.seed_delivery()
        scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )
        attempt = await scheduler._load_due_delivery(1, self.now)
        self.assertIsNotNone(attempt)
        assert attempt is not None

        async with self.session() as session, session.begin():
            await session.execute(
                delete(NotificationDelivery).where(NotificationDelivery.id == attempt.id)
            )
            session.add(
                NotificationDelivery(
                    event_id="1",
                    chat_id=10,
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

        replacement = (await self.deliveries())[0]
        self.assertEqual(replacement.id, attempt.id)
        await scheduler._record_success(attempt, self.now)

        replacement = (await self.deliveries())[0]
        self.assertEqual(replacement.message, "replacement")
        self.assertEqual(replacement.status, DeliveryStatus.PENDING.value)

    async def test_inflight_delivery_transient_failure_cannot_update_replacement_row(
        self,
    ) -> None:
        await self.seed_delivery()
        scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )
        attempt = await scheduler._load_due_delivery(1, self.now)
        self.assertIsNotNone(attempt)
        assert attempt is not None
        await self.replace_delivery_row(attempt.id)

        await scheduler._record_transient_failure(attempt, RuntimeError("simulated"), self.now)

        replacement = (await self.deliveries())[0]
        self.assertEqual(replacement.message, "replacement")
        self.assertEqual(replacement.status, DeliveryStatus.PENDING.value)
        self.assertEqual(replacement.attempt_count, 0)
        self.assertIsNone(replacement.next_attempt_at)
        self.assertIsNone(replacement.last_error)

    async def test_inflight_delivery_terminal_failure_cannot_update_replacement_row(
        self,
    ) -> None:
        await self.seed_delivery()
        scheduler = ScheduleScheduler(
            self.bot,
            service=self.service,
            session_factory=self.session,
            clock=lambda: self.now,
        )
        attempt = await scheduler._load_due_delivery(1, self.now)
        self.assertIsNotNone(attempt)
        assert attempt is not None
        await self.replace_delivery_row(attempt.id)

        await scheduler._record_terminal_failure(attempt, RuntimeError("simulated"), self.now)

        replacement = (await self.deliveries())[0]
        self.assertEqual(replacement.message, "replacement")
        self.assertEqual(replacement.status, DeliveryStatus.PENDING.value)
        self.assertEqual(replacement.attempt_count, 0)
        self.assertIsNone(replacement.next_attempt_at)
        self.assertIsNone(replacement.last_error)

    async def test_canonical_selection_skips_existing_incompatible_id_for_new_id(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        async with self.session() as session, session.begin():
            session.add(
                ProcessedScheduleEvent(
                    event_id="1",
                    date_graph="2026-09-21T00:00:00+03:00",
                    snapshot_hash=None,
                    created_at=self.now,
                )
            )
        fetch = self.response(
            self.event(1, {"3.2": {"00:00": "0"}}),
            self.event(2, {"3.2": {"00:00": "0"}}),
        )

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual(result.persisted_event_ids, ("2",))
        self.assertEqual(
            [event.event_id for event in await self.events()],
            ["1", "2"],
        )
        self.assertEqual([delivery.event_id for delivery in await self.deliveries()], ["2"])
        self.assertEqual(len(await self.caches()), 1)

    async def test_canonical_selection_prefers_processed_id_with_matching_content(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        times = {"00:00": "0"}
        async with self.session() as session, session.begin():
            session.add(
                ProcessedScheduleEvent(
                    event_id="2",
                    date_graph=self.date_graph,
                    snapshot_hash=self.service.compute_snapshot_hash(
                        self.date_graph, {"3.2": times}
                    ),
                    created_at=self.now,
                )
            )
        fetch = self.response(
            self.event(1, {"3.2": times}),
            self.event(2, {"3.2": times}),
        )

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual(result.persisted_event_ids, ("2",))
        self.assertEqual([event.event_id for event in await self.events()], ["2"])
        self.assertEqual([delivery.event_id for delivery in await self.deliveries()], ["2"])
        self.assertEqual(len(await self.caches()), 1)

    async def test_canonical_selection_prefers_compatible_existing_revision(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        async with self.session() as session, session.begin():
            session.add(
                ProcessedScheduleEvent(
                    event_id="1",
                    date_graph=self.date_graph,
                    snapshot_hash="old-hash",
                    created_at=self.now,
                )
            )
        fetch = self.response(
            self.event(2, {"3.2": {"00:00": "0"}}),
            self.event(1, {"3.2": {"00:00": "0"}}),
        )

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual(result.persisted_event_ids, ("1",))
        self.assertEqual([event.event_id for event in await self.events()], ["1"])
        self.assertEqual([delivery.event_id for delivery in await self.deliveries()], ["1"])

    async def test_second_fetch_cannot_start_while_first_caller_holds_group_lock(self) -> None:
        first_ingestion = self.make_ingestion()
        second_ingestion = self.make_ingestion()
        await self.add_users(10)
        first_fetch_started = asyncio.Event()
        release_first_fetch = asyncio.Event()
        second_caller_started = asyncio.Event()
        second_fetch_started = asyncio.Event()
        fetch_calls = 0

        async def fetch(group: str, date: datetime | None = None) -> ScheduleFetchResult:
            del group, date
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                first_fetch_started.set()
                await release_first_fetch.wait()
            else:
                second_fetch_started.set()
            return self.response(self.event(1))

        async def run_second() -> IngestionResult:
            second_caller_started.set()
            return await second_ingestion.fetch_and_ingest(group="3.2", city_id=21005)

        self.fetch_schedule_mock.side_effect = fetch
        first = asyncio.create_task(first_ingestion.fetch_and_ingest(group="3.2", city_id=21005))
        await asyncio.wait_for(first_fetch_started.wait(), timeout=2.0)
        second = asyncio.create_task(run_second())
        await asyncio.wait_for(second_caller_started.wait(), timeout=2.0)
        # run_second runs synchronously up to the lock acquisition, so reaching
        # second_caller_started proves the second caller is already waiting.
        self.assertEqual(fetch_calls, 1)
        release_first_fetch.set()
        first_result, second_result = await asyncio.gather(first, second)

        self.assertTrue(second_fetch_started.is_set())
        self.assertEqual(fetch_calls, 2)
        self.assertEqual(first_result.status.value, "persisted")
        self.assertEqual(second_result.status.value, "unchanged")
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(len(await self.caches()), 1)

    async def test_independent_groups_do_not_block_each_other(self) -> None:
        ingestion = self.make_ingestion()
        first_fetch_started = asyncio.Event()
        release_first_fetch = asyncio.Event()
        second_fetch_started = asyncio.Event()

        async def fetch(group: str, date: datetime | None = None) -> ScheduleFetchResult:
            del date
            if group == "3.2":
                first_fetch_started.set()
                await release_first_fetch.wait()
                return self.response(self.event(1))
            second_fetch_started.set()
            return self.response(self.event(2, {"4.1": {"00:00": "1"}}))

        self.fetch_schedule_mock.side_effect = fetch
        first = asyncio.create_task(ingestion.fetch_and_ingest(group="3.2", city_id=21005))
        await asyncio.wait_for(first_fetch_started.wait(), timeout=2.0)
        second = asyncio.create_task(ingestion.fetch_and_ingest(group="4.1", city_id=21005))
        try:
            await asyncio.wait_for(second_fetch_started.wait(), timeout=1.0)
            self.assertFalse(first.done())
        finally:
            release_first_fetch.set()
        await asyncio.gather(first, second)

        self.assertTrue(first_fetch_started.is_set())
        self.assertTrue(second_fetch_started.is_set())

    async def test_group_lock_is_released_after_fetch_exception(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch_calls = 0

        async def fetch(group: str, date: datetime | None = None) -> ScheduleFetchResult:
            del group, date
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                raise RuntimeError("simulated fetch failure")
            return self.response(self.event(1))

        self.fetch_schedule_mock.side_effect = fetch
        with self.assertRaisesRegex(RuntimeError, "simulated fetch failure"):
            await ingestion.fetch_and_ingest(group="3.2", city_id=21005)

        result = await asyncio.wait_for(
            ingestion.fetch_and_ingest(group="3.2", city_id=21005),
            timeout=1.0,
        )

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual(len(await self.events()), 1)

    async def test_group_lock_is_released_after_fetch_cancellation(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        fetch_started = asyncio.Event()
        fetch_calls = 0

        async def fetch(group: str, date: datetime | None = None) -> ScheduleFetchResult:
            del group, date
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                fetch_started.set()
                await asyncio.Event().wait()
            return self.response(self.event(1))

        self.fetch_schedule_mock.side_effect = fetch
        first = asyncio.create_task(ingestion.fetch_and_ingest(group="3.2", city_id=21005))
        await asyncio.wait_for(fetch_started.wait(), timeout=2.0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first

        result = await asyncio.wait_for(
            ingestion.fetch_and_ingest(group="3.2", city_id=21005),
            timeout=1.0,
        )

        self.assertEqual(result.status.value, "persisted")
        self.assertEqual(len(await self.events()), 1)

    async def test_concurrent_same_event_discovery_is_idempotent(self) -> None:
        first_ingestion = self.make_ingestion()
        second_ingestion = self.make_ingestion()
        await self.add_users(10)
        first_fetch_started = asyncio.Event()
        release_first_fetch = asyncio.Event()
        fetch_calls = 0

        async def fetch(group: str, date: datetime | None = None) -> ScheduleFetchResult:
            del group, date
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                first_fetch_started.set()
                await release_first_fetch.wait()
            return self.response(self.event(1))

        self.fetch_schedule_mock.side_effect = fetch
        first = asyncio.create_task(first_ingestion.fetch_and_ingest(group="3.2", city_id=21005))
        await asyncio.wait_for(first_fetch_started.wait(), timeout=2.0)
        second = asyncio.create_task(second_ingestion.fetch_and_ingest(group="3.2", city_id=21005))
        release_first_fetch.set()
        first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(
            {first_result.status.value, second_result.status.value}, {"persisted", "unchanged"}
        )
        self.assertEqual(len(await self.events()), 1)
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(len(await self.caches()), 1)

    async def test_ambiguous_date_is_skipped_while_other_date_is_processed(self) -> None:
        ingestion = self.make_ingestion()
        await self.add_users(10)
        ambiguous_date = self.event_date
        valid_date = ambiguous_date + timedelta(days=1)
        await self.seed_cache({"00:00": "10"})
        fetch = self.response(
            self.event(1, {"3.2": {"00:00": "0"}}),
            self.event(2, {"3.2": {"00:00": "1"}}),
            self.event(
                3,
                {"3.2": {"00:00": "1"}},
                date_graph=f"{valid_date.isoformat()}T00:00:00+03:00",
            ),
            dates=frozenset((ambiguous_date, valid_date)),
        )

        result = await ingestion.ingest(fetch, group="3.2", city_id=21005)

        self.assertEqual(result.status.value, "conflict")
        self.assertEqual(result.ambiguous_date_groups, ((ambiguous_date, "3.2"),))
        self.assertEqual(result.persisted_event_ids, ("3",))
        self.assertEqual([event.event_id for event in await self.events()], ["3"])
        self.assertEqual([delivery.event_id for delivery in await self.deliveries()], ["3"])
        caches = {cache.date_graph: json.loads(cache.times_json) for cache in await self.caches()}
        self.assertEqual(
            caches,
            {
                ambiguous_date.isoformat(): {"00:00": "10"},
                valid_date.isoformat(): {"00:00": "1"},
            },
        )
