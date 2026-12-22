import asyncio
import datetime
import math
import os
import time
import re
import logging
from html import escape
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile
from loader import (db, BG_SEMAPHORE, SENT_REMINDERS, WRAPPED_CACHE, HW_AI_CACHE,
    USER_LAST_CALL, KYIV_TZ, fernet, BOT_USERNAME
)
from services.diarynz import (cleanup_session_cache, clear_grade_statement_cache, nz_blocked,
    get_diary_schedule, get_grade_events, get_diary_homework, get_homework_events,
    get_diary_grades, InvalidCredentials, NZBlocked
)
from services.digest import has_lessons, has_conf_link, build_digest_text, is_school_time
from utils import safe_send, alert_nz_blocked, REF_REWARD_INVITES
from services.drawer import draw_wrapped
import gc

logger = logging.getLogger(__name__)

LESSON_TIMES = ["08:00", "09:00", "10:00", "11:00", "12:00", "13:00", "14:00"]
LEAD_MIN = 5
# Скільки разів качати розклад перед уроком, шукаючи посилання. Раніше —
# щохвилини всі LEAD_MIN хвилин, а в школах без онлайну посилання не з'являється
# ніколи: ~20k сторінок/добу на ~580 юзерів через платний проксі задарма.
# ponytail: посилання, додане вчителем пізніше за RETRY_BEFORE_MIN, не прийде.
REMINDER_RETRY_BEFORE_MIN = 2   # друга спроба — за 2 хв до уроку
REMINDER_TRIES: dict[tuple[int, str], int] = {}


def reminder_fetch_due(tries: int, now: datetime.datetime, lesson_dt: datetime.datetime) -> bool:
    """Чи качати розклад зараз: перша спроба на початку вікна, друга — під кінець."""
    if tries == 0:
        return True
    return tries == 1 and now >= lesson_dt - datetime.timedelta(minutes=REMINDER_RETRY_BEFORE_MIN)
DIGEST_HOUR = 7
DIGEST_MINUTE = 30
DIGEST_ACTIVE_DAYS = 14  # кого вважаємо живим і варто скрапити щоранку

IDLE_SLEEP_SEC = 5 * 60

BACKUP_DIR = "backups"
BACKUP_KEEP = 7
WEEKLY_WRAPPED_POLL_SEC = 3600

# Перевірка оцінок — головний споживач трафіку платного проксі (сторінка
# новин кожного VIP). Раз на 10 хв цілодобово = ~83k сторінок/добу на 577 VIP.
# Учителі ставлять оцінки вдень і ввечері, тож частіше лише в буденний день.
GRADES_FROM_HOUR, GRADES_TO_HOUR = 7, 21
GRADES_ACTIVE_SEC = 20 * 60      # будні 7:00–21:00
GRADES_IDLE_SEC = 2 * 3600       # ніч і вихідні


def grades_check_interval(now: datetime.datetime) -> int:
    """Інтервал між проходами перевірки оцінок (від старту до старту)."""
    if is_school_time(now, GRADES_FROM_HOUR, GRADES_TO_HOUR):
        return GRADES_ACTIVE_SEC
    return GRADES_IDLE_SEC


def weekly_wrapped_week_key(now: datetime.datetime | None = None) -> str | None:
    """Return the Friday key for the current Wrapped delivery window."""
    now = now or datetime.datetime.now(KYIV_TZ)
    if now.weekday() not in (4, 5, 6):
        return None
    if now.weekday() == 4 and now.hour < 18:
        return None
    friday = now.date() - datetime.timedelta(days=(now.weekday() - 4) % 7)
    return friday.isoformat()


async def sleep_to_next_minute():
    """Чекає до початку наступної хвилини (щоб запускатися рівно в :00 секунд)."""
    now = datetime.datetime.now(tz=KYIV_TZ)
    nxt = (now + datetime.timedelta(minutes=1)).replace(second=0, microsecond=0)
    await asyncio.sleep((nxt - now).total_seconds())


def build_dt_for_today(hhmm: str, now: datetime.datetime) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


