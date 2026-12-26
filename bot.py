#!/usr/bin/env python3
"""
Dallol Soundboard Bot — a Telegram soundboard bot like @comsobot.

Features
- Inline mode: type @YourBotName <search> in ANY chat to send a sound.
- Add sound flow: title -> tags -> voice / audio / video (<=20 MB, <=60 s),
  OR send media first (caption = title). Videos / video notes / video files
  are converted to MP3 audio with ffmpeg before saving, like @comsobot, so
  inline search always sends audio/voice, never the original video.
- SQLite storage of Telegram file_id (no media files stored on disk).
- My sounds, delete, popular sounds, help.
- Internet search like @comsobot: plain inline `<word>` shows this bot's
  public sounds first, then appends myinstants.com results for the same
  word (deduped, max 50 total), so a search never comes back empty just
  because nobody uploaded that sound yet. `ins: <word>` (alias `web:`)
  is internet-only. MP3s are sent by URL (nothing downloaded/hosted
  here). /internet explains it.
- Admin dashboard (/admin): inline-button panel — Stats, Users, Sounds, Top,
  Recent, Broadcast (button flow with confirm), Ban/Unban, Refresh, Back,
  with paginated user/sound lists. The old admin commands still work too.
  Admins are listed in ADMIN_IDS in .env and/or admin_ids.txt.
- Amharic + English UI (per-user language, /language to switch).

Setup: see README.md. Token goes in .env only — never in chat / code.
"""
import asyncio
import contextlib
import hmac
import html
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    ChosenInlineResult,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultCachedAudio,
    InlineQueryResultCachedVideo,
    InlineQueryResultArticle,
    InlineQueryResultAudio,
    InlineQueryResultCachedVoice,
    InputTextMessageContent,
    InlineQueryResultsButton,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

TOKEN = os.getenv("BOT_TOKEN", "").strip()


# Admin Telegram numeric IDs, comma/space separated, e.g. ADMIN_IDS=123456789,987654321
# Get your ID from @userinfobot. Never put the bot token here — token stays in .env only.
# IDs are merged from ADMIN_IDS in .env and from admin_ids.txt next to bot.py
# (one "ADMIN_IDS=id1,id2" line, or bare IDs one per line).
def _load_admin_ids() -> set:
    ids = {
        int(x)
        for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "").strip())
        if x.isdigit()
    }
    ids_file = Path(__file__).with_name("admin_ids.txt")
    try:
        for line in ids_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                line = line.split("=", 1)[1]
            ids.update(int(x) for x in re.split(r"[,\s]+", line) if x.isdigit())
    except OSError:
        pass
    return ids


ADMIN_IDS = _load_admin_ids()
# Optional owner-claim secret. If set (>=8 chars) in the hosting variables,
# the owner can send /claimadmin <code> once to become admin. Disabled when
# unset, so random users can never claim admin. Never hard-code a real code.
ADMIN_CLAIM_CODE = os.getenv("ADMIN_CLAIM_CODE", "").strip()
BOT_ID = None  # filled at startup; the bot's own ID is never an admin
INLINE_ENABLED = None  # filled at startup from get_me().supports_inline_queries


