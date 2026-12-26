# 🔊 Telegram Soundboard Bot (like @comsobot)


> 🌍 **All sounds are public.** Every uploaded sound can be searched and sent inline by anyone, whoever uploaded it. There are no private/hidden sounds; only the uploader (or an admin) can delete a sound.
A fun soundboard bot for engaging people: anyone can type `@YourBotName laugh`
in **any chat** and send a sound. Users add their own voice / audio / video
sounds with a title and tags, search them inline, see popular sounds, and
manage (play / delete) their own sounds. UI in **English + አማርኛ**.

Built with **aiogram 3** (stable) + **SQLite** (stores Telegram `file_id`
only — no media files on disk).

## Features

- **Inline mode search** — `@YourBotName <word>` in any chat shows this
  bot's public sounds first (every word must match title or tags), then
  appends internet (myinstants.com) results for the same word, deduped,
  max 50 total — so plain search never comes back empty. Empty search
  shows popular local sounds + a hint.
- **Add sound flow** — `/add` or ➕ button → title → tags → voice/audio/video
  (max **20 MB**, max **60 seconds**). Media can also be sent first: caption
  becomes the title, or the bot asks title/tags after. **Videos, video notes
  and video files are converted to MP3 audio with ffmpeg** before saving
  (like @comsobot), so inline always sends audio/voice. If conversion fails
  (no audio track / ffmpeg missing) nothing is saved and the user is told.
- **My sounds** — `/mysounds`, tap ▶️ to play, 🗑️ to delete (own sounds only).
- **Popular** — `/popular`, ranked by how many times a sound was sent inline.
- **Internet search** — like @comsobot: plain `@Voice_Funbot laugh` already includes internet results after local sounds; `@Voice_Funbot ins: laugh` (alias `web:`) is internet-only, searching **myinstants.com** public sounds and sending the MP3 by URL. `/internet` (🌍 Internet sounds button) explains it; `/internet bruh` sends matches in DM. Internet sounds are streamed from myinstants.com, never downloaded/hosted/saved by this bot. Search uses the public page `https://www.myinstants.com/en/search/?name=<query>` with an 8s timeout (`MYINSTANTS_TIMEOUT`), a bot User-Agent, and a 10-minute in-memory cache. Failures show a graceful retry message inline.
- **Welcome** — `/start` greets the user in their language (all 17):
  what Voice Fun does, inline use (`@Voice_Funbot laugh` in any chat),
  automatic internet sounds, adding voice/audio/video (video → audio),
  all sounds public, and a guide to the buttons below.
- **Help** — `/help`. **Language** — `/language` (or 🌐 button) opens a
  flag picker with **17 UI languages**: top-10 world languages
  🇬🇧 English, 🇨🇳 中文, 🇮🇳 हिन्दी, 🇪🇸 Español, 🇫🇷 Français, 🇸🇦 العربية,
  🇧🇩 বাংলা, 🇵🇹 Português, 🇷🇺 Русский, 🇵🇰 اردو — plus 🇪🇹 አማርኛ and
  🇪🇹 Afaan Oromoo (Ethiopia), and 🇪🇹 ትግርኛ, 🇸🇴 Soomaali, 🇩🇪 Deutsch,
  🇹🇷 Türkçe, 🇰🇪 Kiswahili. New users are auto-detected from their
  Telegram app language (`language_code`, e.g. `pt-br` → Português,
  `zh-hans` → 中文); unsupported languages fall back to English.