async def check_lessons():
    while True:
        # Поза шкільним часом навіть не ходимо в БД: раніше цикл щохвилини
        # будив усіх користувачів цілодобово, включно з канікулами й ніччю
        if not is_school_time(datetime.datetime.now(KYIV_TZ)):
            await asyncio.sleep(IDLE_SLEEP_SEC)
            continue

        if nz_blocked():
            await alert_nz_blocked()
            await sleep_to_next_minute()
            continue

        users = db.get_users_with_notify()
        now_ts = int(time.time())

        tasks = []
        for user_id, login, enc_password in users:
            try:
                vip_flag, expires = db.get_vip_status(user_id)
                is_vip = bool(vip_flag) and (expires == 0 or expires > now_ts)
                if not login or not enc_password or not is_vip:
                    continue
                tasks.append(_check_lessons_nz(user_id, login, enc_password))
            except Exception:
                logger.exception("Failed to schedule lesson check for user_id=%s", user_id)

        if tasks:
            # паралельно, щоб усі юзери встигали у вікно нагадування;
            # навантаження на скрапінг обмежує BG_SEMAPHORE і темп NZ_BG_RPS
            await asyncio.gather(*tasks)

        await sleep_to_next_minute()


async def _check_lessons_nz(user_id: int, login: str, enc_password: str):
    """NZ: скрапимо тільки коли якийсь урок у вікні нагадування.
    Скрап саме в момент перевірки (а не з ранкового кешу) — щоб побачити
    посилання, яке вчитель додав за 10 хвилин до уроку."""
    try:
        now = datetime.datetime.now(KYIV_TZ)

        target_idx = target_time = target_key = target_dt = None
        for idx, lesson_time in enumerate(LESSON_TIMES, start=1):
            lesson_dt = build_dt_for_today(lesson_time, now)
            notify_dt = lesson_dt - datetime.timedelta(minutes=LEAD_MIN)
            # вікно аж до початку уроку: якщо тік запізнився, нагадування
            # все одно піде, а дублі відсікає SENT_REMINDERS
            if notify_dt <= now < lesson_dt:
                key = f"nz|{now.date().isoformat()}|{lesson_time}"
                if (user_id, key) not in SENT_REMINDERS:
                    target_idx, target_time, target_key, target_dt = idx, lesson_time, key, lesson_dt
                break

        if target_idx is None:
            return

        tries = REMINDER_TRIES.get((user_id, target_key), 0)
        if not reminder_fetch_due(tries, now, target_dt):
            return
        # рахуємо спробу до запиту: впала з помилкою — теж спроба, інакше
        # збій щохвилини повертав би той самий шквал
        REMINDER_TRIES[(user_id, target_key)] = tries + 1

        password = fernet.decrypt(enc_password.encode()).decode()
        async with BG_SEMAPHORE:
            schedule_text = await asyncio.to_thread(get_diary_schedule,
                login,
                password, days=["сьогодні"], user_id=user_id, db=db, fernet=fernet
            )

        lessons_list = []
        for line in schedule_text.splitlines():
            m = re.match(r"\d+\.\s*(.*)", line)
            if m:
                lessons_list.append(m.group(1).strip())

        if len(lessons_list) < target_idx:
            return

        lesson_name = lessons_list[target_idx - 1]
        if not has_conf_link(lesson_name):
            return  # посилання ще нема — друга спроба ближче до уроку

        minutes_left = max(1, math.ceil((target_dt - now).total_seconds() / 60))
        text = (
            f"🔔 Нагадування: через {minutes_left} хв починається "
            f"<b>{lesson_name}</b> о <b>{target_time}</b>."
        )
        if await safe_send(user_id, text, parse_mode="HTML", disable_web_page_preview=False):
            SENT_REMINDERS.add((user_id, target_key))
    except Exception:
        logger.exception("NZ lesson reminder failed for user_id=%s", user_id)


