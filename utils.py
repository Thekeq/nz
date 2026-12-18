import asyncio
import datetime
import time
import re
import logging
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter, TelegramForbiddenError
from aiogram.types import InputRichMessage
from loader import ADMIN_ID, RATE_LOCK, USER_LAST_CALL, RICH_MESSAGES, db, bot
from textutils import split_message, CAPTION_LIMIT
from services.diarynz import nz_blocked

logger = logging.getLogger(__name__)
DEFAULT_COOLDOWN = 5


async def answer_long(message, text: str, reply_markup=None, **kwargs):
    """Відповідає текстом будь-якої довжини, ріжучи на частини.

    Клавіатуру чіпляємо лише до останньої частини, щоб кнопки
    не дублювались під кожним куском.
    """
    parts = split_message(text)
    for i, part in enumerate(parts):
        is_last = i == len(parts) - 1
        await message.answer(
            part,
            reply_markup=reply_markup if is_last else None,
            **kwargs
        )
    return len(parts)


NZ_BLOCKED_TEXT = (
    "🛑 <b>NZ.ua зараз не пускає бота</b> — сайт увімкнув захист від автоматичних запитів.\n"
    "Це не через твій акаунт і не через пароль. Ми вже розбираємось — спробуй пізніше 🙏"
)
NZ_ALERT_COOLDOWN = 6 * 3600
_nz_alert_at = 0.0


async def alert_nz_blocked():
    """Один алерт адміну на 6 годин: щоб дізнатися раніше за юзерів, але не потонути."""
    global _nz_alert_at
    if time.time() - _nz_alert_at < NZ_ALERT_COOLDOWN:
        return
    _nz_alert_at = time.time()
    try:
        await bot.send_message(
            ADMIN_ID,
            "🛑 <b>NZ.ua блокує бота (403 challenge або 429 rate limit)</b>\n"
            "Бот не може зайти на сайт. Запити на паузі по 15 хв, юзерам показуємо пояснення.",
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("Failed to alert admin about NZ block")


async def nz_error_text(default: str) -> str:
    """Текст для юзера, коли запит до NZ впав: якщо сайт блокує бота — правда
    про це замість безликого «Сталася помилка», інакше default."""
    if not nz_blocked():
        return default
    await alert_nz_blocked()
    return NZ_BLOCKED_TEXT


async def answer_rich(message, rich_html: str | None, fallback: str, reply_markup=None,
                      fallback_markup=None, **kwargs):
    """Rich-повідомлення, а якщо Telegram його не прийняв — звичайний HTML.

    Відкат ловить те, що відхилив сервер: помилку розмітки, ліміти rich.
    Краще старий вигляд, ніж мовчання.
    kwargs ідуть лише в запасний варіант (parse_mode, disable_web_page_preview),
    fallback_markup — клавіатура для нього, якщо має відрізнятися.
    """
    if RICH_MESSAGES and rich_html:
        try:
            return await message.answer_rich(
                InputRichMessage(html=rich_html), reply_markup=reply_markup
            )
        except TelegramBadRequest:
            logger.exception("Rich message rejected, falling back to HTML")
    await answer_long(message, fallback, reply_markup=fallback_markup or reply_markup, **kwargs)


async def edit_rich(message, rich_html: str | None, fallback: str, reply_markup=None, **kwargs):
    """Те саме для редагування (перемикання днів у розкладі / ДЗ)."""
    try:
        if RICH_MESSAGES and rich_html:
            try:
                await message.edit_text(
                    rich_message=InputRichMessage(html=rich_html),
                    reply_markup=reply_markup, parse_mode=None,
                )
                return
            except TelegramBadRequest as e:
                if "message is not modified" in str(e):
                    return
                logger.exception("Rich edit rejected, falling back to HTML")
        await message.edit_text(fallback, reply_markup=reply_markup, **kwargs)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


async def safe_send(
        user_id: int,
        text: str,
        photo: str | None = None,
        **kwargs
) -> bool:
    """Надсилає повідомлення (або фото з підписом) з обробкою лімітів Telegram.

    Повертає True, якщо надіслано. При флуд-ліміті чекає і повторює один раз.
    Якщо юзер заблокував бота — позначає його в БД, і наступні розсилки
    та фонові перевірки його вже пропускають.
    """
    async def deliver():
        if photo:
            await bot.send_photo(user_id, photo=photo, caption=text, **kwargs)
        else:
            await bot.send_message(user_id, text, **kwargs)

    try:
        await deliver()
        return True
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        try:
            await deliver()
            return True
        except Exception:
            logger.exception("Retry send failed for user_id=%s", user_id)
            return False
    except TelegramForbiddenError:
        try:
            db.mark_blocked(user_id)
            logger.info("User %s blocked the bot, excluded from broadcasts", user_id)
        except Exception:
            logger.exception("Failed to mark user_id=%s as blocked", user_id)
        return False
    except Exception:
        logger.exception("send_message failed for user_id=%s", user_id)
        return False


async def user_can_call(user_id: int, action: str, cooldown: int = DEFAULT_COOLDOWN) -> bool:
    if user_id == ADMIN_ID:
        return True

    now = time.time()
    key = (user_id, action)
    async with RATE_LOCK:
        last = USER_LAST_CALL.get(key, 0)
        if now - last < cooldown:
            return False
        USER_LAST_CALL[key] = now
    return True


def track_activity(user_id: int):
    try:
        db.add_activity(user_id)
    except Exception:
        logger.exception("Failed to track activity for user_id=%s", user_id)


def clean_html(raw_html: str) -> str:
    cleanr = re.compile('<.*?>')
    cleantext = re.sub(cleanr, '', raw_html)
    cleantext = cleantext.replace('\n', ' ').strip()
    return re.sub(r'\s+', ' ', cleantext)


def fix_ai_response(text: str) -> str:
    text = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'`(.*?)`', r'<code>\1</code>', text)
    if len(text) > 0 and text[-1] not in ['.', '!', '?', '>', '”']:
        text += "..."
    if text.count("<code>") > text.count("</code>"): text += "</code>"
    if text.count("<pre>") > text.count("</pre>"): text += "</pre>"
    if text.count("<b>") > text.count("</b>"): text += "</b>"
    return text


