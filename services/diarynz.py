import re
import html
import math
import os
import logging
import json
import threading
import contextvars
import functools
import inspect
import time
import zlib
from contextlib import contextmanager
from concurrent.futures import Future
from collections import Counter, defaultdict
from urllib.parse import urljoin
import hashlib
import pytz
import requests
from curl_cffi import requests as curl_requests, CurlOpt
from bs4 import BeautifulSoup
import datetime

from services.digest import homework_hash, NO_HOMEWORK
from services import rich

logger = logging.getLogger(__name__)
_SESSION_LOCKS: dict[int, threading.RLock] = {}
_SESSION_LOCKS_GUARD = threading.Lock()
_SCRAPER_CACHE: dict[int, dict] = {}
_SCRAPER_CACHE_TTL = 20 * 60
_GRADE_STATEMENT_CACHE: dict[int, dict] = {}
# Кожен scraper тримає TCP-з'єднання і Cloudflare-кліренс у пам'яті.
# На VPS з 1 ГБ RAM необмежений кеш — прямий шлях до OOM у години пік,
# тому витісняємо найдавніше використані.
_SCRAPER_CACHE_MAX = 40
_INFLIGHT_CALLS: dict[tuple, Future] = {}
_INFLIGHT_GUARD = threading.Lock()


class InvalidCredentials(Exception):
    pass


class NZBlocked(Exception):
    """Cloudflare перед NZ.ua не пускає бота: 403 + cf-mitigated або 429 rate limit."""


# Запобіжник: побачили блокування — 15 хвилин узагалі не ходимо на сайт.
# Без нього кожен юзер і кожна фонова перевірка (уроки — щохвилини!) билися
# б у 403, а шквал запитів з однієї IP тільки продовжує блокування.
# Після паузи перший же запит перевіряє, чи зняли блок.
NZ_BLOCK_PAUSE = 15 * 60
_nz_blocked_at = 0.0


def nz_blocked() -> bool:
    return time.time() - _nz_blocked_at < NZ_BLOCK_PAUSE


def _raise_if_blocked(resp=None):
    """Без resp — перевірка запобіжника перед запитом; з resp — розбір відповіді."""
    global _nz_blocked_at
    if resp is None:
        if nz_blocked():
            raise NZBlocked("NZ.ua is blocking the bot (paused)")
        return
    # 429 — rate limit (Cloudflare на /login після шквалу перелогінів):
    # продовжувати долбити означає лише продовжувати бан
    if resp.status_code == 429 or (resp.status_code == 403 and _is_cloudflare_block(resp)):
        _nz_blocked_at = time.time()
        logger.warning("NZ.ua answered %s cf-mitigated=%s, pausing requests for %ss",
                       resp.status_code, resp.headers.get("cf-mitigated"), NZ_BLOCK_PAUSE)
        raise NZBlocked(f"NZ.ua is blocking the bot ({resp.status_code})")


_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _is_cloudflare_block(resp) -> bool:
    """403 від Cloudflare, а не від самого сайту: challenge (cf-mitigated) або
    сторінка бану IP «Access denied | … used Cloudflare to restrict access» —
    у неї cf-mitigated немає, і без цієї перевірки бот сотнями ловив
    «Не удалось получить CSRF токен» замість паузи."""
    if resp.headers.get("cf-mitigated"):
        return True
    title = _TITLE_RE.search((resp.text or "")[:5000])
    return bool(title and "cloudflare" in title.group(1).lower())


LINK_PRIORITIES = [
    "meet.google.com",
    "zoom.us",
]

BASE = "https://nz.ua"

DEFAULT_HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Referer": "https://nz.ua/",
    "Origin": "https://nz.ua",
}


def pick_best_link(box):
    links = [
        a.get("href")
        for a in box.select(".diary-lesson-text a")
        if a.get("href") and a.get("href").startswith("https://")
    ]

    if not links:
        return None

    for domain in LINK_PRIORITIES:
        for href in links:
            if domain in href:
                return href

    return links[0]