async def check_grades():
    while True:
        if nz_blocked():
            await alert_nz_blocked()
            await asyncio.sleep(60 * 10)
            continue

        started = time.monotonic()
        users = db.get_users_with_grades_notify()  # (user_id, login, enc_password, notify_self)
        for user_id, login, enc_password, notify_self in users:
            if nz_blocked():
                break
            try:
                vip_flag, expires = db.get_vip_status(user_id)
                now_ts = int(time.time())
                is_vip = bool(vip_flag) and (expires == 0 or expires > now_ts)
                if not is_vip or not login or not enc_password:
                    continue

                password = fernet.decrypt(enc_password.encode()).decode()

                async with BG_SEMAPHORE:
                    events = await asyncio.to_thread(get_grade_events,
                        login,
                        password,
                        20, user_id=user_id, db=db, fernet=fernet
                    )

                if not events:
                    continue

                last = set(db.get_last_grade_hashes(user_id))

                # первый запуск: запоминаем самый свежий и НЕ шлём историю
                if not last:
                    db.set_last_grade_hashes(user_id, [e["hash"] for e in events[:3]])
                    continue

                new_events = []
                for ev in events:
                    if ev["hash"] in last:
                        break
                    new_events.append(ev)

                if new_events:
                    # отправим в нормальном виде (без простыни)
                    lines = ["🆕 <b>Нові оцінки:</b>"]
                    sent = new_events[:10]
                    for ev in sent:
                        lines.append(f"• <b>{escape(ev['name'])}</b>:\n{escape(ev['text'])}")

                    delivered = False
                    if notify_self:
                        delivered = await safe_send(user_id, "\n\n".join(lines), disable_web_page_preview=True)
                    for parent_id, _, child_name in db.get_parents(user_id):
                        delivered |= await safe_send(
                            parent_id,
                            f"🆕 <b>Нові оцінки — {escape(child_name or 'дитина')}:</b>\n\n"
                            + "\n\n".join(lines[1:]),
                            disable_web_page_preview=True,
                        )
                    # хеши фиксируем только после успешной отправки:
                    # если Telegram не принял — попробуем в следующем цикле
                    if delivered:
                        db.set_last_grade_hashes(user_id, [e["hash"] for e in events[:3]])
                    await asyncio.sleep(0.25)

            except Exception:
                logger.exception("Grade notification check failed for user_id=%s", user_id)

        # спимо шматками: о 7:00 інтервал стає коротким, і прохід стартує
        # одразу, а не наприкінці двогодинної нічної паузи
        while time.monotonic() - started < grades_check_interval(datetime.datetime.now(KYIV_TZ)):
            await asyncio.sleep(60)


async def memory_cleaner_task():
    """Фонова задача для очистки оперативної пам'яті та застарілих записів."""
    while True:
        await asyncio.sleep(3600)  # Запускаем раз в 1 час (3600 сек)

        # 1. Кеші "тут і зараз": якщо юзер захоче через годину — згенерує заново
        WRAPPED_CACHE.clear()
        HW_AI_CACHE.clear()
        cleanup_session_cache()
        clear_grade_statement_cache()

        now = datetime.datetime.now(KYIV_TZ)
        today = now.date().isoformat()

        # 2. SENT_REMINDERS: ключі формату "nz|YYYY-MM-DD|..." —
        # прибираємо все, що не за сьогодні
        stale = {
            item for item in SENT_REMINDERS
            if len(item[1].split("|")) < 2 or item[1].split("|")[1] != today
        }
        SENT_REMINDERS.difference_update(stale)
        for item in [k for k in REMINDER_TRIES if k[1].split("|")[1:2] != [today]]:
            REMINDER_TRIES.pop(item, None)

        # 3. Рейт-ліміти, старші за годину (інакше словник росте безмежно)
        cutoff = time.time() - 3600
        for key in [k for k, ts in USER_LAST_CALL.items() if ts < cutoff]:
            USER_LAST_CALL.pop(key, None)

        # 4. Завислі FSM-стани (юзер кинув авторизацію і пішов)
        try:
            db.fsm_purge_older_than(48 * 3600)
        except Exception:
            logger.exception("FSM purge failed")

        # 5. Примусовий збір сміття — прибирає «висячі» об'єкти
        # картинок і буферів, важливо на VPS з малим обсягом RAM
        gc.collect()