def resolve_db_path(env=None) -> Path:
    """DB location. Railway's filesystem is EPHEMERAL: without a Volume the
    DB (sounds/users) is wiped on every redeploy, so the bot looks empty /
    "not working". If a Railway Volume is attached, Railway sets
    RAILWAY_VOLUME_MOUNT_PATH — use it automatically (zero config), unless
    DB_PATH is explicitly set."""
    env = os.environ if env is None else env
    explicit = (env.get("DB_PATH") or "").strip()
    if explicit:
        return (Path(explicit) if os.path.isabs(explicit)
                else Path(__file__).with_name(explicit))
    volume = (env.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    if volume:
        return Path(volume) / "sounds.db"
    return Path(__file__).with_name("sounds.db")


DB_PATH = resolve_db_path()
# Bot API can only download files up to 20 MB; stay safely under it so a
# file that passes our check can actually be downloaded for conversion.
MAX_BYTES = 19_500_000
MAX_SECONDS = 60                  # 60 seconds
INLINE_LIMIT = 30
INLINE_TOTAL_LIMIT = 50  # Telegram inline hard cap; local + internet combined
# Internet search (myinstants.com, like @comsobot's `ins:` prefix).
# Public search page, no login: /en/search/?name=<query>; sounds are
# direct MP3s under /media/sounds/. We only pass the URL to Telegram
# inline audio — we never download, store or re-host the file.
MYINSTANTS_SEARCH_URL = "https://www.myinstants.com/en/search/"
MYINSTANTS_TIMEOUT = float(os.getenv("MYINSTANTS_TIMEOUT", "8"))
MYINSTANTS_CACHE_TTL = 600  # seconds; be polite, don't re-hit the site
MYINSTANTS_USER_AGENT = ("VoiceFunBot/1.0 (Telegram soundboard; "
                         "+https://www.myinstants.com/)")
_internet_cache = {}  # query -> (expires_at, [ {title,url}, ... ])
ADMIN_PAGE_SIZE = 8  # users / sounds per dashboard page

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("soundboard")

# ---------------------------------------------------------------- i18n
TEXT = {
    "en": {
        "welcome": "🔊 <b>Soundboard Bot</b>\n\nUse me in any chat: type <code>@{bot} laugh</code> and tap a sound.\n\n🌍 <b>All sounds are public</b> — everyone can find and send every sound.\n🌍 Internet sounds are included too — <code>@{bot} laugh</code> shows bot sounds + internet sounds. <code>ins: laugh</code> = internet only.\n➕ Add your own sound, then send it everywhere!",
        "add": "➕ Add sound", "mine": "🎧 My sounds", "popular": "🔥 Popular",
        "help_btn": "❓ Help", "lang_btn": "🌐 አማርኛ", "admin_btn": "🛠 Admin",
        "internet_btn": "🌍 Internet sounds",
        "error": "⚠️ Something went wrong. Send /start and try again.",
        "inline_off": "⚠️ <b>Inline mode is OFF</b> — searching sounds in other chats will not work until the owner enables it in @BotFather: /setinline, choose this bot, set placeholder <code>Search sounds...</code>. Also /setinlinefeedback → Enabled.",
        "ask_title": "✏️ Send the <b>title</b> of your sound (e.g. <i>funny laugh</i>).\nSend /cancel to stop.",
        "ask_tags": "🏷️ Now send <b>tags</b> separated by commas (e.g. <i>laugh, funny, meme</i>).\nOr send <code>-</code> for no tags.",
        "ask_media": "🎙️ Now send the <b>voice, audio or video</b> (max 20 MB, max 60 seconds). Videos are converted to audio.",
        "converting": "⏳ Converting video to audio…",
        "convert_failed": "⚠️ Could not convert that video to audio (no audio track, or converter unavailable). Send a voice/audio file, or another video. Nothing was saved.",
        "saved": "✅ Saved — <b>public for everyone!</b>\nIn any chat type:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Cancelled.",
        "too_big": "⚠️ Too big. Max 20 MB and 60 seconds. Send a smaller one, or /cancel.",
        "bad_media": "⚠️ Please send a voice, audio or video file. Or /cancel.",
        "title_long": "⚠️ Title too long (max 64 characters). Try again.",
        "no_mine": "🎧 You have no sounds yet.\n\nTap <b>➕ Add sound</b> below, give it a name, then send a voice, audio or video. After that, type <code>@{bot} name</code> in any chat to send it.",
        "my_list": "🎧 <b>Your sounds</b> (🌍 public — everyone can use them) — tap ▶️ to play, 🗑️ to delete:",
        "deleted": "🗑️ Deleted.",
        "not_yours": "That sound is not yours.",
        "popular_list": "🔥 <b>Popular public sounds</b> — from everyone:",
        "no_popular": "🔥 No sounds yet — the library is empty.\n\nBe the first: tap <b>➕ Add sound</b> below and upload a funny voice, audio or video.",
        "lang_set": "Language: English 🇬🇧",
        "banned": "🚫 You are banned from using this bot.",
        "not_admin": "⛔ Admin only.\nYour Telegram ID is <code>{uid}</code>.\nSend /myid to see it. The owner must put this ID in ADMIN_IDS (Railway variables) and redeploy.",
        "myid": "🆔 Your Telegram ID: <code>{uid}</code>\nUsername: {username}\nAdmin: {admin}",
        "internet_help": (
            "🌍 <b>Search sounds from the internet</b>\n\n"
            "In <b>any chat</b> type:\n<code>@{bot} ins: laugh</code>\n"
            "then tap a sound to send it.\n\n"
            "• No prefix = this bot's public sounds first, then internet sounds for the same word: <code>@{bot} laugh</code>\n"
            "• <code>ins:</code> = internet only (myinstants.com, millions of meme sounds)\n"
            "• <code>web:</code> works too: <code>@{bot} web: bruh</code>\n\n"
            "Here in this chat you can also send <code>/internet bruh</code> "
            "and I will send matching internet sounds.\n\n"
            "Internet sounds are streamed from myinstants.com — they are not "
            "saved in this bot. To keep one forever, download it and add it "
            "with ➕ Add sound."
        ),
        "internet_none": "🌍 No internet sounds found for <b>{query}</b>. Try another word, e.g. <code>/internet laugh</code>.",
        "internet_failed": "🌍 Internet search failed right now (site slow/unreachable). Try again in a minute.",
        "internet_hint_title": "🌍 Type a word after ins:",
        "internet_hint": "Example: @{bot} ins: laugh — searches myinstants.com",
        "internet_no_title": "🌍 No internet sounds found",
        "internet_no_desc": "Try another word",
        "internet_fail_title": "🌍 Internet search failed",
        "internet_fail_desc": "Site slow/unreachable — try again in a minute",
        "inline_hint_title": "🔍 Type a word to search",
        "inline_hint_desc": "Example: @{bot} laugh — bot sounds + internet sounds",
        "admin_help": (
            "\n\n👑 <b>Admin</b>\n/admin — button dashboard (Stats, Users, Sounds, "
            "Top, Recent, Broadcast, Ban/Unban)\n"
            "/stats — stats (users, sounds, uses, top, recent)\n"
            "/broadcast &lt;text&gt; — message all users (or reply to a message with /broadcast)\n"
            "/ban &lt;user_id&gt; — ban user\n/unban &lt;user_id&gt; — unban user\n"
            "/userinfo &lt;user_id&gt; — user details\n/allsounds — sounds list, delete any"
        ),
        "help": (
            "❓ <b>How to use</b>\n\n"
            "1️⃣ In <b>any chat</b>, type <code>@{bot}</code> + a word, e.g. <code>@{bot} laugh</code>\n"
            "2️⃣ Tap a sound to send it.\n"
            "3️⃣ Bot sounds come first, internet sounds after. Empty search shows popular sounds. <code>ins: laugh</code> = internet only.\n\n"
            "<b>Commands</b>\n"
            "/add — add a new sound\n/internet — 🌍 search myinstants.com: type <code>@{bot} ins: laugh</code> in any chat\n/mysounds — your sounds (play / delete)\n"
            "/popular — most used sounds\n/myid — show my Telegram ID\n/language — አማርኛ / English\n/cancel — stop adding\n\n"
            "🌍 Every sound is <b>public</b>: anyone can search and send any sound, whoever uploaded it. Only the uploader (or an admin) can delete it.\n\nLimits: voice/audio/video, max 20 MB, max 60 seconds. Videos are converted to audio. You can also send the media first with a caption — the caption becomes the title."
        ),
    },
    "am": {
        "welcome": "🔊 <b>የድምፅ ቦርድ ቦት</b>\n\nበማንኛውም ቻት ውስጥ ተጠቀምብኝ፦ <code>@{bot} ሳቅ</code> ብለህ ጽፈህ ድምፁን ንካ።\n\n🌍 <b>ሁሉም ድምፆች ለሁሉም ክፍት ናቸው</b> — ማንኛውም ሰው ሁሉንም ድምፅ ፈልጎ መላክ ይችላል።\n🌍 የኢንተርኔት ድምፆችም ይካተታሉ — <code>@{bot} laugh</code> የቦቱን + የኢንተርኔት ድምፆች ያሳያል። <code>ins: laugh</code> = ኢንተርኔት ብቻ።\n➕ የራስህን ድምፅ ጨምር፣ ከዚያ በየቦታው ላክ!",
        "add": "➕ ድምፅ ጨምር", "mine": "🎧 ድምፆቼ", "popular": "🔥 ታዋቂ",
        "help_btn": "❓ እገዛ", "lang_btn": "🌐 English", "admin_btn": "🛠 Admin",
        "internet_btn": "🌍 የኢንተርኔት ድምፆች",
        "error": "⚠️ የሆነ ችግር ተፈጥሯል። /start ላክና እንደገና ሞክር።",
        "inline_off": "⚠️ <b>Inline mode ጠፍቷል</b> — ባለቤቱ በ @BotFather ውስጥ /setinline ብሎ እስኪያበራ ድረስ በሌሎች ቻቶች ድምፅ መፈለግ አይሠራም።",
        "ask_title": "✏️ የድምፁን <b>ርዕስ</b> ላክ (ለምሳሌ <i>አስቂኝ ሳቅ</i>)።\nለማቆም /cancel ላክ።",
        "ask_tags": "🏷️ አሁን <b>መለያዎችን</b> በኮማ ለይተህ ላክ (ለምሳሌ <i>ሳቅ, አስቂኝ, ሚም</i>)።\nመለያ ከሌለ <code>-</code> ላክ።",
        "ask_media": "🎙️ አሁን <b>የድምፅ፣ ኦዲዮ ወይም ቪዲዮ</b> ፋይሉን ላክ (ከፍተኛ 20 MB፣ 60 ሰከንድ)። ቪዲዮ ወደ ድምፅ ይቀየራል።",
        "converting": "⏳ ቪዲዮውን ወደ ድምፅ እየቀየርኩ ነው…",
        "convert_failed": "⚠️ ቪዲዮውን ወደ ድምፅ መቀየር አልተቻለም። የድምፅ/ኦዲዮ ፋይል ወይም ሌላ ቪዲዮ ላክ። ምንም አልተቀመጠም።",
        "saved": "✅ ተቀምጧል — <b>ለሁሉም ክፍት ነው!</b>\nበማንኛውም ቻት ውስጥ ጽፍ፦\n<code>@{bot} {title}</code>",
        "cancelled": "❌ ተሰርዟል።",
        "too_big": "⚠️ በጣም ትልቅ ነው። ከፍተኛ 20 MB እና 60 ሰከንድ። ትንሽ ላክ ወይም /cancel።",
        "bad_media": "⚠️ እባክህ የድምፅ፣ ኦዲዮ ወይም ቪዲዮ ፋይል ላክ። ወይም /cancel።",
        "title_long": "⚠️ ርዕሱ በጣም ረጅም ነው (ከፍተኛ 64 ፊደላት)። እንደገና ሞክር።",
        "no_mine": "🎧 እስካሁን ድምፅ የለህም።\n\nከታች <b>➕ ድምፅ ጨምር</b> ንካ፣ ስም ስጠው፣ ከዚያ ድምፅ/ኦዲዮ/ቪዲዮ ላክ።",
        "my_list": "🎧 <b>ድምፆችህ</b> (🌍 ለሁሉም ክፍት) — ለማጫወት ▶️፣ ለመሰረዝ 🗑️ ንካ፦",
        "deleted": "🗑️ ተሰርዟል።",
        "not_yours": "ይህ ድምፅ የራስህ አይደለም።",
        "popular_list": "🔥 <b>ታዋቂ የሁሉም ድምፆች</b>፦",
        "no_popular": "🔥 እስካሁን ድምፅ የለም። አንተ ቀዳሚ ሁን — ከታች <b>➕ ድምፅ ጨምር</b> ንካ።",
        "lang_set": "ቋንቋ፦ አማርኛ 🇪🇹",
        "banned": "🚫 ከዚህ ቦት ተከልክለሃል።",
        "not_admin": "⛔ ለአስተዳዳሪ ብቻ።\nየቴሌግራም IDህ <code>{uid}</code> ነው።\n/myid ላክ። ባለቤቱ ይህን ID በ ADMIN_IDS ውስጥ አስገብቶ እንደገና መላክ አለበት።",
        "myid": "🆔 የቴሌግራም IDህ፦ <code>{uid}</code>\nየተጠቃሚ ስም፦ {username}\nአስተዳዳሪ፦ {admin}",
        "internet_help": (
            "🌍 <b>ከኢንተርኔት ድምፅ ፈልግ</b>\n\n"
            "በማንኛውም <b>ቻት</b> ውስጥ ጽፍ፦\n<code>@{bot} ins: laugh</code>\n"
            "ከዚያ ድምፁን ለመላክ ንካው።\n\n"
            "• ያለ ቅድመ-ቃል = መጀመሪያ የዚህ ቦት ድምፆች፣ ከዚያ ለተመሳሳይ ቃል የኢንተርኔት ድምፆች፦ <code>@{bot} laugh</code>\n"
            "• <code>ins:</code> = ኢንተርኔት ብቻ (myinstants.com)\n"
            "• <code>web:</code> ደግሞ ይሠራል፦ <code>@{bot} web: bruh</code>\n\n"
            "እዚህም <code>/internet bruh</code> ብለህ መላክ ትችላለህ።\n\n"
            "የኢንተርኔት ድምፆች ከ myinstants.com ይላካሉ — በዚህ ቦት ውስጥ አይቀመጡም።"
        ),
        "internet_none": "🌍 ለ <b>{query}</b> የኢንተርኔት ድምፅ አልተገኘም። ሌላ ቃል ሞክር።",
        "internet_failed": "🌍 የኢንተርኔት ፍለጋው አሁን አልሠራም። ከአንድ ደቂቃ በኋላ እንደገና ሞክር።",
        "internet_hint_title": "🌍 ከ ins: በኋላ ቃል ጽፍ",
        "internet_hint": "ምሳሌ፦ @{bot} ins: laugh — myinstants.com ይፈልጋል",
        "internet_no_title": "🌍 የኢንተርኔት ድምፅ አልተገኘም",
        "internet_no_desc": "ሌላ ቃል ሞክር",
        "internet_fail_title": "🌍 የኢንተርኔት ፍለጋ አልሠራም",
        "internet_fail_desc": "ጣቢያው ቀርቷል — እንደገና ሞክር",
        "inline_hint_title": "🔍 ለመፈለግ ቃል ጽፍ",
        "inline_hint_desc": "ምሳሌ፦ @{bot} laugh — የቦቱ + የኢንተርኔት ድምፆች",
        "admin_help": (
            "\n\n👑 <b>አስተዳዳሪ</b>\n/admin — የቁልፍ ዳሽቦርድ (Stats, Users, Sounds, "
            "Top, Recent, Broadcast, Ban/Unban)\n"
            "/stats — ስታቲስቲክስ (ተጠቃሚዎች፣ ድምፆች፣ አጠቃቀም)\n"
            "/broadcast &lt;ጽሑፍ&gt; — ለሁሉም ተጠቃሚዎች ላክ\n"
            "/ban &lt;user_id&gt; — ተጠቃሚ ክልክል\n/unban &lt;user_id&gt; — ክልከላ አንሳ\n"
            "/userinfo &lt;user_id&gt; — የተጠቃሚ ዝርዝር\n/allsounds — የድምፆች ዝርዝር፣ ማንኛውንም ሰርዝ"
        ),
        "help": (
            "❓ <b>እንዴት እንደሚጠቀሙ</b>\n\n"
            "1️⃣ በማንኛውም <b>ቻት</b> ውስጥ <code>@{bot}</code> + ቃል ጽፍ፣ ለምሳሌ <code>@{bot} ሳቅ</code>\n"
            "2️⃣ ድምፁን ለመላክ ንካው።\n"
            "3️⃣ የቦቱ ድምፆች መጀመሪያ፣ የኢንተርኔት ድምፆች ከዚያ። ባዶ ፍለጋ ታዋቂ ድምፆችን ያሳያል። <code>ins: laugh</code> = ኢንተርኔት ብቻ።\n\n"
            "<b>ትዕዛዞች</b>\n"
            "/add — አዲስ ድምፅ ጨምር\n/internet — 🌍 myinstants.com ፈልግ፦ በማንኛውም ቻት <code>@{bot} ins: laugh</code> ጽፍ\n/mysounds — ድምፆችህ (አጫውት / ሰርዝ)\n"
            "/popular — በጣም የተጠቀሙ ድምፆች\n/myid — የቴሌግራም IDዬን አሳይ\n/language — አማርኛ / English\n/cancel — መጨመር አቁም\n\n"
            "🌍 ሁሉም ድምፆች ለሁሉም ክፍት ናቸው፦ ማንኛውም ሰው ማንኛውንም ድምፅ ፈልጎ መላክ ይችላል። መሰረዝ የሚችለው የጫነው ሰው ወይም አስተዳዳሪ ብቻ ነው።\n\nገደብ፦ ድምፅ/ኦዲዮ/ቪዲዮ፣ ከፍተኛ 20 MB፣ 60 ሰከንድ።"
        ),
    },
}


def t(lang: str, key: str, **kw) -> str:
    return TEXT.get(lang, TEXT["en"])[key].format(**kw)


# ---------------------------------------------------------------- DB
@contextlib.contextmanager
def db():
    """SQLite connection that actually closes (sqlite3's own context
    manager only commits). WAL + busy_timeout so inline search and message
    handlers running at the same time don't die with "database is locked"
    (which used to fail silently — the user just saw nothing happen)."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                user_id INTEGER PRIMARY KEY,
                lang TEXT NOT NULL DEFAULT 'en',
                username TEXT,
                first_name TEXT,
                language_code TEXT,
                banned INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER,
                last_seen_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS sounds(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '',
                file_id TEXT NOT NULL,
                file_type TEXT NOT NULL CHECK(file_type IN ('voice','audio','video')),
                uses INTEGER NOT NULL DEFAULT 0,
                is_public INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sounds_title ON sounds(title);
            CREATE INDEX IF NOT EXISTS idx_sounds_owner ON sounds(owner_id);
            CREATE INDEX IF NOT EXISTS idx_sounds_uses ON sounds(uses DESC);
            CREATE TABLE IF NOT EXISTS claimed_admins(
                user_id INTEGER PRIMARY KEY,
                claimed_at INTEGER NOT NULL
            );
            """
        )
        # Migrate databases created by the first version (users: user_id, lang only).
        cols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        for col, ddl in [
            ("username", "TEXT"), ("first_name", "TEXT"),
            ("language_code", "TEXT"),
            ("banned", "INTEGER NOT NULL DEFAULT 0"),
            ("created_at", "INTEGER"), ("last_seen_at", "INTEGER"),
        ]:
            if col not in cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        # EVERY sound is public (Neja's rule): no private/hidden sounds.
        # Add the flag to old DBs and force every existing row public.
        scols = {r["name"] for r in c.execute("PRAGMA table_info(sounds)")}
        if "is_public" not in scols:
            c.execute("ALTER TABLE sounds ADD COLUMN "
                      "is_public INTEGER NOT NULL DEFAULT 1")
        c.execute("UPDATE sounds SET is_public=1 WHERE is_public IS NULL "
                  "OR is_public<>1")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sounds_public "
                  "ON sounds(is_public)")