REF_REWARD_DAYS = 3
REF_REWARD_INVITES = 1
REF_MONTHLY_CAP = 3  # максимум нагород на 30 днів (= 9 днів VIP)

# Акція на вересень: перший запрошений друг дає 5 днів замість 3.
# Одноразово на юзера — далі звичайні 3 дні.
# Дата — перший день ПІСЛЯ акції, тобто 30 вересня ще діє.
PROMO_UNTIL = datetime.date(2026, 10, 1)
PROMO_REWARD_DAYS = 5


def _reward_days(referrer_id: int) -> tuple[int, bool]:
    """(скільки днів дати, чи це акційна нагорода)."""
    if datetime.date.today() >= PROMO_UNTIL:
        return REF_REWARD_DAYS, False
    # акція діє лише на першу нагороду в житті юзера
    first_ever = db.count_recent_ref_grants(referrer_id, days=36500) == 0
    return (PROMO_REWARD_DAYS, True) if first_ever else (REF_REWARD_DAYS, False)


async def process_referral_reward(user_id: int):
    if not db.try_mark_ref_rewarded(user_id):
        return

    referrer_id = db.get_referrer_for_reward(user_id)
    if not referrer_id or referrer_id == user_id:
        return

    count = db.add_invite_and_get(referrer_id, 1)
    need_invite = REF_REWARD_INVITES

    if count < need_invite:
        await safe_send(
            referrer_id,
            f"Ви запросили друга ✅\nПрогрес: {count}/{need_invite} до безкоштовного ВІП ⭐️"
        )
        return

    # Місячний ліміт: без нього активний юзер отримує VIP безкоштовно
    # вічно і ніколи не купує. Запрошення при цьому не згорає.
    if db.count_recent_ref_grants(referrer_id, days=30) >= REF_MONTHLY_CAP:
        await safe_send(
            referrer_id,
            "🎉 Твій друг приєднався! Але ліміт безкоштовного VIP на цей місяць "
            f"вичерпано ({REF_MONTHLY_CAP * REF_REWARD_DAYS} днів).\n"
            "Ліміт відновиться наступного місяця, а безліміт вже зараз — у /vip 😉"
        )
        return

    if not db.try_consume_invites(referrer_id, need_invite):
        return

    days, is_promo = _reward_days(referrer_id)

    # Реферальний VIP — «лайт»: нагадування, сповіщення про оцінки,
    # розклад по днях. ШІ-токени та ексклюзивні теми — лише у платному.
    db.set_vip(referrer_id, days, source="ref")
    db.add_ref_grant(referrer_id)

    await safe_send(
        referrer_id,
        f"🎉 <b>Вітаємо! Твій друг приєднався!</b>\n\n"
        + (f"🔥 <b>Акція до 30 вересня:</b> перший друг = <b>{days} днів</b> VIP!\n"
           if is_promo else "")
        + f"⭐️ VIP продовжено на <b>{days} дні(в)</b>\n"
        f"⏰ Нагадування, 🔔 сповіщення про оцінки та 📅 розклад по днях — твої!\n"
        f"✨ ШІ-асистент без лімітів і 🎨 ексклюзивні теми — у платному /vip",
        parse_mode="HTML"
    )


def compact_num(num):
    if num >= 1_000_000:
        val = round(num / 1_000_000, 1)  # Округляємо до 1 знаку (1.5M)
        return f"{val}M".replace(".0M", "M")  # Прибираємо .0, якщо число ціле
    elif num >= 1_000:
        val = round(num / 1_000, 1)
        return f"{val}K".replace(".0K", "K")
    return str(num)