async def _send_weekly_wrapped(user_id: int, login: str, enc_password: str, week_key: str):
    if not db.try_claim_weekly_wrapped(user_id, week_key):
        return

    photo_bio = None
    try:
        password = fernet.decrypt(enc_password.encode()).decode()
        now = datetime.datetime.now(KYIV_TZ)
        days_back = now.weekday() + 1

        async with BG_SEMAPHORE:
            grades, text = await asyncio.to_thread(
                get_diary_grades,
                login,
                password,
                days_back,
                user_id=user_id,
                db=db,
                fernet=fernet,
            )

        values = [value for value in grades.values() if isinstance(value, (int, float))]
        counts = re.findall(r'\((\d+)\s+оцінок\)', text or "")
        total = sum(map(int, counts)) if counts else len(values)

        if not values or total <= 0:
            if re.search(r"помил|не вдалося|csrf|токен", text or "", re.IGNORECASE):
                db.set_weekly_wrapped_status(user_id, week_key, "error", (text or "Помилка отримання оцінок").strip())
            else:
                db.set_weekly_wrapped_status(user_id, week_key, "no_grades", "За останній тиждень оцінок немає")
            return

        filtered = {key: value for key, value in grades.items() if isinstance(value, (int, float))}
        avg = round(sum(values) / len(values), 1)
        top_subject = max(filtered.items(), key=lambda item: item[1])[0] if filtered else "Тиша..."

        photo_bio = await asyncio.to_thread(
            draw_wrapped,
            username="Учень",
            avg_grade=avg,
            lessons_count=total,
            top_subject=top_subject,
            is_vip=False,
            style_name="default",
        )
        photo = BufferedInputFile(photo_bio.read(), filename="weekly_wrapped.png")
        sent = await safe_send(
            user_id,
            "📊 <b>Твій тижневий NZ Wrapped!</b>\n"
            f"Оцінок отримано: <b>{total}</b>\n"
            f"Середній бал: <b>{avg:.1f}</b>",
            photo=photo,
            parse_mode="HTML",
        )
        if sent:
            db.set_weekly_wrapped_status(user_id, week_key, "sent", "")
        else:
            db.set_weekly_wrapped_status(user_id, week_key, "error", "Telegram не прийняв повідомлення")
    except InvalidCredentials as exc:
        # пароль на nz.ua змінили — до кінця тижня не логінимось щогодини
        # (шквал невдалих логінів і є те, за що Cloudflare ріже /login)
        db.set_weekly_wrapped_status(user_id, week_key, "bad_credentials", str(exc))
    except NZBlocked:
        db.set_weekly_wrapped_status(user_id, week_key, "error", "NZ.ua блокує бота")
    except Exception as exc:
        logger.exception("Weekly Wrapped failed for user_id=%s", user_id)
        db.set_weekly_wrapped_status(user_id, week_key, "error", str(exc))
    finally:
        if photo_bio is not None:
            photo_bio.close()


async def weekly_wrapped_task():
    """Send each logged-in user one weekly Wrapped from Friday 18:00 through Sunday."""
    while True:
        week_key = weekly_wrapped_week_key()
        if week_key and not nz_blocked():
            tasks = [
                _send_weekly_wrapped(user_id, login, enc_password, week_key)
                for user_id, login, enc_password in db.get_users_with_credentials()
            ]
            if tasks:
                await asyncio.gather(*tasks)
        await asyncio.sleep(WEEKLY_WRAPPED_POLL_SEC)


async def _fetch_digest_parts(user_id: int, login: str, enc_password: str):
    """Тягне розклад і ДЗ на сьогодні. Повертає (schedule, homework)."""
    password = fernet.decrypt(enc_password.encode()).decode()

    async with BG_SEMAPHORE:
        schedule = await asyncio.to_thread(
            get_diary_schedule, login, password, days=["сьогодні"], user_id=user_id, db=db, fernet=fernet
        )

    if not has_lessons(schedule):
        return schedule, ""

    homework = ""
    try:
        async with BG_SEMAPHORE:
            homework = await asyncio.to_thread(
                get_diary_homework, login, password, days=["сьогодні"], user_id=user_id, db=db, fernet=fernet
            )
    except Exception:
        # розклад важливіший за ДЗ — без нього дайджест все одно корисний
        logger.exception("Digest homework fetch failed for user_id=%s", user_id)

    return schedule, homework