def get_lang(user_id: int) -> str:
    with db() as c:
        row = c.execute("SELECT lang FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row["lang"] if row else "en"


def set_lang(user_id: int, lang: str) -> None:
    with db() as c:
        c.execute(
            "INSERT INTO users(user_id,lang) VALUES(?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang",
            (user_id, lang),
        )


def is_admin(user_id: int) -> bool:
    # The bot's own ID (a common copy-paste mistake in ADMIN_IDS) is not a
    # person and must never count as admin.
    if BOT_ID is not None and int(user_id) == int(BOT_ID):
        return False
    if user_id in ADMIN_IDS:
        return True
    try:
        with db() as c:
            row = c.execute(
                "SELECT 1 FROM claimed_admins WHERE user_id=?", (user_id,)
            ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def claim_admin(user_id: int, code: str) -> bool:
    """Owner claim: only with the ADMIN_CLAIM_CODE hosting secret (>=8 chars).

    Disabled entirely when the secret is unset/short, so a random user who
    finds the bot cannot claim admin. Constant-time comparison.
    """
    if len(ADMIN_CLAIM_CODE) < 8 or not code:
        return False
    if BOT_ID is not None and int(user_id) == int(BOT_ID):
        return False
    if not hmac.compare_digest(code.strip(), ADMIN_CLAIM_CODE):
        return False
    init_db()
    with db() as c:
        c.execute(
            "INSERT OR IGNORE INTO claimed_admins(user_id,claimed_at) VALUES(?,?)",
            (user_id, int(time.time())),
        )
    return True


def not_admin_text(user_id: int) -> str:
    return t(get_lang(user_id), "not_admin", uid=user_id)


def track_user(user) -> None:
    """Record/update a user (subscriber). Accepts an aiogram User or a raw id."""
    if user is None:
        return
    uid = int(getattr(user, "id", user))
    username = getattr(user, "username", None)
    first_name = getattr(user, "first_name", None)
    # Telegram language_code (e.g. "en", "am") — a language proxy only;
    # Telegram does NOT give the user's country.
    language_code = getattr(user, "language_code", None)
    now = int(time.time())
    # New users whose Telegram app is Amharic start in Amharic.
    lang = "am" if (language_code or "").lower().startswith("am") else "en"
    with db() as c:
        c.execute(
            "INSERT INTO users(user_id,lang,username,first_name,language_code,"
            "created_at,last_seen_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "username=COALESCE(excluded.username, users.username), "
            "first_name=COALESCE(excluded.first_name, users.first_name), "
            "language_code=COALESCE(excluded.language_code, users.language_code), "
            "created_at=COALESCE(users.created_at, excluded.created_at), "
            "last_seen_at=excluded.last_seen_at",
            (uid, lang, username, first_name, language_code, now, now),
        )


def is_banned(user_id: int) -> bool:
    if is_admin(user_id):
        return False
    with db() as c:
        row = c.execute("SELECT banned FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row["banned"])


def fmt_ts(ts) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def user_label(row) -> str:
    name = html.escape(row["first_name"] or "—")
    uname = f"@{html.escape(row['username'])}" if row["username"] else "no username"
    return f"{name} ({uname}, <code>{row['user_id']}</code>)"


def add_sound(owner_id: int, title: str, tags: str, file_id: str, file_type: str) -> int:
    with db() as c:
        cur = c.execute(
            # is_public=1 always: every sound is public, no private sounds
            "INSERT INTO sounds(owner_id,title,tags,file_id,file_type,is_public,created_at) VALUES(?,?,?,?,?,1,?)",
            (owner_id, title, tags, file_id, file_type, int(time.time())),
        )
        return int(cur.lastrowid)


def search_sounds(query: str, limit: int = INLINE_LIMIT):
    q = query.strip().lower()
    with db() as c:
        if not q:
            return c.execute(
                "SELECT * FROM sounds WHERE is_public=1 ORDER BY uses DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        # every word must match title or tags
        words = [w for w in q.replace(",", " ").split() if w]
        clauses, params = [], []
        for w in words:
            clauses.append(
                "(LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(tags) LIKE ? ESCAPE '\\')")
            esc = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params += [f"%{esc}%", f"%{esc}%"]
        return c.execute(
            f"SELECT * FROM sounds WHERE is_public=1 AND {' AND '.join(clauses)} "
            "ORDER BY uses DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()


# ---------------------------------------------------------------- UI
def main_keyboard(lang: str, admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=t(lang, "add")), KeyboardButton(text=t(lang, "mine"))],
        [KeyboardButton(text=t(lang, "popular")), KeyboardButton(text=t(lang, "internet_btn"))],
        [KeyboardButton(text=t(lang, "help_btn")), KeyboardButton(text=t(lang, "lang_btn"))],
    ]
    if admin:  # admins must SEE the admin page, not guess /admin
        rows.append([KeyboardButton(text=t(lang, "admin_btn"))])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


class AddSound(StatesGroup):
    title = State()
    tags = State()
    media = State()


class AdminFlow(StatesGroup):
    broadcast_message = State()   # waiting for the message to broadcast
    broadcast_confirm = State()   # message stored, waiting for ✅/❌ button
    ban_user_id = State()         # waiting for a user ID (action in FSM data)


router = Router()
BOT_USERNAME = "YourBot"  # filled in at startup from get_me()


# ---------------------------------------------------------------- media
def extract_media(message):
    """Return (media_obj, kind) where kind is voice/audio/video, or (None, None).

    Covers what Telegram actually sends: voice, audio, video, round video
    notes, animations (GIF/MP4), and files sent as documents with a
    video/* or audio/* mime type. The old flow missed video_note/document,
    so those uploads silently did nothing.
    """
    if getattr(message, "voice", None):
        return message.voice, "voice"
    if getattr(message, "audio", None):
        return message.audio, "audio"
    if getattr(message, "video", None):
        return message.video, "video"
    if getattr(message, "video_note", None):
        return message.video_note, "video"
    if getattr(message, "animation", None):
        return message.animation, "video"
    sticker = getattr(message, "sticker", None)
    if sticker is not None and (getattr(sticker, "is_video", False)
                                or getattr(sticker, "is_animated", False)):
        return sticker, "video"
    doc = getattr(message, "document", None)
    if doc is not None:
        mime = (getattr(doc, "mime_type", "") or "").lower()
        name = (getattr(doc, "file_name", "") or "").lower()
        if mime.startswith("video/") or name.endswith(
                (".mp4", ".mov", ".mkv", ".webm", ".avi", ".3gp")):
            return doc, "video"
        if mime.startswith("audio/") or name.endswith(
                (".mp3", ".ogg", ".oga", ".m4a", ".wav", ".flac", ".opus")):
            return doc, "audio"
    return None, None


def media_too_big(media) -> bool:
    return ((getattr(media, "file_size", 0) or 0) > MAX_BYTES
            or (getattr(media, "duration", 0) or 0) > MAX_SECONDS)


def safe_filename(title: str) -> str:
    name = re.sub(r"[^A-Za-z0-9 _-]+", "", title or "").strip()[:40]
    return f"{name or 'sound'}.mp3"


async def probe_duration(path: Path):
    """Seconds via ffprobe, or None if unavailable/unreadable. Needed
    because documents/animations often carry no duration from Telegram,
    so a 10-minute video could otherwise slip past the 60s limit."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        return float(out.decode().strip())
    except Exception:
        return None


async def convert_video_to_mp3(src: Path, dst: Path, title: str = "") -> bool:
    """Extract audio from a video/audio file to MP3 with ffmpeg. False on
    failure (ffmpeg missing, no audio track, corrupt file). Title is
    written as ID3 metadata so inline results show the sound's name."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        log.error("ffmpeg not found; cannot convert video to audio")
        return False
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-y", "-i", str(src), "-vn",
        "-codec:a", "libmp3lame", "-q:a", "4",
        "-metadata", f"title={title[:64]}", "-metadata", "artist=Voice Fun",
        str(dst),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        proc.kill()
        log.error("ffmpeg conversion timed out")
        return False
    ok = proc.returncode == 0 and dst.exists() and dst.stat().st_size > 0
    if not ok:
        log.error("ffmpeg failed rc=%s: %s", proc.returncode,
                  (err or b"")[-500:].decode("utf-8", "replace"))
    return ok


async def save_media_sound(message: Message, title: str, tags: str,
                           media, kind: str) -> bool:
    """Save a sound; videos are converted to MP3 audio first (like @comsobot).

    Returns True when saved. On conversion failure nothing is saved and the
    user gets a clear error; the caller keeps the add-flow state for a retry.
    """
    lang = get_lang(message.from_user.id)
    if kind not in ("video", "audio_doc"):
        add_sound(message.from_user.id, title, tags, media.file_id, kind)
        return True
    # "audio_doc" = audio sent as a file/document: its file_id belongs to a
    # document, and Telegram rejects it in cached-audio inline results
    # (breaking the whole inline list). Convert/re-upload so the stored
    # file_id is a real audio file_id, same as for videos.
    status = await message.answer(t(lang, "converting"))
    try:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "input_video"
            dst = Path(td) / "sound.mp3"
            await message.bot.download(media.file_id, destination=src)
            if not await convert_video_to_mp3(src, dst, title):
                await status.edit_text(t(lang, "convert_failed"))
                return False
            # Upload the MP3 once to obtain a Telegram file_id we can store
            # and reuse inline forever.
            duration = await probe_duration(dst)
            if duration is not None and duration > MAX_SECONDS + 2:
                await status.edit_text(t(lang, "too_big"))
                return False
            sent = await message.answer_audio(
                FSInputFile(dst, filename=safe_filename(title)),
                title=title[:64], caption=f"🔊 {title}")
            file_id = sent.audio.file_id if sent.audio else None
            if not file_id:
                await status.edit_text(t(lang, "convert_failed"))
                return False
            add_sound(message.from_user.id, title, tags, file_id, "audio")
    except Exception:  # download/upload errors: clear message, save nothing
        log.exception("video-to-audio conversion failed")
        try:
            await status.edit_text(t(lang, "convert_failed"))
        except Exception:
            pass
        return False
    try:
        await status.delete()
    except Exception:
        pass
    return True


async def finish_add(message: Message, state: FSMContext,
                     title: str, tags: str, media, kind: str) -> None:
    lang = get_lang(message.from_user.id)
    if await save_media_sound(message, title, tags, media, kind):
        await state.clear()
        await message.answer(
            t(lang, "saved", bot=BOT_USERNAME, title=html.escape(title)),
            reply_markup=main_keyboard(lang, is_admin(message.from_user.id)), parse_mode="HTML",
        )


# ---------------------------------------------------------------- commands
@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    if not message.from_user:
        return
    track_user(message.from_user)
    lang = get_lang(message.from_user.id)
    if is_banned(message.from_user.id):
        await message.answer(t(lang, "banned"))
        return
    # Inline "➕ Add a sound" button lands here as /start add — go straight
    # into the add flow instead of just showing the welcome text.
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip().lower() == "add":
        await state.set_state(AddSound.title)
        await message.answer(t(lang, "ask_title"), parse_mode="HTML")
        return
    await message.answer(
        t(lang, "welcome", bot=BOT_USERNAME),
        reply_markup=main_keyboard(lang, is_admin(message.from_user.id)),
        parse_mode="HTML",
    )


@router.message(Command("help"))
async def help_cmd(message: Message):
    track_user(message.from_user)
    lang = get_lang(message.from_user.id)
    text = t(lang, "help", bot=BOT_USERNAME)
    if is_admin(message.from_user.id):
        text += t(lang, "admin_help")
    await message.answer(text, parse_mode="HTML")


@router.message(Command("myid", "id"))
async def myid_cmd(message: Message):
    track_user(message.from_user)
    uid = message.from_user.id
    uname = (f"@{message.from_user.username}"
             if message.from_user.username else "—")
    await message.answer(
        t(get_lang(uid), "myid", uid=uid, username=uname,
          admin="✅ yes" if is_admin(uid) else "❌ no"),
        parse_mode="HTML")


@router.message(Command("claimadmin"))
async def claimadmin_cmd(message: Message, command: CommandObject):
    track_user(message.from_user)
    uid = message.from_user.id
    if is_admin(uid):
        await message.answer("👑 You are already admin. Send /admin.")
        return
    if claim_admin(uid, (command.args or "").strip()):
        await message.answer(
            "👑 Admin claimed. Send /admin.\n"
            f"For permanence also put <code>{uid}</code> in ADMIN_IDS "
            "in the hosting variables.", parse_mode="HTML")
    else:
        await message.answer(
            "⛔ Claim failed or disabled.\n"
            f"Your Telegram ID is <code>{uid}</code>. The owner must put "
            "this ID in ADMIN_IDS (Railway variables) and redeploy, or set "
            "ADMIN_CLAIM_CODE there and give you the code.", parse_mode="HTML")


@router.message(Command("language"))
async def language_cmd(message: Message):
    uid = message.from_user.id
    new = "am" if get_lang(uid) == "en" else "en"
    set_lang(uid, new)
    await message.answer(t(new, "lang_set"),
                         reply_markup=main_keyboard(new, is_admin(uid)))


@router.message(Command("cancel"), StateFilter("*"))
async def cancel_cmd(message: Message, state: FSMContext):
    await state.clear()
    lang = get_lang(message.from_user.id)
    await message.answer(t(lang, "cancelled"),
                         reply_markup=main_keyboard(lang, is_admin(message.from_user.id)))


# buttons (both languages accepted)
@router.message(F.text.in_({TEXT["en"]["add"], TEXT["am"]["add"]}))
@router.message(Command("add"))
async def add_start(message: Message, state: FSMContext):
    track_user(message.from_user)
    lang = get_lang(message.from_user.id)
    if is_banned(message.from_user.id):
        await message.answer(t(lang, "banned"))
        return
    await state.set_state(AddSound.title)
    await message.answer(t(lang, "ask_title"), parse_mode="HTML")


@router.message(AddSound.title, F.text & ~F.text.startswith("/"))
async def add_title(message: Message, state: FSMContext):
    lang = get_lang(message.from_user.id)
    title = message.text.strip()
    if not title or len(title) > 64:
        await message.answer(t(lang, "title_long"))
        return
    await state.update_data(title=title)
    await state.set_state(AddSound.tags)
    await message.answer(t(lang, "ask_tags"), parse_mode="HTML")


@router.message(AddSound.tags, F.text & ~F.text.startswith("/"))
async def add_tags(message: Message, state: FSMContext):
    lang = get_lang(message.from_user.id)
    raw = message.text.strip()
    tags = "" if raw == "-" else ", ".join(
        x.strip().lower() for x in raw.split(",") if x.strip()
    )[:200]
    await state.update_data(tags=tags)
    data = await state.get_data()
    # Media-first flow: the file was already sent, save it now.
    if data.get("pending_file_id"):
        media = type("M", (), {"file_id": data["pending_file_id"],
                               "file_size": data.get("pending_size", 0),
                               "duration": data.get("pending_duration", 0)})()
        await finish_add(message, state, data["title"], tags,
                         media, data["pending_kind"])
        return
    await state.set_state(AddSound.media)
    await message.answer(t(lang, "ask_media"), parse_mode="HTML")


@router.message(
    StateFilter(None, AddSound.title, AddSound.tags, AddSound.media),
    F.voice | F.audio | F.video | F.video_note | F.animation | F.document | F.sticker,
)
async def add_media(message: Message, state: FSMContext):
    """Accept media at any add step, or with no flow started at all.

    - Caption on the media = title, saved immediately (tags empty).
    - In the media step: title/tags already collected, save now.
    - Otherwise (media first, no caption): remember the file, ask title,
      then tags, then save. The old flow silently ignored media sent
      outside the exact title->tags->media order.
    Broadcast/admin flows have their own states and never reach here.
    """
    track_user(message.from_user)
    lang = get_lang(message.from_user.id)
    if is_banned(message.from_user.id):
        await state.clear()
        await message.answer(t(lang, "banned"))
        return
    media, kind = extract_media(message)
    if kind == "audio" and getattr(message, "document", None) is not None:
        kind = "audio_doc"  # re-upload as real audio (see save_media_sound)
    if media is None:
        # Only complain inside the add flow; ignore random documents.
        if await state.get_state() is not None:
            await message.answer(t(lang, "bad_media"))
        return
    if media_too_big(media):
        await message.answer(t(lang, "too_big"))
        return
    data = await state.get_data()
    caption = (message.caption or "").strip()
    title = data.get("title") or (caption[:64] if caption else None)
    if title:
        await finish_add(message, state, title, data.get("tags", ""),
                         media, kind)
        return
    await state.update_data(
        pending_file_id=media.file_id, pending_kind=kind,
        pending_size=getattr(media, "file_size", 0) or 0,
        pending_duration=getattr(media, "duration", 0) or 0)
    await state.set_state(AddSound.title)
    await message.answer(t(lang, "ask_title"), parse_mode="HTML")


async def send_sound(message: Message, row) -> None:
    caption = f"🔊 {row['title']}"
    if row["file_type"] == "voice":
        await message.answer_voice(row["file_id"], caption=caption)
    elif row["file_type"] == "audio":
        await message.answer_audio(row["file_id"], caption=caption)
    else:
        await message.answer_video(row["file_id"], caption=caption)


def my_sounds_page(owner_id: int, lang: str):
    with db() as c:
        rows = c.execute(
            "SELECT * FROM sounds WHERE owner_id=? ORDER BY id DESC LIMIT 50",
            (owner_id,),
        ).fetchall()
    if not rows:
        return (t(lang, "no_mine", bot=BOT_USERNAME),
                main_keyboard(lang, is_admin(owner_id)))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"▶️ {r['title'][:40]}", callback_data=f"play:{r['id']}"),
            InlineKeyboardButton(text="🗑️", callback_data=f"del:{r['id']}"),
        ] for r in rows
    ])
    return t(lang, "my_list"), kb