- `/cancel` stops the add flow at any step.
- **Admin button dashboard** — `/admin` (admins only, see below) opens an
  inline-keyboard panel: **📊 Stats, 👥 Users, 🎵 Sounds, 🔥 Top, 🆕 Recent,
  📣 Broadcast, 🚫 Ban/Unban, 🔄 Refresh, ⬅️ Back**. Users and Sounds are
  paginated (Prev/Next); tapping a user shows their details with a Ban/Unban
  button; Broadcast asks for a message, shows a preview, and only sends after
  you tap ✅. The Stats submenu has a button for each detail: **📈 Joined &
  Growth** (joined total, today/7d/30d, growth by day for 14 days),
  **🟢 Active** (today/7d/30d), **🔊 Sounds & Uses** (uploaded total and
  windows, total uses), **🔥 Top Sounds**, **🏆 Top Uploaders**,
  **🌐 Language** (Telegram `language_code` breakdown — Telegram does not give
  a user's country, so this is a language proxy only, labelled as such in the
  bot), and **🆕 Recent Joins**. All old admin commands still work too.
  Users are tracked automatically on `/start` and inline use.

## 1. Create the bot with BotFather

1. Open Telegram, chat with **@BotFather**.
2. Send `/newbot`, choose a display name (e.g. `Dallol Soundboard`) and a
   username ending in `bot` (e.g. `DallolSoundBot`).
3. BotFather gives you a **token**. ⚠️ Keep it secret:
   - Put it **only** in the `.env` file on the machine that runs the bot.
   - **Never** paste the token in chat, in code, or in GitHub.
   - If it ever leaks, send `/revoke` to BotFather and get a new one.

## 2. Enable inline mode (required!)

Still in @BotFather:

1. Send `/setinline`
2. Choose your bot.
3. Send a placeholder text, e.g. `Search sounds...`

Optional but nice:

- `/setdescription` — e.g. `Send fun sounds in any chat! Type @YourBotName + a word.`
- `/setabouttext`, `/setuserpic` — about text and profile photo.
- `/setcommands` — paste:
  ```
  add - Add a new sound / አዲስ ድምፅ ጨምር
  mysounds - My sounds / ድምፆቼ
  popular - Popular sounds / ታዋቂ ድምፆች
  internet - Internet sounds ins: / የኢንተርኔት ድምፆች
  language - 🌐 Language / ቋንቋ / Afaan
  help - Help / እገዛ
  cancel - Cancel / ሰርዝ
  ```
- Also send `/setinlinefeedback` → choose your bot → `Enabled` (this lets the
  bot count how often each sound is sent, so Popular works).

## 3. Run it

```bash
cd telegram-soundboard-bot
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env             # then edit .env: BOT_TOKEN=... and ADMIN_IDS=...
python bot.py
```

The bot uses long polling — no public server / webhook needed. Keep the
process running (e.g. on a small VPS, or with `nohup python bot.py &`,
systemd, pm2, Docker, etc.). Sounds are saved in `sounds.db` (SQLite) next
to `bot.py`; back that file up to keep the library.

## 4. Admin setup (button dashboard, all subscribers & stats)

1. Get your numeric Telegram ID: send **`/myid`** to this bot (or chat with
   **@userinfobot**). ⚠️ It must be **your user ID** — the bot's own ID is
   not a person, is ignored as admin, and is a common copy-paste mistake.
   `/admin` denied replies show your ID. Optional: set `ADMIN_CLAIM_CODE`
   (long secret) in hosting variables, then send `/claimadmin <secret>`
   once; disabled when unset, so random users cannot claim admin.
2. Put admin IDs in `.env` as `ADMIN_IDS=123456789` (several admins:
   comma-separated, e.g. `ADMIN_IDS=123456789,987654321`) **and/or** in
   `admin_ids.txt` next to `bot.py` (one `ADMIN_IDS=id1,id2` line, or bare
   IDs one per line). Both sources are merged. Restart the bot.
3. Open your bot and send `/admin` — the **button dashboard** opens:

| Button | What |
|---|---|
| 📊 Stats | Overview + submenu: 📈 Joined & Growth (joined total, today/7d/30d, growth by day, last 14 days), 🟢 Active (today/7d/30d + most recently active), 🔊 Sounds & Uses (uploaded total + today/7d/30d, uploaders, total uses, by type), 🔥 Top Sounds (top 10), 🏆 Top Uploaders (top 10), 🌐 Language (`language_code` breakdown — a language proxy only; Telegram gives no country), 🆕 Recent Joins (last 10) |
| 👥 Users | Paginated subscriber list (8 per page, Prev/Next). Tap a user → details (name, username, Telegram language, joined/last-seen, sounds + uses) with a 🚫 Ban / ✅ Unban button |
| 🎵 Sounds | Paginated sound list (8 per page, Prev/Next) with ▶️ play and 🗑️ delete-any; deleting refreshes the same page |
| 🔥 Top | Top 5 sounds + top 5 uploaders |
| 🆕 Recent | 5 recent users + 5 recent sounds |
| 📣 Broadcast | Bot asks for the message (text/photo/video/voice — anything), shows a preview with the recipient count, and sends only after you tap **✅ Send broadcast** (❌ Cancel stops it). Reports sent/failed/total |
| 🚫 Ban/Unban | Choose Ban or Unban, then send the user's numeric ID |
| 🔄 Refresh / ⬅️ Back | Reload the current page / go back (Back on the dashboard closes it) |

The old commands still work for admins:

| Command | What |
|---|---|
| `/admin` | Open the button dashboard |
| `/stats` | Full stats text (overview + top + recent) with the Stats buttons |
| `/broadcast <text>` | Send a message to all (non-banned) tracked users; reports sent/failed. Or **reply** to any message (photo/video/voice/text) with `/broadcast` to copy it to everyone |
| `/ban <user_id>` / `/unban <user_id>` | Banned users cannot add sounds or use inline mode |
| `/userinfo <user_id>` | User details with a Ban/Unban button |
| `/allsounds` | Paginated sounds list with ▶️ play and 🗑️ delete-any buttons |
| `/delsound <sound_id>` | Delete any sound by ID (IDs shown in the dashboard) |

Notes: a "subscriber" here = anyone who pressed `/start` or used the bot
inline (tracked automatically, including their Telegram `language_code`).
"Active today" counts from 00:00 UTC; 7d/30d are rolling windows. Broadcast
can only reach users who have started the bot in DM — others count as
failed. Admins cannot be banned. Existing databases are migrated
automatically (the `language_code` column is added on startup).

## 5. Try it

1. Open your bot, tap **Start**, tap **➕ Add sound**, give a title + tags,
   send a voice message.
2. Open any other chat, type `@YourBotName <title word>`, tap the sound. 🎉

## Files

| File | What |
|---|---|
| `bot.py` | The whole bot |
| `requirements.txt` | Python dependencies (aiogram, python-dotenv) |
| `.env.example` | Copy to `.env`, put token + ADMIN_IDS there — never commit `.env` |
| `admin_ids.txt` | Optional extra admin IDs (merged with `ADMIN_IDS` in `.env`) |
| `sounds.db` | Created automatically (SQLite: users + sounds) |

## Notes

- This is an original clone of the *idea* of @comsobot — your own name,
  sounds and users. Don't copy their branding or sound library.
- Inline results use cached `file_id`s, so sending is instant and free.
- Video notes (round videos), animations and video/audio documents are
  accepted; videos are converted to MP3 audio (ffmpeg required — on
  Railway/Nixpacks `nixpacks.toml` installs it).
- **Railway persistence (IMPORTANT):** the container filesystem is
  ephemeral. Attach a Volume (mount e.g. `/data`) — the bot then uses it
  automatically via `RAILWAY_VOLUME_MOUNT_PATH` (or set
  `DB_PATH=/data/sounds.db`). Without a Volume, sounds/users/claimed
  admins are wiped on every redeploy and the bot looks empty/broken.
- **Inline mode must be ON in @BotFather** (`/setinline` + placeholder,
  `/setinlinefeedback` → Enabled), otherwise typing `@Voice_Funbot word`
  in other chats shows nothing. The bot checks this at startup, logs an
  error, and shows a warning in the admin dashboard if it is off.
- Admins see a **🛠 Admin** button on the main keyboard (only admins);
  `/admin` also works. Only ONE instance may poll with the token — a
  second running copy causes conflicts and missing/random replies.