async def send_digest_to(user_id: int, login: str, enc_password: str, is_vip: bool) -> bool:
    """True якщо дайджест надіслано. Порожній день — не надсилаємо нічого."""
    try:
        schedule, homework = await _fetch_digest_parts(user_id, login, enc_password)
        if not has_lessons(schedule):
            return False

        kb = None if is_vip else InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⭐️ Хочу щоранку", callback_data="vip_menu")]
        ])

        return await safe_send(user_id,
            build_digest_text(schedule, homework, is_vip), parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb
        )
    except Exception:
        logger.exception("Digest failed for user_id=%s", user_id)
        return False


async def morning_digest_task():
    """07:30 — дайджест дня. VIP щодня, решта по понеділках (з апселом)."""
    while True:
        now = datetime.datetime.now(KYIV_TZ)
        nxt = now.replace(hour=DIGEST_HOUR, minute=DIGEST_MINUTE, second=0, microsecond=0)
        if nxt <= now:
            nxt += datetime.timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())

        try:
            today = datetime.datetime.now(KYIV_TZ)
            if today.weekday() >= 5:
                continue  # вихідні — уроків нема, не скрапимо взагалі

            if nz_blocked():
                logger.warning("Morning digest skipped: NZ.ua is blocking the bot")
                await alert_nz_blocked()
                continue

            is_monday = today.weekday() == 0
            recipients = [
                row for row in db.get_digest_recipients(DIGEST_ACTIVE_DAYS)
                if is_monday or row[3]  # row[3] = is_vip
            ]
            logger.info("Morning digest: %s recipients (monday=%s)", len(recipients), is_monday)

            sent = 0
            # чанками, щоб не тримати тисячу корутин на low-RAM VPS
            for i in range(0, len(recipients), 25):
                chunk = recipients[i:i + 25]
                results = await asyncio.gather(*[
                    send_digest_to(uid, login, pwd, is_vip)
                    for uid, login, pwd, is_vip in chunk
                ])
                sent += sum(1 for ok in results if ok)
                await asyncio.sleep(1)

            logger.info("Morning digest done: sent=%s", sent)
        except Exception:
            logger.exception("Morning digest task failed")


