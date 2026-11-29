from __future__ import annotations

import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(
    os.environ,
    {
        "BOT_TOKEN": "test-only-token",
        "POWERON_CITY_ID": "21005",
        "POWERON_API_URL": "https://api-poweron.toe.com.ua/api",
    },
):
    from src.database.models import Base, User
    from src.poweron.service import GROUP_UNAVAILABLE_MESSAGE
    from src.telegram import handlers


class TelegramHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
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