@router.message(F.text.in_({TEXT["en"]["mine"], TEXT["am"]["mine"]}))
@router.message(Command("mysounds"))
async def my_sounds(message: Message):
    track_user(message.from_user)
    text, kb = my_sounds_page(message.from_user.id,
                              get_lang(message.from_user.id))
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(F.text.in_({TEXT["en"]["popular"], TEXT["am"]["popular"]}))
@router.message(Command("popular"))
async def popular(message: Message):
    lang = get_lang(message.from_user.id)
    track_user(message.from_user)
    rows = search_sounds("", limit=10)
    if not rows:
        await message.answer(
            t(lang, "no_popular"),
            reply_markup=main_keyboard(lang, is_admin(message.from_user.id)),
            parse_mode="HTML")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"🔥 {r['title'][:40]} ({r['uses']})", callback_data=f"play:{r['id']}"
        )] for r in rows
    ])
    await message.answer(t(lang, "popular_list"), reply_markup=kb, parse_mode="HTML")


@router.message(F.text.in_({TEXT["en"]["help_btn"], TEXT["am"]["help_btn"]}))
async def help_btn(message: Message):
    await help_cmd(message)


@router.message(F.text.in_({TEXT["en"]["lang_btn"], TEXT["am"]["lang_btn"]}))
async def lang_btn(message: Message):
    await language_cmd(message)


@router.message(F.text.in_({TEXT["en"]["admin_btn"], TEXT["am"]["admin_btn"]}))
async def admin_btn(message: Message, state: FSMContext):
    await admin_dashboard(message, state)  # defined below; checks admin


@router.callback_query(F.data.startswith("play:"))
async def play_cb(cb: CallbackQuery):
    try:
        sid = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer("⚠️ Bad button.", show_alert=True)
        return
    with db() as c:
        row = c.execute("SELECT * FROM sounds WHERE id=?", (sid,)).fetchone()
    if not row:
        await cb.answer("⚠️ Sound not found (deleted?).", show_alert=True)
        return
    try:
        await send_sound(cb.message, row)
        await cb.answer()
    except Exception:
        log.exception("play failed for sound %s", sid)
        await cb.answer("⚠️ Could not play this sound. It may need "
                        "re-uploading.", show_alert=True)


@router.callback_query(F.data.startswith("del:"))
async def del_cb(cb: CallbackQuery):
    lang = get_lang(cb.from_user.id)
    try:
        sid = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer("⚠️ Bad button.", show_alert=True)
        return
    with db() as c:
        if is_admin(cb.from_user.id):  # admin can delete ANY sound
            cur = c.execute("DELETE FROM sounds WHERE id=?", (sid,))
        else:
            cur = c.execute(
                "DELETE FROM sounds WHERE id=? AND owner_id=?", (sid, cb.from_user.id)
            )
    await cb.answer(t(lang, "deleted" if cur.rowcount else "not_yours"), show_alert=True)
    if cur.rowcount:
        # Refresh for the user who tapped. (cb.message.from_user is the BOT,
        # so the old code refreshed the bot's empty list: "no sounds".)
        text, kb = my_sounds_page(cb.from_user.id, lang)
        try:
            await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass


