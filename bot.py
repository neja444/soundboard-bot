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
- UI in 17 languages: top-10 world languages (English, 中文, हिन्दी,
  Español, Français, العربية, বাংলা, Português, Русский, اردو) plus
  አማርኛ + Afaan Oromoo (Ethiopia) and ትግርኛ, Soomaali, Deutsch, Türkçe,
  Kiswahili. Per-user language, auto-detected from the Telegram app
  language for new users, /language opens a flag picker to switch.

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
    InlineQueryResultArticle,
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
# Internet search (internet).
# Public search page, no login: /en/search/?name=<query>; sounds are
# direct MP3s under /media/sounds/. We only pass the URL to Telegram
# inline audio — we never download, store or re-host the file.
MYINSTANTS_SEARCH_URL = "https://www.myinstants.com/en/search/"
MYINSTANTS_TIMEOUT = float(os.getenv("MYINSTANTS_TIMEOUT", "8"))
MYINSTANTS_CACHE_TTL = 600  # seconds; be polite, don't re-hit the site
MYINSTANTS_USER_AGENT = ("VoiceFunBot/1.0 (Telegram soundboard; "
                         "+https://www.internet/)")
_internet_cache = {}  # query -> (expires_at, [ {title,url}, ... ])
# Curated meme shelves: Ethiopian/Amharic first, then worldwide viral.
ETHIOPIAN_MEME_QUERIES = ["ethiopian tiktok", "amharic tiktok", "amharic",
                          "ethiopian meme", "habesha", "ethiopia",
                          "amharic meme", "habesha meme", "amharic funny",
                          "beka"]
WORLD_MEME_QUERIES = ["vine boom", "bruh", "emotional damage", "fahh",
                      "air horn", "sad trombone", "dun dun dun",
                      "wilhelm scream", "record scratch", "chicken screaming"]
ETHIOPIAN_TERMS = ("amharic", "ethiopian", "ethiopia", "habesha",
                   "አማርኛ", "ኢትዮጵያ", "ሀበሻ", "motta", "ሞታ", "tiktok",
                   "ቲክቶክ")
MEME_TERMS = ("meme", "memes", "viral", "funny sound", "ሚም")
ADMIN_PAGE_SIZE = 8  # users / sounds per dashboard page

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("soundboard")

# ---------------------------------------------------------------- i18n
TEXT = {
    "en": {
        "welcome": "👋 Welcome to <b>Voice Fun</b>! 🔊🎉\nYour soundboard in every chat — find funny meme sounds and send them anywhere.\n\n1️⃣ In any chat type <code>@{bot} laugh</code>, then tap a sound to send it.\n🌍 Internet sounds appear automatically too.\n➕ Add your own voice, audio or video (video → audio automatically).\n🌍 All sounds are public — everyone can find and use every sound.\n\n👇 Buttons below: ➕ Add sound · 🎧 My sounds · 🔥 Popular · 🌍 Internet sounds · ❓ Help · 🌐 Language",
        "add": "➕ Add sound", "mine": "🎧 My sounds", "popular": "🔥 Popular",
        "help_btn": "❓ Help", "lang_btn": "🌐 Language", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Choose your language:</b>",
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
            "• <code>ins:</code> = internet only (internet)\n"
            "• <code>web:</code> works too: <code>@{bot} web: bruh</code>\n\n"
            "Here in this chat you can also send <code>/internet bruh</code> "
            "and I will send matching internet sounds.\n\n"
            "Internet sounds are streamed from internet — they are not "
            "saved in this bot. To keep one forever, download it and add it "
            "with ➕ Add sound."
        ),
        "internet_none": "🌍 No internet sounds found for <b>{query}</b>. Try another word, e.g. <code>/internet laugh</code>.",
        "internet_failed": "🌍 Internet search failed right now (site slow/unreachable). Try again in a minute.",
        "internet_hint_title": "🌍 Type a word after ins:",
        "internet_hint": "Example: @{bot} ins: laugh — searches internet",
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
            "/add — add a new sound\n/internet — 🌍 search internet: type <code>@{bot} ins: laugh</code> in any chat\n/mysounds — your sounds (play / delete)\n"
            "/popular — most used sounds\n/myid — show my Telegram ID\n/language — 🌐 choose language\n/cancel — stop adding\n\n"
            "🌍 Every sound is <b>public</b>: anyone can search and send any sound, whoever uploaded it. Only the uploader (or an admin) can delete it.\n\nLimits: voice/audio/video, max 20 MB, max 60 seconds. Videos are converted to audio. You can also send the media first with a caption — the caption becomes the title."
        ),
    },
    "am": {
        "welcome": "👋 ወደ <b>Voice Fun</b> እንኳን ደህና መጣህ! 🔊🎉\nበማንኛውም ቻት ውስጥ የሚሠራ የድምፅ ቦርድህ — አስቂኝ የሜም ድምፆችን ፈልገህ በየቦታው ላክ።\n\n1️⃣ በማንኛውም ቻት <code>@{bot} laugh</code> ጽፈህ ድምፁን ንካ።\n🌍 የኢንተርኔት ድምፆችም በራስ-ሰር ይመጣሉ።\n➕ የራስህን ድምፅ፣ ኦዲዮ ወይም ቪዲዮ ጨምር (ቪዲዮ በራስ-ሰር ወደ ኦዲዮ ይቀየራል)።\n🌍 ሁሉም ድምፆች ለሁሉም ክፍት ናቸው — ማንኛውም ሰው ሁሉንም ድምፅ መጠቀም ይችላል።\n\n👇 ከታች ያሉ ቁልፎች፦ ➕ ድምፅ ጨምር · 🎧 ድምፆቼ · 🔥 ታዋቂ · 🌍 የኢንተርኔት ድምፆች · ❓ እገዛ · 🌐 ቋንቋ",
        "add": "➕ ድምፅ ጨምር", "mine": "🎧 ድምፆቼ", "popular": "🔥 ታዋቂ",
        "help_btn": "❓ እገዛ", "lang_btn": "🌐 ቋንቋ", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>ቋንቋህን ምረጥ፦</b>",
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
        "no_mine": "🎧 እስካሁን ድምፅ የለህም።\n\nከታች <b>➕ ድምፅ ጨምር</b> ንካ፣ ስም ስጠው፣ ከዚያ ድምፅ/ኦዲዮ/ቪዲዮ ላክ። ከዚያ በማንኛውም ቻት <code>@{bot} ስም</code> ጽፍ።",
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
            "• <code>ins:</code> = ኢንተርኔት ብቻ (internet)\n"
            "• <code>web:</code> ደግሞ ይሠራል፦ <code>@{bot} web: bruh</code>\n\n"
            "እዚህም <code>/internet bruh</code> ብለህ መላክ ትችላለህ።\n\n"
            "የኢንተርኔት ድምፆች ከ ኢንተርኔት ይላካሉ — በዚህ ቦት ውስጥ አይቀመጡም።"
        ),
        "internet_none": "🌍 ለ <b>{query}</b> የኢንተርኔት ድምፅ አልተገኘም። ሌላ ቃል ሞክር።",
        "internet_failed": "🌍 የኢንተርኔት ፍለጋው አሁን አልሠራም። ከአንድ ደቂቃ በኋላ እንደገና ሞክር።",
        "internet_hint_title": "🌍 ከ ins: በኋላ ቃል ጽፍ",
        "internet_hint": "ምሳሌ፦ @{bot} ins: laugh — ኢንተርኔት ይፈልጋል",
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
            "/add — አዲስ ድምፅ ጨምር\n/internet — 🌍 ኢንተርኔት ፈልግ፦ በማንኛውም ቻት <code>@{bot} ins: laugh</code> ጽፍ\n/mysounds — ድምፆችህ (አጫውት / ሰርዝ)\n"
            "/popular — በጣም የተጠቀሙ ድምፆች\n/myid — የቴሌግራም IDዬን አሳይ\n/language — 🌐 choose language\n/cancel — መጨመር አቁም\n\n"
            "🌍 ሁሉም ድምፆች ለሁሉም ክፍት ናቸው፦ ማንኛውም ሰው ማንኛውንም ድምፅ ፈልጎ መላክ ይችላል። መሰረዝ የሚችለው የጫነው ሰው ወይም አስተዳዳሪ ብቻ ነው።\n\nገደብ፦ ድምፅ/ኦዲዮ/ቪዲዮ፣ ከፍተኛ 20 MB፣ 60 ሰከንድ።"
        ),
    },
}


# Language picker order: top-10 world languages + Amharic + Afaan Oromo
# (Ethiopia) first, then extra regional/world languages.
LANGUAGES = [
    ("en", "🇬🇧", "English"),
    ("am", "🇪🇹", "አማርኛ"),
    ("om", "🇪🇹", "Afaan Oromoo"),
    ("zh", "🇨🇳", "中文"),
    ("hi", "🇮🇳", "हिन्दी"),
    ("es", "🇪🇸", "Español"),
    ("fr", "🇫🇷", "Français"),
    ("ar", "🇸🇦", "العربية"),
    ("bn", "🇧🇩", "বাংলা"),
    ("pt", "🇵🇹", "Português"),
    ("ru", "🇷🇺", "Русский"),
    ("ur", "🇵🇰", "اردو"),
    ("ti", "🇪🇹", "ትግርኛ"),
    ("so", "🇸🇴", "Soomaali"),
    ("de", "🇩🇪", "Deutsch"),
    ("tr", "🇹🇷", "Türkçe"),
    ("sw", "🇰🇪", "Kiswahili"),
]
LANGUAGE_CODES = [code for code, _flag, _name in LANGUAGES]
# Telegram language_code aliases / 3-letter codes -> our UI language.
_LANG_ALIASES = {
    "orm": "om", "or": "om", "amh": "am", "eng": "en",
    "zho": "zh", "chi": "zh", "cmn": "zh", "hin": "hi",
    "spa": "es", "fra": "fr", "fre": "fr", "ara": "ar",
    "ben": "bn", "por": "pt", "rus": "ru", "urd": "ur",
    "tir": "ti", "tig": "ti", "som": "so", "deu": "de",
    "ger": "de", "tur": "tr", "swa": "sw",
}


def normalize_lang(code) -> str:
    """Telegram language_code (e.g. 'pt-br', 'zh-hans', 'om') -> UI code.
    Unknown languages fall back to English."""
    base = re.split(r"[-_]", (code or "").strip().lower())[0]
    base = _LANG_ALIASES.get(base, base)
    return base if base in LANGUAGE_CODES else "en"


