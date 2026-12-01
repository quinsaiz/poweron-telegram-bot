from __future__ import annotations

import os
import time
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Message, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(
    os.environ,
    {
        "BOT_TOKEN": "123:test-only-token",
        "POWERON_CITY_ID": "21005",
        "POWERON_API_URL": "https://api-poweron.toe.com.ua/api",
    },
):
    from src.database.models import BannedUser, Base
    from src.telegram import middlewares


class AntiFloodMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    user_id = 777

    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        session_patch = patch.object(middlewares, "async_session", self.session)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        self.handler = AsyncMock(return_value="handled")
        self.answer = AsyncMock(return_value=True)
        answer_patch = patch.object(Message, "answer", self.answer)
        answer_patch.start()
        self.addCleanup(answer_patch.stop)
        self.middleware = middlewares.AntiFloodMiddleware(limit=2, window=10, ban_time=300)

    def message(self, user_id: int | None = None) -> Message:
        return Message.model_construct(
            message_id=1,
            from_user=User(id=user_id or self.user_id, is_bot=False, first_name="Test"),
        )

    async def bans(self) -> list[BannedUser]:
        async with self.session() as session:
            return list((await session.execute(select(BannedUser))).scalars().all())

    async def test_non_message_events_are_passed_through(self) -> None:
        event = SimpleNamespace()

        result = await self.middleware(self.handler, event, {})

        self.assertEqual(result, "handled")
        self.handler.assert_awaited_once_with(event, {})

    async def test_messages_without_a_sender_are_passed_through(self) -> None:
        event = Message.model_construct(message_id=1, from_user=None)

        await self.middleware(self.handler, event, {})

        self.handler.assert_awaited_once_with(event, {})

    async def test_messages_at_the_limit_reach_the_handler(self) -> None:
        for _ in range(2):
            self.assertEqual(await self.middleware(self.handler, self.message(), {}), "handled")

        self.assertEqual(self.handler.await_count, 2)
        self.answer.assert_not_awaited()
        self.assertEqual(await self.bans(), [])

    async def test_exceeding_the_limit_bans_the_user_and_persists_the_ban(self) -> None:
        await self.middleware(self.handler, self.message(), {})
        await self.middleware(self.handler, self.message(), {})

        result = await self.middleware(self.handler, self.message(), {})

        self.assertIsNone(result)
        self.assertEqual(self.handler.await_count, 2)
        self.answer.assert_awaited_once_with(
            "❌ **Ви заблоковані на 5 хв за спам!**",
            parse_mode="Markdown",
        )
        self.assertIn(self.user_id, self.middleware.banned_cache)
        bans = await self.bans()
        self.assertEqual(len(bans), 1)
        self.assertEqual(bans[0].chat_id, self.user_id)
        self.assertGreater(bans[0].until_date.replace(tzinfo=UTC), datetime.now(UTC))

    async def test_cached_ban_short_circuits_without_touching_the_database(self) -> None:
        self.middleware.banned_cache[self.user_id] = datetime.now(UTC) + timedelta(minutes=5)

        def fail_session() -> None:
            raise AssertionError("database must not be queried while the ban is cached")

        with patch.object(middlewares, "async_session", fail_session):
            result = await self.middleware(self.handler, self.message(), {})

        self.assertIsNone(result)
        self.handler.assert_not_awaited()

    async def test_expired_cached_ban_is_forgotten_and_the_message_is_handled(self) -> None:
        self.middleware.banned_cache[self.user_id] = datetime.now(UTC) - timedelta(seconds=1)

        result = await self.middleware(self.handler, self.message(), {})

        self.assertEqual(result, "handled")
        self.assertNotIn(self.user_id, self.middleware.banned_cache)
        self.handler.assert_awaited_once()

    async def test_active_database_ban_blocks_and_populates_the_cache(self) -> None:
        until_date = datetime.now(UTC) + timedelta(minutes=5)
        async with self.session() as session, session.begin():
            session.add(BannedUser(chat_id=self.user_id, until_date=until_date))

        result = await self.middleware(self.handler, self.message(), {})

        self.assertIsNone(result)
        self.handler.assert_not_awaited()
        self.assertEqual(self.middleware.banned_cache[self.user_id], until_date)

    async def test_expired_database_ban_is_deleted_and_the_message_is_handled(self) -> None:
        async with self.session() as session, session.begin():
            session.add(
                BannedUser(
                    chat_id=self.user_id,
                    until_date=datetime.now(UTC) - timedelta(seconds=1),
                )
            )

        result = await self.middleware(self.handler, self.message(), {})

        self.assertEqual(result, "handled")
        self.handler.assert_awaited_once()
        self.assertEqual(await self.bans(), [])

    async def test_timestamps_outside_the_window_are_discarded(self) -> None:
        self.middleware.users[self.user_id] = [time.time() - 11, time.time() - 10.5]
        self.middleware.limit = 2

        result = await self.middleware(self.handler, self.message(), {})

        self.assertEqual(result, "handled")
        self.handler.assert_awaited_once()
        self.assertEqual(len(self.middleware.users[self.user_id]), 1)