# ---------------------------------------------------------------- admin
# Button dashboard: /admin -> inline keyboard (Stats, Users, Sounds, Top,
# Recent, Broadcast, Ban/Unban, Refresh, Back). Stats has its own submenu
# (Joined & Growth, Active, Sounds & Uses, Top Sounds, Top Uploaders,
# Language, Recent Joins). All old admin commands keep working.
async def require_admin(message: Message) -> bool:
    track_user(message.from_user)
    if is_admin(message.from_user.id):
        return True
    await message.answer(not_admin_text(message.from_user.id), parse_mode="HTML")
    return False


def parse_id_arg(command: CommandObject):
    args = (command.args or "").strip().split()
    return int(args[0]) if args and args[0].lstrip("-").isdigit() else None


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _nav_row(refresh_data: str, back_data: str = "adm:home"):
    return [_btn("🔄 Refresh", refresh_data), _btn("⬅️ Back", back_data)]


async def _edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    """Edit the dashboard message in place; ignore 'not modified' errors."""
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:  # not-modified / deleted / inaccessible message
        log.debug("dashboard edit skipped: %s", e)


def _counts() -> dict:
    with db() as c:
        return {
            "users": c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],
            "banned": c.execute(
                "SELECT COUNT(*) n FROM users WHERE banned=1").fetchone()["n"],
            "sounds": c.execute("SELECT COUNT(*) n FROM sounds").fetchone()["n"],
            "uses": c.execute(
                "SELECT COALESCE(SUM(uses),0) n FROM sounds").fetchone()["n"],
        }


def dashboard_text() -> str:
    n = _counts()
    text = (
        "👑 <b>Admin dashboard</b>\n\n"
        f"👥 Users / subscribers: <b>{n['users']}</b> (🚫 banned: {n['banned']})\n"
        f"🔊 Sounds: <b>{n['sounds']}</b>   ▶️ Inline uses: <b>{n['uses']}</b>\n\n"
        "Tap a button 👇"
    )
    if INLINE_ENABLED is False:
        text += "\n\n" + t("en", "inline_off")
    return text


def dashboard_kb() -> InlineKeyboardMarkup:
    return _kb([
        [_btn("📊 Stats", "adm:stats"), _btn("👥 Users", "adm:users:0")],
        [_btn("🎵 Sounds", "adm:sounds:0"), _btn("🔥 Top", "adm:top")],
        [_btn("🆕 Recent", "adm:recent"), _btn("📣 Broadcast", "adm:broadcast")],
        [_btn("🚫 Ban/Unban", "adm:banmenu"), _btn("🔄 Refresh", "adm:home")],
        [_btn("⬅️ Back", "adm:close")],
    ])


# ------------------------------------------------------------ stats pages
def _window_starts() -> dict:
    """Epoch starts for today (00:00 UTC), last 7 days, last 30 days."""
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ts = int(now.timestamp())
    return {"today": int(today.timestamp()), "7d": ts - 7 * 86400,
            "30d": ts - 30 * 86400, "now": ts}


def _count_since(c, table: str, col: str, since: int) -> int:
    return c.execute(
        f"SELECT COUNT(*) n FROM {table} WHERE {col}>=?", (since,)).fetchone()["n"]


def stats_overview_text() -> str:
    w = _window_starts()
    n = _counts()
    with db() as c:
        joined_today = _count_since(c, "users", "created_at", w["today"])
        active_today = _count_since(c, "users", "last_seen_at", w["today"])
        active_7 = _count_since(c, "users", "last_seen_at", w["7d"])
        active_30 = _count_since(c, "users", "last_seen_at", w["30d"])
    return (
        "📊 <b>Stats overview</b>\n\n"
        f"👥 Joined total: <b>{n['users']}</b> (today: {joined_today}, "
        f"🚫 banned: {n['banned']})\n"
        f"🟢 Active: today <b>{active_today}</b> · 7d <b>{active_7}</b> · "
        f"30d <b>{active_30}</b>\n"
        f"🔊 Sounds uploaded: <b>{n['sounds']}</b>\n"
        f"▶️ Total inline uses: <b>{n['uses']}</b>\n\n"
        "Tap a button for details 👇"
    )


def stats_kb() -> InlineKeyboardMarkup:
    return _kb([
        [_btn("📈 Joined & Growth", "adm:st:joined"),
         _btn("🟢 Active", "adm:st:active")],
        [_btn("🔊 Sounds & Uses", "adm:st:sounds"),
         _btn("🔥 Top Sounds", "adm:st:topsounds")],
        [_btn("🏆 Top Uploaders", "adm:st:topuploaders"),
         _btn("🌐 Language", "adm:st:language")],
        [_btn("🆕 Recent Joins", "adm:st:recentjoins")],
        _nav_row("adm:stats"),
    ])


def _stats_sub_kb(refresh_data: str) -> InlineKeyboardMarkup:
    return _kb([_nav_row(refresh_data, back_data="adm:stats")])


def stats_joined_text(days: int = 14) -> str:
    w = _window_starts()
    with db() as c:
        total = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        today = _count_since(c, "users", "created_at", w["today"])
        d7 = _count_since(c, "users", "created_at", w["7d"])
        d30 = _count_since(c, "users", "created_at", w["30d"])
        rows = c.execute(
            "SELECT date(created_at,'unixepoch') d, COUNT(*) n FROM users "
            "WHERE created_at IS NOT NULL GROUP BY d").fetchall()
    by_day = {r["d"]: r["n"] for r in rows}
    today_date = datetime.now(timezone.utc).date()
    lines = [
        "📈 <b>Joined & growth</b>", "",
        f"👥 Joined total: <b>{total}</b>",
        f"🆕 Joined today: <b>{today}</b> · last 7d: <b>{d7}</b> · "
        f"last 30d: <b>{d30}</b>",
        "", f"📅 <b>Growth by day</b> (last {days} days, UTC)",
    ]
    for i in range(days - 1, -1, -1):
        day = today_date.fromordinal(today_date.toordinal() - i)
        count = by_day.get(day.isoformat(), 0)
        bar = "▓" * min(count, 20)
        lines.append(f"{day.isoformat()}: <b>{count}</b> {bar}".rstrip())
    return "\n".join(lines)


def stats_active_text() -> str:
    w = _window_starts()
    with db() as c:
        total = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        today = _count_since(c, "users", "last_seen_at", w["today"])
        d7 = _count_since(c, "users", "last_seen_at", w["7d"])
        d30 = _count_since(c, "users", "last_seen_at", w["30d"])
        recent = c.execute(
            "SELECT * FROM users ORDER BY COALESCE(last_seen_at,0) DESC LIMIT 10"
        ).fetchall()

    def pct(x):
        return f" ({x * 100 // total}%)" if total else ""

    lines = [
        "🟢 <b>Active users</b> (seen using the bot)", "",
        f"Today (UTC): <b>{today}</b>{pct(today)}",
        f"Last 7 days: <b>{d7}</b>{pct(d7)}",
        f"Last 30 days: <b>{d30}</b>{pct(d30)}",
        f"👥 Joined total: <b>{total}</b>",
        "", "🕐 <b>Most recently active</b>",
    ]
    lines += [f"• {user_label(r)} — {fmt_ts(r['last_seen_at'])}"
              for r in recent] or ["• —"]
    return "\n".join(lines)


def stats_sounds_text() -> str:
    w = _window_starts()
    n = _counts()
    with db() as c:
        today = _count_since(c, "sounds", "created_at", w["today"])
        d7 = _count_since(c, "sounds", "created_at", w["7d"])
        d30 = _count_since(c, "sounds", "created_at", w["30d"])
        uploaders = c.execute(
            "SELECT COUNT(DISTINCT owner_id) n FROM sounds").fetchone()["n"]
        by_type = c.execute(
            "SELECT file_type, COUNT(*) n FROM sounds GROUP BY file_type "
            "ORDER BY n DESC").fetchall()
    avg = (n["uses"] / n["sounds"]) if n["sounds"] else 0
    lines = [
        "🔊 <b>Sounds & uses</b>", "",
        f"Sounds uploaded total: <b>{n['sounds']}</b>",
        f"Uploaded today: <b>{today}</b> · last 7d: <b>{d7}</b> · "
        f"last 30d: <b>{d30}</b>",
        f"👤 Uploaders: <b>{uploaders}</b>",
        f"▶️ Total inline uses: <b>{n['uses']}</b> "
        f"(avg {avg:.1f} per sound)",
        "", "🎙️ <b>By type</b>",
    ]
    lines += [f"• {r['file_type']}: <b>{r['n']}</b>" for r in by_type] or ["• —"]
    return "\n".join(lines)


def _top_sounds(c, limit: int):
    return c.execute(
        "SELECT * FROM sounds ORDER BY uses DESC, id DESC LIMIT ?",
        (limit,)).fetchall()


def _top_uploaders(c, limit: int):
    return c.execute(
        "SELECT s.owner_id, COUNT(*) n, COALESCE(SUM(s.uses),0) u, "
        "u.username, u.first_name FROM sounds s "
        "LEFT JOIN users u ON u.user_id=s.owner_id "
        "GROUP BY s.owner_id ORDER BY n DESC, u DESC LIMIT ?",
        (limit,)).fetchall()


def _uploader_line(r) -> str:
    return (
        f"• {html.escape(r['first_name'] or '—')} "
        f"({'@' + html.escape(r['username']) if r['username'] else 'no username'}, "
        f"<code>{r['owner_id']}</code>) — {r['n']} sounds, {r['u']} uses")


def stats_top_sounds_text(limit: int = 10) -> str:
    with db() as c:
        rows = _top_sounds(c, limit)
    lines = [f"🔥 <b>Top {limit} sounds</b> (by inline uses)", ""]
    lines += [f"{i}. #{r['id']} {html.escape(r['title'])} — <b>{r['uses']}</b> uses "
              f"(owner <code>{r['owner_id']}</code>)"
              for i, r in enumerate(rows, 1)] or ["• —"]
    return "\n".join(lines)


def stats_top_uploaders_text(limit: int = 10) -> str:
    with db() as c:
        rows = _top_uploaders(c, limit)
    lines = [f"🏆 <b>Top {limit} uploaders</b>", ""]
    lines += [f"{i}. {_uploader_line(r)[2:]}"
              for i, r in enumerate(rows, 1)] or ["• —"]
    return "\n".join(lines)


def stats_language_text() -> str:
    with db() as c:
        total = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        by_code = c.execute(
            "SELECT COALESCE(NULLIF(language_code,''),'unknown') code, "
            "COUNT(*) n FROM users GROUP BY code ORDER BY n DESC").fetchall()
        by_ui = c.execute(
            "SELECT lang, COUNT(*) n FROM users GROUP BY lang ORDER BY n DESC"
        ).fetchall()
    lines = [
        "🌐 <b>Language breakdown</b>", "",
        "ℹ️ Telegram does <b>not</b> give a user's country. This is the "
        "Telegram <code>language_code</code> of their app (e.g. <code>en</code>, "
        "<code>am</code>) — a language proxy only, not a country.",
        "",
    ]
    lines += [
        f"• <code>{html.escape(r['code'])}</code>: <b>{r['n']}</b>"
        + (f" ({r['n'] * 100 // total}%)" if total else "")
        for r in by_code[:20]] or ["• —"]
    if len(by_code) > 20:
        lines.append(f"• …and {len(by_code) - 20} more")
    lines += ["", "🎛️ <b>Bot UI language chosen</b>"]
    lines += [f"• {html.escape(r['lang'])}: <b>{r['n']}</b>"
              for r in by_ui] or ["• —"]
    return "\n".join(lines)