def _dump_cookies(scraper) -> str:
    cookies = []
    for cookie in scraper.cookies.jar:
        rest = {}
        for key, value in (getattr(cookie, "_rest", {}) or {}).items():
            if value is None or isinstance(value, (str, int, float, bool)):
                rest[str(key)] = value
            else:
                rest[str(key)] = str(value)

        cookies.append({
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain or "",
            "path": cookie.path or "/",
            "secure": bool(cookie.secure),
            "expires": cookie.expires,
            "rest": rest,
        })

    payload = {
        "version": 2,
        "cookies": sorted(cookies, key=lambda c: (c["domain"], c["path"], c["name"])),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _load_cookies(scraper, raw_cookies: str):
    payload = json.loads(raw_cookies)

    if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
        # user_agent зі старих (cloudscraper) записів ігноруємо: UA задає
        # impersonate, і чужий UA поверх Chrome-TLS — прямий тригер Cloudflare
        scraper.cookies.clear()
        for item in payload["cookies"]:
            name = item.get("name")
            value = item.get("value")
            if not name or value is None:
                continue

            cookie = requests.cookies.create_cookie(
                name=name,
                value=value,
                domain=item.get("domain") or "",
                path=item.get("path") or "/",
                secure=bool(item.get("secure")),
                expires=item.get("expires"),
                rest=item.get("rest") or {},
            )
            scraper.cookies.jar.set_cookie(cookie)
        return

    # Legacy format: {"PHPSESSID": "...", ...}
    if isinstance(payload, dict):
        scraper.cookies.update(payload)


def _session_signature(raw_cookies: str):
    try:
        payload = json.loads(raw_cookies)
    except (TypeError, ValueError):
        return None

    if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
        cookies = [
            (
                item.get("domain") or "",
                item.get("path") or "/",
                item.get("name"),
                item.get("value"),
                bool(item.get("secure")),
                item.get("expires"),
                tuple(sorted((item.get("rest") or {}).items())),
            )
            for item in payload["cookies"]
            if item.get("name")
        ]
        return payload.get("user_agent"), tuple(sorted(cookies))

    if isinstance(payload, dict):
        return None, tuple(sorted(payload.items()))

    return None


def _record_nz_event(db, event: str):
    if not db:
        return
    try:
        db.record_nz_session_event(event)
    except Exception:
        logger.exception("Failed to record NZ session metric event=%s", event)


def _get_session_lock(user_id: int) -> threading.RLock:
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(user_id)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[user_id] = lock
        return lock


@contextmanager
def _user_session_scope(user_id: int | None):
    if user_id is None:
        yield
        return

    lock = _get_session_lock(user_id)
    with lock:
        yield


def _with_user_session_lock(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        user_id = kwargs.get("user_id")
        if user_id is None:
            try:
                user_id = inspect.signature(func).bind_partial(*args, **kwargs).arguments.get("user_id")
            except TypeError:
                user_id = None

        with _user_session_scope(user_id):
            return func(*args, **kwargs)

    return wrapper


# Ліміт темпу для ФОНОВИХ запитів (оцінки, ДЗ, нагадування, Wrapped, дайджест).
# Саме фон дає майже все навантаження: після роздачі VIP усім він ходив на
# сайт за кожного юзера, і Cloudflare забанив IP. Кнопки юзерів не гальмуємо —
# люди не клікають тисячами, а чекати хвилину на розклад ніхто не стане.
# Прапорець ставить main.supervised для фонових задач; asyncio.to_thread
# переносить його в потік, де робиться запит.
nz_background = contextvars.ContextVar("nz_background", default=False)
_BG_RATE_LOCK = threading.Lock()
_bg_next_slot = 0.0


def _background_rps() -> float:
    try:
        return max(float(os.getenv("NZ_BG_RPS") or 3), 0.05)
    except ValueError:
        return 3.0


def _wait_background_slot():
    """Рівномірно розставляє фонові запити: не частіше NZ_BG_RPS на секунду."""
    global _bg_next_slot
    if not nz_background.get():
        return
    with _BG_RATE_LOCK:
        now = time.monotonic()
        slot = max(now, _bg_next_slot)
        _bg_next_slot = slot + 1 / _background_rps()
    if slot > now:
        time.sleep(slot - now)   # поза локом: інші потоки бронюють наступні слоти


class _Session(curl_requests.Session):
    def request(self, *args, **kwargs):
        _wait_background_slot()
        return super().request(*args, **kwargs)


def _new_scraper():
    # TLS/HTTP2-відбиток справжнього Chrome — Cloudflare бачить браузер, а не Python.
    # IP дата-центру (і навіть Cloudflare Workers) nz.ua все одно відповідає
    # 403 challenge, тому за потреби ходимо через проксі: NZ_PROXY, наприклад
    # socks5h://127.0.0.1:40000 (Cloudflare WARP) або http://user:pass@host:port.
    # Env читаємо тут, а не при імпорті: модуль може імпортуватись раніше load_dotenv.
    # Тільки IPv4: IPv6-адреси WARP nz.ua банить («Attention Required!»), а IPv4 —
    # пускає. Діє, коли DNS резолвить бот: проксі socks5://, не socks5h://.
    return _Session(impersonate="chrome", proxy=os.getenv("NZ_PROXY") or None,
                    curl_options={CurlOpt.IPRESOLVE: 1})  # 1 = CURL_IPRESOLVE_V4


def _get_scraper(user_id: int | None):
    if user_id is None:
        return _new_scraper(), False

    now = time.time()
    with _SESSION_LOCKS_GUARD:
        item = _SCRAPER_CACHE.get(user_id)
        if item and now - item["last_used"] <= _SCRAPER_CACHE_TTL:
            item["last_used"] = now
            return item["scraper"], True

        if item:
            try:
                item["scraper"].close()
            except Exception:
                pass

        scraper = _new_scraper()
        _SCRAPER_CACHE[user_id] = {"scraper": scraper, "last_used": now}

        # витісняємо найдавніше використані, поки не влізе в ліміт
        while len(_SCRAPER_CACHE) > _SCRAPER_CACHE_MAX:
            oldest_id = min(_SCRAPER_CACHE, key=lambda uid: _SCRAPER_CACHE[uid]["last_used"])
            if oldest_id == user_id:
                break
            evicted = _SCRAPER_CACHE.pop(oldest_id)
            try:
                evicted["scraper"].close()
            except Exception:
                pass

        return scraper, False


def _release_scraper(user_id: int | None, scraper, keep: bool):
    if keep:
        if user_id is not None:
            with _SESSION_LOCKS_GUARD:
                item = _SCRAPER_CACHE.get(user_id)
                if item and item.get("scraper") is scraper:
                    item["last_used"] = time.time()
        return
    scraper.close()


# Сторінка щоденника містить увесь тиждень: розклад, ДЗ і посилання, тож після
# уроків кнопки «сьогодні/завтра/день/ДЗ» обслуговує одне завантаження.
# До 15:00 кешу немає навмисно: учитель може додати посилання на онлайн-урок
# будь-якої хвилини, і застаріла сторінка коштувала б учню уроку.
DIARY_URL = "https://nz.ua/schedule/diary"
DIARY_CACHE_FROM_HOUR = 15
DIARY_CACHE_TTL = 10 * 60
_PAGE_CACHE_MAX = 200            # сторінки стиснуті: на VPS 1 ГБ RAM
_KYIV_TZ = pytz.timezone("Europe/Kiev")
_PAGE_CACHE: dict[tuple, tuple[float, bytes]] = {}

# Оцінки неактивних семестрів майже не змінюються, а коштують двох запитів кожен
PAST_SEMESTER_TTL = 24 * 3600
_PAST_SEMESTER_MAX = 2000
_PAST_SEMESTER_CACHE: dict[tuple, tuple[float, dict]] = {}
_DATA_CACHE_LOCK = threading.Lock()


def _account_key(login: str, password: str) -> str:
    """Частина ключа кешу: інший акаунт або новий пароль не отримає чужих даних
    і не «пройде» перевірку входу на закешованій сторінці."""
    return hashlib.sha256(f"{login}\0{password}".encode()).hexdigest()


def _diary_cache_active(now: datetime.datetime | None = None) -> bool:
    # після півночі знову False, тож «сьогодні» не переживе зміну дати
    return (now or datetime.datetime.now(_KYIV_TZ)).hour >= DIARY_CACHE_FROM_HOUR


def _cache_put(cache: dict, limit: int, key: tuple, value):
    with _DATA_CACHE_LOCK:
        cache.pop(key, None)
        cache[key] = (time.time(), value)
        while len(cache) > limit:
            cache.pop(next(iter(cache)))   # dict тримає порядок: перший — найстаріший


def _cache_get(cache: dict, ttl: int, key: tuple):
    with _DATA_CACHE_LOCK:
        item = cache.get(key)
    return item[1] if item and time.time() - item[0] < ttl else None


def _cached_page(user_id: int | None, account: str, url: str) -> BeautifulSoup | None:
    if user_id is None or not _diary_cache_active():
        return None
    page = _cache_get(_PAGE_CACHE, DIARY_CACHE_TTL, (user_id, account, url))
    return BeautifulSoup(zlib.decompress(page).decode(), "html.parser") if page else None


def _store_page(user_id: int | None, account: str, url: str, soup: BeautifulSoup):
    # без .diary-item це помилка сайту чи форма входу — таке не запам'ятовуємо
    if user_id is not None and _diary_cache_active() and soup.select_one(".diary-item"):
        _cache_put(_PAGE_CACHE, _PAGE_CACHE_MAX, (user_id, account, url), zlib.compress(str(soup).encode()))


def _forget_user_data(user_id: int):
    with _DATA_CACHE_LOCK:
        for cache in (_PAGE_CACHE, _PAST_SEMESTER_CACHE):
            for key in [k for k in cache if k[0] == user_id]:
                del cache[key]


def _drop_expired_data():
    now = time.time()
    with _DATA_CACHE_LOCK:
        for cache, ttl in ((_PAGE_CACHE, DIARY_CACHE_TTL), (_PAST_SEMESTER_CACHE, PAST_SEMESTER_TTL)):
            for key in [k for k, item in cache.items() if now - item[0] >= ttl]:
                del cache[key]


def clear_user_session_cache(user_id: int):
    _forget_user_data(user_id)
    with _SESSION_LOCKS_GUARD:
        item = _SCRAPER_CACHE.pop(user_id, None)
    if item:
        try:
            item["scraper"].close()
        except Exception:
            pass


def cleanup_session_cache(max_idle: int = _SCRAPER_CACHE_TTL):
    _drop_expired_data()
    now = time.time()
    expired = []
    with _SESSION_LOCKS_GUARD:
        for user_id, item in list(_SCRAPER_CACHE.items()):
            if now - item["last_used"] > max_idle:
                expired.append((user_id, item))
                _SCRAPER_CACHE.pop(user_id, None)

    for _, item in expired:
        try:
            item["scraper"].close()
        except Exception:
            pass


def _dedupe_key(func, args: tuple, kwargs: dict):
    user_id = kwargs.get("user_id")
    try:
        bound = inspect.signature(func).bind_partial(*args, **kwargs)
        arguments = dict(bound.arguments)
        user_id = user_id if user_id is not None else arguments.get("user_id")
        arguments.pop("password", None)
        arguments.pop("db", None)
        arguments.pop("fernet", None)
        stable_args = tuple(sorted((key, repr(value)) for key, value in arguments.items()))
        return func.__name__, user_id, stable_args
    except Exception:
        pass

    stable_kwargs = tuple(sorted(
        (key, repr(value))
        for key, value in kwargs.items()
        if key not in {"password", "db", "fernet"}
    ))
    safe_args = args[:1] + args[2:]
    return func.__name__, user_id, repr(safe_args), stable_kwargs


def _dedupe_call(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        key = _dedupe_key(func, args, kwargs)
        with _INFLIGHT_GUARD:
            future = _INFLIGHT_CALLS.get(key)
            if future is None:
                future = Future()
                _INFLIGHT_CALLS[key] = future
                owner = True
            else:
                owner = False

        if not owner:
            return future.result()

        try:
            value = func(*args, **kwargs)
            future.set_result(value)
            return value
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            with _INFLIGHT_GUARD:
                _INFLIGHT_CALLS.pop(key, None)

    return wrapper


def _is_login_page(soup: BeautifulSoup) -> bool:
    return bool(
        soup.find("input", {"name": "_csrf"})
        and (
                soup.find("input", {"name": "LoginForm[login]"})
                or soup.find("input", {"name": "LoginForm[password]"})
                or soup.find("form", id="login-form")
        )
    )


def _session_looks_authorized(soup: BeautifulSoup) -> bool:
    if _is_login_page(soup):
        return False
    return bool(
        soup.select_one(".diary-item")
        or soup.select_one("table.marks-report")
        or soup.find("div", id="school-news-list")
        or soup.find("select", {"id": "personalselectform-semester_id"})
    )


def _login_nz(scraper, login: str, password: str):
    r = scraper.get("https://nz.ua/", timeout=10)
    _raise_if_blocked(r)
    soup = BeautifulSoup(r.text, "html.parser")
    csrf_tag = soup.find("input", {"name": "_csrf"})
    if not csrf_tag:
        raise RuntimeError("Не удалось получить CSRF токен.")
    csrf = csrf_tag["value"]

    # список пар, не dict: curl_cffi кодує dict без doseq і зіпсував би rememberMe
    data = [
        ("_csrf", csrf),
        ("LoginForm[login]", login),
        ("LoginForm[password]", password),
        ("LoginForm[rememberMe]", "0"),
        ("LoginForm[rememberMe]", "1"),
        ("ajax", "login-form"),
        ("login-button", "undefined"),
    ]

    resp_val = scraper.post("https://nz.ua/login", data=data, headers=DEFAULT_HEADERS, timeout=10)
    _raise_if_blocked(resp_val)
    try:
        j = resp_val.json()
    except ValueError:
        j = {}
    if j:
        errors = j if isinstance(j, dict) else {}
        msg = (errors.get("loginform-password") or errors.get("loginform-login") or [None])[0]
        if not msg:
            # не логін/пароль, а щось інше (капча, ліміт спроб, нове поле форми):
            # показуємо і логуємо справжню відповідь сайту, а не заглушку
            logger.warning("NZ login rejected with unexpected response: %.500s", resp_val.text)
            first = next((v for v in errors.values() if v), None)
            msg = (first[0] if isinstance(first, list) else first) or "Сталася невідома помилка"
        raise InvalidCredentials(msg)

    scraper.post("https://nz.ua/login", data=data, timeout=10)


def _extract_csrf(soup: BeautifulSoup, scraper=None) -> str | None:
    csrf_tag = soup.find("input", {"name": "_csrf"})
    if csrf_tag and csrf_tag.get("value"):
        return csrf_tag["value"]

    meta_tag = soup.find("meta", {"name": "csrf-token"})
    if meta_tag and meta_tag.get("content"):
        return meta_tag["content"]

    if scraper:
        resp = scraper.get("https://nz.ua/", timeout=10)
        root_soup = BeautifulSoup(resp.text, "html.parser")
        return _extract_csrf(root_soup)

    return None


def _selected_semester_id(select_box) -> str | None:
    selected_option = select_box.find("option", selected=True)
    return selected_option.get("value") if selected_option else None


def _current_semester_id(select_box) -> str | None:
    current_option = select_box.find("option", string=lambda text: text and "(поточний)" in text)
    return current_option.get("value") if current_option else None


def _change_semester(scraper, csrf: str, semester_id: str):
    scraper.post(
        f"{BASE}/site/semester-change",
        data={"_csrf": csrf, "semester_id": semester_id},
        headers=DEFAULT_HEADERS,
        timeout=10,
    )


def _ensure_current_semester(scraper, soup: BeautifulSoup, url: str, params: dict | None = None):
    semester_select = soup.find("select", {"id": "personalselectform-semester_id"})
    if not semester_select:
        return soup

    current_sem_id = _current_semester_id(semester_select)
    if not current_sem_id or _selected_semester_id(semester_select) == current_sem_id:
        return soup

    csrf = _extract_csrf(soup, scraper)
    if not csrf:
        return None

    _change_semester(scraper, csrf, current_sem_id)
    resp = scraper.get(url, params=params, timeout=10)
    return BeautifulSoup(resp.text, "html.parser")


def _open_authorized_page(
        scraper,
        user_id: int | None,
        login: str,
        password: str,
        db=None,
        fernet=None,
        url: str = "https://nz.ua/schedule/diary",
        params: dict | None = None,
):
    def save_current_cookies(previous_raw_cookies: str | None = None):
        if user_id is not None and db and fernet:
            raw_cookies = _dump_cookies(scraper)
            if previous_raw_cookies and _session_signature(previous_raw_cookies) == _session_signature(raw_cookies):
                return

            encrypted_cookies = fernet.encrypt(raw_cookies.encode()).decode()
            db.set_session_cookies(user_id, encrypted_cookies)

    _raise_if_blocked()
    if user_id is not None and db and fernet:
        encrypted = db.get_session_cookies(user_id)
        if encrypted:
            try:
                raw_cookies = fernet.decrypt(encrypted.encode()).decode()
                _load_cookies(scraper, raw_cookies)
            except Exception:
                logger.exception("Stored NZ session cookies are unreadable for user_id=%s", user_id)
                _record_nz_event(db, "cookie_error")
                db.delete_session_cookies(user_id)
            else:
                # Мережеві помилки, NZBlocked і помилки сайту летять нагору, сесію
                # НЕ стираємо: вона, найімовірніше, жива. Раніше будь-який таймаут
                # проксі стирав її — юзера перелогінювало, а шквал перелогінів
                # і є те, за що Cloudflare банить IP.
                resp = scraper.get(url, params=params, timeout=10)
                _raise_if_blocked(resp)
                soup = BeautifulSoup(resp.text, "html.parser")
                if _session_looks_authorized(soup):
                    save_current_cookies(raw_cookies)
                    _record_nz_event(db, "cookie_reuse")
                    logger.debug("Reused NZ session cookies for user_id=%s", user_id)
                    return resp, soup
                if resp.status_code >= 400 and not _is_login_page(soup):
                    raise RuntimeError(f"NZ.ua answered {resp.status_code}")
                logger.debug("Stored NZ session cookies are expired for user_id=%s", user_id)
                _record_nz_event(db, "cookie_expired")
                db.delete_session_cookies(user_id)

    logger.debug("Logging in to NZ for user_id=%s", user_id)
    _record_nz_event(db, "login")
    _login_nz(scraper, login, password)

    resp = scraper.get(url, params=params, timeout=10)
    _raise_if_blocked(resp)
    soup = BeautifulSoup(resp.text, "html.parser")
    if _session_looks_authorized(soup):
        save_current_cookies()
        logger.debug("Saved fresh NZ session cookies for user_id=%s", user_id)
    return resp, soup


def _schedule_date(text: str) -> str:
    match = re.search(r'(\d{1,2}\s+[а-яіїє]+)', text)
    return match.group(1) if match else ""


def _schedule_link(box) -> str | None:
    btn = box.select_one("a.btn.btn-success")
    if btn:
        return btn.get("href")
    link = box.select_one(".diary-lesson-text a")
    href = link.get("href") if link else None
    return href if href and "nz.ua" not in href else None


def _schedule_lessons(item) -> list[dict]:
    lessons = []
    for box in item.select(".diary-box"):
        subject_tag = box.select_one(".diary-item__label")
        time_tag = box.select_one(".diary-item__time")
        lessons.append({
            "subject": subject_tag.get_text(strip=True) if subject_tag else "——",
            "time": " - ".join(t.strip() for t in time_tag.stripped_strings) if time_tag else None,
            "meet": _schedule_link(box),
        })
    return lessons


def _collect_schedule(soup: BeautifulSoup, days: list[str]) -> dict[str, list[dict]]:
    """Парсить розклад зі сторінки щоденника у {«Сьогодні — 19 листопада»: [...]}."""
    schedule_by_day = {}
    for item in soup.select(".diary-item"):
        title_tag = item.select_one(".diary-item__title")
        if not title_tag:
            continue
        title_text = title_tag.get_text(strip=True).lower()

        if "сьогодні" in title_text or "сегодня" in title_text:
            base_name = "сьогодні"
        elif "завтра" in title_text:
            base_name = "завтра"
        else:
            base_name = title_text.split(",")[0].strip()

        if base_name not in days:
            continue

        date_part = _schedule_date(title_text)
        name = base_name.capitalize()
        schedule_by_day[f"{name} — {date_part}" if date_part else name] = _schedule_lessons(item)
    return schedule_by_day


def _next_page_url(soup: BeautifulSoup, schedule: dict, days: list[str]) -> str | None:
    """Адреса наступного тижня, якщо просили «завтра», а на цій сторінці його нема."""
    if "завтра" not in days or any(k.lower().startswith("завтра") for k in schedule):
        return None
    link = soup.select_one("a.pnl-next.diary-link")
    href = link.get("href") if link else None
    return urljoin(BASE, href) if href else None


def _add_tomorrow(schedule: dict, next_soup: BeautifulSoup):
    item = next_soup.select_one(".diary-item")
    if not item:
        return
    title_tag = item.select_one(".diary-item__title")
    date_part = _schedule_date(title_tag.get_text(strip=True).lower()) if title_tag else ""
    schedule[f"Завтра — {date_part}" if date_part else "Завтра"] = _schedule_lessons(item)


def _fetch_diary(scraper, user_id, login, password, db, fernet) -> BeautifulSoup | None:
    """Свіжа сторінка щоденника (і в кеш, якщо він зараз діє); None — нема CSRF."""
    _, soup = _open_authorized_page(
        scraper, user_id, login, password, db=db, fernet=fernet, url=DIARY_URL
    )
    soup = _ensure_current_semester(scraper, soup, DIARY_URL)
    if soup is not None:
        _store_page(user_id, _account_key(login, password), DIARY_URL, soup)
    return soup


@_dedupe_call
@_with_user_session_lock
def get_schedule_data(
        login: str,
        password: str,
        days: list[str] | None = None,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> dict[str, list[dict]] | None:
    """{«Сьогодні — 19 листопада»: [{subject, time, meet}, ...]}; None — сайт не віддав CSRF."""
    if days is None:
        days = ["сьогодні", "завтра"]
    account = _account_key(login, password)

    soup = _cached_page(user_id, account, DIARY_URL)
    if soup is not None:
        schedule = _collect_schedule(soup, days)
        next_url = _next_page_url(soup, schedule, days)
        if not next_url:
            return schedule
        next_soup = _cached_page(user_id, account, next_url)
        if next_soup is not None:
            _add_tomorrow(schedule, next_soup)
            return schedule
        # наступного тижня в кеші нема — йдемо звичайним шляхом за обома

    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        soup = _fetch_diary(scraper, user_id, login, password, db, fernet)
        if soup is None:
            return None

        schedule = _collect_schedule(soup, days)
        next_url = _next_page_url(soup, schedule, days)
        if next_url:
            next_resp = scraper.get(next_url, timeout=10)
            _raise_if_blocked(next_resp)
            next_soup = BeautifulSoup(next_resp.text, "html.parser")
            _store_page(user_id, account, next_url, next_soup)
            _add_tomorrow(schedule, next_soup)
        return schedule
    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)


def format_schedule(schedule_by_day: dict[str, list[dict]] | None, is_tiktok_mode: bool = False) -> str:
    """Звичайний HTML-текст розкладу (сповіщення, дайджест, запасний варіант)."""
    if schedule_by_day is None:
        return "Не вдалося отримати CSRF токен."
    output = ""
    for day_header, lessons in schedule_by_day.items():
        output += f"📅 <b>{day_header}</b>\n"

        visible_lessons = rich.visible_lessons(lessons)
        if not visible_lessons: output += "<i>Уроків немає</i>\n"

        for i, lesson in enumerate(visible_lessons, start=1):
            output += f"{i}. "
            if lesson["time"]: output += f"<i>{lesson['time']}</i> "

            subject = html.escape(lesson["subject"])
            link = lesson['meet']

            if link and is_tiktok_mode:
                # 🔥🔥🔥 TIKTOK LOGIC 🔥🔥🔥
                # тут посилання лишається текстом: сенс режиму — показати
                # його на екрані, але приховати хвіст під спойлером
                output += subject
                if len(link) > 15:
                    output += f": {link[:-8]}<tg-spoiler>{link[-8:]}</tg-spoiler>"
                else:
                    output += f": <tg-spoiler>{link}</tg-spoiler>"
            elif link:
                # предмет-посилання замість «голого» URL: рядок стає
                # вдвічі коротшим і повідомлення не розпливається
                output += f'<a href="{html.escape(link, quote=True)}">{subject}</a> 🔗'
            else:
                output += subject
                if lesson['subject'] != "——":
                    output += ": —"
            output += "\n"
        output += "\n"


    if not output: return "Розклад не знайдено."
    return output


def get_diary_schedule(
        login: str,
        password: str,
        days: list[str] | None = None,
        is_tiktok_mode: bool = False,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> str:
    data = get_schedule_data(login, password, days=days, user_id=user_id, db=db, fernet=fernet)
    return format_schedule(data, is_tiktok_mode)


HW_RE = re.compile(r"Д\s*/\s*[зz]\s*:\s*(.*)", re.IGNORECASE | re.DOTALL)


def extract_homework(box) -> str | None:
    for p in box.select(".diary-lesson-row .diary-lesson-text p"):
        txt = p.get_text("\n", strip=True).replace("\xa0", " ").strip()

        m = HW_RE.search(txt)
        if not m:
            continue

        hw = (m.group(1) or "").strip()
        return hw if hw else None

    if box.select_one(".diary-add-red"):
        return "📌 ДЗ є у вкладці (натисни на предмет)"

    return None


def extract_hw_link(box) -> str | None:
    if not box.select_one(".diary-add-red"):
        return None

    a = box.select_one(".diary-add a[href]")
    if not a:
        return None

    href = a.get("href")
    if not href:
        return None

    if href.startswith("/"):
        return "https://nz.ua" + href

    return href


def _collect_homework(soup: BeautifulSoup, days: list[str]) -> dict[str, list[dict]]:
    """Парсить ДЗ зі сторінки щоденника у {день: [{subject, hw, link}, ...]}."""
    homework_by_day: dict[str, list[dict]] = {}

    for item in soup.select(".diary-item"):
        title_tag = item.select_one(".diary-item__title")
        if not title_tag:
            continue

        title_text = title_tag.get_text(" ", strip=True).lower()

        if "сьогодні" in title_text or "сегодня" in title_text:
            day_name = "сьогодні"
        elif "завтра" in title_text:
            day_name = "завтра"
        else:
            day_name = title_text.split(",")[0].strip()

        if day_name not in days:
            continue

        lessons = []

        for box in item.select(".diary-box"):
            subject_tag = box.select_one(".diary-item__label")
            subject = subject_tag.get_text(strip=True) if subject_tag else "——"

            hw_link = extract_hw_link(box)
            hw = extract_homework(box)
            if not hw:
                continue

            lessons.append({
                "subject": subject,
                "hw": hw,
                "link": hw_link
            })

        if lessons:
            homework_by_day[day_name] = lessons

    return homework_by_day


@_dedupe_call
@_with_user_session_lock
def get_homework_data(
        login: str,
        password: str,
        days: list[str] | None = None,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> dict[str, list[dict]] | None:
    """{день: [{subject, hw, link}, ...]}; None — сайт не віддав CSRF."""
    if days is None:
        days = ["сьогодні"]

    soup = _cached_page(user_id, _account_key(login, password), DIARY_URL)
    if soup is not None:
        return _collect_homework(soup, days)

    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        soup = _fetch_diary(scraper, user_id, login, password, db, fernet)
        return None if soup is None else _collect_homework(soup, days)
    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)


@_dedupe_call
@_with_user_session_lock
def get_day_digest(
        login: str,
        password: str,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> tuple[str, str]:
    """(розклад, ДЗ) на сьогодні текстом — з одного завантаження щоденника."""
    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        soup = _fetch_diary(scraper, user_id, login, password, db, fernet)
    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)
    if soup is None:
        return format_schedule(None), ""

    days = ["сьогодні"]
    return format_schedule(_collect_schedule(soup, days)), format_homework(_collect_homework(soup, days))


def format_homework(homework_by_day: dict[str, list[dict]] | None) -> str:
    """Звичайний HTML-текст ДЗ (сповіщення, дайджест, ШІ, запасний варіант)."""
    if homework_by_day is None:
        return "Не вдалося отримати CSRF токен."
    if not homework_by_day:
        return NO_HOMEWORK

    out = []
    for day, lessons in homework_by_day.items():
        out.append(f"📅 {html.escape(day).capitalize()}")
        for i, l in enumerate(lessons, start=1):
            subj = html.escape(l["subject"])
            hw = html.escape(l["hw"])
            if l.get("link"):
                out.append(
                    f'<b>{i}. <a href="{html.escape(l["link"])}">{subj}:</a></b>'
                )
            else:
                out.append(f"<b>{i}. {subj}:</b>")
            out.append(f"<blockquote expandable>{hw}</blockquote>")
        out.append("")

    return "\n".join(out).strip()


def get_diary_homework(
        login: str,
        password: str,
        days: list[str] | None = None,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> str:
    data = get_homework_data(login, password, days=days, user_id=user_id, db=db, fernet=fernet)
    return format_homework(data)


def _parse_semester_grades(soup: BeautifulSoup) -> dict[str, list[int]]:
    """{предмет: [оцінки]} з таблиці виписки; порожньо, якщо таблиці нема."""
    grades = defaultdict(list)
    for tr in soup.select("table.marks-report tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue
        nums = [int(n) for n in re.findall(r"\b\d{1,2}\b", tds[2].get_text(" ", strip=True))]
        if nums:
            grades[tds[1].get_text(strip=True)].extend(nums)
    return dict(grades)


def _semester_csrf(soup: BeautifulSoup, scraper) -> str | None:
    """Токен форми зміни семестру (може відрізнятися від загального)."""
    form = soup.find("form", {"id": "semester-select-form"})
    csrf_input = form.find("input", {"name": "_csrf"}) if form else None
    if csrf_input and csrf_input.get("value"):
        return csrf_input["value"]
    return _extract_csrf(soup, scraper)


@_dedupe_call
@_with_user_session_lock
def get_grades_data(
        login: str,
        password: str,
        days_back: int = None,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> dict:
    """Оцінки поточного навчального року.

    {"year", "days_back", "subjects": {предмет: {"all": [...], "by_semester": [(назва, [...]), ...]}}}
    або {"error": текст}, якщо сторінка не та, що чекали.
    """
    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        # --- 1. ПОЛУЧАЕМ СПИСОК СЕМЕСТРОВ ---
        grades_url = "https://nz.ua/schedule/grades-statement"
        params = None
        if days_back is not None:
            now = datetime.datetime.now()
            params = {
                "date_from": (now - datetime.timedelta(days=days_back)).strftime("%Y-%m-%d"),
                "date_to": now.strftime("%Y-%m-%d"),
            }

        _, soup = _open_authorized_page(
            scraper, user_id, login, password, db=db, fernet=fernet, url=grades_url, params=params
        )
        soup = _ensure_current_semester(scraper, soup, grades_url, params)
        if soup is None:
            return {"error": "Не удалось получить CSRF токен."}

        # Ищем выпадающий список семестров
        select_box = soup.find("select", {"id": "personalselectform-semester_id"})
        if not select_box:
            return {"error": "Не удалось найти список семестров."}

        # Находим текущий выбранный семестр (чтобы понять текущий год)
        selected_option = select_box.find("option", selected=True)
        if not selected_option:
            # Если ничего не выбрано, берем первый попавшийся как референс
            selected_option = select_box.find("option")

        # Парсим текст, например: "2025-2026 [1], ..." -> Нам нужно "2025-2026"
        current_option_text = selected_option.get_text()
        year_match = re.search(r"(\d{4}-\d{4})", current_option_text)

        if not year_match:
            return {"error": "Не удалось определить текущий учебный год."}

        current_year_str = year_match.group(1)  # "2025-2026"

        semester_options = []
        for index, option in enumerate(select_box.find_all("option"), start=1):
            if current_year_str not in option.get_text():
                continue
            semester_number = re.search(r"\[(\d+)\]", option.get_text())
            semester_label = (
                f"{semester_number.group(1)} семестр"
                if semester_number else f"{index} семестр"
            )
            semester_options.append((option["value"], semester_label))
        if not semester_options:
            semester_options = [(selected_option["value"], "Поточний семестр")]

        # --- 3. СБОР ОЦЕНОК ПО СЕМЕСТРАМ ---
        original_semester_id = _selected_semester_id(select_box)
        if days_back is not None and original_semester_id:
            # Wrapped бере останні ≤7 днів — це завжди поточний семестр,
            # який уже на відкритій сторінці
            semester_options = [o for o in semester_options if o[0] == original_semester_id] or semester_options

        account = _account_key(login, password)
        semester_grades_data = []
        semester_csrf = None
        switched = False
        try:
            for sem_id, semester_label in semester_options:
                if sem_id == original_semester_id:
                    # поточний семестр уже завантажено разом зі списком
                    semester_grades_data.append((semester_label, _parse_semester_grades(soup)))
                    continue

                cache_key = (user_id, account, sem_id)
                cacheable = user_id is not None and days_back is None
                cached = _cache_get(_PAST_SEMESTER_CACHE, PAST_SEMESTER_TTL, cache_key) if cacheable else None
                if cached is not None:
                    semester_grades_data.append((semester_label, cached))
                    continue

                if semester_csrf is None:
                    semester_csrf = _semester_csrf(soup, scraper)
                    if not semester_csrf:
                        return {"error": "Не удалось получить CSRF токен."}

                switched = True
                _change_semester(scraper, semester_csrf, sem_id)
                resp = scraper.get(grades_url, params=params, timeout=10)
                _raise_if_blocked(resp)
                sem_soup = BeautifulSoup(resp.text, "html.parser")
                sem_grades = _parse_semester_grades(sem_soup)
                semester_grades_data.append((semester_label, sem_grades))

                # запам'ятовуємо лише коли сайт справді показав цей семестр:
                # інакше збій на добу перетворився б на «оцінок немає»
                sem_select = sem_soup.find("select", {"id": "personalselectform-semester_id"})
                if cacheable and sem_select and _selected_semester_id(sem_select) == sem_id:
                    _cache_put(_PAST_SEMESTER_CACHE, _PAST_SEMESTER_MAX, cache_key, sem_grades)
        finally:
            if switched and original_semester_id:
                try:
                    _change_semester(scraper, semester_csrf, original_semester_id)
                except Exception:
                    logger.exception("Failed to restore NZ semester after grades fetch")

        all_grades_data = defaultdict(list)
        for _, sem_grades in semester_grades_data:
            for subj, nums in sem_grades.items():
                all_grades_data[subj].extend(nums)

        subjects = {
            subj: {
                "all": all_grades_data[subj],
                "by_semester": [
                    (label, sem_data.get(subj, [])) for label, sem_data in semester_grades_data
                ],
            }
            for subj in sorted(all_grades_data)
        }
        return {"year": current_year_str, "days_back": days_back, "subjects": subjects}

    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)


def format_grades(data: dict) -> tuple[dict[str, float], str, list[str]]:
    """Звичайний HTML: (середні по предметах, головна виписка, сторінки «усі оцінки»).

    Рядки «Предмет: 10.5 (4 оцінок)» у головній виписці — формат, який
    парсять графік і VIP-аналітика (handlers/school.parse_grades_text).
    """
    if "error" in data:
        return {}, data["error"], []

    final_averages = {}
    summary_lines = []
    subjects = data["subjects"]
    days_back = data.get("days_back")

    for subj, info in subjects.items():
        grades_list = info["all"]
        avg = round(sum(grades_list) / len(grades_list), 2)
        final_averages[subj] = avg
        summary_lines.append(
            f"{html.escape(subj)}: {avg} ({len(grades_list)} оцінок)"
        )

    header = f"🎓 <b>Виписка оцінок за {data['year']}</b>\n"
    if days_back:
        header += f"📅 За останні {days_back} днів\n"
    header += "\n📊 <b>Середній бал за рік:</b>\n\n"

    lines = [header, *summary_lines]
    subject_blocks = []
    for subj, info in subjects.items():
        grades_list = info["all"]
        block = [f"📚 <b>{html.escape(subj)}</b>"]

        for semester_label, grades in info["by_semester"]:
            if not grades:
                continue
            avg = round(sum(grades) / len(grades), 2)
            block.append(
                f"<b>{semester_label}:</b> {_format_grade_list(grades)}"
            )
            block.append(f"Середній: <b>{avg}</b> ({len(grades)} оцінок)")
            block.append(_target_progress(grades))

        annual_avg = round(sum(grades_list) / len(grades_list), 2)
        block.append(
            f"<b>За рік:</b> <b>{annual_avg}</b> ({len(grades_list)} оцінок)"
        )
        subject_blocks.append("\n".join(block))

    formatted = "\n".join(lines)
    page_count = math.ceil(len(subject_blocks) / 4)
    pages = [
        (
                f"🧾 <b>Усі оцінки по семестрах</b> · "
                f"{index // 4 + 1}/{page_count}\n"
                "Формат: оцінка x кількість оцінок\n\n"
                + "\n\n".join(subject_blocks[index:index + 4])
        )
        for index in range(0, len(subject_blocks), 4)
    ]
    return final_averages, formatted, pages


def get_diary_grades(
        login: str,
        password: str,
        days_back: int = None,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> tuple[dict[str, float | None], str]:
    try:
        data = get_grades_data(login, password, days_back=days_back, user_id=user_id, db=db, fernet=fernet)
    except (InvalidCredentials, NZBlocked):
        # не «помилка даних»: викликач має знати, що пароль невірний чи сайт блокує
        raise
    except Exception as e:
        logger.exception("Failed to get NZ grades")
        return {}, f"Помилка отримання даних: {e}"
    averages, formatted, pages = format_grades(data)
    store_grade_statement(user_id, formatted, pages)
    return averages, formatted


def store_grade_statement(user_id: int, main: str, pages: list[str]):
    """Кеш для кнопок «Усі оцінки». Без сторінок — помилка, не затираємо."""
    if pages:
        _GRADE_STATEMENT_CACHE[user_id] = {"main": main, "pages": pages}


def set_grade_statement_main(user_id: int, text: str):
    report = _GRADE_STATEMENT_CACHE.setdefault(user_id, {"main": "", "pages": []})
    report["main"] = text


def get_grade_statement(user_id: int) -> tuple[str, list[str]]:
    report = _GRADE_STATEMENT_CACHE.get(user_id, {})
    return report.get("main", ""), list(report.get("pages", []))


def clear_grade_statement_cache():
    _GRADE_STATEMENT_CACHE.clear()


def _format_grade_list(grades: list[int]) -> str:
    """Display grade counts as a descending, compact list."""
    counts = Counter(grades)
    return " <b>|</b> ".join(
        f"{grade}x{counts[grade]}"
        for grade in sorted(counts, reverse=True)
    )


def _target_progress(grades: list[int]) -> str:
    current_grade = rich.rounded_grade(grades)
    if current_grade >= 12:
        return "🎯 Цілі: Максимальний рівень досягнуто! 🎉"

    target = current_grade + 1
    needed = rich.needed_twelves(grades, target)
    return f"🎯 Цілі: 12x{needed} до {target}.00"


@_dedupe_call
@_with_user_session_lock
def get_grade_events(
        login: str,
        password: str,
        limit: int = 20,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> list[dict]:
    """
    Возвращает список событий-оценок из /dashboard/news
    [{'name','date','text','hash'}, ...] (свежие сверху)
    """
    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        _, soup = _open_authorized_page(
            scraper, user_id, login, password, db=db, fernet=fernet, url="https://nz.ua/dashboard/news"
        )

        root = soup.find("div", id="school-news-list")
        if not root:
            return []

        items = root.select("div.news-page__item")
        if not items:
            return []

        out = []
        for item in items[:limit]:
            name_el = item.select_one(".news-page__header .news-page__name")
            date_el = item.select_one(".news-page__header .news-page__date")
            desc_el = item.select_one(".news-page__desc")

            name = name_el.get_text(strip=True) if name_el else "—"
            date = date_el.get_text(strip=True) if date_el else ""
            text = ""
            if desc_el:
                for br in desc_el.find_all("br"):
                    br.replace_with("\n")
                text = desc_el.get_text(" ", strip=True)

            # ЖЕСТКИЙ фильтр под твой пример
            t = text.lower()
            if "ви отримали оцінку" not in t:
                continue
            if "дистанц" in t or "дистанцій" in t or "завдання" in t:
                continue

            raw = f"{name}|{text}".encode("utf-8", "ignore")
            h = hashlib.sha1(raw).hexdigest()

            out.append({"name": name, "text": text, "hash": h})

        return out
    except Exception as e:
        raise e
    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)


@_dedupe_call
@_with_user_session_lock
def get_homework_events(
        login: str,
        password: str,
        days: list[str] | None = None,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> list[dict]:
    """
    ДЗ у вигляді подій з хешами — для сповіщень про НОВЕ ДЗ.
    [{'day','subject','hw','link','hash'}, ...]
    Хеш не залежить від дня-мітки («сьогодні» стає «завтра» наступного дня),
    інакше те саме ДЗ прилітало б двічі.
    """
    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        _, soup = _open_authorized_page(
            scraper, user_id, login, password, db=db, fernet=fernet, url="https://nz.ua/schedule/diary"
        )
        soup = _ensure_current_semester(scraper, soup, f"{BASE}/schedule/diary")
        if soup is None:
            return []

        if days is None:
            days = ["сьогодні", "завтра"]

        out = []
        for day_name, lessons in _collect_homework(soup, days).items():
            for lesson in lessons:
                out.append({
                    "day": day_name,
                    "subject": lesson["subject"],
                    "hw": lesson["hw"],
                    "link": lesson.get("link"),
                    "hash": homework_hash(lesson["subject"], lesson["hw"]),
                })
        return out
    except Exception as e:
        raise e
    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)


# diarynz.py

@_dedupe_call
@_with_user_session_lock
def get_news_data(
        login: str,
        password: str,
        limit: int = 10,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> list[dict]:
    """[{name, date, text, link}, ...] — текст сирий, не екранований."""
    scraper, cached_scraper = _get_scraper(user_id)
    _record_nz_event(db, "memory_hit" if cached_scraper else "memory_miss")
    try:
        _, soup = _open_authorized_page(
            scraper, user_id, login, password, db=db, fernet=fernet, url="https://nz.ua/dashboard/news"
        )

        root = soup.find("div", id="school-news-list")
        if not root:
            return []

        out = []
        base = "https://nz.ua"

        for item in root.select("div.news-page__item")[:limit]:
            name_el = item.select_one(".news-page__header .news-page__name")
            date_el = item.select_one(".news-page__header .news-page__date")
            desc_el = item.select_one(".news-page__desc")

            name = name_el.get_text(strip=True) if name_el else "—"
            date = date_el.get_text(strip=True) if date_el else ""

            text = ""
            link = None
            if desc_el:
                for br in desc_el.find_all("br"):
                    br.replace_with("\n")
                text = desc_el.get_text(" ", strip=True)
                link_tag = desc_el.find("a", href=True)
                if link_tag:
                    link = urljoin(base, link_tag["href"])

            out.append({"name": name, "date": date, "text": text, "link": link})

        return out
    except Exception as e:
        raise e
    finally:
        _release_scraper(user_id, scraper, keep=user_id is not None)


def format_news(items: list[dict]) -> str:
    """Звичайний HTML-текст новин (запасний варіант для rich)."""
    if not items:
        return "Новини не знайдені."

    out_lines = []
    for item in items:
        # текст новини пише школа — без екранування один «<» ламав
        # розмітку всього повідомлення
        text = html.escape(item["text"], quote=False)
        if item["link"]:
            # робимо слова "Дистанційне завдання" клікабельними
            text = text.replace(
                "Дистанційне завдання",
                f'<a href="{html.escape(item["link"])}">Дистанційне завдання</a>'
            )
        out_lines.append(
            f"• <b>{html.escape(item['name'], quote=False)}</b> — {html.escape(item['date'], quote=False)}\n{text}".strip()
        )
    return "\n\n".join(out_lines)


def get_diary_news(
        login: str,
        password: str,
        limit: int = 10,
        user_id: int | None = None,
        db=None,
        fernet=None,
) -> str:
    return format_news(get_news_data(login, password, limit, user_id=user_id, db=db, fernet=fernet))