async def check_homework():
    """Пуш про нове ДЗ з Нових Знань."""
    while True:
        # ДЗ задають протягом навчального дня — вночі й на вихідних не скрапимо
        if not is_school_time(datetime.datetime.now(KYIV_TZ)):
            await asyncio.sleep(IDLE_SLEEP_SEC)
            continue

        if nz_blocked():
            await alert_nz_blocked()
            await asyncio.sleep(60 * 10)
            continue

        for user_id, login, enc_password in db.get_users_with_homework_notify():
            if nz_blocked():
                break
            try:
                if not login or not enc_password:
                    continue

                vip_flag, expires = db.get_vip_status(user_id)
                now_ts = int(time.time())
                if not (bool(vip_flag) and (expires == 0 or expires > now_ts)):
                    continue

                password = fernet.decrypt(enc_password.encode()).decode()
                async with BG_SEMAPHORE:
                    events = await asyncio.to_thread(get_homework_events, login, password, days=["сьогодні", "завтра"], user_id=user_id, db=db, fernet=fernet
                    )

                if not events:
                    continue

                known = db.get_homework_hashes(user_id)
                current = [e["hash"] for e in events]

                # перший запуск: запам'ятовуємо стан і НЕ шлемо всю історію
                if not known:
                    db.set_homework_hashes(user_id, current)
                    continue

                known_set = set(known)
                new_events = [e for e in events if e["hash"] not in known_set]
                if not new_events:
                    continue

                lines = ["📕 <b>Нове домашнє завдання</b>", ""]
                for ev in new_events[:5]:
                    lines.append(f"• <b>{escape(ev['subject'])}</b> ({escape(ev['day'])}):")
                    lines.append(f"<blockquote expandable>{escape(ev['hw'])}</blockquote>")
                if len(new_events) > 5:
                    lines.append(f"\n<i>…і ще {len(new_events) - 5}</i> — /homework")

                # хеші фіксуємо лише після успішної відправки
                if await safe_send(user_id, "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True):
                    merged = current + [h for h in known if h not in set(current)]
                    db.set_homework_hashes(user_id, merged)
                await asyncio.sleep(0.25)

            except Exception:
                logger.exception("Homework notification failed for user_id=%s", user_id)

        await asyncio.sleep(20 * 60)


WINBACK_GRACE_SEC = 48 * 3600  # тримати синхронно з handlers/vip.py
VIP_EXPIRY_NOTICE_SEC = 48 * 3600


async def vip_expiry_task():
    """Воронка закінчення VIP: нагадування за ~добу до кінця
    і win-back знижка протягом 48 годин після."""
    while True:
        try:
            winback_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔥 Продовжити за 50 ⭐️ (-33%)", callback_data="buy_winback")],
                [InlineKeyboardButton(text="👨‍👩‍👧 Попросити батьків", callback_data="pa:menu")],
            ])

            for user_id, expires in db.get_vips_expiring_within(VIP_EXPIRY_NOTICE_SEC):
                hours_left = max(1, math.ceil((expires - time.time()) / 3600))
                if await safe_send(user_id,
                    f"⏳ <b>Твій VIP закінчується приблизно через {hours_left} годин!</b>\n"
                    "Після цього вимкнуться ⏰ нагадування перед уроками "
                    "і 🔔 сповіщення про оцінки.\n\n"
                    "Продовжити зараз зі знижкою:\n"
                    f"Або запроси <b>{REF_REWARD_INVITES}</b> друга за своїм посиланням "
                    "і продовж VIP безкоштовно!\n"
                    f"https://t.me/{BOT_USERNAME}?start={user_id}",
                    parse_mode="HTML", reply_markup=winback_kb
                ):
                    db.set_expiry_stage(user_id, 1)
                await asyncio.sleep(0.25)

            for user_id, expires in db.get_vips_just_expired(WINBACK_GRACE_SEC):
                delivered = await safe_send(user_id,
                    "😔 <b>VIP закінчився</b> — нагадування і сповіщення вимкнено.\n\n"
                    "🎁 Тільки <b>48 годин</b>: місяць VIP за <b>50 ⭐️ замість 75</b>\n\n"
                    f"Або запроси <b>{REF_REWARD_INVITES}</b> друга за своїм посиланням "
                    "і продовж VIP безкоштовно!\n"
                    f"https://t.me/{BOT_USERNAME}?start={user_id}",
                    parse_mode="HTML", reply_markup=winback_kb
                )
                if delivered:
                    db.record_command_metric("funnel:winback_sent", 0)
                # батьки — ті, хто справді може заплатити
                from handlers.parents import parent_kb  # lazy: handlers імпортують services
                for parent_id, _, child_name in db.get_parents(user_id):
                    if await safe_send(parent_id,
                        f"⏸ <b>Сповіщення про оцінки {escape(child_name or 'дитини')} на паузі</b> — "
                        "VIP закінчився.\n\nПродовжити можна кнопками нижче:",
                        parse_mode="HTML", reply_markup=parent_kb(user_id, active=False)
                    ):
                        delivered = True
                        db.record_command_metric("funnel:parent_winback_sent", 0)
                    await asyncio.sleep(0.25)
                if delivered:
                    db.set_expiry_stage(user_id, 2)
                await asyncio.sleep(0.25)
        except Exception:
            logger.exception("VIP expiry check failed")

        await asyncio.sleep(3600)


async def daily_backup_task():
    """Щоденний бекап бази о ~03:30: там платні підписки, втрачати не можна."""
    while True:
        now = datetime.datetime.now(KYIV_TZ)
        nxt = now.replace(hour=3, minute=30, second=0, microsecond=0)
        if nxt <= now:
            nxt += datetime.timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())

        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            dest = os.path.join(BACKUP_DIR, f"data-{datetime.date.today().isoformat()}.db")
            await asyncio.to_thread(db.backup_to, dest)

            files = sorted(
                f for f in os.listdir(BACKUP_DIR)
                if f.startswith("data-") and f.endswith(".db")
            )
            for old in files[:-BACKUP_KEEP]:
                os.remove(os.path.join(BACKUP_DIR, old))
            logger.info("DB backup created: %s", dest)
        except Exception:
            logger.exception("DB backup failed")