def stats_recent_joins_text(limit: int = 10) -> str:
    with db() as c:
        rows = c.execute(
            "SELECT * FROM users ORDER BY COALESCE(created_at,0) DESC, "
            "user_id DESC LIMIT ?", (limit,)).fetchall()
    lines = [f"🆕 <b>Recent joins</b> (last {limit})", ""]
    lines += [
        f"• {user_label(r)} — {fmt_ts(r['created_at'])}"
        + (f" · <code>{html.escape(r['language_code'])}</code>"
           if r["language_code"] else "")
        + (" 🚫" if r["banned"] else "")
        for r in rows] or ["• —"]
    return "\n".join(lines)


STATS_PAGES = {
    "joined": stats_joined_text,
    "active": stats_active_text,
    "sounds": stats_sounds_text,
    "topsounds": stats_top_sounds_text,
    "topuploaders": stats_top_uploaders_text,
    "language": stats_language_text,
    "recentjoins": stats_recent_joins_text,
}


def top_text() -> str:
    with db() as c:
        top_sounds = _top_sounds(c, 5)
        top_uploaders = _top_uploaders(c, 5)
    lines = ["🔥 <b>Top sounds</b>"]
    lines += [f"• #{r['id']} {html.escape(r['title'])} — {r['uses']} uses "
              f"(owner <code>{r['owner_id']}</code>)" for r in top_sounds] or ["• —"]
    lines += ["", "🏆 <b>Top uploaders</b>"]
    lines += [_uploader_line(r) for r in top_uploaders] or ["• —"]
    return "\n".join(lines)


def recent_text() -> str:
    with db() as c:
        recent_users = c.execute(
            "SELECT * FROM users ORDER BY COALESCE(created_at,0) DESC, "
            "user_id DESC LIMIT 5").fetchall()
        recent_sounds = c.execute(
            "SELECT * FROM sounds ORDER BY id DESC LIMIT 5").fetchall()
    lines = ["🆕 <b>Recent users</b>"]
    lines += [f"• {user_label(r)} — {fmt_ts(r['created_at'])}"
              + (" 🚫" if r["banned"] else "") for r in recent_users] or ["• —"]
    lines += ["", "🎵 <b>Recent sounds</b>"]
    lines += [f"• #{r['id']} {html.escape(r['title'])} — {r['uses']} uses, "
              f"owner <code>{r['owner_id']}</code>, {fmt_ts(r['created_at'])}"
              for r in recent_sounds] or ["• —"]
    return "\n".join(lines)


def full_stats_text(lang: str) -> str:
    """The old /admin text: overview + top + recent + command help."""
    return "\n\n".join([
        stats_overview_text(), top_text(), recent_text(),
        t(lang, "admin_help").strip(),
    ])


# ------------------------------------------------------- paginated lists
def _page_count(total: int) -> int:
    return max(1, (total + ADMIN_PAGE_SIZE - 1) // ADMIN_PAGE_SIZE)


def _pager_row(kind: str, page: int, pages: int):
    row = []
    if page > 0:
        row.append(_btn("⬅️ Prev", f"adm:{kind}:{page - 1}"))
    row.append(_btn(f"{page + 1}/{pages}", "adm:noop"))
    if page < pages - 1:
        row.append(_btn("Next ➡️", f"adm:{kind}:{page + 1}"))
    return row


def users_page(page: int):
    with db() as c:
        total = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        pages = _page_count(total)
        page = min(max(page, 0), pages - 1)
        rows = c.execute(
            "SELECT * FROM users ORDER BY COALESCE(created_at,0) DESC, "
            "user_id DESC LIMIT ? OFFSET ?",
            (ADMIN_PAGE_SIZE, page * ADMIN_PAGE_SIZE)).fetchall()
    text = (f"👥 <b>Users / subscribers</b> — {total} total\n"
            "Tap a user for details / ban / unban:")
    kb_rows = [[_btn((
        ("🚫 " if r["banned"] else "👤 ")
        + f"{(r['first_name'] or '—')[:24]}"
        + (f" @{r['username']}" if r["username"] else "")
        + f" ({r['user_id']})")[:48],
        f"adm:user:{r['user_id']}:{page}")] for r in rows]
    if not rows:
        text += "\n\nNo users yet."
    kb_rows.append(_pager_row("users", page, pages))
    kb_rows.append(_nav_row(f"adm:users:{page}"))
    return text, _kb(kb_rows)


def user_detail_page(uid: int, page: int):
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        s = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(uses),0) u FROM sounds "
            "WHERE owner_id=?", (uid,)).fetchone()
    if not u:
        text = f"No tracked user <code>{uid}</code> yet (sounds uploaded: {s['n']})."
        return text, _kb([_nav_row(f"adm:user:{uid}:{page}",
                                    back_data=f"adm:users:{page}")])
    text = (
        f"👤 {user_label(u)}\n"
        f"Telegram language: <code>{html.escape(u['language_code'] or 'unknown')}</code>"
        f" · Bot UI: {u['lang']}\n"
        f"Banned: {'yes 🚫' if u['banned'] else 'no'}\n"
        f"Joined: {fmt_ts(u['created_at'])}\n"
        f"Last seen: {fmt_ts(u['last_seen_at'])}\n"
        f"Sounds: {s['n']}  Inline uses of their sounds: {s['u']}"
    )
    toggle = (_btn("✅ Unban user", f"adm:unban:{uid}:{page}") if u["banned"]
              else _btn("🚫 Ban user", f"adm:ban:{uid}:{page}"))
    kb = _kb([[toggle],
              _nav_row(f"adm:user:{uid}:{page}", back_data=f"adm:users:{page}")])
    return text, kb


def sounds_page(page: int):
    with db() as c:
        total = c.execute("SELECT COUNT(*) n FROM sounds").fetchone()["n"]
        pages = _page_count(total)
        page = min(max(page, 0), pages - 1)
        rows = c.execute(
            "SELECT * FROM sounds ORDER BY id DESC LIMIT ? OFFSET ?",
            (ADMIN_PAGE_SIZE, page * ADMIN_PAGE_SIZE)).fetchall()
    text = (f"🎵 <b>All sounds</b> — {total} total\n"
            "▶️ play · 🗑️ deletes any sound:")
    kb_rows = [[
        _btn(f"▶️ #{r['id']} {r['title'][:32]} ({r['uses']})", f"play:{r['id']}"),
        _btn("🗑️", f"adel:{r['id']}:{page}"),
    ] for r in rows]
    if not rows:
        text += "\n\nNo sounds yet."
    kb_rows.append(_pager_row("sounds", page, pages))
    kb_rows.append(_nav_row(f"adm:sounds:{page}"))
    return text, _kb(kb_rows)


# ------------------------------------------------------------- actions
def set_banned(uid: int, ban: bool, actor_id: int):
    """Returns (ok, message). Admins / yourself can never be banned."""
    if ban and (is_admin(uid) or uid == actor_id):
        return False, "⛔ You cannot ban an admin / yourself."
    track_user(uid)  # make sure the row exists
    with db() as c:
        c.execute("UPDATE users SET banned=? WHERE user_id=?",
                  (1 if ban else 0, uid))
    return True, f"{'🚫 Banned' if ban else '✅ Unbanned'} user <code>{uid}</code>"


async def do_broadcast(bot, text=None, copy_from=None):
    """Send to all non-banned tracked users. Returns (sent, failed, total)."""
    with db() as c:
        ids = [r["user_id"] for r in c.execute(
            "SELECT user_id FROM users WHERE banned=0 ORDER BY user_id")]
    sent = failed = 0
    for uid in ids:
        try:
            if text:
                await bot.send_message(uid, text)
            else:  # copy a message (photo/video/voice/text…)
                await bot.copy_message(
                    chat_id=uid, from_chat_id=copy_from[0],
                    message_id=copy_from[1])
            sent += 1
        except TelegramAPIError:
            failed += 1  # blocked bot / never started DM / deactivated
        await asyncio.sleep(0.05)  # stay under Telegram rate limits
    return sent, failed, len(ids)


def _broadcast_recipients() -> int:
    with db() as c:
        return c.execute(
            "SELECT COUNT(*) n FROM users WHERE banned=0").fetchone()["n"]


# ------------------------------------------------------------ commands
@router.message(Command("admin"))
async def admin_dashboard(message: Message, state: FSMContext):
    if not await require_admin(message):
        return
    await state.clear()
    await message.answer(dashboard_text(), reply_markup=dashboard_kb(),
                         parse_mode="HTML")


@router.message(Command("stats"))
async def admin_stats(message: Message):
    if not await require_admin(message):
        return
    await message.answer(
        full_stats_text(get_lang(message.from_user.id)),
        reply_markup=stats_kb(), parse_mode="HTML")


