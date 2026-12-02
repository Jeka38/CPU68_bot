import asyncio
import html
import io
import logging
import os
import random
import re
import sqlite3
import sys
import tarfile
import tempfile
import time
import traceback
from functools import lru_cache
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import BaseFilter, Command
from aiogram.types import BufferedInputFile, ErrorEvent, FSInputFile, Message
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont


# -------------------- CONFIG --------------------

# Load only the .env next to bot.py; do not search parent directories or CWD.
# This must happen before i18n is imported so LANGUAGE from .env is honoured.
load_dotenv(Path(__file__).with_name(".env"))

from i18n import t  # noqa: E402
from ranks import BEYOND_RANK, RANKS  # noqa: E402

TOKEN = os.getenv("BOT_TOKEN", "").strip()

# SQLite DB and WAL files contain user data: keep them owner-only where supported.
os.umask(0o077)


def env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


def parse_ids(value: str) -> set[int]:
    return {
        int(part)
        for part in re.split(r"[,\s]+", value.strip())
        if part.isdigit()
    }


def parse_chat_ids(value: str) -> set[int]:
    """Parse negative Telegram chat IDs (groups/supergroups)."""
    result = set()
    for part in re.split(r"[,\s]+", value.strip()):
        try:
            chat_id = int(part)
        except ValueError:
            continue
        if chat_id < 0:
            result.add(chat_id)
    return result


# Telegram tokens look like "123456789:AA...". Also redact any token-shaped
# string so proxy/HTML error pages that echo the request URL cannot leak it.
_BOT_TOKEN_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")


def redact_secrets(text: str) -> str:
    if TOKEN:
        text = text.replace(TOKEN, "<bot-token>")
    return _BOT_TOKEN_RE.sub("<bot-token>", text)


