import os
import asyncio
import pytz
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from dotenv import load_dotenv
from db import DataBase
from fsm_storage import SQLiteStorage
from cryptography.fernet import Fernet

# Завантажуємо змінні оточення
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
KEY = os.getenv("key")
DB_FILE = os.getenv("DB_FILE", "data.db")
BOT_USERNAME = os.getenv("BOT_USERNAME", "nzdiary_bot").lstrip("@")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set")
if not KEY:
    raise RuntimeError("key not set")

ADMIN_ID = int(os.getenv("ADMIN_ID", "1076078800"))

CHANNEL_ID = "@nzdiaryua"
CHANNEL_URL = "https://t.me/nzdiaryua"

# Rich-повідомлення (таблиці, заголовки, згортання — Bot API 10.1+).
# RICH_MESSAGES=0 (і перезапуск) повертає старий HTML без правок коду,
# якщо на якихось клієнтах вони покажуться криво.
RICH_MESSAGES = os.getenv("RICH_MESSAGES", "1") != "0"

# Ініціалізація
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
db = DataBase(DB_FILE)
storage = SQLiteStorage(db)
dp = Dispatcher(storage=storage)
fernet = Fernet(KEY)

# Глобальні об'єкти
SEMAPHORE = asyncio.Semaphore(3)
# Окрема черга для фонових задач: інакше сотні фонових перевірок, що чекають
# свого слоту темпу, стояли б у SEMAPHORE перед кнопками юзерів
BG_SEMAPHORE = asyncio.Semaphore(2)
RATE_LOCK = asyncio.Lock()
KYIV_TZ = pytz.timezone("Europe/Kiev")

# Кеші
USER_LAST_CALL = {}
SENT_REMINDERS = set()
HW_AI_CACHE = {}
WRAPPED_CACHE = {}