@router.message(Command("broadcast"))
async def broadcast(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    text = (command.args or "").strip()
    reply = message.reply_to_message
    if not text and not reply:
        await message.answer(
            "Usage: /broadcast <text>  — or reply to a message with /broadcast\n"
            "Or tap 📣 Broadcast in /admin.")
        return
    status = await message.answer(
        f"📣 Broadcasting to {_broadcast_recipients()} users…")
    sent, failed, total = await do_broadcast(
        message.bot, text=text or None,
        copy_from=(reply.chat.id, reply.message_id) if reply and not text else None)
    await status.edit_text(
        f"📣 Broadcast done. ✅ Sent: {sent}  ❌ Failed: {failed}  "
        f"👥 Total: {total}")


@router.message(Command("ban", "unban"))
async def ban_cmd(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    ban = message.text.split()[0].lstrip("/").split("@")[0] == "ban"
    uid = parse_id_arg(command)
    if uid is None:
        await message.answer(f"Usage: /{'ban' if ban else 'unban'} <user_id>")
        return
    _ok, msg = set_banned(uid, ban, message.from_user.id)
    await message.answer(msg, parse_mode="HTML")


@router.message(Command("userinfo"))
async def userinfo_cmd(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    uid = parse_id_arg(command)
    if uid is None:
        await message.answer("Usage: /userinfo <user_id>")
        return
    text, kb = user_detail_page(uid, 0)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(Command("allsounds"))
async def all_sounds(message: Message):
    if not await require_admin(message):
        return
    text, kb = sounds_page(0)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("adel:"))
async def admin_del_cb(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer(f"⛔ Admin only. Your ID: {cb.from_user.id} — send /myid", show_alert=True)
        return
    parts = cb.data.split(":")
    sid = int(parts[1])
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    with db() as c:
        cur = c.execute("DELETE FROM sounds WHERE id=?", (sid,))
    await cb.answer("🗑️ Deleted." if cur.rowcount else "Already gone.",
                    show_alert=True)
    if cur.rowcount:
        text, kb = sounds_page(page)  # refresh same page in place
        await _edit(cb, text, kb)


@router.message(Command("delsound", "delete_sound"))
async def del_sound_cmd(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    sid = parse_id_arg(command)
    if sid is None:
        await message.answer(
            "Usage: /delsound <sound_id>  (IDs are in /admin and /allsounds)")
        return
    with db() as c:
        cur = c.execute("DELETE FROM sounds WHERE id=?", (sid,))
    await message.answer(f"🗑️ Deleted sound #{sid}." if cur.rowcount
                         else f"Sound #{sid} not found.")


# ------------------------------------------------- dashboard callbacks
@router.callback_query(F.data.startswith("adm:"))
async def admin_cb(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer(f"⛔ Admin only. Your ID: {cb.from_user.id} — send /myid", show_alert=True)
        return
    track_user(cb.from_user)
    parts = cb.data.split(":")
    action = parts[1] if len(parts) > 1 else "home"

    if action == "noop":
        await cb.answer()
        return
    if action == "close":
        await state.clear()
        await _edit(cb, "👑 Admin dashboard closed. Send /admin to open it again.",
                    _kb([[_btn("👑 Open dashboard", "adm:home")]]))
        await cb.answer()
        return
    if action == "home":
        await state.clear()
        await _edit(cb, dashboard_text(), dashboard_kb())
    elif action == "stats":
        await _edit(cb, stats_overview_text(), stats_kb())
    elif action == "st" and len(parts) > 2 and parts[2] in STATS_PAGES:
        await _edit(cb, STATS_PAGES[parts[2]](),
                    _stats_sub_kb(f"adm:st:{parts[2]}"))
    elif action == "top":
        await _edit(cb, top_text(), _kb([_nav_row("adm:top")]))
    elif action == "recent":
        await _edit(cb, recent_text(), _kb([_nav_row("adm:recent")]))
    elif action == "users":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = users_page(page)
        await _edit(cb, text, kb)
    elif action == "user" and len(parts) > 2:
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, kb = user_detail_page(int(parts[2]), page)
        await _edit(cb, text, kb)
    elif action == "sounds":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = sounds_page(page)
        await _edit(cb, text, kb)
    elif action in ("ban", "unban") and len(parts) > 2:
        uid = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        ok, msg = set_banned(uid, action == "ban", cb.from_user.id)
        await cb.answer(msg.replace("<code>", "").replace("</code>", ""),
                        show_alert=not ok)
        text, kb = user_detail_page(uid, page)
        await _edit(cb, text, kb)
        return
    elif action == "banmenu":
        await _edit(
            cb, "🚫 <b>Ban / Unban</b>\n\nChoose an action, then send the "
                "user's numeric Telegram ID.\n"
                "(Or tap a user in 👥 Users.)",
            _kb([[_btn("🚫 Ban user", "adm:banask"),
                  _btn("✅ Unban user", "adm:unbanask")],
                 _nav_row("adm:banmenu")]))
    elif action in ("banask", "unbanask"):
        ban = action == "banask"
        await state.set_state(AdminFlow.ban_user_id)
        await state.update_data(ban=ban)
        await cb.message.answer(
            f"{'🚫 Ban' if ban else '✅ Unban'}: send the user's numeric "
            "Telegram ID, or /cancel.")
    elif action == "broadcast":
        await state.set_state(AdminFlow.broadcast_message)
        await cb.message.answer(
            "📣 <b>Broadcast</b>\n\nSend me the message to send to all "
            f"<b>{_broadcast_recipients()}</b> users — text, photo, video, "
            "voice, anything.\nSend /cancel to stop.", parse_mode="HTML")
    elif action == "bc" and len(parts) > 2:
        if parts[2] == "cancel":
            await state.clear()
            await _edit(cb, "❌ Broadcast cancelled.", dashboard_kb())
        elif parts[2] == "send":
            data = await state.get_data()
            await state.clear()
            if not data.get("bc_text") and not data.get("bc_copy"):
                await cb.answer("Nothing to send — start again from 📣 Broadcast.",
                                show_alert=True)
                await _edit(cb, dashboard_text(), dashboard_kb())
                return
            await _edit(cb, "📣 Broadcasting… please wait.", _kb([]))
            sent, failed, total = await do_broadcast(
                cb.bot, text=data.get("bc_text"),
                copy_from=tuple(data["bc_copy"]) if data.get("bc_copy") else None)
            await _edit(
                cb,
                f"📣 Broadcast done. ✅ Sent: {sent}  ❌ Failed: {failed}  "
                f"👥 Total: {total}",
                _kb([[_btn("👑 Dashboard", "adm:home")]]))
    else:
        await _edit(cb, dashboard_text(), dashboard_kb())
    await cb.answer()


# ------------------------------------------- dashboard message flows
@router.message(AdminFlow.broadcast_message)
async def broadcast_message_in(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        await message.answer(not_admin_text(message.from_user.id), parse_mode="HTML")
        return
    if message.text:
        await state.update_data(bc_text=message.text, bc_copy=None)
        preview = f"📝 Text:\n\n{html.escape(message.text[:1000])}"
    else:
        await state.update_data(
            bc_text=None, bc_copy=[message.chat.id, message.message_id])
        kind = message.content_type or "message"
        preview = f"📎 {kind} message (will be copied as-is)"
    await state.set_state(AdminFlow.broadcast_confirm)
    await message.answer(
        f"📣 <b>Broadcast preview</b>\n\n{preview}\n\n"
        f"Send to <b>{_broadcast_recipients()}</b> users?",
        reply_markup=_kb([[
            _btn("✅ Send broadcast", "adm:bc:send"),
            _btn("❌ Cancel", "adm:bc:cancel"),
        ]]),
        parse_mode="HTML")


@router.message(AdminFlow.ban_user_id, F.text)
async def ban_id_in(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        await message.answer(not_admin_text(message.from_user.id), parse_mode="HTML")
        return
    raw = message.text.strip()
    if not raw.lstrip("-").isdigit():
        await message.answer("⚠️ Send a numeric user ID, or /cancel.")
        return
    data = await state.get_data()
    await state.clear()
    _ok, msg = set_banned(int(raw), bool(data.get("ban")), message.from_user.id)
    text, kb = user_detail_page(int(raw), 0)
    await message.answer(f"{msg}\n\n{text}", reply_markup=kb, parse_mode="HTML")



@router.message()
async def fallback(message: Message, state: FSMContext):
    """Last message handler: NEVER leave a private-chat user in silence.

    Random text, unknown commands, photos/stickers mid-flow, or a title
    sent after a restart wiped the FSM state used to get no reply at all,
    which reads as "bot not working". Groups are ignored (privacy mode /
    noise); commands addressed to the bot still work there.
    """
    if not message.from_user or message.chat.type != "private":
        return
    track_user(message.from_user)
    lang = get_lang(message.from_user.id)
    current = await state.get_state()
    if current == AddSound.media.state:
        await message.answer(t(lang, "bad_media"), parse_mode="HTML")
    elif current == AddSound.title.state:
        await message.answer(t(lang, "ask_title"), parse_mode="HTML")
    elif current == AddSound.tags.state:
        await message.answer(t(lang, "ask_tags"), parse_mode="HTML")
    elif current in (AdminFlow.broadcast_message.state,
                     AdminFlow.broadcast_confirm.state,
                     AdminFlow.ban_user_id.state):
        await message.answer("Send the requested item, tap a button, "
                             "or /cancel.")
    elif is_banned(message.from_user.id):
        await message.answer(t(lang, "banned"))
    else:
        await message.answer(
            t(lang, "welcome", bot=BOT_USERNAME),
            reply_markup=main_keyboard(lang, is_admin(message.from_user.id)),
            parse_mode="HTML")



# ---------------------------------------------------------------- internet search
# Like @comsobot: `ins: <word>` searches myinstants.com (internet only);
# plain `<word>` appends these results after local public sounds (see
# _inline_search). The public search
# page (no login) is /en/search/?name=<query> and each result button plays
# a direct MP3 under /media/sounds/. We parse title + MP3 URL and hand the
# URL to Telegram as inline audio; the file is never downloaded or hosted
# by this bot. Results are cached and requests time out politely.

def parse_internet_query(raw: str):
    """Return the internet search term if raw starts with ins:/web:, else None."""
    m = re.match(r"\s*(?:ins|web)\s*:\s*(.*)$", raw or "", re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else None


def parse_myinstants_html(page: str, limit: int = INLINE_TOTAL_LIMIT):
    """Extract [{title, url}] from a myinstants search page, in page order."""
    # Result buttons: onclick="play('/media/sounds/bruh.mp3', ...)"
    mp3s = re.findall(r"play\(\s*['\"](/media/sounds/[^'\"]+\.mp3)['\"]", page or "")
    # Titles: <div class="instant-link ..."><a href="/en/instant/.../">Bruh</a>
    titles = re.findall(
        r'class="instant-link[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>', page or "",
        re.IGNORECASE | re.DOTALL)
    if not titles:  # fallback: any instant page link text
        titles = re.findall(
            r'<a[^>]+href="[^"]*/instant/[^"]*"[^>]*>(.*?)</a>', page or "",
            re.IGNORECASE | re.DOTALL)
    out, seen = [], set()
    for i, path in enumerate(mp3s):
        url = urllib.parse.urljoin("https://www.myinstants.com", path)
        parts = urllib.parse.urlparse(url)
        # Only ever hand Telegram a myinstants MP3 URL, nothing else.
        if parts.hostname not in ("www.myinstants.com", "myinstants.com") \
                or not parts.path.startswith("/media/sounds/") \
                or not parts.path.lower().endswith(".mp3") or url in seen:
            continue
        seen.add(url)
        title = ""
        if i < len(titles):
            title = html.unescape(re.sub(r"<[^>]+>", "", titles[i])).strip()
        if not title:  # derive from filename: vine-boom.mp3 -> Vine Boom
            stem = Path(parts.path).stem.replace("-", " ").replace("_", " ")
            title = stem.strip().title() or "Internet sound"
        out.append({"title": title[:64], "url": url})
        if len(out) >= limit:
            break
    return out


def _fetch_myinstants_html(query: str) -> str:
    """Blocking fetch (run in a thread). Raises on network/HTTP errors."""
    url = MYINSTANTS_SEARCH_URL + "?" + urllib.parse.urlencode({"name": query})
    req = urllib.request.Request(url, headers={
        "User-Agent": MYINSTANTS_USER_AGENT,
        "Accept": "text/html",
        "Accept-Language": "en",
    })
    with urllib.request.urlopen(req, timeout=MYINSTANTS_TIMEOUT) as resp:
        return resp.read(2_000_000).decode("utf-8", "replace")


async def search_myinstants(query: str, limit: int = INLINE_TOTAL_LIMIT):
    """Cached async search. Returns [] on no results; raises on fetch failure
    so callers can show a graceful 'try again' instead of silence."""
    q = " ".join((query or "").split()).lower()[:64]
    if not q:
        return []
    now = time.time()
    hit = _internet_cache.get(q)
    if hit and hit[0] > now:
        return hit[1][:limit]
    page = await asyncio.to_thread(_fetch_myinstants_html, q)
    results = parse_myinstants_html(page, limit=INLINE_TOTAL_LIMIT)
    _internet_cache[q] = (now + MYINSTANTS_CACHE_TTL, results)
    if len(_internet_cache) > 200:  # keep memory bounded
        for k in [k for k, v in _internet_cache.items() if v[0] <= now]:
            _internet_cache.pop(k, None)
    return results[:limit]


def _internet_article(rid: str, title: str, desc: str, text: str):
    return InlineQueryResultArticle(
        id=rid, title=title, description=desc,
        input_message_content=InputTextMessageContent(message_text=text))


def _norm_title(title: str) -> str:
    """Title key for deduping local vs internet results."""
    return re.sub(r"[^0-9a-z]+", " ", (title or "").lower()).strip()


def _local_inline_result(r):
    rid = str(r["id"])  # result id = sound id, used to count uses
    if r["file_type"] == "voice":
        return InlineQueryResultCachedVoice(
            id=rid, voice_file_id=r["file_id"], title=r["title"],
            caption=f"🔊 {r['title']}")
    if r["file_type"] == "audio":
        return InlineQueryResultCachedAudio(
            id=rid, audio_file_id=r["file_id"], caption=f"🔊 {r['title']}")
    return InlineQueryResultCachedVideo(
        id=rid, video_file_id=r["file_id"], title=r["title"],
        caption=f"🔊 {r['title']}")


def _internet_inline_result(r, i: int):
    return InlineQueryResultAudio(
        id=f"ins:{i}", audio_url=r["url"], title=r["title"],
        caption=f"🌍 {r['title']} (myinstants.com)")


async def _inline_internet(query: InlineQuery, term: str, lang: str):
    if not term:
        await query.answer(
            [_internet_article("ins:hint", t(lang, "internet_hint_title"),
                               t(lang, "internet_hint", bot=BOT_USERNAME),
                               t(lang, "internet_hint", bot=BOT_USERNAME))],
            cache_time=5, is_personal=True)
        return
    try:
        found = await search_myinstants(term)
    except Exception:
        log.exception("myinstants search failed for %r", term)
        await query.answer(
            [_internet_article("ins:fail", t(lang, "internet_fail_title"),
                               t(lang, "internet_fail_desc"),
                               t(lang, "internet_failed"))],
            cache_time=5, is_personal=True)
        return
    if not found:
        await query.answer(
            [_internet_article("ins:none", t(lang, "internet_no_title"),
                               t(lang, "internet_no_desc"),
                               t(lang, "internet_none",
                                 query=html.escape(term)))],
            cache_time=30, is_personal=True)
        return
    results = [_internet_inline_result(r, i)
               for i, r in enumerate(found[:INLINE_TOTAL_LIMIT])]
    await query.answer(
        results, cache_time=300, is_personal=False,
        button=InlineQueryResultsButton(text="➕ Add a sound",
                                        start_parameter="add"))


@router.message(F.text.in_({TEXT["en"]["internet_btn"], TEXT["am"]["internet_btn"]}))
@router.message(Command("internet", "web", "ins"))
async def internet_cmd(message: Message, command: CommandObject = None):
    track_user(message.from_user)
    lang = get_lang(message.from_user.id)
    if is_banned(message.from_user.id):
        await message.answer(t(lang, "banned"))
        return
    term = ((command.args if command else "") or "").strip()
    if not term:
        await message.answer(
            t(lang, "internet_help", bot=BOT_USERNAME),
            reply_markup=main_keyboard(lang, is_admin(message.from_user.id)),
            parse_mode="HTML")
        return
    try:
        found = await search_myinstants(term, limit=5)
    except Exception:
        log.exception("myinstants search failed for %r", term)
        await message.answer(t(lang, "internet_failed"), parse_mode="HTML")
        return
    if not found:
        await message.answer(
            t(lang, "internet_none", query=html.escape(term)),
            parse_mode="HTML")
        return
    for r in found:  # Telegram fetches the MP3 URL; we host nothing
        try:
            await message.answer_audio(
                r["url"], title=r["title"],
                caption=f"🌍 {r['title']} (myinstants.com)")
        except TelegramAPIError:
            log.exception("sending internet sound failed: %s", r["url"])


# ---------------------------------------------------------------- inline mode
@router.inline_query()
async def inline_search(query: InlineQuery):
    try:
        await _inline_search(query)
    except Exception:
        log.exception("inline search failed")
        try:
            await query.answer([], cache_time=0, is_personal=True)
        except Exception:
            pass


async def _inline_search(query: InlineQuery):
    track_user(query.from_user)
    if is_banned(query.from_user.id):
        await query.answer([], cache_time=5, is_personal=True)
        return
    lang = get_lang(query.from_user.id)
    term = parse_internet_query(query.query)
    if term is not None:  # ins: / web: -> internet only, like @comsobot
        await _inline_internet(query, term, lang)
        return
    text = (query.query or "").strip()
    button = InlineQueryResultsButton(text="➕ Add a sound",
                                      start_parameter="add")
    if not text:
        # Empty search: popular local sounds + a hint (no internet call).
        rows = search_sounds("", limit=INLINE_TOTAL_LIMIT - 1)
        results = [_local_inline_result(r) for r in rows]
        hint = t(lang, "inline_hint_desc", bot=BOT_USERNAME)
        results.append(_internet_article(
            "hint", t(lang, "inline_hint_title"), hint, hint))
        await query.answer(results[:INLINE_TOTAL_LIMIT], cache_time=0,
                           is_personal=True, button=button)
        return
    # Plain search (what people actually type: "@Voice_Funbot laugh"):
    # this bot's public sounds first, then internet results for the same
    # word appended — so it never looks empty just because nobody has
    # uploaded that sound yet. Deduped by title/URL, capped at 50 total.
    rows = search_sounds(text, limit=INLINE_TOTAL_LIMIT)
    results = [_local_inline_result(r) for r in rows]
    seen_titles = {_norm_title(r["title"]) for r in rows}
    found = []
    internet_failed = False
    if len(results) < INLINE_TOTAL_LIMIT:
        try:
            found = await search_myinstants(text, limit=INLINE_TOTAL_LIMIT)
        except Exception:
            # Local results still show; failure only matters if we have
            # nothing at all to show.
            log.exception("myinstants search failed for %r", text)
            internet_failed = True
    seen_urls = set()
    for r in found:
        if len(results) >= INLINE_TOTAL_LIMIT:
            break
        key = _norm_title(r["title"])
        if r["url"] in seen_urls or (key and key in seen_titles):
            continue
        seen_urls.add(r["url"])
        if key:
            seen_titles.add(key)
        results.append(_internet_inline_result(r, len(results)))
    if not results:  # nothing local, nothing internet: never silence
        if internet_failed:
            results = [_internet_article(
                "ins:fail", t(lang, "internet_fail_title"),
                t(lang, "internet_fail_desc"), t(lang, "internet_failed"))]
        else:
            results = [_internet_article(
                "ins:none", t(lang, "internet_no_title"),
                t(lang, "internet_no_desc"),
                t(lang, "internet_none", query=html.escape(text)))]
    await query.answer(results[:INLINE_TOTAL_LIMIT], cache_time=0,
                       is_personal=True, button=button)


@router.chosen_inline_result()
async def chosen(result: ChosenInlineResult):
    track_user(result.from_user)
    try:
        sid = int(result.result_id)
    except (TypeError, ValueError):
        return
    with db() as c:
        c.execute("UPDATE sounds SET uses=uses+1 WHERE id=?", (sid,))


async def on_error(event: ErrorEvent) -> bool:
    """No silent failures: log it and tell the user something went wrong."""
    log.exception("handler error: %s", event.exception)
    update = event.update
    try:
        if update.message and update.message.from_user:
            lang = get_lang(update.message.from_user.id)
            await update.message.answer(t(lang, "error"))
        elif update.callback_query:
            await update.callback_query.answer(
                "⚠️ Something went wrong. Send /start.", show_alert=True)
        elif update.inline_query:
            await update.inline_query.answer([], cache_time=0,
                                             is_personal=True)
    except Exception:
        pass
    return True


# ---------------------------------------------------------------- main
async def main() -> None:
    global BOT_USERNAME, BOT_ID, INLINE_ENABLED
    if not TOKEN:
        raise SystemExit("BOT_TOKEN missing. Copy .env.example to .env and put the token there.")
    init_db()
    bot = Bot(TOKEN)
    me = await bot.get_me()
    BOT_USERNAME = me.username or "Voice_Funbot"
    BOT_ID = me.id
    INLINE_ENABLED = bool(getattr(me, "supports_inline_queries", False))
    if not INLINE_ENABLED:
        log.error("INLINE MODE IS OFF for @%s — inline sound search in "
                  "other chats will NOT work. Owner: open @BotFather, "
                  "/setinline, choose @%s, placeholder 'Search sounds...', "
                  "then /setinlinefeedback -> Enabled.",
                  BOT_USERNAME, BOT_USERNAME)
    if any(k.startswith("RAILWAY_") for k in os.environ) and not (
            os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
            or os.path.isabs(os.getenv("DB_PATH", ""))):
        log.warning("Running on Railway WITHOUT a Volume: sounds/users DB "
                    "at %s is ephemeral and will be WIPED on redeploy. "
                    "Attach a Railway Volume (mount /data); the bot will "
                    "then use it automatically.", DB_PATH)
    if BOT_ID in ADMIN_IDS:
        log.warning("ADMIN_IDS contains the bot's own ID %s — that is not a "
                    "person and is ignored. Put the owner's user ID (send "
                    "/myid to the bot) in ADMIN_IDS instead.", BOT_ID)
    log.info("Starting @%s (admins: %s)", BOT_USERNAME,
             ", ".join(map(str, sorted(ADMIN_IDS)))
             or "none — set ADMIN_IDS in .env or admin_ids.txt")
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Start / main menu"),
            BotCommand(command="add", description="➕ Add a sound"),
            BotCommand(command="mysounds", description="🎧 My sounds"),
            BotCommand(command="popular", description="🔥 Popular sounds"),
            BotCommand(command="internet", description="🌍 Internet sounds (ins:)"),
            BotCommand(command="admin", description="🛠 Admin dashboard"),
            BotCommand(command="myid", description="🆔 My Telegram ID"),
            BotCommand(command="language", description="🌐 አማርኛ / English"),
            BotCommand(command="help", description="❓ Help"),
            BotCommand(command="cancel", description="Cancel"),
        ])
    except TelegramAPIError:
        log.exception("set_my_commands failed (non-fatal)")
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    dp.errors.register(on_error)
    # Do NOT drop pending updates: messages sent while the bot redeploys
    # (e.g. /start) must be answered after restart, not silently eaten.
    # If a webhook was ever set, this also clears it so polling can run.
    # NOTE: only ONE instance may poll with this token — a second running
    # copy (old deployment/local run) causes TelegramConflictError and
    # replies become random/missing.
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
