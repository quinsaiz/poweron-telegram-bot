from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

with patch.dict(
    os.environ,
    {
        "BOT_TOKEN": "test-only-token",
        "POWERON_CITY_ID": "21005",
        "POWERON_API_URL": "https://api-poweron.toe.com.ua/api",
    },
):
    from src.database.engine import configure_sqlite_foreign_keys
    from src.database.models import Base, User
    from src.poweron.service import GROUP_UNAVAILABLE_MESSAGE
    from src.telegram import handlers


class TelegramHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        path = Path(self.temp_dir.name) / "handlers.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{path}",
            poolclass=NullPool,
        )
        configure_sqlite_foreign_keys(self.engine)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(self.engine.dispose)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            answer=AsyncMock(),
        )

    async def users(self) -> list[User]:
        async with self.session() as session:
            return list((await session.execute(select(User))).scalars().all())

    async def user(self, chat_id: int = 123) -> User | None:
        async with self.session() as session:
            return await session.scalar(select(User).where(User.chat_id == chat_id))

    async def seed_user(self, *, chat_id: int = 123, **values: object) -> None:
        async with self.session() as session, session.begin():
            session.add(User(chat_id=chat_id, **values))

    @staticmethod
    def aware(value: datetime | None) -> datetime | None:
        if value is None or value.tzinfo is not None:
            return value
        return value.replace(tzinfo=UTC)

    def service_for(self, group: str | None) -> SimpleNamespace:
        resolver = SimpleNamespace(ensure_group=AsyncMock(return_value=group))
        return SimpleNamespace(group_resolver=resolver)

    async def test_help_reports_configured_poll_interval(self) -> None:
        with patch.object(handlers.settings, "POWERON_POLL_INTERVAL_SECONDS", 60):
            await handlers.cmd_help(self.message)

        self.assertIn("щохвилини", self.message.answer.await_args.args[0])

    async def test_start_creates_user_and_reports_discovered_group(self) -> None:
        resolver = SimpleNamespace(ensure_group=AsyncMock(return_value="2.2"))
        service = SimpleNamespace(group_resolver=resolver)
        with (
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=service),
        ):
            await handlers.cmd_start(self.message)

        self.assertEqual([user.chat_id for user in await self.users()], [123])
        answer = self.message.answer.await_args.args[0]
        self.assertIn("визначена автоматично: **2.2**", answer)
        self.assertNotIn("3.2", answer)

    async def test_start_creates_user_and_reports_group_unavailability(self) -> None:
        resolver = SimpleNamespace(ensure_group=AsyncMock(return_value=None))
        service = SimpleNamespace(group_resolver=resolver)
        with (
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=service),
        ):
            await handlers.cmd_start(self.message)

        self.assertEqual([user.chat_id for user in await self.users()], [123])
        answer = self.message.answer.await_args.args[0]
        self.assertIn("тимчасово недоступна", answer)
        self.assertNotIn("3.2", answer)

    async def test_new_start_registers_enabled_notifications_with_created_at(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
        with (
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=self.service_for("2.2")),
            patch.object(handlers, "utc_now", return_value=now),
        ):
            await handlers.cmd_start(self.message)

        user = await self.user()
        self.assertIsNotNone(user)
        assert user is not None
        self.assertTrue(user.notifications_enabled)
        self.assertIsNone(user.notifications_disabled_reason)
        self.assertIsNone(user.notifications_disabled_at)
        self.assertEqual(self.aware(user.created_at), now)

    async def test_repeated_start_restores_notifications_without_changing_created_at(self) -> None:
        created_at = datetime(2024, 1, 1, 8, 0, tzinfo=UTC)
        disabled_at = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
        await self.seed_user(
            notifications_enabled=False,
            notifications_disabled_reason="telegram_forbidden",
            notifications_disabled_at=disabled_at,
            created_at=created_at,
        )

        with (
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=self.service_for("2.2")),
        ):
            await handlers.cmd_start(self.message)

        users = await self.users()
        self.assertEqual([user.chat_id for user in users], [123])
        user = users[0]
        self.assertTrue(user.notifications_enabled)
        self.assertIsNone(user.notifications_disabled_reason)
        self.assertIsNone(user.notifications_disabled_at)
        self.assertEqual(self.aware(user.created_at), created_at)
        self.assertIn("З поверненням!", self.message.answer.await_args.args[0])

    async def test_returning_legacy_user_keeps_unknown_created_at(self) -> None:
        await self.seed_user(
            notifications_enabled=False,
            notifications_disabled_reason="telegram_not_found",
            notifications_disabled_at=datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
        )
        async with self.session() as session, session.begin():
            await session.execute(text("UPDATE users SET created_at = NULL WHERE chat_id = 123"))

        with (
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=self.service_for("2.2")),
        ):
            await handlers.cmd_start(self.message)

        user = await self.user()
        self.assertIsNotNone(user)
        assert user is not None
        self.assertIsNone(user.created_at)
        self.assertTrue(user.notifications_enabled)
        self.assertIsNone(user.notifications_disabled_reason)
        self.assertIsNone(user.notifications_disabled_at)

    async def test_concurrent_repeated_start_creates_a_single_user(self) -> None:
        messages = [
            SimpleNamespace(
                from_user=SimpleNamespace(id=123),
                answer=AsyncMock(),
            )
            for _ in range(2)
        ]
        with (
            patch.object(handlers, "async_session", self.session),
            patch.object(handlers, "PowerService", return_value=self.service_for("2.2")),
        ):
            await asyncio.gather(*(handlers.cmd_start(message) for message in messages))

        users = await self.users()
        self.assertEqual([user.chat_id for user in users], [123])
        self.assertEqual(len(users), 1)

    async def test_today_reports_distinct_group_unavailability(self) -> None:
        ingestion = SimpleNamespace(
            resolve_for_user=AsyncMock(return_value=SimpleNamespace(text=GROUP_UNAVAILABLE_MESSAGE))
        )
        await handlers.get_today_schedule(self.message, ingestion=ingestion)

        ingestion.resolve_for_user.assert_awaited_once()
        self.message.answer.assert_awaited_once_with(
            GROUP_UNAVAILABLE_MESSAGE,
            parse_mode="Markdown",
        )

    async def test_successful_group_discovery_preserves_no_schedule_response(self) -> None:
        no_schedule = "❌ **Графіка на 24 вересня ще немає**"
        ingestion = SimpleNamespace(
            resolve_for_user=AsyncMock(return_value=SimpleNamespace(text=no_schedule))
        )
        await handlers.get_tomorrow_schedule(self.message, ingestion=ingestion)

        ingestion.resolve_for_user.assert_awaited_once()
        self.message.answer.assert_awaited_once_with(no_schedule, parse_mode="Markdown")

    async def test_today_and_tomorrow_resolve_kyiv_dates_through_ingestion(self) -> None:
        now = datetime(2026, 9, 22, 21, 30, tzinfo=UTC)
        ingestion = SimpleNamespace(
            resolve_for_user=AsyncMock(return_value=SimpleNamespace(text="schedule"))
        )
        with patch.object(handlers, "kyiv_now", return_value=now):
            await handlers.get_today_schedule(self.message, ingestion=ingestion)
            await handlers.get_tomorrow_schedule(self.message, ingestion=ingestion)

        self.assertEqual(
            [call.args for call in ingestion.resolve_for_user.await_args_list],
            [(123, now), (123, now + timedelta(days=1))],
        )

    async def test_configured_ingestion_is_shared_by_handlers(self) -> None:
        configured = SimpleNamespace(resolve_for_user=AsyncMock())
        with patch.object(handlers, "_schedule_ingestion", None):
            handlers.configure_schedule_ingestion(configured)
            self.assertIs(handlers.get_schedule_ingestion(), configured)
            await handlers.get_today_schedule(self.message)
        configured.resolve_for_user.assert_awaited_once()