TEXT.update({
    "om": {
        "welcome": "👋 Baga gara <b>Voice Fun</b> dhuftan! 🔊🎉\nBooti sagalee chaata hunda keessatti — sagalee meme kolfaa barbaadii bakka hundatti ergi.\n\n1️⃣ Chaata kamiyyuu keessatti <code>@{bot} laugh</code> barreessi sagalee tuqi.\n🌍 Sagaleen interneetiis ofumaan ni dhufa.\n➕ Sagalee, audio ykn viidiyoo kee dabali (viidiyoon ofumaan gara audiootti jijjiirama).\n🌍 Sagaleewwan hundi ummataaf banaa dha — namni hundi sagalee hunda fayyadamuu danda'a.\n\n👇 Qabduwwan armaan gadii: ➕ Sagalee dabali · 🎧 Sagaleewwan koo · 🔥 Beekamoo · 🌍 Sagalee interneetii · ❓ Gargaarsa · 🌐 Afaan",
        "add": "➕ Sagalee dabali", "mine": "🎧 Sagaleewwan koo", "popular": "🔥 Beekamoo",
        "help_btn": "❓ Gargaarsa", "lang_btn": "🌐 Afaan", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Afaan kee filadhu:</b>",
        "internet_btn": "🌍 Sagalee interneetii",
        "error": "⚠️ Wanti tokko dogoggoreera. /start ergiitii irra deebi'ii yaali.",
        "inline_off": "⚠️ <b>Inline mode cufameera</b> — abbaan @BotFather keessatti /setinline jedhee hanga banutti chaata biroo keessatti sagalee barbaaduun hin hojjetu.",
        "ask_title": "✏️ <b>Mata-duree</b> sagalee keetii ergi (fkn <i>kolfa nama kofalchiisu</i>).\nDhaabuuf /cancel ergi.",
        "ask_tags": "🏷️ Amma <b>mallattoolee</b> koomaadhaan adda baasii ergi (fkn <i>kolfa, qoosaa, meme</i>).\nYookaan mallattoo malee <code>-</code> ergi.",
        "ask_media": "🎙️ Amma <b>sagalee, audio yookaan viidiyoo</b> ergi (hanga 20 MB, sekondii 60). Viidiyoon gara sagaleetti jijjiirama.",
        "converting": "⏳ Viidiyoo gara sagaleetti jijjiiramaa jira…",
        "convert_failed": "⚠️ Viidiyoo sana gara sagaleetti jijjiiruun hin danda'amne. Faayilii sagalee/audio yookaan viidiyoo biraa ergi. Homtuu hin kuufamne.",
        "saved": "✅ Kuufameera — <b>nama hundaaf banaa dha!</b>\nChaata kamiyyuu keessatti barreessi:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Haqameera.",
        "too_big": "⚠️ Baay'ee guddaa dha. Hanga 20 MB fi sekondii 60. Xiqqaa ergi, yookaan /cancel.",
        "bad_media": "⚠️ Faayilii sagalee, audio yookaan viidiyoo ergi. Yookaan /cancel.",
        "title_long": "⚠️ Mata-dureen baay'ee dheeraa dha (hanga qubee 64). Irra deebi'ii yaali.",
        "no_mine": "🎧 Amma sagalee hin qabdu.\n\nJala <b>➕ Sagalee dabali</b> tuqi, maqaa kenni, sagalee/audio/viidiyoo ergi. Sana booda chaata kamiyyuu keessatti <code>@{bot} maqaa</code> barreessi.",
        "my_list": "🎧 <b>Sagaleewwan kee</b> (🌍 ummataaf banaa) — taphachuuf ▶️, haquuf 🗑️ tuqi:",
        "deleted": "🗑️ Haqameera.",
        "not_yours": "Sagaleen sun kan kee miti.",
        "popular_list": "🔥 <b>Sagaleewwan beekamoo ummataa</b> — nama hunda irraa:",
        "no_popular": "🔥 Amma sagaleen hin jiru.\n\nIsa jalqabaa ta'i: jala <b>➕ Sagalee dabali</b> tuqii sagalee qoosaa olkaa'i.",
        "lang_set": "Afaan: Afaan Oromoo 🇪🇹",
        "banned": "🚫 Booti kana fayyadamuu irraa dhorkamteetta.",
        "not_admin": "⛔ Admin qofaaf.\nID Telegram kee <code>{uid}</code> dha.\n/myid ergi. Abbaan ID kana ADMIN_IDS keessa galchee deebisee erguu qaba.",
        "myid": "🆔 ID Telegram kee: <code>{uid}</code>\nMaqaa fayyadamaa: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Interneetii irraa sagalee barbaadi</b>\n\nChaata <b>kamiyyuu</b> keessatti barreessi:\n<code>@{bot} ins: laugh</code>\nsana booda sagalee erguuf tuqi.\n\n• Mallattoo malee = dura sagalee booti kanaa, sana booda sagalee interneetii jecha sanaaf: <code>@{bot} laugh</code>\n• <code>ins:</code> = interneetii qofa (internet)\n• <code>web:</code> ni hojjeta: <code>@{bot} web: bruh</code>\n\nAsittis <code>/internet bruh</code> erguu dandeessa.\n\nSagaleewwan interneetii internet irraa ergamu — booti kana keessatti hin kuufaman.",
        "internet_none": "🌍 <b>{query}</b> dhaaf sagaleen interneetii hin argamne. Jecha biraa yaali.",
        "internet_failed": "🌍 Barbaachi interneetii amma hin milkoofne. Daqiiqaa tokko booda irra deebi'ii yaali.",
        "internet_hint_title": "🌍 ins: booda jecha barreessi",
        "internet_hint": "Fakkeenya: @{bot} ins: laugh — internet barbaada",
        "internet_no_title": "🌍 Sagaleen interneetii hin argamne",
        "internet_no_desc": "Jecha biraa yaali",
        "internet_fail_title": "🌍 Barbaachi interneetii hin milkoofne",
        "internet_fail_desc": "Saayitiin suuta jira — irra deebi'ii yaali",
        "inline_hint_title": "🔍 Barbaaduuf jecha barreessi",
        "inline_hint_desc": "Fakkeenya: @{bot} laugh — sagalee booti + interneetii",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — daashboordii (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — istaatistiksii\n/broadcast &lt;barreeffama&gt; — fayyadamtoota hundaaf ergi\n/ban &lt;user_id&gt; — fayyadamaa dhorki\n/unban &lt;user_id&gt; — dhorkaa kaasi\n/userinfo &lt;user_id&gt; — odeeffannoo fayyadamaa\n/allsounds — tarree sagaleewwanii, kamiyyuu haqi",
        "help": "❓ <b>Akkamitti fayyadamna</b>\n\n1️⃣ Chaata <b>kamiyyuu</b> keessatti <code>@{bot}</code> + jecha barreessi, fkn <code>@{bot} laugh</code>\n2️⃣ Sagalee erguuf tuqi.\n3️⃣ Sagalee booti dura, interneetii booda. Barbaachi duwwaan beekamoo agarsiisa. <code>ins: laugh</code> = interneetii qofa.\n\n<b>Ajajawwan</b>\n/add — sagalee haaraa dabali\n/internet — 🌍 internet barbaadi\n/mysounds — sagaleewwan kee\n/popular — sagaleewwan baay'ee fayyadaman\n/myid — ID koo agarsiisi\n/language — 🌐 afaan filadhu\n/cancel — dabaluu dhaabi\n\n🌍 Sagaleen hundi <b>ummataaf banaa</b> dha. Haquu kan danda'u olkaa'aa yookaan admin qofa.\n\nDaangaa: sagalee/audio/viidiyoo, hanga 20 MB, sekondii 60. Viidiyoon gara sagaleetti jijjiirama.",
    },
    "zh": {
        "welcome": "👋 欢迎来到 <b>Voice Fun</b>！🔊🎉\n你在每个聊天里的音效板——搜索搞笑表情包声音，随处发送。\n\n1️⃣ 在任何聊天输入 <code>@{bot} laugh</code>，点一个声音发送。\n🌍 互联网声音也会自动出现。\n➕ 添加你自己的语音、音频或视频（视频自动转音频）。\n🌍 所有声音都是公开的——每个人都能使用每个声音。\n\n👇 下方按钮：➕ 添加声音 · 🎧 我的声音 · 🔥 热门 · 🌍 互联网声音 · ❓ 帮助 · 🌐 语言",
        "add": "➕ 添加声音", "mine": "🎧 我的声音", "popular": "🔥 热门",
        "help_btn": "❓ 帮助", "lang_btn": "🌐 语言", "admin_btn": "🛠 管理员",
        "choose_language": "🌐 <b>选择你的语言：</b>",
        "internet_btn": "🌍 互联网声音",
        "error": "⚠️ 出了点问题。发送 /start 再试一次。",
        "inline_off": "⚠️ <b>内联模式已关闭</b> — 在所有者通过 @BotFather 的 /setinline 启用之前，无法在其他聊天中搜索声音。",
        "ask_title": "✏️ 发送你的声音的<b>标题</b>（例如 <i>funny laugh</i>）。\n发送 /cancel 停止。",
        "ask_tags": "🏷️ 现在发送用逗号分隔的<b>标签</b>（例如 <i>laugh, funny, meme</i>）。\n或发送 <code>-</code> 表示没有标签。",
        "ask_media": "🎙️ 现在发送<b>语音、音频或视频</b>（最大 20 MB，最长 60 秒）。视频会被转换成音频。",
        "converting": "⏳ 正在把视频转换成音频…",
        "convert_failed": "⚠️ 无法把该视频转换成音频。请发送语音/音频文件或其他视频。没有保存任何内容。",
        "saved": "✅ 已保存 — <b>对所有人公开！</b>\n在任何聊天中输入：\n<code>@{bot} {title}</code>",
        "cancelled": "❌ 已取消。",
        "too_big": "⚠️ 太大了。最大 20 MB 和 60 秒。请发送更小的，或 /cancel。",
        "bad_media": "⚠️ 请发送语音、音频或视频文件。或 /cancel。",
        "title_long": "⚠️ 标题太长（最多 64 个字符）。请重试。",
        "no_mine": "🎧 你还没有声音。\n\n点下面的 <b>➕ 添加声音</b>，起个名字，然后发送语音、音频或视频。之后在任何聊天输入 <code>@{bot} 名字</code> 即可发送。",
        "my_list": "🎧 <b>你的声音</b>（🌍 公开 — 所有人都能用）— 点 ▶️ 播放，🗑️ 删除：",
        "deleted": "🗑️ 已删除。",
        "not_yours": "这个声音不是你的。",
        "popular_list": "🔥 <b>热门公开声音</b> — 来自所有人：",
        "no_popular": "🔥 还没有声音 — 声音库是空的。\n\n做第一个：点下面的 <b>➕ 添加声音</b> 上传一个搞笑语音、音频或视频。",
        "lang_set": "语言：中文 🇨🇳",
        "banned": "🚫 你已被禁止使用这个机器人。",
        "not_admin": "⛔ 仅限管理员。\n你的 Telegram ID 是 <code>{uid}</code>。\n发送 /myid 查看。所有者必须把此 ID 放入 ADMIN_IDS 并重新部署。",
        "myid": "🆔 你的 Telegram ID：<code>{uid}</code>\n用户名：{username}\n管理员：{admin}",
        "internet_help": "🌍 <b>从互联网搜索声音</b>\n\n在<b>任何聊天</b>中输入：\n<code>@{bot} ins: laugh</code>\n然后点一个声音发送。\n\n• 不加前缀 = 先显示本机器人的公开声音，再显示同一词的互联网声音：<code>@{bot} laugh</code>\n• <code>ins:</code> = 仅互联网（internet）\n• <code>web:</code> 也可以：<code>@{bot} web: bruh</code>\n\n在这里也可以发送 <code>/internet bruh</code>。\n\n互联网声音来自 internet — 不会保存在本机器人中。",
        "internet_none": "🌍 没有找到 <b>{query}</b> 的互联网声音。换个词试试。",
        "internet_failed": "🌍 互联网搜索现在失败了。一分钟后再试。",
        "internet_hint_title": "🌍 在 ins: 后输入一个词",
        "internet_hint": "例如：@{bot} ins: laugh — 搜索 internet",
        "internet_no_title": "🌍 没找到互联网声音",
        "internet_no_desc": "换个词试试",
        "internet_fail_title": "🌍 互联网搜索失败",
        "internet_fail_desc": "网站慢/无法访问 — 一分钟后再试",
        "inline_hint_title": "🔍 输入一个词搜索",
        "inline_hint_desc": "例如：@{bot} laugh — 机器人声音 + 互联网声音",
        "admin_help": "\n\n👑 <b>管理员</b>\n/admin — 按钮面板（Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban）\n/stats — 统计\n/broadcast &lt;文本&gt; — 给所有用户发消息\n/ban &lt;user_id&gt; — 封禁用户\n/unban &lt;user_id&gt; — 解封\n/userinfo &lt;user_id&gt; — 用户详情\n/allsounds — 声音列表，可删除任何声音",
        "help": "❓ <b>如何使用</b>\n\n1️⃣ 在<b>任何聊天</b>中输入 <code>@{bot}</code> + 一个词，例如 <code>@{bot} laugh</code>\n2️⃣ 点一个声音发送。\n3️⃣ 机器人声音在前，互联网声音在后。空搜索显示热门声音。<code>ins: laugh</code> = 仅互联网。\n\n<b>命令</b>\n/add — 添加新声音\n/internet — 🌍 搜索 internet\n/mysounds — 你的声音（播放/删除）\n/popular — 最常用的声音\n/myid — 显示我的 Telegram ID\n/language — 🌐 选择语言\n/cancel — 停止添加\n\n🌍 每个声音都是<b>公开的</b>：任何人都能搜索和发送任何声音。只有上传者（或管理员）能删除。\n\n限制：语音/音频/视频，最大 20 MB，最长 60 秒。视频会被转换成音频。",
    },
    "hi": {
        "welcome": "👋 <b>Voice Fun</b> में स्वागत है! 🔊🎉\nहर चैट में आपका साउंडबोर्ड — मज़ेदार मीम आवाज़ें खोजें और कहीं भी भेजें।\n\n1️⃣ किसी भी चैट में <code>@{bot} laugh</code> लिखें, फिर आवाज़ पर टैप करें।\n🌍 इंटरनेट आवाज़ें भी अपने आप आती हैं।\n➕ अपनी वॉइस, ऑडियो या वीडियो जोड़ें (वीडियो अपने आप ऑडियो बनता है)।\n🌍 सभी आवाज़ें सार्वजनिक हैं — हर कोई हर आवाज़ इस्तेमाल कर सकता है।\n\n👇 नीचे के बटन: ➕ आवाज़ जोड़ें · 🎧 मेरी आवाज़ें · 🔥 लोकप्रिय · 🌍 इंटरनेट आवाज़ें · ❓ मदद · 🌐 भाषा",
        "add": "➕ आवाज़ जोड़ें", "mine": "🎧 मेरी आवाज़ें", "popular": "🔥 लोकप्रिय",
        "help_btn": "❓ मदद", "lang_btn": "🌐 भाषा", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>अपनी भाषा चुनें:</b>",
        "internet_btn": "🌍 इंटरनेट आवाज़ें",
        "error": "⚠️ कुछ गलत हो गया। /start भेजकर फिर कोशिश करें।",
        "inline_off": "⚠️ <b>इनलाइन मोड बंद है</b> — मालिक @BotFather में /setinline से चालू करे, तब तक अन्य चैट में आवाज़ खोज काम नहीं करेगी।",
        "ask_title": "✏️ अपनी आवाज़ का <b>शीर्षक</b> भेजें (जैसे <i>funny laugh</i>)।\nरोकने के लिए /cancel भेजें।",
        "ask_tags": "🏷️ अब कॉमा से अलग <b>टैग</b> भेजें (जैसे <i>laugh, funny, meme</i>)।\nया बिना टैग के लिए <code>-</code> भेजें।",
        "ask_media": "🎙️ अब <b>वॉइस, ऑडियो या वीडियो</b> भेजें (अधिकतम 20 MB, 60 सेकंड)। वीडियो ऑडियो में बदला जाता है।",
        "converting": "⏳ वीडियो को ऑडियो में बदला जा रहा है…",
        "convert_failed": "⚠️ इस वीडियो को ऑडियो में नहीं बदला जा सका। वॉइस/ऑडियो फ़ाइल या दूसरा वीडियो भेजें। कुछ सेव नहीं हुआ।",
        "saved": "✅ सेव हो गया — <b>सबके लिए सार्वजनिक!</b>\nकिसी भी चैट में लिखें:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ रद्द किया गया।",
        "too_big": "⚠️ बहुत बड़ा है। अधिकतम 20 MB और 60 सेकंड। छोटा भेजें या /cancel।",
        "bad_media": "⚠️ कृपया वॉइस, ऑडियो या वीडियो फ़ाइल भेजें। या /cancel।",
        "title_long": "⚠️ शीर्षक बहुत लंबा है (अधिकतम 64 अक्षर)। फिर कोशिश करें।",
        "no_mine": "🎧 आपकी अभी कोई आवाज़ नहीं है।\n\nनीचे <b>➕ आवाज़ जोड़ें</b> दबाएँ, नाम दें, फिर वॉइस/ऑडियो/वीडियो भेजें। बाद में किसी भी चैट में <code>@{bot} नाम</code> लिखें।",
        "my_list": "🎧 <b>आपकी आवाज़ें</b> (🌍 सार्वजनिक) — चलाने के लिए ▶️, हटाने के लिए 🗑️ दबाएँ:",
        "deleted": "🗑️ हटाया गया।",
        "not_yours": "यह आवाज़ आपकी नहीं है।",
        "popular_list": "🔥 <b>लोकप्रिय सार्वजनिक आवाज़ें</b> — सबकी:",
        "no_popular": "🔥 अभी कोई आवाज़ नहीं है।\n\nपहले बनें: नीचे <b>➕ आवाज़ जोड़ें</b> दबाकर मज़ेदार आवाज़ अपलोड करें।",
        "lang_set": "भाषा: हिन्दी 🇮🇳",
        "banned": "🚫 आपको इस बॉट का इस्तेमाल करने से रोका गया है।",
        "not_admin": "⛔ केवल Admin।\nआपकी Telegram ID <code>{uid}</code> है।\n/myid भेजें। मालिक को यह ID ADMIN_IDS में डालकर फिर से डिप्लॉय करना होगा।",
        "myid": "🆔 आपकी Telegram ID: <code>{uid}</code>\nयूज़रनेम: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>इंटरनेट से आवाज़ें खोजें</b>\n\n<b>किसी भी चैट</b> में लिखें:\n<code>@{bot} ins: laugh</code>\nफिर भेजने के लिए आवाज़ पर टैप करें।\n\n• बिना उपसर्ग = पहले इस बॉट की सार्वजनिक आवाज़ें, फिर उसी शब्द की इंटरनेट आवाज़ें: <code>@{bot} laugh</code>\n• <code>ins:</code> = केवल इंटरनेट (internet)\n• <code>web:</code> भी चलता है: <code>@{bot} web: bruh</code>\n\nयहाँ <code>/internet bruh</code> भी भेज सकते हैं।\n\nइंटरनेट आवाज़ें internet से आती हैं — इस बॉट में सेव नहीं होतीं।",
        "internet_none": "🌍 <b>{query}</b> के लिए इंटरनेट आवाज़ नहीं मिली। दूसरा शब्द आज़माएँ।",
        "internet_failed": "🌍 इंटरनेट खोज अभी विफल हुई। एक मिनट बाद फिर कोशिश करें।",
        "internet_hint_title": "🌍 ins: के बाद शब्द लिखें",
        "internet_hint": "उदाहरण: @{bot} ins: laugh — internet खोजता है",
        "internet_no_title": "🌍 इंटरनेट आवाज़ नहीं मिली",
        "internet_no_desc": "दूसरा शब्द आज़माएँ",
        "internet_fail_title": "🌍 इंटरनेट खोज विफल",
        "internet_fail_desc": "साइट धीमी है — एक मिनट बाद कोशिश करें",
        "inline_hint_title": "🔍 खोजने के लिए शब्द लिखें",
        "inline_hint_desc": "उदाहरण: @{bot} laugh — बॉट + इंटरनेट आवाज़ें",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — डैशबोर्ड (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — आँकड़े\n/broadcast &lt;टेक्स्ट&gt; — सभी यूज़र को भेजें\n/ban &lt;user_id&gt; — यूज़र रोकें\n/unban &lt;user_id&gt; — रोक हटाएँ\n/userinfo &lt;user_id&gt; — यूज़र विवरण\n/allsounds — आवाज़ों की सूची, कोई भी हटाएँ",
        "help": "❓ <b>कैसे इस्तेमाल करें</b>\n\n1️⃣ <b>किसी भी चैट</b> में <code>@{bot}</code> + शब्द लिखें, जैसे <code>@{bot} laugh</code>\n2️⃣ भेजने के लिए आवाज़ पर टैप करें।\n3️⃣ बॉट आवाज़ें पहले, इंटरनेट बाद में। खाली खोज लोकप्रिय दिखाती है। <code>ins: laugh</code> = केवल इंटरनेट।\n\n<b>कमांड</b>\n/add — नई आवाज़ जोड़ें\n/internet — 🌍 internet खोजें\n/mysounds — आपकी आवाज़ें\n/popular — सबसे ज़्यादा इस्तेमाल आवाज़ें\n/myid — मेरी Telegram ID\n/language — 🌐 भाषा चुनें\n/cancel — जोड़ना रोकें\n\n🌍 हर आवाज़ <b>सार्वजनिक</b> है। हटाना केवल अपलोडर या Admin कर सकता है।\n\nसीमा: वॉइस/ऑडियो/वीडियो, अधिकतम 20 MB, 60 सेकंड। वीडियो ऑडियो में बदलता है।",
    },
    "es": {
        "welcome": "👋 ¡Bienvenido a <b>Voice Fun</b>! 🔊🎉\nTu tablero de sonidos en cada chat: busca sonidos de memes y envíalos a cualquier parte.\n\n1️⃣ En cualquier chat escribe <code>@{bot} laugh</code> y toca un sonido.\n🌍 Los sonidos de internet aparecen automáticamente.\n➕ Añade tu voz, audio o video (el video se convierte en audio solo).\n🌍 Todos los sonidos son públicos: cualquiera puede usar cada sonido.\n\n👇 Botones de abajo: ➕ Añadir sonido · 🎧 Mis sonidos · 🔥 Populares · 🌍 Sonidos de internet · ❓ Ayuda · 🌐 Idioma",
        "add": "➕ Añadir sonido", "mine": "🎧 Mis sonidos", "popular": "🔥 Populares",
        "help_btn": "❓ Ayuda", "lang_btn": "🌐 Idioma", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Elige tu idioma:</b>",
        "internet_btn": "🌍 Sonidos de internet",
        "error": "⚠️ Algo salió mal. Envía /start e inténtalo otra vez.",
        "inline_off": "⚠️ <b>El modo inline está desactivado</b> — buscar en otros chats no funcionará hasta que el dueño lo active en @BotFather con /setinline.",
        "ask_title": "✏️ Envía el <b>título</b> de tu sonido (ej. <i>funny laugh</i>).\nEnvía /cancel para parar.",
        "ask_tags": "🏷️ Ahora envía <b>etiquetas</b> separadas por comas (ej. <i>laugh, funny, meme</i>).\nO envía <code>-</code> sin etiquetas.",
        "ask_media": "🎙️ Ahora envía la <b>voz, audio o video</b> (máx. 20 MB, 60 segundos). Los videos se convierten a audio.",
        "converting": "⏳ Convirtiendo video a audio…",
        "convert_failed": "⚠️ No se pudo convertir ese video a audio. Envía voz/audio u otro video. No se guardó nada.",
        "saved": "✅ Guardado — <b>¡público para todos!</b>\nEn cualquier chat escribe:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Cancelado.",
        "too_big": "⚠️ Demasiado grande. Máx. 20 MB y 60 segundos. Envía uno menor o /cancel.",
        "bad_media": "⚠️ Envía un archivo de voz, audio o video. O /cancel.",
        "title_long": "⚠️ Título demasiado largo (máx. 64 caracteres). Inténtalo otra vez.",
        "no_mine": "🎧 Aún no tienes sonidos.\n\nToca <b>➕ Añadir sonido</b>, ponle nombre y envía voz/audio/video. Luego escribe <code>@{bot} nombre</code> en cualquier chat.",
        "my_list": "🎧 <b>Tus sonidos</b> (🌍 públicos) — ▶️ reproducir, 🗑️ borrar:",
        "deleted": "🗑️ Borrado.",
        "not_yours": "Ese sonido no es tuyo.",
        "popular_list": "🔥 <b>Sonidos públicos populares</b> — de todos:",
        "no_popular": "🔥 Aún no hay sonidos.\n\nSé el primero: toca <b>➕ Añadir sonido</b> y sube un sonido divertido.",
        "lang_set": "Idioma: Español 🇪🇸",
        "banned": "🚫 Estás bloqueado en este bot.",
        "not_admin": "⛔ Solo Admin.\nTu ID de Telegram es <code>{uid}</code>.\nEnvía /myid. El dueño debe poner este ID en ADMIN_IDS y redesplegar.",
        "myid": "🆔 Tu ID de Telegram: <code>{uid}</code>\nUsuario: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Buscar sonidos en internet</b>\n\nEn <b>cualquier chat</b> escribe:\n<code>@{bot} ins: laugh</code>\ny toca un sonido para enviarlo.\n\n• Sin prefijo = sonidos públicos del bot primero, luego internet: <code>@{bot} laugh</code>\n• <code>ins:</code> = solo internet (internet)\n• <code>web:</code> también funciona: <code>@{bot} web: bruh</code>\n\nAquí también puedes enviar <code>/internet bruh</code>.\n\nLos sonidos de internet vienen de internet — no se guardan en este bot.",
        "internet_none": "🌍 No se encontraron sonidos de internet para <b>{query}</b>. Prueba otra palabra.",
        "internet_failed": "🌍 La búsqueda de internet falló ahora. Inténtalo en un minuto.",
        "internet_hint_title": "🌍 Escribe una palabra tras ins:",
        "internet_hint": "Ejemplo: @{bot} ins: laugh — busca en internet",
        "internet_no_title": "🌍 Sin sonidos de internet",
        "internet_no_desc": "Prueba otra palabra",
        "internet_fail_title": "🌍 Búsqueda de internet fallida",
        "internet_fail_desc": "Sitio lento — inténtalo en un minuto",
        "inline_hint_title": "🔍 Escribe una palabra para buscar",
        "inline_hint_desc": "Ejemplo: @{bot} laugh — bot + internet",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — panel (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — estadísticas\n/broadcast &lt;texto&gt; — mensaje a todos\n/ban &lt;user_id&gt; — bloquear\n/unban &lt;user_id&gt; — desbloquear\n/userinfo &lt;user_id&gt; — detalles\n/allsounds — lista, borrar cualquiera",
        "help": "❓ <b>Cómo usar</b>\n\n1️⃣ En <b>cualquier chat</b> escribe <code>@{bot}</code> + palabra, ej. <code>@{bot} laugh</code>\n2️⃣ Toca un sonido para enviarlo.\n3️⃣ Sonidos del bot primero, internet después. Vacío = populares. <code>ins: laugh</code> = solo internet.\n\n<b>Comandos</b>\n/add — añadir sonido\n/internet — 🌍 buscar en internet\n/mysounds — tus sonidos\n/popular — más usados\n/myid — mi ID\n/language — 🌐 elegir idioma\n/cancel — parar\n\n🌍 Cada sonido es <b>público</b>. Solo quien lo subió o un Admin puede borrarlo.\n\nLímites: voz/audio/video, máx. 20 MB, 60 segundos. El video se convierte a audio.",
    },
    "fr": {
        "welcome": "👋 Bienvenue sur <b>Voice Fun</b> ! 🔊🎉\nTa boîte à sons dans chaque chat : trouve des sons de memes et envoie-les partout.\n\n1️⃣ Dans n'importe quel chat, écris <code>@{bot} laugh</code> et touche un son.\n🌍 Les sons internet apparaissent automatiquement.\n➕ Ajoute ta voix, un audio ou une vidéo (la vidéo devient audio automatiquement).\n🌍 Tous les sons sont publics : tout le monde peut utiliser chaque son.\n\n👇 Boutons ci-dessous : ➕ Ajouter un son · 🎧 Mes sons · 🔥 Populaires · 🌍 Sons internet · ❓ Aide · 🌐 Langue",
        "add": "➕ Ajouter un son", "mine": "🎧 Mes sons", "popular": "🔥 Populaires",
        "help_btn": "❓ Aide", "lang_btn": "🌐 Langue", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Choisis ta langue :</b>",
        "internet_btn": "🌍 Sons internet",
        "error": "⚠️ Quelque chose a mal tourné. Envoie /start et réessaie.",
        "inline_off": "⚠️ <b>Le mode inline est désactivé</b> — la recherche dans d'autres chats ne marchera pas avant activation par le propriétaire dans @BotFather avec /setinline.",
        "ask_title": "✏️ Envoie le <b>titre</b> de ton son (ex. <i>funny laugh</i>).\nEnvoie /cancel pour arrêter.",
        "ask_tags": "🏷️ Envoie maintenant des <b>étiquettes</b> séparées par des virgules (ex. <i>laugh, funny, meme</i>).\nOu <code>-</code> sans étiquettes.",
        "ask_media": "🎙️ Envoie maintenant la <b>voix, l'audio ou la vidéo</b> (max 20 MB, 60 secondes). Les vidéos sont converties en audio.",
        "converting": "⏳ Conversion de la vidéo en audio…",
        "convert_failed": "⚠️ Impossible de convertir cette vidéo en audio. Envoie voix/audio ou une autre vidéo. Rien n'a été enregistré.",
        "saved": "✅ Enregistré — <b>public pour tous !</b>\nDans n'importe quel chat écris :\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Annulé.",
        "too_big": "⚠️ Trop gros. Max 20 MB et 60 secondes. Envoie plus petit ou /cancel.",
        "bad_media": "⚠️ Envoie un fichier voix, audio ou vidéo. Ou /cancel.",
        "title_long": "⚠️ Titre trop long (max 64 caractères). Réessaie.",
        "no_mine": "🎧 Tu n'as pas encore de sons.\n\nTouche <b>➕ Ajouter un son</b>, donne un nom, envoie voix/audio/vidéo. Ensuite écris <code>@{bot} nom</code> dans n'importe quel chat.",
        "my_list": "🎧 <b>Tes sons</b> (🌍 publics) — ▶️ lire, 🗑️ supprimer :",
        "deleted": "🗑️ Supprimé.",
        "not_yours": "Ce son n'est pas à toi.",
        "popular_list": "🔥 <b>Sons publics populaires</b> — de tout le monde :",
        "no_popular": "🔥 Pas encore de sons.\n\nSois le premier : touche <b>➕ Ajouter un son</b> et envoie un son drôle.",
        "lang_set": "Langue : Français 🇫🇷",
        "banned": "🚫 Tu es banni de ce bot.",
        "not_admin": "⛔ Admin seulement.\nTon ID Telegram est <code>{uid}</code>.\nEnvoie /myid. Le propriétaire doit mettre cet ID dans ADMIN_IDS et redéployer.",
        "myid": "🆔 Ton ID Telegram : <code>{uid}</code>\nNom d'utilisateur : {username}\nAdmin : {admin}",
        "internet_help": "🌍 <b>Chercher des sons sur internet</b>\n\nDans <b>n'importe quel chat</b> écris :\n<code>@{bot} ins: laugh</code>\npuis touche un son pour l'envoyer.\n\n• Sans préfixe = sons publics du bot d'abord, puis internet : <code>@{bot} laugh</code>\n• <code>ins:</code> = internet seulement (internet)\n• <code>web:</code> marche aussi : <code>@{bot} web: bruh</code>\n\nIci tu peux aussi envoyer <code>/internet bruh</code>.\n\nLes sons internet viennent de internet — ils ne sont pas enregistrés dans ce bot.",
        "internet_none": "🌍 Aucun son internet pour <b>{query}</b>. Essaie un autre mot.",
        "internet_failed": "🌍 La recherche internet a échoué. Réessaie dans une minute.",
        "internet_hint_title": "🌍 Écris un mot après ins:",
        "internet_hint": "Exemple : @{bot} ins: laugh — cherche internet",
        "internet_no_title": "🌍 Aucun son internet",
        "internet_no_desc": "Essaie un autre mot",
        "internet_fail_title": "🌍 Recherche internet échouée",
        "internet_fail_desc": "Site lent — réessaie dans une minute",
        "inline_hint_title": "🔍 Écris un mot pour chercher",
        "inline_hint_desc": "Exemple : @{bot} laugh — bot + internet",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — panneau (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — statistiques\n/broadcast &lt;texte&gt; — message à tous\n/ban &lt;user_id&gt; — bannir\n/unban &lt;user_id&gt; — débannir\n/userinfo &lt;user_id&gt; — détails\n/allsounds — liste, supprimer n'importe lequel",
        "help": "❓ <b>Comment utiliser</b>\n\n1️⃣ Dans <b>n'importe quel chat</b> écris <code>@{bot}</code> + un mot, ex. <code>@{bot} laugh</code>\n2️⃣ Touche un son pour l'envoyer.\n3️⃣ Sons du bot d'abord, internet ensuite. Vide = populaires. <code>ins: laugh</code> = internet seulement.\n\n<b>Commandes</b>\n/add — ajouter un son\n/internet — 🌍 chercher internet\n/mysounds — tes sons\n/popular — les plus utilisés\n/myid — mon ID\n/language — 🌐 choisir la langue\n/cancel — arrêter\n\n🌍 Chaque son est <b>public</b>. Seul l'auteur ou un Admin peut le supprimer.\n\nLimites : voix/audio/vidéo, max 20 MB, 60 secondes. La vidéo devient audio.",
    },
    "ar": {
        "welcome": "👋 مرحبًا بك في <b>Voice Fun</b>! 🔊🎉\nلوحة الأصوات في كل محادثة — ابحث عن أصوات الميم المضحكة وأرسلها في أي مكان.\n\n1️⃣ في أي محادثة اكتب <code>@{bot} laugh</code> ثم اضغط صوتًا لإرساله.\n🌍 أصوات الإنترنت تظهر تلقائيًا أيضًا.\n➕ أضف صوتك أو ملفًا صوتيًا أو فيديو (يتحول الفيديو إلى صوت تلقائيًا).\n🌍 كل الأصوات عامة — يمكن للجميع استخدام كل صوت.\n\n👇 الأزرار بالأسفل: ➕ إضافة صوت · 🎧 أصواتي · 🔥 الشائعة · 🌍 أصوات الإنترنت · ❓ مساعدة · 🌐 اللغة",
        "add": "➕ إضافة صوت", "mine": "🎧 أصواتي", "popular": "🔥 الشائعة",
        "help_btn": "❓ مساعدة", "lang_btn": "🌐 اللغة", "admin_btn": "🛠 المشرف",
        "choose_language": "🌐 <b>اختر لغتك:</b>",
        "internet_btn": "🌍 أصوات الإنترنت",
        "error": "⚠️ حدث خطأ. أرسل /start وحاول مرة أخرى.",
        "inline_off": "⚠️ <b>وضع الإنلاين متوقف</b> — لن يعمل البحث في المحادثات الأخرى حتى يفعّله المالك في @BotFather عبر /setinline.",
        "ask_title": "✏️ أرسل <b>عنوان</b> صوتك (مثال <i>funny laugh</i>).\nأرسل /cancel للإيقاف.",
        "ask_tags": "🏷️ الآن أرسل <b>وسومًا</b> مفصولة بفواصل (مثال <i>laugh, funny, meme</i>).\nأو أرسل <code>-</code> بدون وسوم.",
        "ask_media": "🎙️ الآن أرسل <b>الصوت أو الأوديو أو الفيديو</b> (حد أقصى 20 MB و60 ثانية). يُحوَّل الفيديو إلى أوديو.",
        "converting": "⏳ جارٍ تحويل الفيديو إلى أوديو…",
        "convert_failed": "⚠️ تعذر تحويل هذا الفيديو إلى أوديو. أرسل صوتًا/أوديو أو فيديو آخر. لم يُحفظ شيء.",
        "saved": "✅ تم الحفظ — <b>عام للجميع!</b>\nفي أي محادثة اكتب:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ تم الإلغاء.",
        "too_big": "⚠️ كبير جدًا. حد أقصى 20 MB و60 ثانية. أرسل أصغر أو /cancel.",
        "bad_media": "⚠️ أرسل ملف صوت أو أوديو أو فيديو. أو /cancel.",
        "title_long": "⚠️ العنوان طويل جدًا (حد أقصى 64 حرفًا). حاول مرة أخرى.",
        "no_mine": "🎧 ليس لديك أصوات بعد.\n\nاضغط <b>➕ إضافة صوت</b>، أعطه اسمًا، ثم أرسل صوتًا/أوديو/فيديو. بعدها اكتب <code>@{bot} الاسم</code> في أي محادثة.",
        "my_list": "🎧 <b>أصواتك</b> (🌍 عامة) — ▶️ تشغيل، 🗑️ حذف:",
        "deleted": "🗑️ تم الحذف.",
        "not_yours": "هذا الصوت ليس لك.",
        "popular_list": "🔥 <b>الأصوات العامة الشائعة</b> — من الجميع:",
        "no_popular": "🔥 لا أصوات بعد.\n\nكن الأول: اضغط <b>➕ إضافة صوت</b> وارفع صوتًا مضحكًا.",
        "lang_set": "اللغة: العربية 🇸🇦",
        "banned": "🚫 أنت محظور من هذا البوت.",
        "not_admin": "⛔ للمشرف فقط.\nمعرفك في تيليجرام <code>{uid}</code>.\nأرسل /myid. يجب على المالك وضع هذا المعرف في ADMIN_IDS وإعادة النشر.",
        "myid": "🆔 معرفك في تيليجرام: <code>{uid}</code>\nاسم المستخدم: {username}\nمشرف: {admin}",
        "internet_help": "🌍 <b>ابحث عن أصوات من الإنترنت</b>\n\nفي <b>أي محادثة</b> اكتب:\n<code>@{bot} ins: laugh</code>\nثم اضغط صوتًا لإرساله.\n\n• بدون بادئة = أصوات البوت العامة أولًا ثم الإنترنت: <code>@{bot} laugh</code>\n• <code>ins:</code> = الإنترنت فقط (internet)\n• <code>web:</code> يعمل أيضًا: <code>@{bot} web: bruh</code>\n\nهنا يمكنك أيضًا إرسال <code>/internet bruh</code>.\n\nأصوات الإنترنت من internet — لا تُحفظ في هذا البوت.",
        "internet_none": "🌍 لم يتم العثور على أصوات إنترنت لـ <b>{query}</b>. جرّب كلمة أخرى.",
        "internet_failed": "🌍 فشل بحث الإنترنت الآن. حاول بعد دقيقة.",
        "internet_hint_title": "🌍 اكتب كلمة بعد ins:",
        "internet_hint": "مثال: @{bot} ins: laugh — يبحث في internet",
        "internet_no_title": "🌍 لا أصوات إنترنت",
        "internet_no_desc": "جرّب كلمة أخرى",
        "internet_fail_title": "🌍 فشل بحث الإنترنت",
        "internet_fail_desc": "الموقع بطيء — حاول بعد دقيقة",
        "inline_hint_title": "🔍 اكتب كلمة للبحث",
        "inline_hint_desc": "مثال: @{bot} laugh — البوت + الإنترنت",
        "admin_help": "\n\n👑 <b>المشرف</b>\n/admin — لوحة (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — إحصائيات\n/broadcast &lt;نص&gt; — رسالة للجميع\n/ban &lt;user_id&gt; — حظر\n/unban &lt;user_id&gt; — رفع الحظر\n/userinfo &lt;user_id&gt; — تفاصيل\n/allsounds — القائمة، حذف أي صوت",
        "help": "❓ <b>كيفية الاستخدام</b>\n\n1️⃣ في <b>أي محادثة</b> اكتب <code>@{bot}</code> + كلمة، مثال <code>@{bot} laugh</code>\n2️⃣ اضغط صوتًا لإرساله.\n3️⃣ أصوات البوت أولًا ثم الإنترنت. فارغ = الشائعة. <code>ins: laugh</code> = الإنترنت فقط.\n\n<b>الأوامر</b>\n/add — إضافة صوت\n/internet — 🌍 بحث internet\n/mysounds — أصواتك\n/popular — الأكثر استخدامًا\n/myid — معرفي\n/language — 🌐 اختيار اللغة\n/cancel — إيقاف\n\n🌍 كل صوت <b>عام</b>. الحذف للرافع أو المشرف فقط.\n\nالحدود: صوت/أوديو/فيديو، حد أقصى 20 MB و60 ثانية. الفيديو يتحول إلى أوديو.",
    },
    "bn": {
        "welcome": "👋 <b>Voice Fun</b>-এ স্বাগতম! 🔊🎉\nপ্রতিটি চ্যাটে আপনার সাউন্ডবোর্ড — মজার মিম সাউন্ড খুঁজে যেকোনো জায়গায় পাঠান।\n\n1️⃣ যেকোনো চ্যাটে <code>@{bot} laugh</code> লিখে একটি সাউন্ডে ট্যাপ করুন।\n🌍 ইন্টারনেট সাউন্ডও নিজে নিজে আসে।\n➕ নিজের ভয়েস, অডিও বা ভিডিও যোগ করুন (ভিডিও নিজে নিজে অডিও হয়)।\n🌍 সব সাউন্ড পাবলিক — সবাই প্রতিটি সাউন্ড ব্যবহার করতে পারে।\n\n👇 নিচের বোতাম: ➕ সাউন্ড যোগ করুন · 🎧 আমার সাউন্ড · 🔥 জনপ্রিয় · 🌍 ইন্টারনেট সাউন্ড · ❓ সাহায্য · 🌐 ভাষা",
        "add": "➕ সাউন্ড যোগ করুন", "mine": "🎧 আমার সাউন্ড", "popular": "🔥 জনপ্রিয়",
        "help_btn": "❓ সাহায্য", "lang_btn": "🌐 ভাষা", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>আপনার ভাষা বেছে নিন:</b>",
        "internet_btn": "🌍 ইন্টারনেট সাউন্ড",
        "error": "⚠️ কিছু ভুল হয়েছে। /start পাঠিয়ে আবার চেষ্টা করুন।",
        "inline_off": "⚠️ <b>ইনলাইন মোড বন্ধ</b> — মালিক @BotFather-এ /setinline দিয়ে চালু না করা পর্যন্ত অন্য চ্যাটে খোঁজা কাজ করবে না।",
        "ask_title": "✏️ আপনার সাউন্ডের <b>শিরোনাম</b> পাঠান (যেমন <i>funny laugh</i>)।\nথামাতে /cancel পাঠান।",
        "ask_tags": "🏷️ এখন কমা দিয়ে <b>ট্যাগ</b> পাঠান (যেমন <i>laugh, funny, meme</i>)।\nঅথবা ট্যাগ ছাড়া <code>-</code> পাঠান।",
        "ask_media": "🎙️ এখন <b>ভয়েস, অডিও বা ভিডিও</b> পাঠান (সর্বোচ্চ 20 MB, 60 সেকেন্ড)। ভিডিও অডিওতে বদলানো হয়।",
        "converting": "⏳ ভিডিও অডিওতে বদলানো হচ্ছে…",
        "convert_failed": "⚠️ এই ভিডিও অডিওতে বদলানো যায়নি। ভয়েস/অডিও বা অন্য ভিডিও পাঠান। কিছু সেভ হয়নি।",
        "saved": "✅ সেভ হয়েছে — <b>সবার জন্য পাবলিক!</b>\nযেকোনো চ্যাটে লিখুন:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ বাতিল করা হয়েছে।",
        "too_big": "⚠️ অনেক বড়। সর্বোচ্চ 20 MB ও 60 সেকেন্ড। ছোট পাঠান বা /cancel।",
        "bad_media": "⚠️ ভয়েস, অডিও বা ভিডিও ফাইল পাঠান। অথবা /cancel।",
        "title_long": "⚠️ শিরোনাম অনেক লম্বা (সর্বোচ্চ 64 অক্ষর)। আবার চেষ্টা করুন।",
        "no_mine": "🎧 আপনার এখনো সাউন্ড নেই।\n\nনিচে <b>➕ সাউন্ড যোগ করুন</b> চাপুন, নাম দিন, ভয়েস/অডিও/ভিডিও পাঠান। পরে যেকোনো চ্যাটে <code>@{bot} নাম</code> লিখুন।",
        "my_list": "🎧 <b>আপনার সাউন্ড</b> (🌍 পাবলিক) — ▶️ চালাতে, 🗑️ মুছতে চাপুন:",
        "deleted": "🗑️ মোছা হয়েছে।",
        "not_yours": "এই সাউন্ড আপনার নয়।",
        "popular_list": "🔥 <b>জনপ্রিয় পাবলিক সাউন্ড</b> — সবার:",
        "no_popular": "🔥 এখনো সাউন্ড নেই।\n\nপ্রথম হোন: নিচে <b>➕ সাউন্ড যোগ করুন</b> চেপে মজার সাউন্ড আপলোড করুন।",
        "lang_set": "ভাষা: বাংলা 🇧🇩",
        "banned": "🚫 আপনাকে এই বট ব্যবহারে নিষেধ করা হয়েছে।",
        "not_admin": "⛔ শুধু Admin।\nআপনার Telegram ID <code>{uid}</code>।\n/myid পাঠান। মালিককে এই ID ADMIN_IDS-এ দিয়ে আবার ডিপ্লয় করতে হবে।",
        "myid": "🆔 আপনার Telegram ID: <code>{uid}</code>\nইউজারনেম: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>ইন্টারনেট থেকে সাউন্ড খুঁজুন</b>\n\n<b>যেকোনো চ্যাটে</b> লিখুন:\n<code>@{bot} ins: laugh</code>\nতারপর পাঠাতে সাউন্ডে ট্যাপ করুন।\n\n• প্রিফিক্স ছাড়া = আগে বটের পাবলিক সাউন্ড, তারপর ইন্টারনেট: <code>@{bot} laugh</code>\n• <code>ins:</code> = শুধু ইন্টারনেট (internet)\n• <code>web:</code> ও কাজ করে: <code>@{bot} web: bruh</code>\n\nএখানে <code>/internet bruh</code> ও পাঠাতে পারেন।\n\nইন্টারনেট সাউন্ড internet থেকে আসে — এই বটে সেভ হয় না।",
        "internet_none": "🌍 <b>{query}</b>-এর জন্য ইন্টারনেট সাউন্ড পাওয়া যায়নি। অন্য শব্দ চেষ্টা করুন।",
        "internet_failed": "🌍 ইন্টারনেট খোঁজা এখন ব্যর্থ। এক মিনিট পর চেষ্টা করুন।",
        "internet_hint_title": "🌍 ins:-এর পর শব্দ লিখুন",
        "internet_hint": "উদাহরণ: @{bot} ins: laugh — internet খোঁজে",
        "internet_no_title": "🌍 ইন্টারনেট সাউন্ড নেই",
        "internet_no_desc": "অন্য শব্দ চেষ্টা করুন",
        "internet_fail_title": "🌍 ইন্টারনেট খোঁজা ব্যর্থ",
        "internet_fail_desc": "সাইট ধীর — এক মিনিট পর চেষ্টা করুন",
        "inline_hint_title": "🔍 খুঁজতে শব্দ লিখুন",
        "inline_hint_desc": "উদাহরণ: @{bot} laugh — বট + ইন্টারনেট",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — ড্যাশবোর্ড (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — পরিসংখ্যান\n/broadcast &lt;টেক্সট&gt; — সবাইকে পাঠান\n/ban &lt;user_id&gt; — নিষেধ করুন\n/unban &lt;user_id&gt; — নিষেধ তুলুন\n/userinfo &lt;user_id&gt; — বিবরণ\n/allsounds — তালিকা, যেকোনো মুছুন",
        "help": "❓ <b>কীভাবে ব্যবহার করবেন</b>\n\n1️⃣ <b>যেকোনো চ্যাটে</b> <code>@{bot}</code> + শব্দ লিখুন, যেমন <code>@{bot} laugh</code>\n2️⃣ পাঠাতে সাউন্ডে ট্যাপ করুন।\n3️⃣ বট সাউন্ড আগে, ইন্টারনেট পরে। খালি = জনপ্রিয়। <code>ins: laugh</code> = শুধু ইন্টারনেট।\n\n<b>কমান্ড</b>\n/add — সাউন্ড যোগ করুন\n/internet — 🌍 internet খুঁজুন\n/mysounds — আপনার সাউন্ড\n/popular — সবচেয়ে ব্যবহৃত\n/myid — আমার ID\n/language — 🌐 ভাষা বেছে নিন\n/cancel — থামুন\n\n🌍 প্রতিটি সাউন্ড <b>পাবলিক</b>। মুছতে পারে আপলোডকারী বা Admin।\n\nসীমা: ভয়েস/অডিও/ভিডিও, সর্বোচ্চ 20 MB, 60 সেকেন্ড। ভিডিও অডিও হয়।",
    },
    "pt": {
        "welcome": "👋 Bem-vindo ao <b>Voice Fun</b>! 🔊🎉\nA tua caixa de sons em cada chat — encontra sons de memes e envia-os para qualquer lado.\n\n1️⃣ Em qualquer chat escreve <code>@{bot} laugh</code> e toca num som.\n🌍 Os sons da internet aparecem automaticamente.\n➕ Adiciona a tua voz, áudio ou vídeo (o vídeo vira áudio automaticamente).\n🌍 Todos os sons são públicos — todos podem usar cada som.\n\n👇 Botões abaixo: ➕ Adicionar som · 🎧 Meus sons · 🔥 Populares · 🌍 Sons da internet · ❓ Ajuda · 🌐 Idioma",
        "add": "➕ Adicionar som", "mine": "🎧 Meus sons", "popular": "🔥 Populares",
        "help_btn": "❓ Ajuda", "lang_btn": "🌐 Idioma", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Escolhe o teu idioma:</b>",
        "internet_btn": "🌍 Sons da internet",
        "error": "⚠️ Algo correu mal. Envia /start e tenta outra vez.",
        "inline_off": "⚠️ <b>Modo inline desligado</b> — pesquisar noutros chats não funciona até o dono ativar no @BotFather com /setinline.",
        "ask_title": "✏️ Envia o <b>título</b> do teu som (ex. <i>funny laugh</i>).\nEnvia /cancel para parar.",
        "ask_tags": "🏷️ Agora envia <b>etiquetas</b> separadas por vírgulas (ex. <i>laugh, funny, meme</i>).\nOu <code>-</code> sem etiquetas.",
        "ask_media": "🎙️ Agora envia a <b>voz, áudio ou vídeo</b> (máx. 20 MB, 60 segundos). Vídeos são convertidos em áudio.",
        "converting": "⏳ A converter vídeo em áudio…",
        "convert_failed": "⚠️ Não foi possível converter esse vídeo em áudio. Envia voz/áudio ou outro vídeo. Nada foi guardado.",
        "saved": "✅ Guardado — <b>público para todos!</b>\nEm qualquer chat escreve:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Cancelado.",
        "too_big": "⚠️ Demasiado grande. Máx. 20 MB e 60 segundos. Envia menor ou /cancel.",
        "bad_media": "⚠️ Envia um ficheiro de voz, áudio ou vídeo. Ou /cancel.",
        "title_long": "⚠️ Título demasiado longo (máx. 64 caracteres). Tenta outra vez.",
        "no_mine": "🎧 Ainda não tens sons.\n\nToca <b>➕ Adicionar som</b>, dá um nome e envia voz/áudio/vídeo. Depois escreve <code>@{bot} nome</code> em qualquer chat.",
        "my_list": "🎧 <b>Os teus sons</b> (🌍 públicos) — ▶️ tocar, 🗑️ apagar:",
        "deleted": "🗑️ Apagado.",
        "not_yours": "Esse som não é teu.",
        "popular_list": "🔥 <b>Sons públicos populares</b> — de todos:",
        "no_popular": "🔥 Ainda não há sons.\n\nSê o primeiro: toca <b>➕ Adicionar som</b> e envia um som engraçado.",
        "lang_set": "Idioma: Português 🇵🇹",
        "banned": "🚫 Estás banido deste bot.",
        "not_admin": "⛔ Só Admin.\nO teu ID do Telegram é <code>{uid}</code>.\nEnvia /myid. O dono deve pôr este ID em ADMIN_IDS e reimplantar.",
        "myid": "🆔 O teu ID do Telegram: <code>{uid}</code>\nUtilizador: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Pesquisar sons na internet</b>\n\nEm <b>qualquer chat</b> escreve:\n<code>@{bot} ins: laugh</code>\ndepois toca num som para enviar.\n\n• Sem prefixo = sons públicos do bot primeiro, depois internet: <code>@{bot} laugh</code>\n• <code>ins:</code> = só internet (internet)\n• <code>web:</code> também funciona: <code>@{bot} web: bruh</code>\n\nAqui também podes enviar <code>/internet bruh</code>.\n\nSons da internet vêm de internet — não são guardados neste bot.",
        "internet_none": "🌍 Sem sons da internet para <b>{query}</b>. Tenta outra palavra.",
        "internet_failed": "🌍 A pesquisa na internet falhou agora. Tenta daqui a um minuto.",
        "internet_hint_title": "🌍 Escreve uma palavra após ins:",
        "internet_hint": "Exemplo: @{bot} ins: laugh — pesquisa internet",
        "internet_no_title": "🌍 Sem sons da internet",
        "internet_no_desc": "Tenta outra palavra",
        "internet_fail_title": "🌍 Pesquisa na internet falhou",
        "internet_fail_desc": "Site lento — tenta daqui a um minuto",
        "inline_hint_title": "🔍 Escreve uma palavra para pesquisar",
        "inline_hint_desc": "Exemplo: @{bot} laugh — bot + internet",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — painel (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — estatísticas\n/broadcast &lt;texto&gt; — mensagem para todos\n/ban &lt;user_id&gt; — banir\n/unban &lt;user_id&gt; — desbanir\n/userinfo &lt;user_id&gt; — detalhes\n/allsounds — lista, apagar qualquer um",
        "help": "❓ <b>Como usar</b>\n\n1️⃣ Em <b>qualquer chat</b> escreve <code>@{bot}</code> + palavra, ex. <code>@{bot} laugh</code>\n2️⃣ Toca num som para enviar.\n3️⃣ Sons do bot primeiro, internet depois. Vazio = populares. <code>ins: laugh</code> = só internet.\n\n<b>Comandos</b>\n/add — adicionar som\n/internet — 🌍 pesquisar internet\n/mysounds — os teus sons\n/popular — mais usados\n/myid — o meu ID\n/language — 🌐 escolher idioma\n/cancel — parar\n\n🌍 Cada som é <b>público</b>. Só quem enviou ou um Admin pode apagar.\n\nLimites: voz/áudio/vídeo, máx. 20 MB, 60 segundos. Vídeo vira áudio.",
    },
    "ru": {
        "welcome": "👋 Добро пожаловать в <b>Voice Fun</b>! 🔊🎉\nТвой саундборд в каждом чате — ищи смешные мем-звуки и отправляй куда угодно.\n\n1️⃣ В любом чате напиши <code>@{bot} laugh</code> и нажми звук.\n🌍 Звуки из интернета появляются автоматически.\n➕ Добавь свой голос, аудио или видео (видео само станет аудио).\n🌍 Все звуки публичные — каждый может использовать каждый звук.\n\n👇 Кнопки ниже: ➕ Добавить звук · 🎧 Мои звуки · 🔥 Популярные · 🌍 Звуки из интернета · ❓ Помощь · 🌐 Язык",
        "add": "➕ Добавить звук", "mine": "🎧 Мои звуки", "popular": "🔥 Популярные",
        "help_btn": "❓ Помощь", "lang_btn": "🌐 Язык", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Выбери язык:</b>",
        "internet_btn": "🌍 Звуки из интернета",
        "error": "⚠️ Что-то пошло не так. Отправь /start и попробуй снова.",
        "inline_off": "⚠️ <b>Inline-режим выключен</b> — поиск в других чатах не заработает, пока владелец не включит его в @BotFather через /setinline.",
        "ask_title": "✏️ Отправь <b>название</b> звука (напр. <i>funny laugh</i>).\nОтправь /cancel, чтобы остановить.",
        "ask_tags": "🏷️ Теперь отправь <b>теги</b> через запятую (напр. <i>laugh, funny, meme</i>).\nИли <code>-</code> без тегов.",
        "ask_media": "🎙️ Теперь отправь <b>голос, аудио или видео</b> (макс. 20 MB, 60 секунд). Видео превращается в аудио.",
        "converting": "⏳ Превращаю видео в аудио…",
        "convert_failed": "⚠️ Не удалось превратить это видео в аудио. Отправь голос/аудио или другое видео. Ничего не сохранено.",
        "saved": "✅ Сохранено — <b>публично для всех!</b>\nВ любом чате напиши:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Отменено.",
        "too_big": "⚠️ Слишком большой. Макс. 20 MB и 60 секунд. Отправь меньше или /cancel.",
        "bad_media": "⚠️ Отправь файл голоса, аудио или видео. Или /cancel.",
        "title_long": "⚠️ Название слишком длинное (макс. 64 символа). Попробуй снова.",
        "no_mine": "🎧 У тебя пока нет звуков.\n\nНажми <b>➕ Добавить звук</b>, дай название и отправь голос/аудио/видео. Потом пиши <code>@{bot} название</code> в любом чате.",
        "my_list": "🎧 <b>Твои звуки</b> (🌍 публичные) — ▶️ играть, 🗑️ удалить:",
        "deleted": "🗑️ Удалено.",
        "not_yours": "Этот звук не твой.",
        "popular_list": "🔥 <b>Популярные публичные звуки</b> — от всех:",
        "no_popular": "🔥 Звуков пока нет.\n\nБудь первым: нажми <b>➕ Добавить звук</b> и загрузи смешной звук.",
        "lang_set": "Язык: Русский 🇷🇺",
        "banned": "🚫 Тебе запрещён этот бот.",
        "not_admin": "⛔ Только Admin.\nТвой Telegram ID <code>{uid}</code>.\nОтправь /myid. Владелец должен добавить этот ID в ADMIN_IDS и передеплоить.",
        "myid": "🆔 Твой Telegram ID: <code>{uid}</code>\nИмя пользователя: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Искать звуки в интернете</b>\n\nВ <b>любом чате</b> напиши:\n<code>@{bot} ins: laugh</code>\nзатем нажми звук, чтобы отправить.\n\n• Без префикса = публичные звуки бота сначала, затем интернет: <code>@{bot} laugh</code>\n• <code>ins:</code> = только интернет (internet)\n• <code>web:</code> тоже работает: <code>@{bot} web: bruh</code>\n\nЗдесь можно отправить <code>/internet bruh</code>.\n\nЗвуки из интернета с internet — в этом боте не сохраняются.",
        "internet_none": "🌍 Звуков из интернета для <b>{query}</b> не найдено. Попробуй другое слово.",
        "internet_failed": "🌍 Поиск в интернете сейчас не удался. Попробуй через минуту.",
        "internet_hint_title": "🌍 Напиши слово после ins:",
        "internet_hint": "Пример: @{bot} ins: laugh — ищет internet",
        "internet_no_title": "🌍 Звуков из интернета нет",
        "internet_no_desc": "Попробуй другое слово",
        "internet_fail_title": "🌍 Поиск в интернете не удался",
        "internet_fail_desc": "Сайт медленный — попробуй через минуту",
        "inline_hint_title": "🔍 Напиши слово для поиска",
        "inline_hint_desc": "Пример: @{bot} laugh — бот + интернет",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — панель (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — статистика\n/broadcast &lt;текст&gt; — всем пользователям\n/ban &lt;user_id&gt; — забанить\n/unban &lt;user_id&gt; — разбанить\n/userinfo &lt;user_id&gt; — детали\n/allsounds — список, удалить любой",
        "help": "❓ <b>Как пользоваться</b>\n\n1️⃣ В <b>любом чате</b> напиши <code>@{bot}</code> + слово, напр. <code>@{bot} laugh</code>\n2️⃣ Нажми звук, чтобы отправить.\n3️⃣ Звуки бота сначала, интернет потом. Пусто = популярные. <code>ins: laugh</code> = только интернет.\n\n<b>Команды</b>\n/add — добавить звук\n/internet — 🌍 искать internet\n/mysounds — твои звуки\n/popular — самые используемые\n/myid — мой ID\n/language — 🌐 выбрать язык\n/cancel — остановить\n\n🌍 Каждый звук <b>публичный</b>. Удалить может загрузивший или Admin.\n\nЛимиты: голос/аудио/видео, макс. 20 MB, 60 секунд. Видео становится аудио.",
    },
    "ur": {
        "welcome": "👋 <b>Voice Fun</b> میں خوش آمدید! 🔊🎉\nہر چیٹ میں آپ کا ساؤنڈ بورڈ — مزے دار میم آوازیں تلاش کریں اور کہیں بھی بھیجیں۔\n\n1️⃣ کسی بھی چیٹ میں <code>@{bot} laugh</code> لکھیں اور آواز پر ٹیپ کریں۔\n🌍 انٹرنیٹ آوازیں بھی خود بخود آتی ہیں۔\n➕ اپنی آواز، آڈیو یا ویڈیو شامل کریں (ویڈیو خود بخود آڈیو بن جاتا ہے)۔\n🌍 تمام آوازیں عوامی ہیں — ہر کوئی ہر آواز استعمال کر سکتا ہے۔\n\n👇 نیچے کے بٹن: ➕ آواز شامل کریں · 🎧 میری آوازیں · 🔥 مقبول · 🌍 انٹرنیٹ آوازیں · ❓ مدد · 🌐 زبان",
        "add": "➕ آواز شامل کریں", "mine": "🎧 میری آوازیں", "popular": "🔥 مقبول",
        "help_btn": "❓ مدد", "lang_btn": "🌐 زبان", "admin_btn": "🛠 ایڈمن",
        "choose_language": "🌐 <b>اپنی زبان منتخب کریں:</b>",
        "internet_btn": "🌍 انٹرنیٹ آوازیں",
        "error": "⚠️ کچھ غلط ہو گیا۔ /start بھیج کر دوبارہ کوشش کریں۔",
        "inline_off": "⚠️ <b>ان لائن موڈ بند ہے</b> — مالک @BotFather میں /setinline سے آن کرے تب تک دوسری چیٹس میں تلاش کام نہیں کرے گی۔",
        "ask_title": "✏️ اپنی آواز کا <b>عنوان</b> بھیجیں (مثلاً <i>funny laugh</i>)۔\nروکنے کے لیے /cancel بھیجیں۔",
        "ask_tags": "🏷️ اب کوما سے الگ <b>ٹیگز</b> بھیجیں (مثلاً <i>laugh, funny, meme</i>)۔\nیا بغیر ٹیگ <code>-</code> بھیجیں۔",
        "ask_media": "🎙️ اب <b>وائس، آڈیو یا ویڈیو</b> بھیجیں (زیادہ سے زیادہ 20 MB، 60 سیکنڈ)۔ ویڈیو آڈیو میں بدلتی ہے۔",
        "converting": "⏳ ویڈیو آڈیو میں بدلی جا رہی ہے…",
        "convert_failed": "⚠️ اس ویڈیو کو آڈیو میں نہیں بدلا جا سکا۔ وائس/آڈیو یا دوسری ویڈیو بھیجیں۔ کچھ محفوظ نہیں ہوا۔",
        "saved": "✅ محفوظ ہو گئی — <b>سب کے لیے عوامی!</b>\nکسی بھی چیٹ میں لکھیں:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ منسوخ کر دیا گیا۔",
        "too_big": "⚠️ بہت بڑی ہے۔ زیادہ سے زیادہ 20 MB اور 60 سیکنڈ۔ چھوٹی بھیجیں یا /cancel۔",
        "bad_media": "⚠️ وائس، آڈیو یا ویڈیو فائل بھیجیں۔ یا /cancel۔",
        "title_long": "⚠️ عنوان بہت لمبا ہے (زیادہ سے زیادہ 64 حروف)۔ دوبارہ کوشش کریں۔",
        "no_mine": "🎧 ابھی آپ کی کوئی آواز نہیں۔\n\nنیچے <b>➕ آواز شامل کریں</b> دبائیں، نام دیں، وائس/آڈیو/ویڈیو بھیجیں۔ بعد میں کسی بھی چیٹ میں <code>@{bot} نام</code> لکھیں۔",
        "my_list": "🎧 <b>آپ کی آوازیں</b> (🌍 عوامی) — ▶️ چلائیں، 🗑️ حذف کریں:",
        "deleted": "🗑️ حذف کر دی گئی۔",
        "not_yours": "یہ آواز آپ کی نہیں۔",
        "popular_list": "🔥 <b>مقبول عوامی آوازیں</b> — سب کی:",
        "no_popular": "🔥 ابھی کوئی آواز نہیں۔\n\nپہلے بنیں: نیچے <b>➕ آواز شامل کریں</b> دبا کر مزاحیہ آواز اپ لوڈ کریں۔",
        "lang_set": "زبان: اردو 🇵🇰",
        "banned": "🚫 آپ کو اس بوٹ سے روک دیا گیا ہے۔",
        "not_admin": "⛔ صرف ایڈمن۔\nآپ کی Telegram ID <code>{uid}</code> ہے۔\n/myid بھیجیں۔ مالک کو یہ ID ADMIN_IDS میں ڈال کر دوبارہ ڈیپلائے کرنا ہوگا۔",
        "myid": "🆔 آپ کی Telegram ID: <code>{uid}</code>\nصارف نام: {username}\nایڈمن: {admin}",
        "internet_help": "🌍 <b>انٹرنیٹ سے آوازیں تلاش کریں</b>\n\n<b>کسی بھی چیٹ</b> میں لکھیں:\n<code>@{bot} ins: laugh</code>\nپھر بھیجنے کے لیے آواز پر ٹیپ کریں۔\n\n• بغیر سابقہ = پہلے بوٹ کی عوامی آوازیں، پھر انٹرنیٹ: <code>@{bot} laugh</code>\n• <code>ins:</code> = صرف انٹرنیٹ (internet)\n• <code>web:</code> بھی چلتا ہے: <code>@{bot} web: bruh</code>\n\nیہاں <code>/internet bruh</code> بھی بھیج سکتے ہیں۔\n\nانٹرنیٹ آوازیں internet سے آتی ہیں — اس بوٹ میں محفوظ نہیں ہوتیں۔",
        "internet_none": "🌍 <b>{query}</b> کے لیے انٹرنیٹ آواز نہیں ملی۔ دوسرا لفظ آزمائیں۔",
        "internet_failed": "🌍 انٹرنیٹ تلاش ابھی ناکام ہوئی۔ ایک منٹ بعد کوشش کریں۔",
        "internet_hint_title": "🌍 ins: کے بعد لفظ لکھیں",
        "internet_hint": "مثال: @{bot} ins: laugh — internet تلاش کرتا ہے",
        "internet_no_title": "🌍 انٹرنیٹ آواز نہیں ملی",
        "internet_no_desc": "دوسرا لفظ آزمائیں",
        "internet_fail_title": "🌍 انٹرنیٹ تلاش ناکام",
        "internet_fail_desc": "سائٹ سست ہے — ایک منٹ بعد کوشش کریں",
        "inline_hint_title": "🔍 تلاش کے لیے لفظ لکھیں",
        "inline_hint_desc": "مثال: @{bot} laugh — بوٹ + انٹرنیٹ",
        "admin_help": "\n\n👑 <b>ایڈمن</b>\n/admin — ڈیش بورڈ (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — اعداد و شمار\n/broadcast &lt;متن&gt; — سب کو بھیجیں\n/ban &lt;user_id&gt; — روکیں\n/unban &lt;user_id&gt; — روک ہٹائیں\n/userinfo &lt;user_id&gt; — تفصیلات\n/allsounds — فہرست، کوئی بھی حذف کریں",
        "help": "❓ <b>کیسے استعمال کریں</b>\n\n1️⃣ <b>کسی بھی چیٹ</b> میں <code>@{bot}</code> + لفظ لکھیں، مثلاً <code>@{bot} laugh</code>\n2️⃣ بھیجنے کے لیے آواز پر ٹیپ کریں۔\n3️⃣ بوٹ آوازیں پہلے، انٹرنیٹ بعد میں۔ خالی = مقبول۔ <code>ins: laugh</code> = صرف انٹرنیٹ۔\n\n<b>احکامات</b>\n/add — آواز شامل کریں\n/internet — 🌍 internet تلاش کریں\n/mysounds — آپ کی آوازیں\n/popular — سب سے زیادہ استعمال شدہ\n/myid — میری ID\n/language — 🌐 زبان منتخب کریں\n/cancel — روکیں\n\n🌍 ہر آواز <b>عوامی</b> ہے۔ حذف اپ لوڈر یا ایڈمن کر سکتا ہے۔\n\nحد: وائس/آڈیو/ویڈیو، زیادہ سے زیادہ 20 MB، 60 سیکنڈ۔ ویڈیو آڈیو بنتی ہے۔",
    },
    "ti": {
        "welcome": "👋 ናብ <b>Voice Fun</b> እንቋዕ ብደሓን መጻእካ! 🔊🎉\nኣብ ነፍሲ ወከፍ ቻት ዝሰርሕ ቦርድ ድምጽኻ — ናይ ሚም ድምጽታት ድለ እሞ ኣብ ኩሉ ቦታ ስደድ።\n\n1️⃣ ኣብ ዝኾነ ቻት <code>@{bot} laugh</code> ጽሓፍ እሞ ድምጺ ጠውቕ።\n🌍 ድምጽታት ኢንተርነት እውን ብባዕሎም ይመጹ።\n➕ ድምጽኻ፣ ኦድዮ ወይ ቪድዮ ወስኽ (ቪድዮ ብባዕሉ ናብ ኦድዮ ይቕየር)።\n🌍 ኩሎም ድምጽታት ንህዝቢ ክፉታት እዮም — ነፍሲ ወከፍ ሰብ ነፍሲ ወከፍ ድምጺ ክጥቀም ይኽእል።\n\n👇 ኣብ ታሕቲ ዘለዉ ቁልፍታት: ➕ ድምጺ ወስኽ · 🎧 ድምጽታተይ · 🔥 ፍሉጣት · 🌍 ድምጽታት ኢንተርነት · ❓ ሓገዝ · 🌐 ቋንቋ",
        "add": "➕ ድምጺ ወስኽ", "mine": "🎧 ድምጽታተይ", "popular": "🔥 ፍሉጣት",
        "help_btn": "❓ ሓገዝ", "lang_btn": "🌐 ቋንቋ", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>ቋንቋኻ ምረጽ:</b>",
        "internet_btn": "🌍 ድምጽታት ኢንተርነት",
        "error": "⚠️ ገለ ጌጋ ኣጋጢሙ። /start ስደድ እሞ እንደገና ፈትን።",
        "inline_off": "⚠️ <b>Inline mode ጠፊኡ ኣሎ</b> — ዋናኡ ኣብ @BotFather ብ /setinline ክሳብ ዝኸፍቶ ኣብ ካልእ ቻታት ድምጺ ምድላይ ኣይሰርሕን።",
        "ask_title": "✏️ <b>ኣርእስቲ</b> ድምጽኻ ስደድ (ንኣብነት <i>funny laugh</i>)።\nንምቁራጽ /cancel ስደድ።",
        "ask_tags": "🏷️ ሕጂ <b>መለለዪታት</b> ብኮማ ፈሊኻ ስደድ (ንኣብነት <i>laugh, funny, meme</i>)።\nወይ ብዘይ መለለዪ <code>-</code> ስደድ።",
        "ask_media": "🎙️ ሕጂ <b>ድምጺ፣ ኦድዮ ወይ ቪድዮ</b> ስደድ (ዝለዓለ 20 MB፣ 60 ሰከንድ)። ቪድዮ ናብ ኦድዮ ይቕየር።",
        "converting": "⏳ ቪድዮ ናብ ኦድዮ ይቕየር ኣሎ…",
        "convert_failed": "⚠️ እቲ ቪድዮ ናብ ኦድዮ ክቕየር ኣይከኣለን። ድምጺ/ኦድዮ ወይ ካልእ ቪድዮ ስደድ። ዋላ ሓደ ኣይተዓቅበን።",
        "saved": "✅ ተዓቂቡ — <b>ንኹሉ ክፉት!</b>\nኣብ ዝኾነ ቻት ጽሓፍ:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ ተሰሪዙ።",
        "too_big": "⚠️ ኣዝዩ ዓቢ እዩ። ዝለዓለ 20 MBን 60 ሰከንድን። ንእሽቶ ስደድ ወይ /cancel።",
        "bad_media": "⚠️ ፋይል ድምጺ፣ ኦድዮ ወይ ቪድዮ ስደድ። ወይ /cancel።",
        "title_long": "⚠️ ኣርእስቲ ኣዝዩ ነዊሕ እዩ (ዝለዓለ 64 ፊደላት)። እንደገና ፈትን።",
        "no_mine": "🎧 ገና ድምጺ የብልካን።\n\nኣብ ታሕቲ <b>➕ ድምጺ ወስኽ</b> ጠውቕ፣ ስም ሃብ፣ ድምጺ/ኦድዮ/ቪድዮ ስደድ። ድሕሪኡ ኣብ ዝኾነ ቻት <code>@{bot} ስም</code> ጽሓፍ።",
        "my_list": "🎧 <b>ድምጽታትካ</b> (🌍 ንህዝቢ ክፉታት) — ▶️ ንምጽዋት፣ 🗑️ ንምድምሳስ:",
        "deleted": "🗑️ ተደምሲሱ።",
        "not_yours": "እቲ ድምጺ ናትካ ኣይኮነን።",
        "popular_list": "🔥 <b>ፍሉጣት ድምጽታት ህዝቢ</b> — ካብ ኩሉ:",
        "no_popular": "🔥 ገና ድምጺ የለን።\n\nቀዳማይ ኩን: ኣብ ታሕቲ <b>➕ ድምጺ ወስኽ</b> ጠዊቕካ ዘስሕቕ ድምጺ ስደድ።",
        "lang_set": "ቋንቋ: ትግርኛ 🇪🇹",
        "banned": "🚫 ካብዚ ቦት ተኸልኪልካ ኣለኻ።",
        "not_admin": "⛔ Admin ጥራይ።\nID Telegramኻ <code>{uid}</code> እዩ።\n/myid ስደድ። ዋናኡ እዚ ID ኣብ ADMIN_IDS ኣእትዩ እንደገና ክሰድድ ኣለዎ።",
        "myid": "🆔 ID Telegramኻ: <code>{uid}</code>\nስም ተጠቃሚ: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>ካብ ኢንተርነት ድምጽታት ድለ</b>\n\nኣብ <b>ዝኾነ ቻት</b> ጽሓፍ:\n<code>@{bot} ins: laugh</code>\nድሕሪኡ ንምስዳድ ድምጺ ጠውቕ።\n\n• ብዘይ መእተዊ = መጀመርታ ድምጽታት ቦት፣ ድሕሪኡ ኢንተርነት: <code>@{bot} laugh</code>\n• <code>ins:</code> = ኢንተርነት ጥራይ (internet)\n• <code>web:</code> እውን ይሰርሕ: <code>@{bot} web: bruh</code>\n\nኣብዚ እውን <code>/internet bruh</code> ክትሰድድ ትኽእል።\n\nድምጽታት ኢንተርነት ካብ internet ይመጹ — ኣብዚ ቦት ኣይዕቀቡን።",
        "internet_none": "🌍 ን <b>{query}</b> ድምጺ ኢንተርነት ኣይተረኽበን። ካልእ ቃል ፈትን።",
        "internet_failed": "🌍 ምድላይ ኢንተርነት ሕጂ ኣይሰርሐን። ድሕሪ ሓደ ደቒቕ እንደገና ፈትን።",
        "internet_hint_title": "🌍 ድሕሪ ins: ቃል ጽሓፍ",
        "internet_hint": "ኣብነት: @{bot} ins: laugh — internet ይደሊ",
        "internet_no_title": "🌍 ድምጺ ኢንተርነት የለን",
        "internet_no_desc": "ካልእ ቃል ፈትን",
        "internet_fail_title": "🌍 ምድላይ ኢንተርነት ኣይሰርሐን",
        "internet_fail_desc": "ሳይት ቀስ ኢሉ — ድሕሪ ደቒቕ ፈትን",
        "inline_hint_title": "🔍 ንምድላይ ቃል ጽሓፍ",
        "inline_hint_desc": "ኣብነት: @{bot} laugh — ቦት + ኢንተርነት",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — ዳሽቦርድ (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — ስታቲስቲክስ\n/broadcast &lt;ጽሑፍ&gt; — ንኹሎም ስደድ\n/ban &lt;user_id&gt; — ክልክል\n/unban &lt;user_id&gt; — ክልከላ ኣልዕል\n/userinfo &lt;user_id&gt; — ዝርዝር\n/allsounds — ዝርዝር፣ ዝኾነ ኣጥፍእ",
        "help": "❓ <b>ከመይ ትጥቀም</b>\n\n1️⃣ ኣብ <b>ዝኾነ ቻት</b> <code>@{bot}</code> + ቃል ጽሓፍ፣ ንኣብነት <code>@{bot} laugh</code>\n2️⃣ ንምስዳድ ድምጺ ጠውቕ።\n3️⃣ ድምጽታት ቦት መጀመርታ፣ ኢንተርነት ድሕሪኡ። ባዶ = ፍሉጣት። <code>ins: laugh</code> = ኢንተርነት ጥራይ።\n\n<b>ትእዛዛት</b>\n/add — ድምጺ ወስኽ\n/internet — 🌍 internet ድለ\n/mysounds — ድምጽታትካ\n/popular — ዝበዝሐ ዝጥቀም\n/myid — IDይ\n/language — 🌐 ቋንቋ ምረጽ\n/cancel — ኣቁም\n\n🌍 ነፍሲ ወከፍ ድምጺ <b>ንህዝቢ ክፉት</b> እዩ። ምድምሳስ ዝኸኣል ዝሰደደ ወይ Admin ጥራይ።\n\nደረት: ድምጺ/ኦድዮ/ቪድዮ፣ ዝለዓለ 20 MB፣ 60 ሰከንድ። ቪድዮ ኦድዮ ይኸውን።",
    },
    "so": {
        "welcome": "👋 Ku soo dhawoow <b>Voice Fun</b>! 🔊🎉\nSawirka codkaaga chat kasta — raadi codad meme oo qosol leh oo meel walba u dir.\n\n1️⃣ Chat kasta qor <code>@{bot} laugh</code> oo taabo cod.\n🌍 Codadka internet-kuna si toos ah ayay u yimaadaan.\n➕ Codkaaga, audio ama video ku dar (video-gu si toos ah audio ayuu noqdaa).\n🌍 Dhammaan codadku waa dadweyne — qof walba cod walba wuu isticmaali karaa.\n\n👇 Badhamada hoose: ➕ Cod ku dar · 🎧 Codadkayga · 🔥 Caanka ah · 🌍 Codadka internet-ka · ❓ Caawimo · 🌐 Luuqad",
        "add": "➕ Cod ku dar", "mine": "🎧 Codadkayga", "popular": "🔥 Caanka ah",
        "help_btn": "❓ Caawimo", "lang_btn": "🌐 Luuqad", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Dooro luuqaddaada:</b>",
        "internet_btn": "🌍 Codadka internet-ka",
        "error": "⚠️ Waxbaa qaldamay. Dir /start oo isku day mar kale.",
        "inline_off": "⚠️ <b>Inline mode waa damay</b> — raadinta chat-yada kale ma shaqeyn doonto ilaa milkiiluhu @BotFather ku shido /setinline.",
        "ask_title": "✏️ Dir <b>cinwaanka</b> codkaaga (tusaale <i>funny laugh</i>).\nDir /cancel si aad u joojiso.",
        "ask_tags": "🏷️ Hadda dir <b>tags</b> kooma kala soocay (tusaale <i>laugh, funny, meme</i>).\nAma dir <code>-</code> tags la'aan.",
        "ask_media": "🎙️ Hadda dir <b>cod, audio ama video</b> (ugu badnaan 20 MB, 60 ilbiriqsi). Video-ga audio ayaa loo beddelaa.",
        "converting": "⏳ Video-ga audio loo beddelayaa…",
        "convert_failed": "⚠️ Video-gaas audio looma beddeli karin. Dir cod/audio ama video kale. Waxba lama kaydin.",
        "saved": "✅ Waa la kaydiyay — <b>dadweyne u furan!</b>\nChat kasta qor:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Waa la joojiyay.",
        "too_big": "⚠️ Aad buu u weyn yahay. Ugu badnaan 20 MB iyo 60 ilbiriqsi. Dir mid yar ama /cancel.",
        "bad_media": "⚠️ Dir fayl cod, audio ama video. Ama /cancel.",
        "title_long": "⚠️ Cinwaanku aad buu u dheer yahay (ugu badnaan 64 xaraf). Isku day mar kale.",
        "no_mine": "🎧 Weli cod ma lihid.\n\nTaabo <b>➕ Cod ku dar</b>, magac sii, dir cod/audio/video. Kadib chat kasta qor <code>@{bot} magac</code>.",
        "my_list": "🎧 <b>Codadkaaga</b> (🌍 dadweyne) — ▶️ ciyaar, 🗑️ tirtir:",
        "deleted": "🗑️ Waa la tirtiray.",
        "not_yours": "Codkaasi kaaga ma aha.",
        "popular_list": "🔥 <b>Codadka dadweyne ee caanka ah</b> — qof walba:",
        "no_popular": "🔥 Weli cod ma jiro.\n\nNoqo kii ugu horreeyay: taabo <b>➕ Cod ku dar</b> oo soo geli cod qosol leh.",
        "lang_set": "Luuqad: Soomaali 🇸🇴",
        "banned": "🚫 Bot-kan waa lagaa mamnuucay.",
        "not_admin": "⛔ Admin oo keliya.\nID-gaaga Telegram waa <code>{uid}</code>.\nDir /myid. Milkiiluhu waa inuu ID-gan geliyaa ADMIN_IDS oo dib u deploy-gareeyaa.",
        "myid": "🆔 ID-gaaga Telegram: <code>{uid}</code>\nMagaca isticmaale: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Internet-ka codad ka raadi</b>\n\n<b>Chat kasta</b> qor:\n<code>@{bot} ins: laugh</code>\nkadib taabo cod si aad u dirto.\n\n• Horgale la'aan = codadka bot-ka marka hore, kadib internet: <code>@{bot} laugh</code>\n• <code>ins:</code> = internet oo keliya (internet)\n• <code>web:</code> sidoo kale wuu shaqeeyaa: <code>@{bot} web: bruh</code>\n\nHalkan waxaad kaloo diri kartaa <code>/internet bruh</code>.\n\nCodadka internet-ku internet ayay ka yimaadaan — bot-kan laguma kaydiyo.",
        "internet_none": "🌍 Cod internet ah oo <b>{query}</b> ah lama helin. Eray kale isku day.",
        "internet_failed": "🌍 Raadinta internet-ku hadda way fashilantay. Daqiiqad kadib isku day.",
        "internet_hint_title": "🌍 Eray qor ins: kadib",
        "internet_hint": "Tusaale: @{bot} ins: laugh — internet raadiyaa",
        "internet_no_title": "🌍 Cod internet ah ma jiro",
        "internet_no_desc": "Eray kale isku day",
        "internet_fail_title": "🌍 Raadinta internet-ku way fashilantay",
        "internet_fail_desc": "Site-ku waa gaabis — daqiiqad kadib isku day",
        "inline_hint_title": "🔍 Eray qor si aad u raadiso",
        "inline_hint_desc": "Tusaale: @{bot} laugh — bot + internet",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — dashboard (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — tirakoob\n/broadcast &lt;qoraal&gt; — dhammaan u dir\n/ban &lt;user_id&gt; — mamnuuc\n/unban &lt;user_id&gt; — mamnuuca ka qaad\n/userinfo &lt;user_id&gt; — faahfaahin\n/allsounds — liiska, mid kasta tirtir",
        "help": "❓ <b>Sida loo isticmaalo</b>\n\n1️⃣ <b>Chat kasta</b> qor <code>@{bot}</code> + eray, tusaale <code>@{bot} laugh</code>\n2️⃣ Taabo cod si aad u dirto.\n3️⃣ Codadka bot-ka marka hore, internet kadib. Madhan = caanka. <code>ins: laugh</code> = internet oo keliya.\n\n<b>Amarrada</b>\n/add — cod ku dar\n/internet — 🌍 internet raadi\n/mysounds — codadkaaga\n/popular — kuwa ugu isticmaal badan\n/myid — ID-gayga\n/language — 🌐 luuqad dooro\n/cancel — jooji\n\n🌍 Cod kasta waa <b>dadweyne</b>. Tirtiri karaa soo-geliyaha ama Admin oo keliya.\n\nXad: cod/audio/video, ugu badnaan 20 MB, 60 ilbiriqsi. Video audio ayuu noqdaa.",
    },
    "de": {
        "welcome": "👋 Willkommen bei <b>Voice Fun</b>! 🔊🎉\nDein Soundboard in jedem Chat — finde lustige Meme-Sounds und sende sie überallhin.\n\n1️⃣ Schreibe in jedem Chat <code>@{bot} laugh</code> und tippe auf einen Sound.\n🌍 Internet-Sounds erscheinen automatisch.\n➕ Füge deine Stimme, Audio oder Video hinzu (Video wird automatisch zu Audio).\n🌍 Alle Sounds sind öffentlich — jeder kann jeden Sound nutzen.\n\n👇 Buttons unten: ➕ Sound hinzufügen · 🎧 Meine Sounds · 🔥 Beliebt · 🌍 Internet-Sounds · ❓ Hilfe · 🌐 Sprache",
        "add": "➕ Sound hinzufügen", "mine": "🎧 Meine Sounds", "popular": "🔥 Beliebt",
        "help_btn": "❓ Hilfe", "lang_btn": "🌐 Sprache", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Wähle deine Sprache:</b>",
        "internet_btn": "🌍 Internet-Sounds",
        "error": "⚠️ Etwas ist schiefgelaufen. Sende /start und versuche es erneut.",
        "inline_off": "⚠️ <b>Inline-Modus ist aus</b> — Suche in anderen Chats geht nicht, bis der Besitzer ihn in @BotFather mit /setinline einschaltet.",
        "ask_title": "✏️ Sende den <b>Titel</b> deines Sounds (z. B. <i>funny laugh</i>).\nSende /cancel zum Stoppen.",
        "ask_tags": "🏷️ Sende jetzt <b>Tags</b> mit Kommas getrennt (z. B. <i>laugh, funny, meme</i>).\nOder <code>-</code> ohne Tags.",
        "ask_media": "🎙️ Sende jetzt <b>Sprache, Audio oder Video</b> (max. 20 MB, 60 Sekunden). Videos werden zu Audio.",
        "converting": "⏳ Video wird zu Audio umgewandelt…",
        "convert_failed": "⚠️ Dieses Video konnte nicht zu Audio werden. Sende Sprache/Audio oder ein anderes Video. Nichts gespeichert.",
        "saved": "✅ Gespeichert — <b>öffentlich für alle!</b>\nIn jedem Chat schreibe:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Abgebrochen.",
        "too_big": "⚠️ Zu groß. Max. 20 MB und 60 Sekunden. Sende kleiner oder /cancel.",
        "bad_media": "⚠️ Sende eine Sprach-, Audio- oder Videodatei. Oder /cancel.",
        "title_long": "⚠️ Titel zu lang (max. 64 Zeichen). Versuche es erneut.",
        "no_mine": "🎧 Du hast noch keine Sounds.\n\nTippe <b>➕ Sound hinzufügen</b>, gib einen Namen und sende Sprache/Audio/Video. Dann schreibe <code>@{bot} Name</code> in jedem Chat.",
        "my_list": "🎧 <b>Deine Sounds</b> (🌍 öffentlich) — ▶️ spielen, 🗑️ löschen:",
        "deleted": "🗑️ Gelöscht.",
        "not_yours": "Dieser Sound gehört dir nicht.",
        "popular_list": "🔥 <b>Beliebte öffentliche Sounds</b> — von allen:",
        "no_popular": "🔥 Noch keine Sounds.\n\nSei der Erste: Tippe <b>➕ Sound hinzufügen</b> und lade einen lustigen Sound hoch.",
        "lang_set": "Sprache: Deutsch 🇩🇪",
        "banned": "🚫 Du bist bei diesem Bot gesperrt.",
        "not_admin": "⛔ Nur Admin.\nDeine Telegram-ID ist <code>{uid}</code>.\nSende /myid. Der Besitzer muss diese ID in ADMIN_IDS eintragen und neu deployen.",
        "myid": "🆔 Deine Telegram-ID: <code>{uid}</code>\nBenutzername: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Sounds aus dem Internet suchen</b>\n\nIn <b>jedem Chat</b> schreibe:\n<code>@{bot} ins: laugh</code>\ndann tippe einen Sound zum Senden.\n\n• Ohne Präfix = öffentliche Bot-Sounds zuerst, dann Internet: <code>@{bot} laugh</code>\n• <code>ins:</code> = nur Internet (internet)\n• <code>web:</code> geht auch: <code>@{bot} web: bruh</code>\n\nHier kannst du auch <code>/internet bruh</code> senden.\n\nInternet-Sounds kommen von internet — sie werden hier nicht gespeichert.",
        "internet_none": "🌍 Keine Internet-Sounds für <b>{query}</b>. Versuche ein anderes Wort.",
        "internet_failed": "🌍 Internet-Suche ist gerade fehlgeschlagen. Versuche es in einer Minute.",
        "internet_hint_title": "🌍 Schreibe ein Wort nach ins:",
        "internet_hint": "Beispiel: @{bot} ins: laugh — sucht internet",
        "internet_no_title": "🌍 Keine Internet-Sounds",
        "internet_no_desc": "Versuche ein anderes Wort",
        "internet_fail_title": "🌍 Internet-Suche fehlgeschlagen",
        "internet_fail_desc": "Seite langsam — versuche es in einer Minute",
        "inline_hint_title": "🔍 Schreibe ein Wort zum Suchen",
        "inline_hint_desc": "Beispiel: @{bot} laugh — Bot + Internet",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — Dashboard (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — Statistik\n/broadcast &lt;Text&gt; — an alle senden\n/ban &lt;user_id&gt; — sperren\n/unban &lt;user_id&gt; — entsperren\n/userinfo &lt;user_id&gt; — Details\n/allsounds — Liste, jeden löschen",
        "help": "❓ <b>So geht's</b>\n\n1️⃣ In <b>jedem Chat</b> schreibe <code>@{bot}</code> + Wort, z. B. <code>@{bot} laugh</code>\n2️⃣ Tippe einen Sound zum Senden.\n3️⃣ Bot-Sounds zuerst, Internet danach. Leer = beliebt. <code>ins: laugh</code> = nur Internet.\n\n<b>Befehle</b>\n/add — Sound hinzufügen\n/internet — 🌍 internet suchen\n/mysounds — deine Sounds\n/popular — meistgenutzt\n/myid — meine ID\n/language — 🌐 Sprache wählen\n/cancel — stoppen\n\n🌍 Jeder Sound ist <b>öffentlich</b>. Löschen kann nur der Uploader oder Admin.\n\nLimits: Sprache/Audio/Video, max. 20 MB, 60 Sekunden. Video wird Audio.",
    },
    "tr": {
        "welcome": "👋 <b>Voice Fun</b>'a hoş geldin! 🔊🎉\nHer sohbette ses panon — komik meme sesleri bul ve her yere gönder.\n\n1️⃣ Herhangi bir sohbette <code>@{bot} laugh</code> yaz ve bir sese dokun.\n🌍 İnternet sesleri de otomatik gelir.\n➕ Sesini, ses dosyanı veya videonu ekle (video otomatik sese dönüşür).\n🌍 Tüm sesler herkese açık — herkes her sesi kullanabilir.\n\n👇 Aşağıdaki düğmeler: ➕ Ses ekle · 🎧 Seslerim · 🔥 Popüler · 🌍 İnternet sesleri · ❓ Yardım · 🌐 Dil",
        "add": "➕ Ses ekle", "mine": "🎧 Seslerim", "popular": "🔥 Popüler",
        "help_btn": "❓ Yardım", "lang_btn": "🌐 Dil", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Dilini seç:</b>",
        "internet_btn": "🌍 İnternet sesleri",
        "error": "⚠️ Bir şeyler ters gitti. /start gönderip tekrar dene.",
        "inline_off": "⚠️ <b>Inline modu kapalı</b> — sahibi @BotFather'da /setinline ile açana kadar başka sohbetlerde arama çalışmaz.",
        "ask_title": "✏️ Sesinin <b>başlığını</b> gönder (örn. <i>funny laugh</i>).\nDurdurmak için /cancel gönder.",
        "ask_tags": "🏷️ Şimdi virgülle ayrılmış <b>etiketler</b> gönder (örn. <i>laugh, funny, meme</i>).\nVeya etiketsiz <code>-</code> gönder.",
        "ask_media": "🎙️ Şimdi <b>ses, audio veya video</b> gönder (en fazla 20 MB, 60 saniye). Videolar audio'ya çevrilir.",
        "converting": "⏳ Video audio'ya çevriliyor…",
        "convert_failed": "⚠️ Bu video audio'ya çevrilemedi. Ses/audio veya başka video gönder. Hiçbir şey kaydedilmedi.",
        "saved": "✅ Kaydedildi — <b>herkese açık!</b>\nHer sohbette yaz:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ İptal edildi.",
        "too_big": "⚠️ Çok büyük. En fazla 20 MB ve 60 saniye. Küçük gönder veya /cancel.",
        "bad_media": "⚠️ Ses, audio veya video dosyası gönder. Veya /cancel.",
        "title_long": "⚠️ Başlık çok uzun (en fazla 64 karakter). Tekrar dene.",
        "no_mine": "🎧 Henüz sesin yok.\n\n<b>➕ Ses ekle</b>'ye dokun, isim ver, ses/audio/video gönder. Sonra her sohbette <code>@{bot} isim</code> yaz.",
        "my_list": "🎧 <b>Seslerin</b> (🌍 herkese açık) — ▶️ oynat, 🗑️ sil:",
        "deleted": "🗑️ Silindi.",
        "not_yours": "Bu ses senin değil.",
        "popular_list": "🔥 <b>Popüler herkese açık sesler</b> — herkesten:",
        "no_popular": "🔥 Henüz ses yok.\n\nİlk sen ol: <b>➕ Ses ekle</b>'ye dokunup komik bir ses yükle.",
        "lang_set": "Dil: Türkçe 🇹🇷",
        "banned": "🚫 Bu botta yasaklandın.",
        "not_admin": "⛔ Sadece Admin.\nTelegram ID'n <code>{uid}</code>.\n/myid gönder. Sahibi bu ID'yi ADMIN_IDS'e koyup yeniden deploy etmeli.",
        "myid": "🆔 Telegram ID'n: <code>{uid}</code>\nKullanıcı adı: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>İnternetten ses ara</b>\n\n<b>Her sohbette</b> yaz:\n<code>@{bot} ins: laugh</code>\nsonra göndermek için sese dokun.\n\n• Öneksiz = önce botun herkese açık sesleri, sonra internet: <code>@{bot} laugh</code>\n• <code>ins:</code> = sadece internet (internet)\n• <code>web:</code> de çalışır: <code>@{bot} web: bruh</code>\n\nBurada <code>/internet bruh</code> da gönderebilirsin.\n\nİnternet sesleri internet'dan gelir — bu botta kaydedilmez.",
        "internet_none": "🌍 <b>{query}</b> için internet sesi bulunamadı. Başka kelime dene.",
        "internet_failed": "🌍 İnternet araması şimdi başarısız oldu. Bir dakika sonra dene.",
        "internet_hint_title": "🌍 ins: sonrasına kelime yaz",
        "internet_hint": "Örnek: @{bot} ins: laugh — internet arar",
        "internet_no_title": "🌍 İnternet sesi yok",
        "internet_no_desc": "Başka kelime dene",
        "internet_fail_title": "🌍 İnternet araması başarısız",
        "internet_fail_desc": "Site yavaş — bir dakika sonra dene",
        "inline_hint_title": "🔍 Aramak için kelime yaz",
        "inline_hint_desc": "Örnek: @{bot} laugh — bot + internet",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — panel (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — istatistik\n/broadcast &lt;metin&gt; — herkese gönder\n/ban &lt;user_id&gt; — yasakla\n/unban &lt;user_id&gt; — yasağı kaldır\n/userinfo &lt;user_id&gt; — detaylar\n/allsounds — liste, herhangi birini sil",
        "help": "❓ <b>Nasıl kullanılır</b>\n\n1️⃣ <b>Her sohbette</b> <code>@{bot}</code> + kelime yaz, örn. <code>@{bot} laugh</code>\n2️⃣ Göndermek için sese dokun.\n3️⃣ Bot sesleri önce, internet sonra. Boş = popüler. <code>ins: laugh</code> = sadece internet.\n\n<b>Komutlar</b>\n/add — ses ekle\n/internet — 🌍 internet ara\n/mysounds — seslerin\n/popular — en çok kullanılanlar\n/myid — ID'm\n/language — 🌐 dil seç\n/cancel — durdur\n\n🌍 Her ses <b>herkese açık</b>. Silebilen yükleyen veya Admin.\n\nSınır: ses/audio/video, en fazla 20 MB, 60 saniye. Video audio olur.",
    },
    "sw": {
        "welcome": "👋 Karibu <b>Voice Fun</b>! 🔊🎉\nBodi yako ya sauti katika kila gumzo — tafuta sauti za meme za kuchekesha na uzitume popote.\n\n1️⃣ Katika gumzo lolote andika <code>@{bot} laugh</code> kisha gusa sauti.\n🌍 Sauti za interneti pia huja zenyewe.\n➕ Ongeza sauti yako, audio au video (video hubadilika kuwa audio yenyewe).\n🌍 Sauti zote ni za umma — kila mtu anaweza kutumia kila sauti.\n\n👇 Vitufe hapa chini: ➕ Ongeza sauti · 🎧 Sauti zangu · 🔥 Maarufu · 🌍 Sauti za interneti · ❓ Msaada · 🌐 Lugha",
        "add": "➕ Ongeza sauti", "mine": "🎧 Sauti zangu", "popular": "🔥 Maarufu",
        "help_btn": "❓ Msaada", "lang_btn": "🌐 Lugha", "admin_btn": "🛠 Admin",
        "choose_language": "🌐 <b>Chagua lugha yako:</b>",
        "internet_btn": "🌍 Sauti za interneti",
        "error": "⚠️ Kitu kimeharibika. Tuma /start na ujaribu tena.",
        "inline_off": "⚠️ <b>Inline mode imezimwa</b> — kutafuta katika gumzo nyingine hakutafanya kazi hadi mmiliki aiwashe @BotFather kwa /setinline.",
        "ask_title": "✏️ Tuma <b>kichwa</b> cha sauti yako (mfano <i>funny laugh</i>).\nTuma /cancel kusimamisha.",
        "ask_tags": "🏷️ Sasa tuma <b>vitambulisho</b> vilivyotenganishwa kwa koma (mfano <i>laugh, funny, meme</i>).\nAu tuma <code>-</code> bila vitambulisho.",
        "ask_media": "🎙️ Sasa tuma <b>sauti, audio au video</b> (kiwango cha juu 20 MB, sekunde 60). Video hubadilishwa kuwa audio.",
        "converting": "⏳ Video inabadilishwa kuwa audio…",
        "convert_failed": "⚠️ Video hiyo haikuweza kubadilishwa kuwa audio. Tuma sauti/audio au video nyingine. Hakuna kilichohifadhiwa.",
        "saved": "✅ Imehifadhiwa — <b>ya umma kwa wote!</b>\nKatika gumzo lolote andika:\n<code>@{bot} {title}</code>",
        "cancelled": "❌ Imeghairiwa.",
        "too_big": "⚠️ Kubwa sana. Kiwango cha juu 20 MB na sekunde 60. Tuma ndogo au /cancel.",
        "bad_media": "⚠️ Tuma faili ya sauti, audio au video. Au /cancel.",
        "title_long": "⚠️ Kichwa kirefu sana (kiwango cha juu herufi 64). Jaribu tena.",
        "no_mine": "🎧 Bado huna sauti.\n\nGusa <b>➕ Ongeza sauti</b>, ipe jina, tuma sauti/audio/video. Kisha andika <code>@{bot} jina</code> katika gumzo lolote.",
        "my_list": "🎧 <b>Sauti zako</b> (🌍 za umma) — ▶️ cheza, 🗑️ futa:",
        "deleted": "🗑️ Imefutwa.",
        "not_yours": "Sauti hiyo si yako.",
        "popular_list": "🔥 <b>Sauti maarufu za umma</b> — kutoka kwa wote:",
        "no_popular": "🔥 Bado hakuna sauti.\n\nKuwa wa kwanza: gusa <b>➕ Ongeza sauti</b> na upakie sauti ya kuchekesha.",
        "lang_set": "Lugha: Kiswahili 🇰🇪",
        "banned": "🚫 Umepigwa marufuku katika boti hii.",
        "not_admin": "⛔ Admin pekee.\nID yako ya Telegram ni <code>{uid}</code>.\nTuma /myid. Mmiliki lazima aweke ID hii katika ADMIN_IDS na a-deploy tena.",
        "myid": "🆔 ID yako ya Telegram: <code>{uid}</code>\nJina la mtumiaji: {username}\nAdmin: {admin}",
        "internet_help": "🌍 <b>Tafuta sauti kutoka internetini</b>\n\nKatika <b>gumzo lolote</b> andika:\n<code>@{bot} ins: laugh</code>\nkisha gusa sauti kuituma.\n\n• Bila kiambishi = sauti za umma za boti kwanza, kisha interneti: <code>@{bot} laugh</code>\n• <code>ins:</code> = interneti pekee (internet)\n• <code>web:</code> pia inafanya kazi: <code>@{bot} web: bruh</code>\n\nHapa pia unaweza kutuma <code>/internet bruh</code>.\n\nSauti za interneti hutoka internet — hazihifadhiwi katika boti hii.",
        "internet_none": "🌍 Hakuna sauti za interneti za <b>{query}</b>. Jaribu neno lingine.",
        "internet_failed": "🌍 Utafutaji wa interneti umeshindwa sasa. Jaribu baada ya dakika moja.",
        "internet_hint_title": "🌍 Andika neno baada ya ins:",
        "internet_hint": "Mfano: @{bot} ins: laugh — hutafuta internet",
        "internet_no_title": "🌍 Hakuna sauti za interneti",
        "internet_no_desc": "Jaribu neno lingine",
        "internet_fail_title": "🌍 Utafutaji wa interneti umeshindwa",
        "internet_fail_desc": "Tovuti ni polepole — jaribu baada ya dakika",
        "inline_hint_title": "🔍 Andika neno kutafuta",
        "inline_hint_desc": "Mfano: @{bot} laugh — boti + interneti",
        "admin_help": "\n\n👑 <b>Admin</b>\n/admin — dashibodi (Stats, Users, Sounds, Top, Recent, Broadcast, Ban/Unban)\n/stats — takwimu\n/broadcast &lt;maandishi&gt; — tuma kwa wote\n/ban &lt;user_id&gt; — piga marufuku\n/unban &lt;user_id&gt; — ondoa marufuku\n/userinfo &lt;user_id&gt; — maelezo\n/allsounds — orodha, futa yoyote",
        "help": "❓ <b>Jinsi ya kutumia</b>\n\n1️⃣ Katika <b>gumzo lolote</b> andika <code>@{bot}</code> + neno, mfano <code>@{bot} laugh</code>\n2️⃣ Gusa sauti kuituma.\n3️⃣ Sauti za boti kwanza, interneti baadaye. Tupu = maarufu. <code>ins: laugh</code> = interneti pekee.\n\n<b>Amri</b>\n/add — ongeza sauti\n/internet — 🌍 tafuta internet\n/mysounds — sauti zako\n/popular — zinazotumika zaidi\n/myid — ID yangu\n/language — 🌐 chagua lugha\n/cancel — simamisha\n\n🌍 Kila sauti ni ya <b>umma</b>. Kufuta ni mpakiaji au Admin pekee.\n\nVikomo: sauti/audio/video, kiwango cha juu 20 MB, sekunde 60. Video huwa audio.",
    },
})


def t(lang: str, key: str, **kw) -> str:
    """UI string in `lang`; missing language/key falls back to English."""
    code = normalize_lang(lang)
    template = TEXT.get(code, {}).get(key, TEXT["en"][key])
    return template.format(**kw)


def button_texts(key: str) -> set:
    """Reply-keyboard label for `key` in every language (so buttons keep
    working after the user switches language)."""
    return {TEXT[code][key] for code in LANGUAGE_CODES if key in TEXT.get(code, {})}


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
            CREATE TABLE IF NOT EXISTS voice_cache(
                source_key TEXT PRIMARY KEY,
                voice_file_id TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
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
    return normalize_lang(row["lang"]) if row else "en"


def set_lang(user_id: int, lang: str) -> None:
    lang = normalize_lang(lang)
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
    # New users start in their Telegram app language when we support it
    # (am, om, zh, hi, es, fr, ar, bn, pt, ru, ur, ti, so, de, tr, sw...);
    # anything else falls back to English. Existing users keep their pick
    # (lang is not in the ON CONFLICT update below).
    lang = normalize_lang(language_code)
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
        "-codec:a", "libmp3lame", "-q:a", "4", "-map_metadata", "-1",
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


def storage_chat_id():
    raw=(os.getenv("VOICE_STORAGE_CHAT_ID") or "").strip()
    if raw.lstrip("-").isdigit(): return int(raw)
    ids=[i for i in sorted(ADMIN_IDS) if i!=BOT_ID]
    return ids[0] if ids else None

async def convert_to_voice_ogg(src: Path, dst: Path) -> bool:
    """Any audio/video -> OGG/Opus voice, ALL metadata stripped.
    Voice messages show only waveform+duration: no title/performer."""
    ffmpeg=shutil.which("ffmpeg")
    if not ffmpeg: return False
    proc=await asyncio.create_subprocess_exec(
        ffmpeg,"-y","-i",str(src),"-vn","-codec:a","libopus","-b:a","48k",
        "-ar","48000","-ac","1","-map_metadata","-1",str(dst),
        stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
    try: _o,err=await asyncio.wait_for(proc.communicate(),timeout=120)
    except asyncio.TimeoutError:
        proc.kill(); return False
    ok=proc.returncode==0 and dst.exists() and dst.stat().st_size>0
    if not ok: log.error("voice convert failed: %s",(err or b"")[-300:].decode("utf-8","replace"))
    return ok

async def _upload_voice(bot, ogg: Path):
    """Upload ogg as voice to storage chat, delete msg, return file_id."""
    chat=storage_chat_id()
    if not chat: return None
    sent=await bot.send_voice(chat,FSInputFile(ogg,filename="voice.ogg"),
                              disable_notification=True)
    fid=sent.voice.file_id if sent.voice else None
    try: await bot.delete_message(chat,sent.message_id)
    except Exception: pass
    return fid

_voice_locks={}
async def ensure_voice_file_id(bot, source_key: str, fetcher):
    """Cached voice file_id for source; fetcher(src_path) downloads source."""
    with db() as c:
        row=c.execute("SELECT voice_file_id FROM voice_cache WHERE source_key=?",(source_key,)).fetchone()
    if row: return row["voice_file_id"]
    lock=_voice_locks.setdefault(source_key,asyncio.Lock())
    async with lock:
        with db() as c:
            row=c.execute("SELECT voice_file_id FROM voice_cache WHERE source_key=?",(source_key,)).fetchone()
        if row: return row["voice_file_id"]
        try:
            with tempfile.TemporaryDirectory() as td:
                src=Path(td)/"input"; dst=Path(td)/"voice.ogg"
                await fetcher(src)
                if not await convert_to_voice_ogg(src,dst): return None
                fid=await _upload_voice(bot,dst)
        except Exception:
            log.exception("ensure voice failed %s",source_key[:80]); return None
        if fid:
            with db() as c:
                c.execute("INSERT OR REPLACE INTO voice_cache VALUES(?,?,?)",(source_key,fid,int(time.time())))
        return fid

async def ensure_local_voice(bot,row):
    if row["file_type"]=="voice": return row["file_id"]
    async def fetch(src): await bot.download(row["file_id"],destination=src)
    fid=await ensure_voice_file_id(bot,f"local:{row['id']}:{row['file_id']}",fetch)
    if fid:
        with db() as c:
            c.execute("UPDATE sounds SET file_id=?,file_type='voice' WHERE id=?",(fid,row["id"]))
    return fid

def _fetch_url_bytes(url):
    req=urllib.request.Request(url,headers={"User-Agent":MYINSTANTS_USER_AGENT})
    with urllib.request.urlopen(req,timeout=15) as r: return r.read(20_000_000)

async def ensure_internet_voice(bot,r):
    async def fetch(src):
        src.write_bytes(await asyncio.to_thread(_fetch_url_bytes,r["url"]))
    return await ensure_voice_file_id(bot,f"url:{r['url']}",fetch)

async def _resolve_voice_ids(coros, max_new=20):
    """Run conversion coros concurrently (semaphore), None on failure."""
    sem=asyncio.Semaphore(8)
    async def run(c):
        async with sem:
            try: return await c
            except Exception: return None
    return await asyncio.gather(*(run(c) for c in coros))


async def save_media_sound(message: Message, title: str, tags: str,
                           media, kind: str) -> bool:
    """Save as VOICE only (waveform, no title/performer text ever).
    Voice uploads stored as-is; audio/video/document converted to
    OGG/Opus with metadata stripped, uploaded once for a voice file_id."""
    lang = get_lang(message.from_user.id)
    if kind == "voice":
        add_sound(message.from_user.id, title, tags, media.file_id, "voice")
        return True
    status = await message.answer(t(lang, "converting"))
    try:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "input"; dst = Path(td) / "voice.ogg"
            await message.bot.download(media.file_id, destination=src)
            if not await convert_to_voice_ogg(src, dst):
                await status.edit_text(t(lang, "convert_failed")); return False
            duration = await probe_duration(dst)
            if duration is not None and duration > MAX_SECONDS + 2:
                await status.edit_text(t(lang, "too_big")); return False
            fid = await _upload_voice(message.bot, dst)
            if not fid:  # no storage chat: visible voice to uploader (no text)
                sent = await message.answer_voice(FSInputFile(dst, filename="voice.ogg"))
                fid = sent.voice.file_id if sent.voice else None
            if not fid:
                await status.edit_text(t(lang, "convert_failed")); return False
            add_sound(message.from_user.id, title, tags, fid, "voice")
    except Exception:
        log.exception("voice conversion failed")
        try: await status.edit_text(t(lang, "convert_failed"))
        except Exception: pass
        return False
    try: await status.delete()
    except Exception: pass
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


def language_picker_kb(current: str) -> InlineKeyboardMarkup:
    """Flag + native-name buttons, 2 per row; ✅ marks the current pick."""
    rows, row = [], []
    for code, flag, name in LANGUAGES:
        mark = "✅ " if code == current else ""
        row.append(InlineKeyboardButton(
            text=f"{mark}{flag} {name}", callback_data=f"lang:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("language"))
async def language_cmd(message: Message):
    track_user(message.from_user)
    uid = message.from_user.id
    lang = get_lang(uid)
    await message.answer(t(lang, "choose_language"),
                         reply_markup=language_picker_kb(lang),
                         parse_mode="HTML")


@router.callback_query(F.data.startswith("lang:"))
async def language_cb(cb: CallbackQuery):
    code = normalize_lang((cb.data or "").split(":", 1)[1]
                          if ":" in (cb.data or "") else "")
    track_user(cb.from_user)
    set_lang(cb.from_user.id, code)
    await cb.answer(t(code, "lang_set"))
    try:
        await cb.message.edit_text(t(code, "choose_language"),
                                   reply_markup=language_picker_kb(code),
                                   parse_mode="HTML")
    except Exception:
        pass
    await cb.message.answer(
        t(code, "lang_set"),
        reply_markup=main_keyboard(code, is_admin(cb.from_user.id)))


@router.message(Command("cancel"), StateFilter("*"))
async def cancel_cmd(message: Message, state: FSMContext):
    await state.clear()
    lang = get_lang(message.from_user.id)
    await message.answer(t(lang, "cancelled"),
                         reply_markup=main_keyboard(lang, is_admin(message.from_user.id)))


# buttons (label in any UI language accepted)
@router.message(F.text.in_(button_texts("add")))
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
    # Only the voice waveform: convert legacy audio/video rows first.
    fid = await ensure_local_voice(message.bot, row)
    if fid:
        await message.answer_voice(fid)
    else:
        log.error("send_sound: voice conversion failed id=%s", row["id"])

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


@router.message(F.text.in_(button_texts("mine")))
@router.message(Command("mysounds"))
async def my_sounds(message: Message):
    track_user(message.from_user)
    text, kb = my_sounds_page(message.from_user.id,
                              get_lang(message.from_user.id))
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(F.text.in_(button_texts("popular")))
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


@router.message(F.text.in_(button_texts("help_btn")))
async def help_btn(message: Message):
    await help_cmd(message)


@router.message(F.text.in_(button_texts("lang_btn")))
async def lang_btn(message: Message):
    await language_cmd(message)


@router.message(F.text.in_(button_texts("admin_btn")))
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


def clean_internet_title(title: str) -> str:
    """Strip source/domain text: 'Bruh (internet)' -> 'Bruh'."""
    t = html.unescape(title or "").strip()
    t = re.sub(r"\(\s*(?:www\.)?[\w-]+\.(?:com|net|org|io|co)\s*\)", "", t, flags=re.I)
    t = re.sub(r"\b(?:www\.)?myinstants\.com\b", "", t, flags=re.I)
    t = re.sub(r"\s*[-|]\s*$", "", t)
    t = " ".join(t.split()).strip(" -|")
    return (t or "Internet sound")[:64]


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
        out.append({"title": clean_internet_title(title), "url": url})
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


def _is_ethiopian_query(term: str) -> bool:
    t = (term or "").lower()
    return any(k in t for k in ETHIOPIAN_TERMS)


def _is_meme_query(term: str) -> bool:
    t = (term or "").strip().lower()
    return t in MEME_TERMS or _is_ethiopian_query(t)


async def search_curated_memes(limit: int = INLINE_TOTAL_LIMIT,
                               ethiopian_only: bool = False):
    """Ethiopian/Amharic viral memes first, then worldwide viral memes.
    Each result tagged kind='ethiopian'|'world'. Failures skipped."""
    shelves = [("ethiopian", ETHIOPIAN_MEME_QUERIES)]
    if not ethiopian_only:
        shelves.append(("world", WORLD_MEME_QUERIES))
    out, seen = [], set()
    for kind, queries in shelves:
        batches = await asyncio.gather(
            *(search_myinstants(q, limit=20) for q in queries),
            return_exceptions=True)
        # round-robin so one query does not fill the whole shelf
        for i in range(20):
            for batch in batches:
                if isinstance(batch, Exception) or i >= len(batch):
                    continue
                r = batch[i]
                if r["url"] in seen:
                    continue
                seen.add(r["url"])
                out.append({**r, "title": clean_internet_title(r["title"]),
                            "kind": kind})
                if len(out) >= limit:
                    return out
    return out


async def search_internet_smart(term: str, limit: int = INLINE_TOTAL_LIMIT):
    """Meme/Ethiopian/Amharic terms -> curated shelves; else plain search.
    Ethiopian results first, worldwide viral after."""
    if _is_meme_query(term):
        curated = await search_curated_memes(
            limit=limit, ethiopian_only=False)
        # 'motta'/'tiktok' direct search returns wrong (Ed Motta etc.);
        # curated Ethiopian TikTok shelf only for those.
        if _is_ethiopian_query(term) and not any(
                k in term.lower() for k in ("motta", "ሞታ")):
            try:
                direct = await search_myinstants(term, limit=limit)
            except Exception:
                direct = []
            seen = {r["url"] for r in direct}
            merged = [{**r, "kind": "ethiopian",
                       "title": clean_internet_title(r["title"])}
                      for r in direct]
            merged += [r for r in curated if r["url"] not in seen]
            return merged[:limit]
        return curated
    return await search_myinstants(term, limit=limit)


def _internet_article(rid: str, title: str, desc: str, text: str):
    return InlineQueryResultArticle(
        id=rid, title=title, description=desc,
        input_message_content=InputTextMessageContent(message_text=text))


def _norm_title(title: str) -> str:
    """Title key for deduping local vs internet results."""
    return re.sub(r"[^0-9a-z]+", " ", (title or "").lower()).strip()


def _local_inline_result(r, voice_file_id):
    # CachedVoice only: sent message is waveform, title only in picker.
    return InlineQueryResultCachedVoice(
        id=str(r["id"]), voice_file_id=voice_file_id, title=r["title"])

def _internet_inline_result(r, i: int, voice_file_id):
    return InlineQueryResultCachedVoice(
        id=f"ins:{i}", voice_file_id=voice_file_id,
        title=clean_internet_title(r["title"]))

async def _local_results(bot, rows):
    fids = await _resolve_voice_ids([ensure_local_voice(bot, r) for r in rows])
    return [_local_inline_result(r, f) for r, f in zip(rows, fids) if f]

async def _internet_results(bot, found, start=0):
    fids = await _resolve_voice_ids(
        [ensure_internet_voice(bot, r) for r in found])
    return [_internet_inline_result(r, start + i, f)
            for i, (r, f) in enumerate(zip(found, fids)) if f]

async def _inline_internet(query: InlineQuery, term: str, lang: str):
    if not term:
        await query.answer(
            [_internet_article("ins:hint", t(lang, "internet_hint_title"),
                               t(lang, "internet_hint", bot=BOT_USERNAME),
                               t(lang, "internet_hint", bot=BOT_USERNAME))],
            cache_time=5, is_personal=True)
        return
    try:
        found = await search_internet_smart(term)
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
    results = await _internet_results(query.bot, found[:INLINE_TOTAL_LIMIT])
    await query.answer(
        results, cache_time=0, is_personal=True,
        button=InlineQueryResultsButton(text="➕ Add a sound",
                                        start_parameter="add"))


@router.message(F.text.in_(button_texts("internet_btn")))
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
        found = await search_internet_smart(term, limit=5)
    except Exception:
        log.exception("myinstants search failed for %r", term)
        await message.answer(t(lang, "internet_failed"), parse_mode="HTML")
        return
    if not found:
        await message.answer(
            t(lang, "internet_none", query=html.escape(term)),
            parse_mode="HTML")
        return
    for r in found:  # voice waveform only, never audio title/performer
        fid = await ensure_internet_voice(message.bot, r)
        if fid:
            try: await message.answer_voice(fid)
            except TelegramAPIError: log.exception("voice send failed")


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
        # Empty search: popular local sounds, then Ethiopian/Amharic
        # viral memes, then worldwide viral memes.
        rows = search_sounds("", limit=INLINE_TOTAL_LIMIT)
        results = await _local_results(query.bot, rows)
        seen_titles = {_norm_title(r["title"]) for r in rows}
        if len(results) < INLINE_TOTAL_LIMIT:
            try:
                memes = await search_curated_memes(limit=INLINE_TOTAL_LIMIT)
            except Exception:
                log.exception("curated meme search failed")
                memes = []
            memes = [m for m in memes
                     if _norm_title(m["title"]) not in seen_titles]
            results += await _internet_results(
                query.bot, memes[:INLINE_TOTAL_LIMIT - len(results)],
                start=len(results))
        if not results:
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
    results = await _local_results(query.bot, rows)
    seen_titles = {_norm_title(r["title"]) for r in rows}
    found = []
    internet_failed = False
    if len(results) < INLINE_TOTAL_LIMIT:
        try:
            found = await search_internet_smart(text, limit=INLINE_TOTAL_LIMIT)
        except Exception:
            # Local results still show; failure only matters if we have
            # nothing at all to show.
            log.exception("myinstants search failed for %r", text)
            internet_failed = True
    seen_urls, picked = set(), []
    for r in found:
        if len(results) + len(picked) >= INLINE_TOTAL_LIMIT:
            break
        key = _norm_title(r["title"])
        if r["url"] in seen_urls or (key and key in seen_titles):
            continue
        seen_urls.add(r["url"])
        if key: seen_titles.add(key)
        picked.append(r)
    results += await _internet_results(query.bot, picked, start=len(results))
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


async def warm_voice_cache(bot):
    """Background: convert legacy local audio/video + meme shelf to
    cached voice so inline answers are instant and text-free."""
    try:
        with db() as c:
            rows = c.execute("SELECT * FROM sounds WHERE file_type<>'voice'").fetchall()
        await _resolve_voice_ids([ensure_local_voice(bot, r) for r in rows])
        memes = await search_curated_memes(limit=INLINE_TOTAL_LIMIT)
        await _resolve_voice_ids([ensure_internet_voice(bot, r) for r in memes])
        log.info("voice cache warm: %d local converted", len(rows))
    except Exception:
        log.exception("warm_voice_cache failed")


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
            BotCommand(command="language", description="🌐 Language / ቋንቋ / Afaan"),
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
    asyncio.create_task(warm_voice_cache(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
