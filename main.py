import asyncio
import logging
from html import escape
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import ExceptionTypeFilter
from aiogram.types import ErrorEvent
from loader import dp, bot, LOG_LEVEL, db, ADMIN_ID
from services.diarynz import nz_background
from handlers import auth, school, vip, admin, common, parents
from middlewares import ChannelSubscriptionMiddleware, MetricsMiddleware
from services.background import (
    check_lessons, check_grades, check_homework, memory_cleaner_task,
    daily_backup_task, vip_expiry_task, morning_digest_task,
    weekly_wrapped_task,
)

# Налаштування логування
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


async def supervised(name: str, task_fn):
    """Тримає фонову задачу живою: якщо впала — алерт адміну і перезапуск.
    Без цього виняток поза per-user try/except назавжди вбиває задачу."""
    nz_background.set(True)   # запити цієї задачі йдуть під темпом NZ_BG_RPS
    while True:
        try:
            await task_fn()
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("Background task %s crashed, restarting in 60s", name)
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"⚠️ Фонова задача <b>{name}</b> впала:\n"
                    f"<code>{escape(repr(e))}</code>\n"
                    f"Перезапуск через 60 сек."
                )
            except Exception:
                pass
            await asyncio.sleep(60)


async def user_blocked_bot(event: ErrorEvent):
    """Юзер заблокував бота, поки ми відповідали: це не помилка коду,
    трейсбек у лозі — лише шум. Позначаємо як safe_send (знімається в ensure_user)."""
    user = getattr(event.update.event, "from_user", None)
    if user:
        db.mark_blocked(user.id)
        logger.info("User %s blocked the bot during an update", user.id)
    return True


async def main():
    logger.info("Bot starting")

    dp.errors.register(user_blocked_bot, ExceptionTypeFilter(TelegramForbiddenError))

    metrics = MetricsMiddleware(db)
    channel_subscription = ChannelSubscriptionMiddleware()
    dp.message.middleware(metrics)
    dp.callback_query.middleware(metrics)
    dp.message.middleware(channel_subscription)
    dp.callback_query.middleware(channel_subscription)

    # Реєстрація роутерів
    dp.include_router(admin.router)
    dp.include_router(auth.router)
    dp.include_router(vip.router)
    dp.include_router(school.router)
    # до common: там загальний /start, який інакше з'їв би /start p_<token>
    dp.include_router(parents.router)
    dp.include_router(common.router)

    # Запуск фонових задач (із перезапуском при падінні)
    asyncio.create_task(supervised("check_lessons", check_lessons))
    asyncio.create_task(supervised("check_grades", check_grades))
    asyncio.create_task(supervised("check_homework", check_homework))
    asyncio.create_task(supervised("morning_digest", morning_digest_task))
    asyncio.create_task(supervised("memory_cleaner", memory_cleaner_task))
    asyncio.create_task(supervised("daily_backup", daily_backup_task))
    asyncio.create_task(supervised("vip_expiry", vip_expiry_task))
    asyncio.create_task(supervised("weekly_wrapped", weekly_wrapped_task))

    # Запуск бота
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped")
