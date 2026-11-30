from datetime import timedelta

from aiogram import F, Router, types
from aiogram.filters import Command
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.config import settings
from src.database.engine import async_session
from src.database.models import User
from src.domain_time import kyiv_now, utc_now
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


async def _register_or_restore_user(chat_id: int) -> bool:
    registered_at = utc_now()
    async with async_session() as session:
        existing_user_id = await session.scalar(select(User.id).where(User.chat_id == chat_id))
        await session.execute(
            sqlite_insert(User)
            .values(
                chat_id=chat_id,
                notifications_enabled=True,
                notifications_disabled_reason=None,
                notifications_disabled_at=None,
                created_at=registered_at,
            )
            .on_conflict_do_update(
                index_elements=[User.chat_id],
                set_={
                    "notifications_enabled": True,
                    "notifications_disabled_reason": None,
                    "notifications_disabled_at": None,
                },
            )
        )
        await session.commit()
    return existing_user_id is None


@router.message(Command("start"))
async def cmd_start(message: types.Message) -> None:
    if not message.from_user:
        return

    is_new_user = await _register_or_restore_user(message.from_user.id)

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
