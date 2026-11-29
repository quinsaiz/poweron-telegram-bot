from datetime import timedelta

from aiogram import F, Router, types
from aiogram.filters import Command
from sqlalchemy import select

from src.config import settings
from src.database.engine import async_session
from src.database.models import User
from src.domain_time import kyiv_now
from src.poweron.ingestion import ScheduleIngestionService
from src.poweron.service import PowerService
from src.telegram.utils import get_main_keyboard

router = Router()

_schedule_ingestion: ScheduleIngestionService | None = None


def configure_schedule_ingestion(service: ScheduleIngestionService) -> None:
    global _schedule_ingestion
    _schedule_ingestion = service


def get_schedule_ingestion() -> ScheduleIngestionService:
    global _schedule_ingestion
    if _schedule_ingestion is None:
        _schedule_ingestion = ScheduleIngestionService()
    return _schedule_ingestion


def _refresh_interval_text(seconds: int) -> str:
    if seconds == 60:
        return "щохвилини"
    if seconds % 60 == 0:
        return f"кожні {seconds // 60} хв"
    return f"кожні {seconds} с"


@router.message(Command("start"))
async def cmd_start(message: types.Message) -> None:
    if not message.from_user:
        return

    async with async_session() as session:
        result = await session.execute(select(User).where(User.chat_id == message.from_user.id))
        user = result.scalar_one_or_none()

        is_new_user = user is None
        if is_new_user:
            session.add(User(chat_id=message.from_user.id))
            await session.commit()

    service = PowerService()
    group = await service.group_resolver.ensure_group()
    greeting = "👋 Вітаю!" if is_new_user else "З поверненням! 👋"
    if group is None:
        await message.answer(
            f"{greeting}\n\n⚠️ Інформація про групу тимчасово недоступна. Спробуйте пізніше.",
            reply_markup=get_main_keyboard(),
        )
    else:
        await message.answer(
            f"{greeting}\n\n"
            f"🏘 Ваша група визначена автоматично: **{group}**\n\n"
            "Використовуйте кнопки нижче або команди:\n"
            "• /today - графік на сьогодні\n"
            "• /tomorrow - графік на завтра\n"
            "Також ви можете просто написати сьогодні або завтра\n",
            reply_markup=get_main_keyboard(),
            parse_mode="Markdown",
        )


@router.message(Command("help"))
async def cmd_help(message: types.Message) -> None:
    await message.answer(
        "ℹ️ **Допомога**\n\n"
        "**Доступні команди:**\n"
        "• /today - графік на сьогодні\n"
        "• /tomorrow - графік на завтра\n"
        "Також ви можете просто написати **сьогодні** або **завтра**\n\n"
        "**Позначення:**\n"
        "🟢 Світло є\n"
        "🔴 Немає світла\n"
        "🟡 Перемикання\n\n"
        "💡 Графіки оновлюються автоматично "
        f"{_refresh_interval_text(settings.POWERON_POLL_INTERVAL_SECONDS)}",
        parse_mode="Markdown",
    )


@router.message(Command("today"))
async def get_today_schedule(
    message: types.Message,
    ingestion: ScheduleIngestionService | None = None,
) -> None:
    if not message.from_user:
        return

    service = ingestion or get_schedule_ingestion()
    resolution = await service.resolve_for_user(message.from_user.id, kyiv_now())
    await message.answer(resolution.text, parse_mode="Markdown")


@router.message(Command("tomorrow"))
async def get_tomorrow_schedule(
    message: types.Message,
    ingestion: ScheduleIngestionService | None = None,
) -> None:
    if not message.from_user:
        return

    service = ingestion or get_schedule_ingestion()
    tomorrow = kyiv_now() + timedelta(days=1)
    resolution = await service.resolve_for_user(message.from_user.id, tomorrow)
    await message.answer(resolution.text, parse_mode="Markdown")


@router.message(F.text.lower().in_(["допомога", "help"]))
async def text_help(message: types.Message) -> None:
    await cmd_help(message)


@router.message(F.text.lower().in_(["📅 сьогодні", "сьогодні"]))
async def text_today(message: types.Message) -> None:
    await get_today_schedule(message)


@router.message(F.text.lower().in_(["🔜 завтра", "завтра"]))
async def text_tomorrow(message: types.Message) -> None:
    await get_tomorrow_schedule(message)