class _RedactingFormatter(logging.Formatter):
    """Strip bot tokens from log messages and tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


# DB_PATH defaults to users.db next to bot.py. In Docker it is set to
# /data/users.db, which is a bind mount so the database lives outside the image.
_db_env = os.getenv("DB_PATH", "").strip()
DB_PATH = Path(_db_env) if _db_env else Path(__file__).with_name("users.db")
if not DB_PATH.is_absolute():
    DB_PATH = Path(__file__).resolve().parent / DB_PATH
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

def env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default
    return max(minimum, value)


# Hard cap for message counters. Prevents int overflow in SQLite and absurd values.
MAX_MESSAGES = 10_000_000
DEFAULT_MESSAGES_PER_RANK = env_int("MESSAGES_PER_RANK", 100, minimum=1)
MIN_MESSAGES_PER_RANK = 1
MAX_MESSAGES_PER_RANK = MAX_MESSAGES
MESSAGES_PER_RANK = DEFAULT_MESSAGES_PER_RANK
# Anti-spam: minimum seconds between counted messages / public commands per user.
MESSAGE_COOLDOWN_SECONDS = env_seconds("MESSAGE_COOLDOWN_SECONDS", 2.0)
COMMAND_COOLDOWN_SECONDS = env_seconds("COMMAND_COOLDOWN_SECONDS", 3.0)

# Telegram user IDs allowed to use the /a* admin commands.
ADMIN_IDS = parse_ids(os.getenv("ADMIN_IDS", ""))
# Optional bootstrap for the group whitelist (only used when the table is empty).
ALLOWED_CHAT_IDS_ENV = parse_chat_ids(os.getenv("ALLOWED_CHAT_IDS", ""))
# Where unhandled errors are sent in private messages (falls back to ADMIN_IDS).
ERROR_REPORT_IDS = parse_ids(os.getenv("ERROR_REPORT_IDS", "")) or ADMIN_IDS
ERROR_NOTIFY_COOLDOWN_SECONDS = env_seconds(
    "ERROR_NOTIFY_COOLDOWN_SECONDS", 300.0
)

logging.basicConfig(
    level=logging.INFO,
    handlers=[logging.StreamHandler()],
)
for _root_handler in logging.getLogger().handlers:
    _root_handler.setFormatter(
        _RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
logger = logging.getLogger("cpu_evolution")

# Rank N starts at (N - 1) * MESSAGES_PER_RANK messages.
# The CPU names live in ranks.py; RANK_STYLES below must stay in sync with it.

# One visual theme per rank, in the same order as RANKS:
# (accent RGB, chip RGB, chip label, family). Family is kept for compatibility.
RANK_STYLES = [
    ((224, 100, 100), (107, 48, 48), "286", "gen"),
    ((224, 114, 100), (107, 54, 48), "386DX", "gen"),
    ((224, 127, 100), (107, 61, 48), "486DX", "gen"),
    ((224, 141, 100), (107, 67, 48), "DX2", "gen"),
    ((224, 154, 100), (107, 73, 48), "P133", "gen"),
    ((224, 168, 100), (107, 80, 48), "PPro", "gen"),
    ((224, 181, 100), (107, 86, 48), "K6-2", "gen"),
    ((224, 195, 100), (107, 93, 48), "PII", "gen"),
    ((224, 208, 100), (107, 99, 48), "PIII", "gen"),
    ((224, 222, 100), (107, 106, 48), "ATHLN", "gen"),
    ((213, 224, 100), (101, 107, 48), "P4", "gen"),
    ((199, 224, 100), (95, 107, 48), "XP", "gen"),
    ((186, 224, 100), (88, 107, 48), "P4HT", "gen"),
    ((172, 224, 100), (82, 107, 48), "X2", "gen"),
    ((159, 224, 100), (76, 107, 48), "C2D", "gen"),
    ((145, 224, 100), (69, 107, 48), "Q6600", "gen"),
    ((132, 224, 100), (63, 107, 48), "i7-920", "gen"),
    ((118, 224, 100), (56, 107, 48), "2600K", "gen"),
    ((105, 224, 100), (50, 107, 48), "FX", "gen"),
    ((100, 224, 109), (48, 107, 52), "3770K", "gen"),
    ((100, 224, 123), (48, 107, 58), "4790K", "gen"),
    ((100, 224, 136), (48, 107, 65), "7700K", "gen"),
    ((100, 224, 150), (48, 107, 71), "R7", "gen"),
    ((100, 224, 163), (48, 107, 78), "2400G", "gen"),
    ((100, 224, 177), (48, 107, 84), "8700K", "gen"),
    ((100, 224, 190), (48, 107, 91), "9900K", "gen"),
    ((100, 224, 204), (48, 107, 97), "5600X", "gen"),
    ((100, 224, 217), (48, 107, 103), "10900K", "gen"),
    ((100, 217, 224), (48, 103, 107), "3900X", "gen"),
    ((100, 204, 224), (48, 97, 107), "11900K", "gen"),
    ((100, 190, 224), (48, 91, 107), "7500F", "gen"),
    ((100, 177, 224), (48, 84, 107), "5950X", "gen"),
    ((100, 163, 224), (48, 78, 107), "5800X3D", "gen"),
    ((100, 150, 224), (48, 71, 107), "12900K", "gen"),
    ((100, 136, 224), (48, 65, 107), "13900K", "gen"),
    ((100, 123, 224), (48, 58, 107), "7950X", "gen"),
    ((100, 109, 224), (48, 52, 107), "7800X3D", "gen"),
    ((105, 100, 224), (50, 48, 107), "14900KS", "gen"),
    ((118, 100, 224), (56, 48, 107), "9950X", "gen"),
    ((132, 100, 224), (63, 48, 107), "ULTRA9", "gen"),
    ((145, 100, 224), (69, 48, 107), "9950X3D", "gen"),
    ((159, 100, 224), (76, 48, 107), "9950X3D2", "gen"),
    ((172, 100, 224), (82, 48, 107), "M1U", "gen"),
    ((186, 100, 224), (88, 48, 107), "M2U", "gen"),
    ((199, 100, 224), (95, 48, 107), "TR5995", "gen"),
    ((213, 100, 224), (101, 48, 107), "w9X", "gen"),
    ((224, 100, 222), (107, 48, 106), "Xeon", "gen"),
    ((224, 100, 208), (107, 48, 99), "TR7980", "gen"),
    ((224, 100, 195), (107, 48, 93), "TR7995", "gen"),
    ((224, 100, 181), (107, 48, 86), "TR9980", "gen"),
    ((224, 100, 168), (107, 48, 80), "TR9985", "gen"),
    ((224, 100, 154), (107, 48, 73), "9655P", "gen"),
    ((224, 100, 141), (107, 48, 67), "9965", "gen"),
    ((224, 100, 127), (107, 48, 61), "9755", "gen"),
    ((224, 100, 114), (107, 48, 54), "TR9995", "gen"),
]

# SECURITY: every SQL query in this file uses ? placeholders.
# Never build SQL with f-strings, .format() or string concatenation.
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("""
CREATE TABLE IF NOT EXISTS users (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    messages INTEGER NOT NULL DEFAULT 0,
    last_counted_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS allowed_chats (
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    added_at REAL NOT NULL DEFAULT 0
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS ignored_users (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
)
""")
user_columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
if "last_counted_at" not in user_columns:
    db.execute(
        "ALTER TABLE users ADD COLUMN last_counted_at REAL NOT NULL DEFAULT 0"
    )
# Seed the whitelist from env once, on the first start with an empty table.
# After that the DB is authoritative: deleting all groups must not resurrect them.
seeded = db.execute(
    "SELECT value FROM settings WHERE key='whitelist_seeded'"
).fetchone()
if not seeded:
    if ALLOWED_CHAT_IDS_ENV and not db.execute(
        "SELECT 1 FROM allowed_chats LIMIT 1"
    ).fetchone():
        for allowed_chat_id in sorted(ALLOWED_CHAT_IDS_ENV):
            db.execute(
                """
                INSERT OR IGNORE INTO allowed_chats(chat_id, title, added_at)
                VALUES (?, '', ?)
                """,
                (allowed_chat_id, time.time()),
            )
    db.execute(
        "INSERT INTO settings(key, value) VALUES ('whitelist_seeded', '1')"
    )
db.commit()

dp = Dispatcher()

ALLOWED_CHATS = {
    int(row["chat_id"])
    for row in db.execute("SELECT chat_id FROM allowed_chats")
}


def is_chat_allowed(chat_id: int) -> bool:
    """Only groups explicitly added to the whitelist are served."""
    return chat_id in ALLOWED_CHATS


# -------------------- SETTINGS / BACKUP --------------------


def get_setting(key: str, default: str | None = None) -> str | None:
    row = db.execute(
        "SELECT value FROM settings WHERE key=?", (key,)
    ).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


def load_messages_per_rank() -> int:
    """Load the rank step from DB; fall back to env/default on bad values."""
    global MESSAGES_PER_RANK
    try:
        value = int(get_setting("messages_per_rank", "") or "")
    except (TypeError, ValueError):
        value = DEFAULT_MESSAGES_PER_RANK
    MESSAGES_PER_RANK = max(
        MIN_MESSAGES_PER_RANK, min(value, MAX_MESSAGES_PER_RANK)
    )
    make_rank_card.cache_clear()
    return MESSAGES_PER_RANK


def set_messages_per_rank(value: int) -> int:
    """Validate, persist and apply the rank step."""
    global MESSAGES_PER_RANK
    clamped = max(MIN_MESSAGES_PER_RANK, min(value, MAX_MESSAGES_PER_RANK))
    set_setting("messages_per_rank", str(clamped))
    MESSAGES_PER_RANK = clamped
    make_rank_card.cache_clear()
    return clamped


def _backup_enabled() -> bool:
    return get_setting("backup_enabled", "0") == "1"


def _backup_interval_seconds() -> float:
    try:
        hours = float(get_setting("backup_interval_hours", "24") or "24")
    except ValueError:
        hours = 24.0
    return max(1.0, hours) * 3600.0


def create_backup_archive() -> str:
    """Create a tar.gz with bot files and database; return temp file path."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    fd, out_path = tempfile.mkstemp(prefix=f"cpu68-backup-{ts}-", suffix=".tar.gz")
    os.close(fd)
    root = Path(__file__).resolve().parent
    include_names = {
        "bot.py", "ranks.py", "i18n.py", "requirements.txt",
        "Dockerfile", "docker-compose.yml", ".env.example",
        ".dockerignore", ".gitignore", "README.txt", "AGENTS.md",
    }
    include_dirs = {"locales"}
    with tarfile.open(out_path, "w:gz") as tar:
        # Database files
        for p in [DB_PATH, Path(str(DB_PATH) + "-wal"), Path(str(DB_PATH) + "-shm")]:
            try:
                if p.exists():
                    tar.add(p, arcname=f"data/{p.name}")
            except Exception:
                pass
        # Bot/source files (no .env, no secrets)
        for name in sorted(include_names):
            p = root / name
            if p.is_file():
                tar.add(p, arcname=f"app/{name}")
        for dname in sorted(include_dirs):
            p = root / dname
            if p.is_dir():
                tar.add(p, arcname=f"app/{dname}")
    return out_path


async def send_backup(bot: Bot, manual: bool = False) -> tuple[bool, str]:
    """Create and send backup archive to ERROR_REPORT_IDS. Returns (ok, detail)."""
    if not ERROR_REPORT_IDS:
        return False, t("backup_no_recipients")
    archive_path = None
    try:
        archive_path = await asyncio.to_thread(create_backup_archive)
        caption = t(
            "backup_caption_manual" if manual else "backup_caption_auto",
            time=time.strftime("%Y-%m-%d %H:%M:%S"),
            db=DB_PATH.name,
        )
        ok = False
        for admin_id in ERROR_REPORT_IDS:
            try:
                await bot.send_document(
                    chat_id=admin_id,
                    document=FSInputFile(archive_path),
                    caption=caption,
                )
                ok = True
            except Exception as exc:  # noqa: BLE001
                logger.warning(t("log_report_send_failed", admin_id=admin_id, error=exc))
        if ok:
            set_setting("backup_last_at", str(time.time()))
            return True, caption
        return False, t("backup_send_failed")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Backup failed")
        return False, str(exc)
    finally:
        if archive_path:
            try:
                os.remove(archive_path)
            except OSError:
                pass


async def backup_scheduler(bot: Bot):
    """Periodically send backups when enabled."""
    await asyncio.sleep(30)
    while True:
        try:
            if _backup_enabled():
                last = float(get_setting("backup_last_at", "0") or "0")
                interval = _backup_interval_seconds()
                if time.time() - last >= interval:
                    await send_backup(bot, manual=False)
        except Exception:  # noqa: BLE001
            logger.exception("Backup scheduler error")
        await asyncio.sleep(60)


# -------------------- RANKS / DATABASE --------------------

def rank_index(messages: int) -> int:
    return min(max(messages, 0) // MESSAGES_PER_RANK, len(RANKS) - 1)


def rank_name(messages: int) -> str:
    if messages >= len(RANKS) * MESSAGES_PER_RANK:
        return BEYOND_RANK
    return RANKS[rank_index(messages)]


def next_rank_name(messages: int):
    idx = messages // MESSAGES_PER_RANK
    if idx + 1 >= len(RANKS):
        return None
    return RANKS[idx + 1]


def progress_percent(messages: int) -> int:
    if messages >= len(RANKS) * MESSAGES_PER_RANK:
        return 100
    current = messages % MESSAGES_PER_RANK
    return int(current * 100 / MESSAGES_PER_RANK) if MESSAGES_PER_RANK else 100


def get_messages(chat_id: int, user_id: int) -> int:
    row = db.execute(
        "SELECT messages FROM users WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    return int(row["messages"]) if row else 0


def get_last_counted_at(chat_id: int, user_id: int) -> float:
    row = db.execute(
        "SELECT last_counted_at FROM users WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    return float(row["last_counted_at"]) if row else 0.0


def count_user_message(chat_id: int, user_id: int, display_name: str, now: float):
    row = db.execute(
        "SELECT messages FROM users WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    if not row:
        # First seen message: register/update nickname, but do not count it.
        db.execute(
            """
            INSERT INTO users(chat_id, user_id, display_name, messages, last_counted_at)
            VALUES (?, ?, ?, 0, ?)
            """,
            (chat_id, user_id, display_name, now),
        )
        db.commit()
        return 0, 0
    old_count = min(int(row["messages"]), MAX_MESSAGES)
    new_count = min(old_count + 1, MAX_MESSAGES)
    db.execute(
        """
        UPDATE users
        SET display_name=?, messages=?, last_counted_at=?
        WHERE chat_id=? AND user_id=?
        """,
        (display_name, new_count, now, chat_id, user_id),
    )
    db.commit()
    return old_count, new_count


def get_user(chat_id: int, user_id: int):
    return db.execute(
        "SELECT * FROM users WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()


def save_user(chat_id: int, user_id: int, display_name: str, messages: int):
    # Defense in depth: values land in a SQLite INTEGER column.
    messages = max(0, min(int(messages), MAX_MESSAGES))
    db.execute(
        """
        INSERT INTO users(chat_id, user_id, display_name, messages)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET
            display_name=excluded.display_name,
            messages=excluded.messages
        """,
        (chat_id, user_id, display_name, messages),
    )
    db.commit()


def is_user_ignored(chat_id: int, user_id: int) -> bool:
    row = db.execute(
        "SELECT 1 FROM ignored_users WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    return row is not None


def ignore_user(chat_id: int, user_id: int) -> None:
    db.execute(
        "INSERT OR IGNORE INTO ignored_users(chat_id, user_id) VALUES (?, ?)",
        (chat_id, user_id),
    )
    db.commit()


def unignore_user(chat_id: int, user_id: int) -> bool:
    cursor = db.execute(
        "DELETE FROM ignored_users WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    )
    db.commit()
    return cursor.rowcount > 0


def get_top(chat_id: int, limit: int = 10):
    return db.execute(
        """
        SELECT user_id, display_name, messages
        FROM users
        WHERE chat_id=?
        ORDER BY messages DESC, display_name COLLATE NOCASE ASC
        LIMIT ?
        """,
        (chat_id, limit),
    ).fetchall()


def get_allowed_chats():
    return db.execute(
        """
        SELECT chat_id, title
        FROM allowed_chats
        ORDER BY added_at ASC, chat_id ASC
        """
    ).fetchall()


def add_allowed_chat(chat_id: int, title: str):
    db.execute(
        """
        INSERT INTO allowed_chats(chat_id, title, added_at)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            title=CASE
                WHEN excluded.title = '' THEN allowed_chats.title
                ELSE excluded.title
            END
        """,
        (chat_id, title, time.time()),
    )
    db.commit()
    ALLOWED_CHATS.add(chat_id)


def remove_allowed_chat(chat_id: int) -> bool:
    cursor = db.execute(
        "DELETE FROM allowed_chats WHERE chat_id=?", (chat_id,)
    )
    db.commit()
    ALLOWED_CHATS.discard(chat_id)
    return cursor.rowcount > 0


# -------------------- HELP / ANTI-SPAM --------------------

class FloodControl(BaseFilter):
    """Drop repeated public commands from the same user in the same chat."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.last_seen: dict[tuple[int, int], float] = {}

    async def __call__(self, message: Message) -> bool:
        user = message.from_user
        if not user:
            return False
        key = (message.chat.id, user.id)
        now = time.monotonic()
        if now - self.last_seen.get(key, 0.0) < self.seconds:
            return False
        self.last_seen[key] = now
        if len(self.last_seen) > 10_000:
            cutoff = now - max(self.seconds, 60.0)
            self.last_seen = {
                k: v for k, v in self.last_seen.items() if v >= cutoff
            }
        return True


COMMAND_THROTTLE = FloodControl(COMMAND_COOLDOWN_SECONDS)
BLOCKED_NOTICE_THROTTLE = FloodControl(COMMAND_COOLDOWN_SECONDS)


class ChatAllowed(BaseFilter):
    """Allow group commands only in whitelisted chats (private chats pass)."""

    async def __call__(self, message: Message) -> bool:
        if message.chat.type not in ("group", "supergroup"):
            return True
        return is_chat_allowed(message.chat.id)


def is_admin(user) -> bool:
    return bool(user) and user.id in ADMIN_IDS


# -------------------- SAFE USER TEXT --------------------

# C0/C1 controls plus zero-width and bidi format characters: they break card
# rendering and can be used to spoof names (RTL override, invisible joiners).
_UNSAFE_CHARS_RE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


def clean_text(value: str) -> str:
    """Collapse whitespace and drop control/format characters in user text."""
    text = _UNSAFE_CHARS_RE.sub(" ", value or "")
    return " ".join(text.split())


def user_address_name(user) -> str:
    """Preferred name for addressing a user: username or full name."""
    if not user:
        return ""
    username = getattr(user, "username", None)
    if username:
        return str(username)
    return getattr(user, "full_name", "") or ""


def esc_name(value: str, limit: int = 48) -> str:
    """Sanitize, truncate and HTML-escape a user/group name."""
    text = clean_text(value) or "—"
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return html.escape(text)


def tg_len(text: str) -> int:
    """Telegram counts message length in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def join_lines_fit(lines: list[str], limit: int = 3800) -> str:
    """Join lines and drop the tail instead of exceeding Telegram's 4096 limit."""
    kept: list[str] = []
    total = 0
    for line in lines:
        line_len = tg_len(line) + 1
        if total + line_len > limit:
            kept.append("…")
            break
        kept.append(line)
        total += line_len
    return "\n".join(kept)


# -------------------- ERROR REPORTING --------------------

_error_last_sent: dict[str, float] = {}


def _traceback_text(exc: BaseException) -> str:
    text = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    # Root cause is at the end; keep the tail of very long tracebacks.
    if len(text) > 3200:
        text = "..." + text[-3200:]
    return text


def _truncate_html(text: str, limit: int) -> str:
    """Cut escaped text without breaking an HTML entity at the end."""
    if len(text) <= limit:
        return text
    cut = text[: max(0, limit - 3)]
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return cut + "..."


def _error_message(header: str, exc: BaseException) -> str:
    """Build a Telegram-safe (<4096 chars) HTML message with a traceback."""
    tag_len = len("<pre></pre>")
    budget = max(400, 4000 - len(header) - tag_len - 8)
    body = _truncate_html(html.escape(_traceback_text(exc)), budget)
    return redact_secrets(f"{header}<pre>{body}</pre>")


BOT_COMMAND_TTL = 10
BOT_REPLY_TTL = 60


def schedule_delete(bot: Bot, chat_id: int, message_id: int, delay: int = BOT_REPLY_TTL):
    # Do not auto-delete messages in private chats.
    if chat_id > 0:
        return

    async def _job():
        try:
            await asyncio.sleep(delay)
            await bot.delete_message(chat_id, message_id)
        except Exception:
            pass

    asyncio.create_task(_job())


async def answer_and_expire(message: Message, *args, **kwargs):
    kwargs.setdefault("reply_to_message_id", message.message_id)
    sent = await message.answer(*args, **kwargs)
    if sent:
        schedule_delete(sent.bot, sent.chat.id, sent.message_id, delay=BOT_REPLY_TTL)
    return sent


async def send_photo_and_expire(bot: Bot, *, auto_delete: bool = True, **kwargs):
    sent = await bot.send_photo(**kwargs)
    if sent and auto_delete:
        schedule_delete(bot, sent.chat.id, sent.message_id, delay=BOT_REPLY_TTL)
    return sent


async def send_message_and_expire(bot: Bot, *, auto_delete: bool = True, **kwargs):
    sent = await bot.send_message(**kwargs)
    if sent and auto_delete:
        schedule_delete(bot, sent.chat.id, sent.message_id, delay=BOT_REPLY_TTL)
    return sent


def _update_context(event: ErrorEvent) -> str:
    update = event.update
    message = getattr(update, "message", None)
    if message is None:
        message = getattr(update, "edited_message", None)

    lines = [f"update: <code>{type(update).__name__}</code>"]
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    user = getattr(message, "from_user", None)
    user_id = getattr(user, "id", None)
    name = getattr(user, "full_name", None)
    text_value = getattr(message, "text", None) or getattr(
        message, "caption", None
    )

    if chat_id is not None:
        lines.append(f"chat_id: <code>{chat_id}</code>")
    if user_id is not None:
        lines.append(f"user_id: <code>{user_id}</code>")
    if user:
        name = user_address_name(user) or name
    if name:
        lines.append(f"user: {esc_name(name, 64)}")
    # Only commands are included: regular group messages stay private.
    if text_value and text_value.startswith("/"):
        lines.append(f"command: <code>{html.escape(text_value[:160])}</code>")
    return "\n".join(lines)


def format_error_report(event: ErrorEvent) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    header = t(
        "error_report_header",
        stamp=stamp,
        context=_update_context(event),
    )
    return _error_message(header, event.exception)


def format_fatal_error(exc: BaseException) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    header = t("fatal_report_header", stamp=stamp)
    return _error_message(header, exc)


async def notify_admins(bot: Bot, text: str, signature: str | None = None) -> None:
    """Send an error report to every configured admin in private messages."""
    if not ERROR_REPORT_IDS:
        return

    text = redact_secrets(text)

    if signature:
        now = time.monotonic()
        last = _error_last_sent.get(signature)
        if last is not None and now - last < ERROR_NOTIFY_COOLDOWN_SECONDS:
            return
        _error_last_sent[signature] = now
        if len(_error_last_sent) > 500:
            # Hard cap: keep the newest signatures, never grow without bound.
            for key in list(_error_last_sent)[:200]:
                _error_last_sent.pop(key, None)
        elif len(_error_last_sent) > 200:
            cutoff = now - max(ERROR_NOTIFY_COOLDOWN_SECONDS, 60.0)
            for key in [
                k for k, sent_at in _error_last_sent.items() if sent_at < cutoff
            ]:
                _error_last_sent.pop(key, None)

    for admin_id in ERROR_REPORT_IDS:
        try:
            sent = await bot.send_message(admin_id, text, parse_mode="HTML")
            if sent:
                schedule_delete(bot, sent.chat.id, sent.message_id)
        except Exception as exc:
            # An admin may not have started the bot yet; never fail because of it.
            logger.warning(
                t("log_report_send_failed", admin_id=admin_id, error=exc)
            )


PUBLIC_HELP = t("public_help")
ADMIN_USAGE = t("admin_usage")


def admin_help_text(user_id: int) -> str:
    return t(
        "admin_help",
        usage=ADMIN_USAGE,
        user_id=user_id,
        step=MESSAGES_PER_RANK,
        default=DEFAULT_MESSAGES_PER_RANK,
    )


# -------------------- IMAGE CARD --------------------

def load_font(size: int, bold: bool = False):
    candidates = []
    if os.name == "nt":
        candidates += [
            r"C:\Windows\Fonts\arialbd.ttf" if bold else r"C:\Windows\Fonts\arial.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
        ]
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _lighten(color, amount: float):
    return tuple(min(255, int(c + (255 - c) * amount)) for c in color)


def _darken(color, amount: float):
    return tuple(max(0, int(c * (1 - amount))) for c in color)


def _wrap_lines(draw, text: str, font, max_width: int) -> list[str]:
    """Greedy word wrap; words wider than the line are split by characters."""
    words: list[str] = []
    for word in text.split():
        while draw.textlength(word, font=font) > max_width and len(word) > 1:
            cut = len(word) - 1
            while cut > 1 and draw.textlength(word[:cut], font=font) > max_width:
                cut -= 1
            words.append(word[:cut])
            word = word[cut:]
        words.append(word)

    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}" if current else word
        if current and draw.textlength(candidate, font=font) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _ellipsize(draw, line: str, font, max_width: int) -> str:
    """Trim a line to max_width, appending '...' when text was dropped."""
    if draw.textlength(line, font=font) <= max_width:
        return line
    while line and draw.textlength(line + "...", font=font) > max_width:
        line = line[:-1]
    line = line.rstrip()
    return f"{line}..." if line else "..."


def layout_card_name(draw, text: str, max_width: int):
    """Fit a display name into 1-3 lines, shrinking the font only if needed.

    Returns ``(font, lines)``. Names that still overflow at the smallest size
    are capped at three lines and the remainder is replaced with an ellipsis.
    """
    overflow = None
    for size, max_lines in ((27, 1), (25, 2), (22, 3)):
        font = load_font(size, True)
        lines = _wrap_lines(draw, text, font, max_width)
        if len(lines) <= max_lines:
            return font, lines
        overflow = (font, lines)
    font, lines = overflow
    if len(lines) > 3:
        lines = lines[:2] + [" ".join(lines[2:])]
    return font, [_ellipsize(draw, line, font, max_width) for line in lines]


def _draw_chip_label(draw, cx, cy, label, accent, big=30, small=17, dy=8):
    draw.text(
        (cx, cy - dy), label,
        font=load_font(big if len(label) <= 5 else max(16, big - 10), True),
        fill=_lighten(accent, 0.65), anchor="mm",
    )
    draw.text(
        (cx, cy + dy + 22), "CPU", font=load_font(small, True),
        fill=_lighten(accent, 0.35), anchor="mm",
    )


def draw_cpu(draw, cx, cy, idx, accent, chip, label, family):
    """Draw a unique CPU illustration per rank index (0-based)."""
    i = idx
    # Base package geometry varies by era/index
    pkg_w = 150 + (i % 7) * 28 + (i // 7) * 6
    pkg_h = 150 + ((i * 3) % 7) * 22 + (i // 11) * 5
    pkg_w = min(pkg_w, 340)
    pkg_h = min(pkg_h, 280)
    rad = 6 + (i % 5) * 4
    # Outer package
    draw.rounded_rectangle(
        (cx - pkg_w // 2, cy - pkg_h // 2, cx + pkg_w // 2, cy + pkg_h // 2),
        radius=rad, fill=_darken(chip, 0.25), outline=accent, width=3 + (i % 2),
    )
    # Inner substrate/IHS
    inset = 14 + (i % 4) * 4
    draw.rounded_rectangle(
        (cx - pkg_w // 2 + inset, cy - pkg_h // 2 + inset,
         cx + pkg_w // 2 - inset, cy + pkg_h // 2 - inset),
        radius=max(4, rad - 4), fill=chip, outline=_lighten(accent, 0.25), width=2,
    )

    mode = i % 6
    # Decorative elements unique per rank
    if mode == 0:
        # Pin grid / pads around
        step = 18 + (i % 3) * 4
        pin = _lighten(accent, 0.25)
        for p in range(-pkg_w // 2 + 20, pkg_w // 2 - 19, step):
            draw.line((cx + p, cy - pkg_h // 2 - 12, cx + p, cy - pkg_h // 2), fill=pin, width=4)
            draw.line((cx + p, cy + pkg_h // 2, cx + p, cy + pkg_h // 2 + 12), fill=pin, width=4)
        for p in range(-pkg_h // 2 + 20, pkg_h // 2 - 19, step):
            draw.line((cx - pkg_w // 2 - 12, cy + p, cx - pkg_w // 2, cy + p), fill=pin, width=4)
            draw.line((cx + pkg_w // 2, cy + p, cx + pkg_w // 2 + 12, cy + p), fill=pin, width=4)
    elif mode == 1:
        # Vertical cartridge/notch style
        draw.rectangle((cx - 18, cy + pkg_h // 2 - 26, cx + 18, cy + pkg_h // 2 - 6),
                       fill=(20, 30, 45, 255), outline=_darken(accent, 0.2), width=2)
        draw.polygon([(cx - pkg_w // 2 + inset, cy - pkg_h // 2 + inset),
                      (cx - pkg_w // 2 + inset + 22, cy - pkg_h // 2 + inset),
                      (cx - pkg_w // 2 + inset, cy - pkg_h // 2 + inset + 22)],
                     fill=(9, 15, 29, 255))
    elif mode == 2:
        # Central die window
        dw = 50 + (i % 5) * 16
        dh = 36 + ((i * 2) % 5) * 14
        draw.rounded_rectangle((cx - dw, cy - dh - 10, cx + dw, cy + dh - 10), radius=6,
                               fill=(10, 18, 30, 255), outline=_lighten(accent, 0.3), width=2)
        for k in range(1 + (i % 3)):
            draw.line((cx - dw + 10, cy - dh + 10 + k * 14 - 10, cx + dw - 10, cy - dh + 10 + k * 14 - 10),
                      fill=(*accent, 90), width=1)
    elif mode == 3:
        # Multi-die chiplets
        dies = 1 + (i % 4)
        cols = 2 if dies > 2 else dies
        rows = (dies + cols - 1) // cols
        dw, dh = 44 + (i % 3) * 8, 34 + (i % 4) * 6
        gap = 8
        total_w = cols * dw + (cols - 1) * gap
        total_h = rows * dh + (rows - 1) * gap
        ox = cx - total_w // 2
        oy = cy - total_h // 2 - 8
        for d in range(dies):
            r, c = divmod(d, cols)
            x = ox + c * (dw + gap)
            y = oy + r * (dh + gap)
            draw.rounded_rectangle((x, y, x + dw, y + dh), radius=5,
                                   fill=(10, 18, 30, 255), outline=_lighten(accent, 0.28), width=2)
    elif mode == 4:
        # LGA/contact pads look
        for gx in range(-3, 4):
            for gy in range(-2, 3):
                if (gx + gy + i) % 3 == 0:
                    x = cx + gx * 28
                    y = cy + gy * 22 - 6
                    draw.rounded_rectangle((x - 8, y - 6, x + 8, y + 6), radius=2,
                                           fill=(*accent, 120), outline=_lighten(accent, 0.2), width=1)
    else:
        # Ring/trace style
        for r in range(28, 28 + (i % 4) * 18 + 18, 18):
            draw.ellipse((cx - r, cy - r - 8, cx + r, cy + r - 8), outline=(*accent, 70 + (i % 3) * 25), width=2)
        draw.line((cx - pkg_w // 2 + inset + 8, cy - 8, cx + pkg_w // 2 - inset - 8, cy - 8),
                  fill=(*accent, 80), width=2)

    # Accent bars/markers unique by index
    bars = 2 + (i % 7)
    bw, gap = 10, 5
    total = bars * bw + (bars - 1) * gap
    sx = cx - total // 2
    by = cy + pkg_h // 2 - inset - 16
    for b in range(bars):
        x = sx + b * (bw + gap)
        draw.rounded_rectangle((x, by, x + bw, by + 8), radius=2, fill=(*accent, 150 + (b % 3) * 20))

    # Label position varies slightly
    ly = cy - 6 + (i % 3) * 4
    _draw_chip_label(draw, cx, ly, label, accent, big=30 if len(label) <= 5 else 22, small=15, dy=8)



@lru_cache(maxsize=32)
def make_rank_card(display_name: str, messages: int) -> bytes:
    """Create a shareable 1200x675 Pip-Boy styled profile/rank card.

    Cached: repeated /profile calls for the same user are free.
    """
    W, H = 1200, 675

    idx = rank_index(messages)
    _, _, chip_label, family = RANK_STYLES[min(idx, len(RANK_STYLES) - 1)]
    current_rank = rank_name(messages)
    next_rank = next_rank_name(messages)
    progress = progress_percent(messages)

    # Pip-Boy phosphor palette
    bg = (8, 18, 8)
    bg2 = (14, 28, 14)
    green = (51, 255, 102)
    green_mid = (36, 190, 78)
    green_dim = (22, 120, 50)
    green_dark = (12, 60, 28)
    text_main = green
    text_dim = green_mid
    accent = green
    chip_color = (10, 40, 18)

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img, "RGBA")

    # CRT background glow / vignette bands
    for y in range(H):
        shade = int(8 + 10 * (1 - abs(y - H / 2) / (H / 2)))
        draw.line((0, y, W, y), fill=(shade // 2, shade, shade // 2, 255))

    # Scanlines
    for y in range(0, H, 3):
        draw.line((0, y, W, y), fill=(0, 0, 0, 55))

    # Main Pip-Boy frame
    x1, y1, x2, y2 = 40, 34, 1160, 641
    draw.rectangle((x1, y1, x2, y2), outline=green_mid, width=3)
    draw.rectangle((x1 + 6, y1 + 6, x2 - 6, y2 - 6), outline=green_dark, width=2)

    # Corner brackets
    bl = 34
    for cx, cy, dx, dy in [
        (x1, y1, 1, 1), (x2, y1, -1, 1), (x1, y2, 1, -1), (x2, y2, -1, -1)
    ]:
        draw.line((cx, cy, cx + dx * bl, cy), fill=green, width=4)
        draw.line((cx, cy, cx, cy + dy * bl), fill=green, width=4)

    # Header strip
    draw.rectangle((x1 + 10, y1 + 10, x2 - 10, y1 + 58), fill=(10, 34, 16, 230), outline=green_dim, width=2)
    draw.text((x1 + 24, y1 + 34), "ROBCO INDUSTRIES (TM) TERMLINK PROTOCOL", font=load_font(18, True),
              fill=green_dim, anchor="lm")
    draw.text((x2 - 24, y1 + 34), f"LVL {idx + 1:02d}", font=load_font(22, True),
              fill=green_mid, anchor="rm")

    # Section divider and labels (equal vertical spacing)
    top_y = 118
    gap_y = 28
    draw.text((70, top_y), "CPU EVOLUTION // STATUS", font=load_font(28, True), fill=green, anchor="lm")
    draw.text((70, top_y + gap_y), t("card_rank_label"), font=load_font(18, True), fill=green_dim, anchor="lm")
    divider_y = top_y + gap_y * 2
    draw.line((x1 + 20, divider_y, x2 - 20, divider_y), fill=green_dark, width=2)

    # Right panel for CPU art
    rx1, ry1, rx2, ry2 = 720, 168, 1128, 590
    draw.rectangle((rx1, ry1, rx2, ry2), fill=(8, 26, 12, 220), outline=green_dim, width=2)
    draw.text((rx1 + 16, ry1 + 18), "HARDWARE MODULE", font=load_font(18, True), fill=green_mid, anchor="lm")
    draw.line((rx1 + 10, ry1 + 40, rx2 - 10, ry1 + 40), fill=green_dark, width=2)

    # Rank-specific CPU illustration (Pip-Boy colors)
    cx, cy = (rx1 + rx2) // 2, (ry1 + ry2) // 2 + 10
    draw_cpu(draw, cx, cy, idx, green_mid, chip_color, chip_label, family)
    draw.text((cx, ry2 - 24), t("card_gen", number=idx + 1), font=load_font(20, True),
              fill=green_mid, anchor="mm")

    # Rank text
    rank_text = current_rank.upper()
    max_rank_width = 620
    rank_lines = [rank_text]
    rank_font = load_font(46, True)
    for size, max_lines in ((46, 1), (40, 2), (34, 2), (30, 2), (26, 2)):
        rank_font = load_font(size, True)
        lines = _wrap_lines(draw, rank_text, rank_font, max_rank_width)
        if len(lines) <= max_lines:
            rank_lines = lines
            break
        rank_lines = lines
    else:
        if len(rank_lines) > 2:
            rank_lines = rank_lines[:1] + [" ".join(rank_lines[1:])]
        rank_lines = [_ellipsize(draw, line, rank_font, max_rank_width) for line in rank_lines]
    try:
        r_ascent, r_descent = rank_font.getmetrics()
        rank_line_height = r_ascent + r_descent
    except (AttributeError, OSError):
        rank_line_height = int(getattr(rank_font, "size", 46)) + 6
    rank_spacing = rank_line_height + 2
    left_x = 70
    rank_top = divider_y + gap_y
    for i, line in enumerate(rank_lines):
        draw.text((left_x, rank_top + i * rank_spacing), line, font=rank_font, fill=green)
    rank_bottom = rank_top + rank_line_height + rank_spacing * (len(rank_lines) - 1)

    # User info (flow layout)
    safe_name = clean_text(display_name) or t("card_default_name")
    name_font, name_lines = layout_card_name(draw, safe_name, 620)
    try:
        ascent, descent = name_font.getmetrics()
        line_height = ascent + descent
    except (AttributeError, OSError):
        line_height = int(getattr(name_font, "size", 27)) + 6
    spacing = line_height + 4
    block_height = line_height + spacing * (len(name_lines) - 1)

    y = rank_bottom + 18
    draw.text((left_x, y), "USER:", font=load_font(16, True), fill=green_dim)
    y += 22
    for i, line in enumerate(name_lines):
        draw.text((left_x, y + i * spacing), line, font=name_font, fill=text_main)
    y += block_height + 14
    draw.text((left_x, y), t("card_messages", messages=f"{messages:,}".replace(",", " ")),
              font=load_font(24, True), fill=green_mid)
    y += 38

    # Progress
    draw.text((left_x, y), t("card_progress_label"), font=load_font(16, True), fill=green_dim)
    y += 28
    bar_x1, bar_y1, bar_x2, bar_y2 = left_x, y, 690, y + 26
    draw.rectangle((bar_x1, bar_y1, bar_x2, bar_y2), fill=(6, 22, 10, 255), outline=green_dim, width=2)
    inner_w = bar_x2 - bar_x1 - 8
    fill_w = int(inner_w * max(0, min(progress, 100)) / 100)
    if fill_w > 0:
        # segmented Pip-Boy bar
        seg_w = 12
        gap = 3
        x = bar_x1 + 4
        end_x = bar_x1 + 4 + fill_w
        while x < end_x:
            sx2 = min(x + seg_w, end_x)
            if sx2 > x:
                draw.rectangle((x, bar_y1 + 4, sx2, bar_y2 - 4), fill=green)
            x += seg_w + gap
        # ensure visible fill for small non-zero progress
        if fill_w < 4:
            draw.rectangle((bar_x1 + 4, bar_y1 + 4, bar_x1 + 4 + fill_w, bar_y2 - 4), fill=green)
    pct_text = f"{progress}%"
    pct_color = bg if progress >= 85 else green_mid
    pct_anchor_x = bar_x2 - 8 if progress >= 85 else bar_x1 + 8
    pct_anchor = "rm" if progress >= 85 else "lm"
    draw.text((pct_anchor_x, (bar_y1 + bar_y2) // 2), pct_text,
              font=load_font(14, True), fill=pct_color, anchor=pct_anchor)
    y += 40
    progress_line = (
        t("card_next", progress=progress, next_rank=next_rank)
        if next_rank
        else t("card_max", progress=progress)
    )
    draw.text((left_x, y), progress_line, font=load_font(18, True), fill=green_mid)
    y += 28
    draw.text((left_x, y), t("card_footer", step=MESSAGES_PER_RANK), font=load_font(15, True), fill=green_dim)

    # Footer status line
    draw.line((x1 + 20, y2 - 38, x2 - 20, y2 - 38), fill=green_dark, width=2)
    draw.text((x1 + 24, y2 - 20), "STATUS: ONLINE", font=load_font(15, True), fill=green_dim, anchor="lm")
    draw.text((x2 - 24, y2 - 20), t("card_vault_label"), font=load_font(15, True), fill=green_dim, anchor="rm")

    # Extra CRT noise dots (subtle)
    for i in range(0, W * H, 9000):
        px = (i * 37) % W
        py = (i * 53) % H
        draw.point((px, py), fill=(60, 255, 110, 18))

    output = io.BytesIO()
    img.save(output, format="PNG", optimize=True)
    return output.getvalue()


load_messages_per_rank()


async def send_rank_card(bot: Bot, chat_id: int, user_id: int,
                         display_name: str, messages: int, announce: bool = False,
                         reply_to_message_id: int | None = None,
                         auto_delete: bool = True):
    # Card rendering is CPU-bound: run it in a worker thread so polling and
    # other handlers stay responsive.
    card = await asyncio.to_thread(make_rank_card, display_name, messages)
    safe_name = esc_name(display_name, 64)
    caption = t(
        "rank_up_caption" if announce else "profile_caption",
        name=safe_name,
        rank=html.escape(rank_name(messages)),
        messages=messages,
    )
    nxt = next_rank_name(messages)
    if nxt:
        caption += "\n" + t(
            "rank_next",
            next_rank=html.escape(nxt),
            remaining=MESSAGES_PER_RANK - (messages % MESSAGES_PER_RANK),
        )
    else:
        caption += "\n" + t("rank_max")
    kwargs = {
        "chat_id": chat_id,
        "photo": BufferedInputFile(card, filename="cpu_rank.png"),
        "caption": caption,
        "parse_mode": "HTML",
    }
    if reply_to_message_id is not None:
        kwargs["reply_to_message_id"] = reply_to_message_id
    await send_photo_and_expire(bot, auto_delete=auto_delete, **kwargs)


async def announce_rank_up(
    bot: Bot,
    chat_id: int,
    user_id: int,
    display_name: str,
    old_count: int,
    new_count: int,
    reply_to_message_id: int | None = None,
):
    """Send a rank-up card/text only if a rank boundary was crossed."""
    old_idx = old_count // MESSAGES_PER_RANK
    new_idx = new_count // MESSAGES_PER_RANK
    if new_idx > old_idx and new_idx < len(RANKS):
        await send_rank_card(
            bot, chat_id, user_id, display_name, new_count, announce=True,
            reply_to_message_id=reply_to_message_id,
            auto_delete=False,
        )
    elif new_count == len(RANKS) * MESSAGES_PER_RANK:
        kwargs = {"chat_id": chat_id, "text": t("rank_up_final"), "parse_mode": "HTML"}
        if reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = reply_to_message_id
        await send_message_and_expire(bot, auto_delete=False, **kwargs)


# -------------------- TELEGRAM COMMANDS --------------------

@dp.message(Command("start"), ChatAllowed(), COMMAND_THROTTLE)
async def start_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    await answer_and_expire(message, t("start_text"))


@dp.message(Command("profile"), ChatAllowed(), COMMAND_THROTTLE)
async def profile_command(message: Message, bot: Bot):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    if message.chat.type not in ("group", "supergroup"):
        await answer_and_expire(message, t("profile_group_only"))
        return

    target = message.reply_to_message.from_user if message.reply_to_message else message.from_user
    if not target or target.is_bot:
        await answer_and_expire(message, t("user_not_determined"))
        return

    count = get_messages(message.chat.id, target.id)
    await send_rank_card(
        bot, message.chat.id, target.id, user_address_name(target), count,
        reply_to_message_id=message.message_id,
    )


@dp.message(Command("id"), COMMAND_THROTTLE)
async def id_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    target = message.reply_to_message.from_user if message.reply_to_message else message.from_user
    user_id = target.id if target else t("id_unknown")
    await answer_and_expire(message, 
        t("id_text", chat_id=message.chat.id, user_id=user_id),
        parse_mode="HTML",
    )


@dp.message(Command("top"), ChatAllowed(), COMMAND_THROTTLE)
async def top_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    if message.chat.type not in ("group", "supergroup"):
        await answer_and_expire(message, t("group_only"))
        return

    rows = get_top(message.chat.id, 10)
    if not rows:
        await answer_and_expire(message, t("top_empty"))
        return

    lines = [t("top_header")]
    for place, row in enumerate(rows, start=1):
        name = esc_name(row["display_name"])
        lines.append(
            t(
                "top_line",
                place=place,
                name=name,
                rank=html.escape(rank_name(row["messages"])),
                messages=row["messages"],
            )
        )
    await answer_and_expire(message, join_lines_fit(lines), parse_mode="HTML")


@dp.message(Command("help"), ChatAllowed(), COMMAND_THROTTLE)
async def help_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    text = PUBLIC_HELP
    # Admin commands are listed only in a private chat with an admin.
    if is_admin(message.from_user) and message.chat.type == "private":
        text += "\n\n" + admin_help_text(message.from_user.id)
    await answer_and_expire(message, text, parse_mode="HTML")


# -------------------- TELEGRAM ADMIN --------------------

class IsAdmin(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return is_admin(message.from_user)


class AdminUsage(Exception):
    pass


def admin_args(message: Message) -> list[str]:
    return (message.text or "").split()[1:]


def parse_int(value: str, label: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise AdminUsage(t("parse_int_invalid", label=label)) from None
    # Keep values inside the signed 64-bit range accepted by SQLite.
    if not -(2 ** 63) <= number < 2 ** 63:
        raise AdminUsage(t("parse_int_too_large", label=label))
    return number


def resolve_admin_target(message: Message, args: list[str]):
    """Resolve (chat_id, user_id, display_name, remaining_args) for admin commands."""
    reply = message.reply_to_message
    if (
        reply
        and reply.from_user
        and not reply.from_user.is_bot
        and message.chat.type in ("group", "supergroup")
    ):
        user = reply.from_user
        row = get_user(message.chat.id, user.id)
        name = row["display_name"] if row else user_address_name(user)
        return message.chat.id, user.id, name, args

    if message.chat.type == "private":
        if len(args) < 2:
            raise AdminUsage(t("admin_target_private"))
        chat_id = parse_int(args[0], t("label_chat_id"))
        user_id = parse_int(args[1], t("label_user_id"))
        rest = args[2:]
    else:
        if not args:
            raise AdminUsage(t("admin_target_group"))
        chat_id = message.chat.id
        user_id = parse_int(args[0], t("label_user_id"))
        rest = args[1:]

    row = get_user(chat_id, user_id)
    name = row["display_name"] if row else t(
        "admin_default_name", user_id=user_id
    )
    return chat_id, user_id, name, rest


def resolve_group_target(message: Message, args: list[str]):
    """Resolve (chat_id, title) for /agroup add|del."""
    if args:
        chat_id = parse_int(args[0], t("label_chat_id"))
        if chat_id >= 0:
            raise AdminUsage(t("admin_group_id_negative"))
        return chat_id, ""
    if message.chat.type in ("group", "supergroup"):
        return message.chat.id, message.chat.title or ""
    raise AdminUsage(t("admin_group_id_private"))


async def admin_usage_error(message: Message, exc: AdminUsage):
    await answer_and_expire(message, 
        t(
            "admin_usage_error",
            error=html.escape(str(exc)),
            usage=ADMIN_USAGE,
        ),
        parse_mode="HTML",
    )


@dp.message(Command("admin"), IsAdmin())
async def admin_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    if message.chat.type != "private":
        await answer_and_expire(message, t("admin_dm_only"))
        return
    await answer_and_expire(message, 
        admin_help_text(message.from_user.id),
        parse_mode="HTML",
    )


@dp.message(Command("user"), ChatAllowed(), COMMAND_THROTTLE)
async def user_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    if message.chat.type not in ("group", "supergroup"):
        await answer_and_expire(message, t("group_only"))
        return

    target = message.reply_to_message.from_user if message.reply_to_message else message.from_user
    if not target or target.is_bot:
        await answer_and_expire(message, t("user_not_determined"))
        return

    row = get_user(message.chat.id, target.id)
    if not row:
        await answer_and_expire(message, 
            t("user_not_found", user_id=target.id),
            parse_mode="HTML",
        )
        return

    count = int(row["messages"])
    text = t(
        "user_text",
        name=esc_name(row["display_name"]),
        user_id=target.id,
        rank=html.escape(rank_name(count)),
        count=count,
    )
    nxt = next_rank_name(count)
    if nxt:
        text += t(
            "user_next",
            next_rank=html.escape(nxt),
            remaining=MESSAGES_PER_RANK - count % MESSAGES_PER_RANK,
        )
    else:
        text += t("user_max")
    await answer_and_expire(message, text, parse_mode="HTML")




@dp.message(Command("asetrank"), IsAdmin())
async def asetrank_command(message: Message, bot: Bot):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    try:
        chat_id, user_id, name, rest = resolve_admin_target(
            message, admin_args(message)
        )
        if not rest:
            raise AdminUsage(t("asetrank_need", ranks_count=len(RANKS)))
        selected = parse_int(rest[0], t("label_rank_number"))
        if not 1 <= selected <= len(RANKS):
            raise AdminUsage(t("asetrank_range", ranks_count=len(RANKS)))
    except AdminUsage as exc:
        await admin_usage_error(message, exc)
        return

    old_count = get_messages(chat_id, user_id)
    new_count = (selected - 1) * MESSAGES_PER_RANK
    save_user(chat_id, user_id, name, new_count)
    await answer_and_expire(message, 
        t(
            "asetrank_done",
            name=esc_name(name),
            rank=html.escape(RANKS[selected - 1]),
            messages=new_count,
        ),
        parse_mode="HTML",
    )
    if new_count // MESSAGES_PER_RANK > old_count // MESSAGES_PER_RANK:
        await send_rank_card(
            bot, chat_id, user_id, name, new_count, announce=True,
            auto_delete=False,
        )


@dp.message(Command("areset"), IsAdmin())
async def areset_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    try:
        chat_id, user_id, name, rest = resolve_admin_target(
            message, admin_args(message)
        )
    except AdminUsage as exc:
        await admin_usage_error(message, exc)
        return

    if not rest or rest[0].lower() != "confirm":
        await answer_and_expire(message, 
            t("areset_confirm", name=esc_name(name)),
            parse_mode="HTML",
        )
        return

    old_count = get_messages(chat_id, user_id)
    save_user(chat_id, user_id, name, 0)
    await answer_and_expire(message, 
        t("areset_done", old=old_count),
        parse_mode="HTML",
    )


@dp.message(Command("aignore"), IsAdmin())
async def aignore_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    try:
        chat_id, user_id, name, _rest = resolve_admin_target(
            message, admin_args(message)
        )
    except AdminUsage as exc:
        await admin_usage_error(message, exc)
        return

    ignore_user(chat_id, user_id)
    save_user(chat_id, user_id, name, 0)
    db.execute(
        "UPDATE users SET messages=0 WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    )
    db.commit()
    await answer_and_expire(
        message,
        t("aignore_done", name=esc_name(name), user_id=user_id),
        parse_mode="HTML",
    )


@dp.message(Command("aunignore"), IsAdmin())
async def aunignore_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    try:
        chat_id, user_id, name, _rest = resolve_admin_target(
            message, admin_args(message)
        )
    except AdminUsage as exc:
        await admin_usage_error(message, exc)
        return

    removed = unignore_user(chat_id, user_id)
    await answer_and_expire(
        message,
        t("aunignore_done" if removed else "aunignore_not_found", name=esc_name(name), user_id=user_id),
        parse_mode="HTML",
    )


@dp.message(Command("arankstep"), IsAdmin())
async def arankstep_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    args = admin_args(message)

    if not args:
        await answer_and_expire(
            message,
            t(
                "arankstep_status",
                step=MESSAGES_PER_RANK,
                default=DEFAULT_MESSAGES_PER_RANK,
                minimum=MIN_MESSAGES_PER_RANK,
                maximum=MAX_MESSAGES_PER_RANK,
            ),
            parse_mode="HTML",
        )
        return

    if args[0].lower() in ("reset", "default"):
        old = MESSAGES_PER_RANK
        step = set_messages_per_rank(DEFAULT_MESSAGES_PER_RANK)
        await answer_and_expire(
            message,
            t("arankstep_reset", step=step, old=old),
            parse_mode="HTML",
        )
        return

    try:
        value = parse_int(args[0], t("label_rank_step"))
    except AdminUsage as exc:
        await admin_usage_error(message, exc)
        return

    if not MIN_MESSAGES_PER_RANK <= value <= MAX_MESSAGES_PER_RANK:
        await answer_and_expire(
            message,
            t(
                "arankstep_range",
                minimum=MIN_MESSAGES_PER_RANK,
                maximum=MAX_MESSAGES_PER_RANK,
            ),
            parse_mode="HTML",
        )
        return

    old = MESSAGES_PER_RANK
    step = set_messages_per_rank(value)
    await answer_and_expire(
        message,
        t("arankstep_done", step=step, old=old),
        parse_mode="HTML",
    )


@dp.message(Command("abackup"), IsAdmin())
async def abackup_command(message: Message, bot: Bot):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    if message.chat.type != "private":
        await answer_and_expire(message, t("admin_dm_only"))
        return
    args = admin_args(message)
    action = (args[0].lower() if args else "status")

    if action == "now":
        await answer_and_expire(message, t("backup_creating"))
        ok, detail = await send_backup(bot, manual=True)
        await answer_and_expire(
            message,
            t("backup_sent" if ok else "backup_failed", detail=html.escape(str(detail))),
            parse_mode="HTML",
        )
        return

    if action in ("on", "enable"):
        set_setting("backup_enabled", "1")
        if not get_setting("backup_last_at"):
            set_setting("backup_last_at", "0")
        await answer_and_expire(message, t("backup_enabled_on"), parse_mode="HTML")
        return

    if action in ("off", "disable"):
        set_setting("backup_enabled", "0")
        await answer_and_expire(message, t("backup_enabled_off"), parse_mode="HTML")
        return

    if action == "interval":
        if len(args) < 2:
            await answer_and_expire(message, t("backup_interval_usage"), parse_mode="HTML")
            return
        try:
            hours = float(args[1].replace(",", "."))
        except ValueError:
            await answer_and_expire(message, t("backup_interval_usage"), parse_mode="HTML")
            return
        if hours < 1:
            hours = 1.0
        set_setting("backup_interval_hours", str(hours))
        await answer_and_expire(
            message,
            t("backup_interval_set", hours=hours),
            parse_mode="HTML",
        )
        return

    if action in ("status", "show"):
        enabled = _backup_enabled()
        hours = _backup_interval_seconds() / 3600.0
        last = float(get_setting("backup_last_at", "0") or "0")
        if last > 0:
            last_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last))
        else:
            last_str = t("backup_never")
        await answer_and_expire(
            message,
            t(
                "backup_status",
                state=t("backup_state_on" if enabled else "backup_state_off"),
                hours=hours,
                last=last_str,
            ),
            parse_mode="HTML",
        )
        return

    await answer_and_expire(message, t("backup_help"), parse_mode="HTML")


@dp.message(Command("ranks"), ChatAllowed(), COMMAND_THROTTLE)
async def ranks_command(message: Message):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    lines = [t("ranks_header")]
    for i, rank in enumerate(RANKS, 1):
        low = (i - 1) * MESSAGES_PER_RANK
        high = low + MESSAGES_PER_RANK - 1
        lines.append(
            t(
                "ranks_line",
                number=i,
                rank=html.escape(rank),
                low=low,
                high=high,
            )
        )
    lines.append(
        t(
            "ranks_beyond",
            beyond_rank=BEYOND_RANK,
            threshold=len(RANKS) * MESSAGES_PER_RANK,
        )
    )
    await answer_and_expire(message, "\n".join(lines), parse_mode="HTML")


@dp.message(Command("agroup"), IsAdmin())
async def agroup_command(message: Message, bot: Bot):
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    args = admin_args(message)
    if not args:
        await answer_and_expire(message, t("agroup_help"), parse_mode="HTML")
        return

    action = args[0].lower()
    rest = args[1:]

    if action == "list":
        rows = get_allowed_chats()
        if not rows:
            await answer_and_expire(message, t("agroup_empty"), parse_mode="HTML")
            return
        lines = [t("agroup_header")]
        for row in rows:
            title = row["title"] or t("agroup_no_title")
            lines.append(
                t(
                    "agroup_line",
                    title=esc_name(title),
                    chat_id=row["chat_id"],
                )
            )
        await answer_and_expire(message, join_lines_fit(lines), parse_mode="HTML")
        return

    if action not in ("add", "del"):
        await answer_and_expire(message, t("agroup_unknown_action"), parse_mode="HTML")
        return

    try:
        chat_id, title = resolve_group_target(message, rest)
    except AdminUsage as exc:
        await answer_and_expire(message, 
            t("agroup_error", error=html.escape(str(exc))),
            parse_mode="HTML",
        )
        return

    if action == "add":
        if not title:
            try:
                chat = await bot.get_chat(chat_id)
                title = chat.title or chat.full_name or ""
            except Exception:
                title = ""
        add_allowed_chat(chat_id, title)
        await answer_and_expire(message, 
            t("agroup_added", chat_id=chat_id),
            parse_mode="HTML",
        )
        return

    if remove_allowed_chat(chat_id):
        await answer_and_expire(message, 
            t("agroup_removed", chat_id=chat_id),
            parse_mode="HTML",
        )
    else:
        await answer_and_expire(message, 
            t("agroup_not_found", chat_id=chat_id),
            parse_mode="HTML",
        )


# -------------------- NEW MEMBER WELCOME --------------------


@dp.message(F.new_chat_members, ChatAllowed())
async def welcome_new_members(message: Message, bot: Bot):
    for user in message.new_chat_members or []:
        if user.is_bot:
            continue
        if user.username:
            name = f"@{user.username}"
        else:
            name = clean_text(user.full_name or "") or t("card_default_name")
        delay = random.randint(30, 60)

        async def _welcome(chat_id: int, username: str, wait: int):
            try:
                await asyncio.sleep(wait)
                await bot.send_message(
                    chat_id=chat_id,
                    text=t("welcome_new_member", name=username),
                )
            except Exception:
                pass

        asyncio.create_task(_welcome(message.chat.id, name, delay))


# Register this catch-all handler AFTER command handlers.
@dp.message(F.chat.type.in_({"group", "supergroup"}), ChatAllowed())
async def count_group_messages(message: Message, bot: Bot):
    user = message.from_user
    if not user or user.is_bot:
        return

    # Do not count bot commands (including commands with captions).
    text_value = message.text or message.caption or ""
    if text_value.startswith("/"):
        return

    chat_id = message.chat.id
    if is_user_ignored(chat_id, user.id):
        return
    now = time.time()
    if now - get_last_counted_at(chat_id, user.id) < MESSAGE_COOLDOWN_SECONDS:
        return
    address = user_address_name(user)
    old_count, new_count = count_user_message(
        chat_id, user.id, address, now
    )
    await announce_rank_up(
        bot, chat_id, user.id, address, old_count, new_count,
        reply_to_message_id=message.message_id,
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def blocked_group_command(message: Message):
    """Explain why public commands are ignored in a non-whitelisted group."""
    if is_chat_allowed(message.chat.id):
        return
    text_value = message.text or message.caption or ""
    if not text_value.startswith("/"):
        return
    schedule_delete(message.bot, message.chat.id, message.message_id, delay=BOT_COMMAND_TTL)
    if not await BLOCKED_NOTICE_THROTTLE(message):
        return
    await answer_and_expire(message, t("blocked_notice"))


@dp.errors()
async def on_error(event: ErrorEvent, bot: Bot):
    """Report unhandled handler errors to admins (not to the group)."""
    logger.error(t("log_unhandled"), exc_info=event.exception)
    try:
        await notify_admins(
            bot,
            format_error_report(event),
            signature=f"{type(event.exception).__name__}:"
            f"{str(event.exception)[:200]}",
        )
    except Exception:
        logger.exception(t("log_report_failed"))


# -------------------- CONSOLE ADMIN MODE --------------------

def ask_int(prompt: str) -> int:
    while True:
        try:
            return int(input(prompt).strip())
        except ValueError:
            print(t("ask_int_invalid"))


def console_user_summary(chat_id: int, user_id: int):
    row = get_user(chat_id, user_id)
    if not row:
        print(t("console_user_not_found"))
        return
    count = row["messages"]
    print(t("console_user_name", name=row["display_name"]))
    print(t("console_user_messages", count=count))
    print(t("console_user_rank", rank=rank_name(count)))
    nxt = next_rank_name(count)
    if nxt:
        print(t("console_user_next", next_rank=nxt))
        print(
            t(
                "console_user_remaining",
                remaining=MESSAGES_PER_RANK - count % MESSAGES_PER_RANK,
            )
        )
    print()


async def console_menu():
    if not TOKEN:
        print(t("token_missing"))
        return

    async with Bot(TOKEN) as bot:
        while True:
            print("\n" + "=" * 42)
            print(t("console_title"))
            print("=" * 42)
            print(t("console_menu_find"))
            print(t("console_menu_add"))
            print(t("console_menu_setrank"))
            print(t("console_menu_reset"))
            print(t("console_menu_top"))
            print(t("console_menu_card"))
            print(t("console_menu_ranks"))
            print(t("console_menu_exit"))

            choice = input(t("console_choose")).strip()

            if choice == "0":
                break

            elif choice == "1":
                chat_id = ask_int(t("console_ask_chat"))
                user_id = ask_int(t("console_ask_user"))
                console_user_summary(chat_id, user_id)

            elif choice == "2":
                chat_id = ask_int(t("console_ask_chat"))
                user_id = ask_int(t("console_ask_user"))
                amount = ask_int(t("console_ask_amount"))
                if amount <= 0:
                    print(t("console_add_positive"))
                    continue
                row = get_user(chat_id, user_id)
                name = row["display_name"] if row else t(
                    "admin_default_name", user_id=user_id
                )
                old = get_messages(chat_id, user_id)
                new = old + amount
                save_user(chat_id, user_id, name, new)
                print(t("console_add_done", old=old, new=new, rank=rank_name(new)))
                if old // MESSAGES_PER_RANK != new // MESSAGES_PER_RANK:
                    confirm = input(t("console_ask_card")).lower()
                    if confirm == "y":
                        await send_rank_card(bot, chat_id, user_id, name, new, announce=True, auto_delete=False)
                        print(t("console_card_sent"))

            elif choice == "3":
                chat_id = ask_int(t("console_ask_chat"))
                user_id = ask_int(t("console_ask_user"))
                print("\n".join(f"{i + 1}. {name}" for i, name in enumerate(RANKS)))
                selected = ask_int(t("console_ask_rank"))
                if not 1 <= selected <= len(RANKS):
                    print(t("console_no_rank"))
                    continue
                row = get_user(chat_id, user_id)
                name = row["display_name"] if row else t(
                    "admin_default_name", user_id=user_id
                )
                old = get_messages(chat_id, user_id)
                new = (selected - 1) * MESSAGES_PER_RANK
                save_user(chat_id, user_id, name, new)
                print(
                    t(
                        "console_rank_set",
                        rank=RANKS[selected - 1],
                        messages=new,
                    )
                )
                if new // MESSAGES_PER_RANK > old // MESSAGES_PER_RANK:
                    confirm = input(t("console_ask_card_plain")).lower()
                    if confirm == "y":
                        await send_rank_card(bot, chat_id, user_id, name, new, announce=True, auto_delete=False)
                        print(t("console_card_sent"))

            elif choice == "4":
                chat_id = ask_int(t("console_ask_chat"))
                user_id = ask_int(t("console_ask_user"))
                confirm = input(t("console_ask_reset"))
                if confirm == "RESET":
                    row = get_user(chat_id, user_id)
                    name = row["display_name"] if row else t(
                        "admin_default_name", user_id=user_id
                    )
                    save_user(chat_id, user_id, name, 0)
                    print(t("console_reset_done"))
                else:
                    print(t("console_cancelled"))

            elif choice == "5":
                chat_id = ask_int(t("console_ask_chat"))
                rows = get_top(chat_id, 20)
                if not rows:
                    print(t("console_top_empty"))
                for i, row in enumerate(rows, 1):
                    print(
                        t(
                            "console_top_line",
                            place=i,
                            name=row["display_name"],
                            messages=row["messages"],
                            rank=rank_name(row["messages"]),
                        )
                    )

            elif choice == "6":
                chat_id = ask_int(t("console_ask_chat"))
                user_id = ask_int(t("console_ask_user"))
                row = get_user(chat_id, user_id)
                name = row["display_name"] if row else t(
                    "admin_default_name", user_id=user_id
                )
                count = get_messages(chat_id, user_id)
                await send_rank_card(bot, chat_id, user_id, name, count, announce=False)
                print(t("console_test_card_sent"))

            elif choice == "7":
                for i, name in enumerate(RANKS, 1):
                    low = (i - 1) * MESSAGES_PER_RANK
                    high = low + MESSAGES_PER_RANK - 1
                    print(
                        t(
                            "console_ranks_line",
                            number=i,
                            rank=name,
                            low=low,
                            high=high,
                        )
                    )

            else:
                print(t("console_unknown"))


# -------------------- STARTUP --------------------

async def run_bot():
    if not TOKEN:
        raise RuntimeError(t("token_missing"))
    if not ADMIN_IDS:
        print(t("startup_admin_missing"))
    if not ERROR_REPORT_IDS:
        print(t("startup_errors_missing"))
    if not ALLOWED_CHATS:
        print(t("startup_no_groups"))

    bot = Bot(TOKEN)
    print(t("startup_started"))
    delay = 5
    asyncio.create_task(backup_scheduler(bot))
    try:
        while True:
            try:
                await dp.start_polling(bot)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Keep the container alive: report and retry with backoff.
                logger.error(t("log_polling_error"), exc_info=exc)
                try:
                    await notify_admins(
                        bot,
                        format_fatal_error(exc),
                        signature=f"fatal:{type(exc).__name__}:{str(exc)[:200]}",
                    )
                except Exception:
                    logger.exception(t("log_fatal_send_failed"))
                print(t("retry_polling", seconds=delay))
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)
            else:
                delay = 5
    finally:
        await bot.session.close()


def main():
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "menu"
    if mode == "bot":
        asyncio.run(run_bot())
    elif mode == "console":
        asyncio.run(console_menu())
    else:
        print(t("menu_title"))
        print(t("menu_start_bot"))
        print(t("menu_console"))
        print(t("menu_exit"))
        choice = input(t("menu_choice")).strip()
        if choice == "1":
            asyncio.run(run_bot())
        elif choice == "2":
            asyncio.run(console_menu())


if __name__ == "__main__":
    main()
