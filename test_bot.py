"""Local tests: python -m unittest test_bot -v  (needs aiogram + ffmpeg)."""
import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_tmp = tempfile.mkdtemp()
os.environ["DB_PATH"] = str(Path(_tmp) / "test.db")
os.environ["ADMIN_IDS"] = "111,9000490956"  # 9000490956 = bot's own ID case
os.environ["ADMIN_CLAIM_CODE"] = "test-claim-secret"

import bot  # noqa: E402

bot.init_db()
bot.BOT_ID = 9000490956
# Voice conversion needs Telegram upload; stub it in tests: every sound
# resolves to a cached voice file_id (production converts to OGG/Opus).
async def _fake_local_voice(_bot, row):
    return row["file_id"] if row["file_type"] == "voice" else f"voice:{row['id']}"
async def _fake_internet_voice(_bot, r):
    return "voice:" + r["url"].rsplit("/", 1)[-1]
bot.ensure_local_voice = _fake_local_voice
bot.ensure_internet_voice = _fake_internet_voice


def msg(**kw):
    base = dict(voice=None, audio=None, video=None, video_note=None,
                animation=None, document=None, caption=None, sticker=None)
    base.update(kw)
    return SimpleNamespace(**base)


def media(file_id="fid", size=1000, duration=5, **kw):
    return SimpleNamespace(file_id=file_id, file_size=size,
                           duration=duration, **kw)


class AdminTests(unittest.TestCase):
    def test_bot_own_id_is_not_admin(self):
        self.assertFalse(bot.is_admin(9000490956))

    def test_listed_person_is_admin_random_is_not(self):
        self.assertTrue(bot.is_admin(111))
        self.assertFalse(bot.is_admin(222))

    def test_claim_requires_secret(self):
        self.assertFalse(bot.claim_admin(333, "wrong"))
        self.assertFalse(bot.is_admin(333))
        self.assertTrue(bot.claim_admin(333, "test-claim-secret"))
        self.assertTrue(bot.is_admin(333))

    def test_not_admin_text_shows_id(self):
        self.assertIn("222", bot.not_admin_text(222))


class ExtractTests(unittest.TestCase):
    def test_all_media_kinds(self):
        self.assertEqual(bot.extract_media(msg(voice=media()))[1], "voice")
        self.assertEqual(bot.extract_media(msg(audio=media()))[1], "audio")
        self.assertEqual(bot.extract_media(msg(video=media()))[1], "video")
        self.assertEqual(bot.extract_media(msg(video_note=media()))[1], "video")
        self.assertEqual(bot.extract_media(msg(animation=media()))[1], "video")
        doc = media(mime_type="video/mp4", file_name="x.mp4")
        self.assertEqual(bot.extract_media(msg(document=doc))[1], "video")
        doc = media(mime_type="audio/mpeg", file_name="x.mp3")
        self.assertEqual(bot.extract_media(msg(document=doc))[1], "audio")
        doc = media(mime_type="application/pdf", file_name="x.pdf")
        self.assertEqual(bot.extract_media(msg(document=doc)), (None, None))

    def test_too_big(self):
        self.assertTrue(bot.media_too_big(media(size=bot.MAX_BYTES + 1)))
        self.assertTrue(bot.media_too_big(media(duration=61)))
        self.assertFalse(bot.media_too_big(media()))


class SaveAndSearchTests(unittest.TestCase):
    def test_audio_saved_and_searchable(self):
        bot.add_sound(111, "funny laugh", "meme, laugh", "fid1", "audio")
        self.assertEqual(len(bot.search_sounds("laugh")), 1)
        self.assertEqual(len(bot.search_sounds("funny meme")), 1)
        self.assertEqual(len(bot.search_sounds("nope")), 0)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not available")
class VideoConversionTests(unittest.TestCase):
    def _sample_mp4(self, path):
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             "testsrc=duration=1:size=64x64:rate=5",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
             "-shortest", "-c:v", "libx264", "-c:a", "aac", str(path)],
            check=True, capture_output=True)

    def test_convert_function(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "in.mp4", Path(td) / "out.mp3"
            self._sample_mp4(src)
            ok = asyncio.run(bot.convert_video_to_mp3(src, dst))
            self.assertTrue(ok)
            self.assertGreater(dst.stat().st_size, 0)

    def test_video_saved_as_voice_not_video(self):
        with tempfile.TemporaryDirectory() as td:
            sample = Path(td) / "in.mp4"
            self._sample_mp4(sample)
            uploaded = {}

            class FakeBot:
                async def download(self, file_id, destination):
                    shutil.copy(sample, destination)
                async def send_voice(self, chat, file, **kw):
                    uploaded["exists"] = Path(file.path).exists()
                    uploaded["suffix"] = Path(file.path).suffix
                    return SimpleNamespace(voice=media(file_id="voicefid"),
                                           message_id=1)
                async def delete_message(self, chat, mid):
                    pass

            class FakeMessage:
                from_user = SimpleNamespace(id=444)
                bot = FakeBot()

                async def answer(self, text, **kw):
                    return SimpleNamespace(
                        edit_text=lambda t: asyncio.sleep(0),
                        delete=lambda: asyncio.sleep(0))

                async def answer_voice(self, file, **kw):
                    uploaded["path"] = file.path
                    uploaded["exists"] = Path(file.path).exists()
                    uploaded["suffix"] = Path(file.path).suffix
                    return SimpleNamespace(voice=media(file_id="voicefid"))

            ok = asyncio.run(bot.save_media_sound(
                FakeMessage(), "meme sound", "meme",
                media(file_id="videofid"), "video"))
            self.assertTrue(ok)
            self.assertTrue(uploaded["exists"])
            self.assertEqual(uploaded["suffix"], ".ogg")
            rows = bot.search_sounds("meme sound")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["file_type"], "voice")
            self.assertEqual(rows[0]["file_id"], "voicefid")

    def test_video_without_audio_track_not_saved(self):
        with tempfile.TemporaryDirectory() as td:
            sample = Path(td) / "silent.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-f", "lavfi", "-i",
                 "testsrc=duration=1:size=64x64:rate=5",
                 "-c:v", "libx264", str(sample)],
                check=True, capture_output=True)

            class FakeBot:
                async def download(self, file_id, destination):
                    shutil.copy(sample, destination)

            class FakeMessage:
                from_user = SimpleNamespace(id=555)
                bot = FakeBot()

                async def answer(self, text, **kw):
                    async def _edit(t):
                        FakeMessage.edited = t
                    return SimpleNamespace(edit_text=_edit,
                                           delete=lambda: asyncio.sleep(0))

            ok = asyncio.run(bot.save_media_sound(
                FakeMessage(), "silent vid", "",
                media(file_id="silentfid"), "video"))
            self.assertFalse(ok)
            self.assertEqual(len(bot.search_sounds("silent vid")), 0)


if __name__ == "__main__":
    unittest.main()


class AdminButtonTests(unittest.TestCase):
    def test_neja_is_admin_from_admin_ids_file(self):
        # admin_ids.txt in repo must contain Neja, not the bot's own ID.
        self.assertTrue(bot.is_admin(1965849484))

    def test_admin_button_only_for_admins(self):
        def texts(kb):
            return [b.text for row in kb.keyboard for b in row]
        self.assertIn("🛠 Admin", texts(bot.main_keyboard("en", admin=True)))
        self.assertNotIn("🛠 Admin", texts(bot.main_keyboard("en", admin=False)))
        self.assertIn("🛠 Admin", texts(bot.main_keyboard("am", admin=True)))

    def test_admin_dashboard_opens_for_neja(self):
        sent = {}

        class FakeState:
            async def clear(self):
                sent["cleared"] = True

        class FakeMessage:
            from_user = SimpleNamespace(id=1965849484, username="neja",
                                        first_name="Neja", language_code="en")

            async def answer(self, text, **kw):
                sent["text"] = text
                sent["kb"] = kw.get("reply_markup")

        asyncio.run(bot.admin_dashboard(FakeMessage(), FakeState()))
        self.assertIn("Admin dashboard", sent["text"])
        datas = [b.callback_data for row in sent["kb"].inline_keyboard
                 for b in row]
        self.assertIn("adm:stats", datas)
        self.assertIn("adm:broadcast", datas)

    def test_admin_dashboard_denied_for_random(self):
        sent = {}

        class FakeState:
            async def clear(self):
                pass

        class FakeMessage:
            from_user = SimpleNamespace(id=999888777, username=None,
                                        first_name="X", language_code="en")

            async def answer(self, text, **kw):
                sent["text"] = text

        asyncio.run(bot.admin_dashboard(FakeMessage(), FakeState()))
        self.assertIn("999888777", sent["text"])


class FlowFixTests(unittest.TestCase):
    def test_db_path_volume_and_explicit(self):
        self.assertEqual(
            str(bot.resolve_db_path({"RAILWAY_VOLUME_MOUNT_PATH": "/data"})),
            "/data/sounds.db")
        self.assertEqual(
            str(bot.resolve_db_path({"DB_PATH": "/x/y.db",
                                     "RAILWAY_VOLUME_MOUNT_PATH": "/data"})),
            "/x/y.db")

    def test_safe_filename(self):
        self.assertEqual(bot.safe_filename("a/b<c>:d"), "abcd.mp3")
        self.assertEqual(bot.safe_filename(""), "sound.mp3")

    def test_video_sticker_extracted(self):
        st = media(is_video=True, is_animated=False)
        m = msg(sticker=st)
        self.assertEqual(bot.extract_media(m)[1], "video")

    def test_empty_states_point_to_add(self):
        text, kb = bot.my_sounds_page(424242, "en")
        self.assertIn("Add sound", text)
        self.assertIn("no sounds yet", bot.t("en", "no_popular").lower()
                      .replace("no sounds yet — the library is empty", "no sounds yet"))

    def test_fallback_never_silent_in_private(self):
        sent = {}

        class FakeState:
            async def get_state(self):
                return None

        class FakeMessage:
            from_user = SimpleNamespace(id=1965849484, username="neja",
                                        first_name="Neja", language_code="en")
            chat = SimpleNamespace(type="private")
            text = "hi"

            async def answer(self, text, **kw):
                sent["text"] = text
                sent["kb"] = kw.get("reply_markup")

        asyncio.run(bot.fallback(FakeMessage(), FakeState()))
        self.assertIn("Welcome to", sent["text"])
        self.assertIn("Voice Fun", sent["text"])
        texts = [b.text for row in sent["kb"].keyboard for b in row]
        self.assertIn("🛠 Admin", texts)  # Neja sees admin button


class PublicSoundsTests(unittest.TestCase):
    """Neja's rule: every bot sound must be public for everyone."""

    def test_user_b_inline_finds_user_a_sound(self):
        orig = bot._fetch_myinstants_html
        bot._fetch_myinstants_html = lambda q: "<html>none</html>"
        self.addCleanup(setattr, bot, "_fetch_myinstants_html", orig)
        bot._internet_cache.clear()
        bot.add_sound(1001, "public zebra giggle", "zebra", "fidz", "audio")
        sent = {}

        class FakeInlineQuery:
            from_user = SimpleNamespace(id=2002, username="b",
                                        first_name="B", language_code="en")
            query = "zebra"
            bot = object()

            async def answer(self, results, **kw):
                sent["results"] = results

        asyncio.run(bot._inline_search(FakeInlineQuery()))
        self.assertTrue(any(getattr(r, "voice_file_id", "").startswith("voice:")
                            for r in sent["results"]))
        self.assertTrue(all(not getattr(r, "caption", None) for r in sent["results"]))

    def test_popular_and_search_include_other_users(self):
        bot.add_sound(1001, "public yak sound", "yak", "fidy", "voice")
        self.assertTrue(any(r["title"] == "public yak sound"
                            for r in bot.search_sounds("yak")))
        self.assertTrue(any(r["title"] == "public yak sound"
                            for r in bot.search_sounds("", limit=50)))

    def test_new_sound_row_is_public(self):
        sid = bot.add_sound(1001, "public flag check", "", "fidf", "audio")
        with bot.db() as c:
            row = c.execute("SELECT is_public FROM sounds WHERE id=?",
                            (sid,)).fetchone()
        self.assertEqual(row["is_public"], 1)

    def test_migration_forces_existing_rows_public(self):
        sid = bot.add_sound(1001, "was hidden wombat", "wombat", "fidw",
                            "audio")
        with bot.db() as c:  # simulate a pre-rule private row
            c.execute("UPDATE sounds SET is_public=0 WHERE id=?", (sid,))
        self.assertEqual(len(bot.search_sounds("wombat")), 0)
        bot.init_db()  # migration must flip it back to public
        rows = bot.search_sounds("wombat")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["is_public"], 1)

    def test_ui_text_says_public(self):
        self.assertIn("public", bot.t("en", "welcome", bot="Voice_Funbot"))
        self.assertIn("public", bot.t("en", "saved", bot="Voice_Funbot",
                                      title="x"))
        self.assertIn("public", bot.t("en", "help", bot="Voice_Funbot"))


SAMPLE_MYINSTANTS_HTML = """
<div class="instant">
  <div class="small-button" onclick="play('/media/sounds/bruh.mp3', '#fff')"></div>
  <div class="instant-link link-secondary"><a href="/en/instant/bruh-123/">Bruh Sound</a></div>
</div>
<div class="instant">
  <div class="small-button" onclick="play('/media/sounds/vine-boom.mp3')"></div>
  <div class="instant-link"><a href="/en/instant/vine-boom-456/">Vine &amp; Boom</a></div>
</div>
<div class="instant">
  <div class="small-button" onclick="play('/media/sounds/bruh.mp3')"></div>
  <div class="instant-link"><a href="/en/instant/bruh-dupe/">Dupe</a></div>
</div>
"""


class InternetSearchTests(unittest.TestCase):
    """ins:/web: internet search (myinstants), HTTP mocked — no network."""

    def setUp(self):
        bot._internet_cache.clear()
        self._orig_fetch = bot._fetch_myinstants_html

    def tearDown(self):
        bot._fetch_myinstants_html = self._orig_fetch
        bot._internet_cache.clear()

    def test_parse_prefix(self):
        self.assertEqual(bot.parse_internet_query("ins: laugh"), "laugh")
        self.assertEqual(bot.parse_internet_query("INS:bruh"), "bruh")
        self.assertEqual(bot.parse_internet_query("web: vine boom"), "vine boom")
        self.assertEqual(bot.parse_internet_query("ins:"), "")
        self.assertIsNone(bot.parse_internet_query("laugh"))
        self.assertIsNone(bot.parse_internet_query("inside joke"))

    def test_parse_html_titles_urls_dedupe(self):
        rows = bot.parse_myinstants_html(SAMPLE_MYINSTANTS_HTML)
        self.assertEqual([r["title"] for r in rows],
                         ["Bruh Sound", "Vine & Boom"])
        self.assertEqual(rows[0]["url"],
                         "https://www.myinstants.com/media/sounds/bruh.mp3")
        self.assertTrue(all(r["url"].endswith(".mp3") for r in rows))

    def test_parse_html_filename_fallback_and_junk(self):
        rows = bot.parse_myinstants_html(
            "play('/media/sounds/air-horn.mp3') play('https://evil.example/x.mp3')")
        self.assertEqual(rows, [{"title": "Air Horn", "url":
            "https://www.myinstants.com/media/sounds/air-horn.mp3"}])
        self.assertEqual(bot.parse_myinstants_html("<html>none</html>"), [])

    def test_search_mocked_http_and_cache(self):
        calls = []
        def fake_fetch(q):
            calls.append(q)
            return SAMPLE_MYINSTANTS_HTML
        bot._fetch_myinstants_html = fake_fetch
        rows = asyncio.run(bot.search_myinstants("Bruh"))
        self.assertEqual(len(rows), 2)
        rows2 = asyncio.run(bot.search_myinstants("bruh"))
        self.assertEqual(rows, rows2)
        self.assertEqual(calls, ["bruh"])  # second hit served from cache

    def _inline(self, query_text, uid=2002):
        sent = {}
        class FakeInlineQuery:
            from_user = SimpleNamespace(id=uid, username="b",
                                        first_name="B", language_code="en")
            query = query_text
            bot = object()
            async def answer(self, results, **kw):
                sent["results"] = results
                sent["kw"] = kw
        asyncio.run(bot._inline_search(FakeInlineQuery()))
        return sent

    def test_inline_ins_returns_cached_voice(self):
        bot._fetch_myinstants_html = lambda q: SAMPLE_MYINSTANTS_HTML
        sent = self._inline("ins: bruh")
        self.assertEqual(len(sent["results"]), 2)
        first = sent["results"][0]
        self.assertEqual(type(first).__name__,
                         "InlineQueryResultCachedVoice")
        self.assertEqual(first.voice_file_id, "voice:bruh.mp3")
        self.assertEqual(first.title, "Bruh Sound")
        # web: alias works too
        sent = self._inline("web: bruh")
        self.assertEqual(len(sent["results"]), 2)

    def test_inline_ins_empty_and_no_results_and_failure_graceful(self):
        bot._fetch_myinstants_html = lambda q: SAMPLE_MYINSTANTS_HTML
        sent = self._inline("ins:")
        self.assertIn("ins:", sent["results"][0].title)
        bot._fetch_myinstants_html = lambda q: "<html>no results</html>"
        sent = self._inline("ins: zzzzz")
        self.assertIn("No internet sounds", sent["results"][0].title)
        def boom(q):
            raise OSError("network down")
        bot._fetch_myinstants_html = boom
        sent = self._inline("ins: laugh")
        self.assertIn("failed", sent["results"][0].title.lower())

    def test_internet_command_help_and_search(self):
        bot._fetch_myinstants_html = lambda q: SAMPLE_MYINSTANTS_HTML
        sent = {"audios": []}
        class FakeMessage:
            bot = object()
            from_user = SimpleNamespace(id=2003, username="c",
                                        first_name="C", language_code="en")
            async def answer(self, text, **kw):
                sent["text"] = text
                sent["kb"] = kw.get("reply_markup")
            async def answer_voice(self, url, **kw):
                sent["audios"].append((url, kw))
        asyncio.run(bot.internet_cmd(FakeMessage()))
        self.assertIn("ins:", sent["text"])
        self.assertNotIn("myinstants.com", sent["text"])
        texts = [b.text for row in sent["kb"].keyboard for b in row]
        self.assertIn("🌍 Internet sounds", texts)
        cmd = SimpleNamespace(args="bruh")
        asyncio.run(bot.internet_cmd(FakeMessage(), cmd))
        self.assertEqual(len(sent["audios"]), 2)
        self.assertEqual(sent["audios"][0][0], "voice:bruh.mp3")

    def test_help_text_en_am_mentions_internet(self):
        for lang in ("en", "am"):
            self.assertIn("ins:", bot.t(lang, "help", bot="Voice_Funbot"))
            self.assertIn("ins:", bot.t(lang, "internet_help",
                                        bot="Voice_Funbot"))
            self.assertNotIn("myinstants.com",
                             bot.t(lang, "internet_help", bot="Voice_Funbot"))


class PlainInlineSearchTests(unittest.TestCase):
    """Plain `@Voice_Funbot laugh` (no ins:): local public sounds first,
    then internet results appended, deduped, capped at 50 total.
    HTTP mocked — no network."""

    def setUp(self):
        bot._internet_cache.clear()
        self._orig_fetch = bot._fetch_myinstants_html

    def tearDown(self):
        bot._fetch_myinstants_html = self._orig_fetch
        bot._internet_cache.clear()

    def _inline(self, query_text, uid=2002):
        sent = {}
        class FakeInlineQuery:
            from_user = SimpleNamespace(id=uid, username="b",
                                        first_name="B", language_code="en")
            query = query_text
            bot = object()
            async def answer(self, results, **kw):
                sent["results"] = results
                sent["kw"] = kw
        asyncio.run(bot._inline_search(FakeInlineQuery()))
        return sent

    def test_plain_no_local_shows_internet(self):
        # Neja's case: types "@Voice_Funbot no" / "laugh", nothing uploaded.
        bot._fetch_myinstants_html = lambda q: SAMPLE_MYINSTANTS_HTML
        sent = self._inline("nomatchzzq")
        self.assertEqual(len(sent["results"]), 2)
        self.assertEqual(sent["results"][0].title, "Bruh Sound")
        self.assertTrue(sent["results"][0].voice_file_id == "voice:bruh.mp3")

    def test_plain_local_first_then_internet_deduped(self):
        bot.add_sound(1001, "Bruh Sound", "plainmixzz", "fidpm", "audio")
        bot._fetch_myinstants_html = lambda q: SAMPLE_MYINSTANTS_HTML
        sent = self._inline("plainmixzz")
        results = sent["results"]
        # local first, internet "Bruh Sound" duplicate skipped, Vine appended
        self.assertFalse(getattr(results[0], "caption", None))
        self.assertTrue(results[0].voice_file_id.startswith("voice:"))
        self.assertEqual(len(results), 2)
        self.assertEqual(results[1].title, "Vine & Boom")
        self.assertTrue(results[1].voice_file_id == "voice:vine-boom.mp3")
        ids = [r.id for r in results]
        self.assertEqual(len(ids), len(set(ids)))

    def test_plain_cap_50_local_first(self):
        for i in range(40):
            bot.add_sound(1001, f"cap local {i}", "captestzz",
                          f"fidcap{i}", "audio")
        html = "".join(
            f"<div onclick=\"play('/media/sounds/cap{i}.mp3')\"></div>"
            f"<div class=\"instant-link\"><a href=\"/en/instant/cap{i}/\">"
            f"Cap Internet {i}</a></div>" for i in range(60))
        bot._fetch_myinstants_html = lambda q: html
        sent = self._inline("captestzz")
        results = sent["results"]
        self.assertEqual(len(results), 50)
        self.assertTrue(all(r.voice_file_id.startswith("voice:")
                            for r in results))
        ids = [r.id for r in results]
        self.assertEqual(len(ids), len(set(ids)))

    def test_plain_empty_query_popular_plus_memes(self):
        calls = []
        def fake_fetch(q):
            calls.append(q)
            return SAMPLE_MYINSTANTS_HTML
        bot._fetch_myinstants_html = fake_fetch
        sent = self._inline("")
        results = sent["results"]
        # empty: local popular + Ethiopian memes first, then world viral
        self.assertIn("amharic", calls)
        self.assertIn("vine boom", calls)
        self.assertLessEqual(len(results), 50)
        self.assertTrue(any(r.voice_file_id.startswith("voice:") for r in results))
        self.assertTrue(all("myinstants" not in (getattr(r, "caption", "")
                                                 or "")
                            for r in results))

    def test_plain_internet_failure_local_still_shows(self):
        bot.add_sound(1001, "offline local zz", "offlinezz", "fidof",
                      "audio")
        def boom(q):
            raise OSError("network down")
        bot._fetch_myinstants_html = boom
        sent = self._inline("offlinezz")
        self.assertEqual(len(sent["results"]), 1)
        self.assertFalse(getattr(sent["results"][0], "caption", None))

    def test_plain_nothing_anywhere_not_silent(self):
        bot._fetch_myinstants_html = lambda q: "<html>none</html>"
        sent = self._inline("absentzzq")
        self.assertEqual(len(sent["results"]), 1)
        self.assertIn("No internet sounds", sent["results"][0].title)
        def boom(q):
            raise OSError("network down")
        bot._fetch_myinstants_html = boom
        bot._internet_cache.clear()
        sent = self._inline("absentzzq")
        self.assertIn("failed", sent["results"][0].title.lower())

    def test_ins_stays_internet_only(self):
        bot.add_sound(1001, "local only zz", "insonlyzz", "fidio", "audio")
        bot._fetch_myinstants_html = lambda q: SAMPLE_MYINSTANTS_HTML
        sent = self._inline("ins: insonlyzz")
        self.assertEqual(len(sent["results"]), 2)
        self.assertTrue(all(r.voice_file_id.startswith("voice:")
                            for r in sent["results"]))
        sent = self._inline("web: insonlyzz")
        self.assertTrue(all(r.voice_file_id.startswith("voice:")
                            for r in sent["results"]))


class LanguageTests(unittest.TestCase):
    # Top-10 world languages + Amharic + Afaan Oromo (Ethiopia) required;
    # ti/so/de/tr/sw kept as extras.
    REQUIRED = ["en", "zh", "hi", "es", "fr", "ar", "bn", "pt", "ru",
                "ur", "am", "om"]
    CORE_KEYS = ["welcome", "add", "mine", "popular", "help_btn",
                  "lang_btn", "choose_language", "internet_btn", "error",
                  "ask_title", "ask_tags", "ask_media", "saved",
                  "cancelled", "no_mine", "my_list", "popular_list",
                  "no_popular", "lang_set", "banned", "not_admin", "myid",
                  "internet_help", "help"]

    def test_required_languages_present(self):
        for code in self.REQUIRED:
            self.assertIn(code, bot.LANGUAGE_CODES)
            self.assertIn(code, bot.TEXT)
        for code in ("ti", "so", "de", "tr", "sw"):
            self.assertIn(code, bot.TEXT)

    def test_each_language_has_all_core_keys_and_placeholders(self):
        import re
        for code in bot.LANGUAGE_CODES:
            for key in self.CORE_KEYS:
                self.assertIn(key, bot.TEXT[code], f"{code}:{key}")
                self.assertTrue(bot.TEXT[code][key].strip())
            # every English key translated, same {placeholders}
            self.assertEqual(set(bot.TEXT[code]), set(bot.TEXT["en"]))
            for key, en_text in bot.TEXT["en"].items():
                self.assertEqual(
                    set(re.findall(r"\{(\w+)\}", bot.TEXT[code][key])),
                    set(re.findall(r"\{(\w+)\}", en_text)),
                    f"{code}:{key} placeholders")
            # rendering with placeholders works in every language
            self.assertIn("Voice_Funbot",
                          bot.t(code, "welcome", bot="Voice_Funbot"))
            self.assertIn("42", bot.t(code, "myid", uid=42,
                                      username="@x", admin="no"))

    def test_picker_lists_all_with_flags_native_names(self):
        kb = bot.language_picker_kb("om")
        buttons = [b for row in kb.inline_keyboard for b in row]
        self.assertEqual(len(buttons), len(bot.LANGUAGES))
        self.assertEqual([b.callback_data for b in buttons],
                         [f"lang:{c}" for c in bot.LANGUAGE_CODES])
        labels = {b.callback_data: b.text for b in buttons}
        # Amharic + Afaan Oromo both Ethiopia flag
        self.assertIn("🇪🇹", labels["lang:am"])
        self.assertIn("አማርኛ", labels["lang:am"])
        self.assertIn("🇪🇹", labels["lang:om"])
        self.assertIn("Afaan Oromoo", labels["lang:om"])
        self.assertIn("🇨🇳", labels["lang:zh"])
        self.assertIn("中文", labels["lang:zh"])
        self.assertIn("🇮🇳", labels["lang:hi"])
        self.assertIn("🇵🇰", labels["lang:ur"])
        # every button carries a flag; current pick marked
        for b in buttons:
            self.assertRegex(b.text, r"[\U0001F1E6-\U0001F1FF]{2}")
        self.assertTrue(labels["lang:om"].startswith("✅"))
        self.assertFalse(labels["lang:en"].startswith("✅"))

    def test_set_language_works_and_normalizes(self):
        bot.set_lang(777001, "om")
        self.assertEqual(bot.get_lang(777001), "om")
        bot.set_lang(777001, "zh-hans")
        self.assertEqual(bot.get_lang(777001), "zh")
        bot.set_lang(777001, "pt-BR")
        self.assertEqual(bot.get_lang(777001), "pt")
        bot.set_lang(777001, "xx")  # unknown -> English fallback
        self.assertEqual(bot.get_lang(777001), "en")

    def test_auto_detect_new_user_from_telegram_language(self):
        cases = [(777101, "am", "am"), (777102, "om", "om"),
                 (777103, "zh-hans", "zh"), (777104, "hi", "hi"),
                 (777105, "es-419", "es"), (777106, "ar", "ar"),
                 (777107, "bn", "bn"), (777108, "ur", "ur"),
                 (777109, "ti", "ti"), (777110, "sw", "sw"),
                 (777111, "ja", "en"), (777112, None, "en")]
        for uid, tg_code, expected in cases:
            bot.track_user(SimpleNamespace(
                id=uid, username=None, first_name="T",
                language_code=tg_code))
            self.assertEqual(bot.get_lang(uid), expected,
                             f"{tg_code} -> {expected}")
        # existing user's chosen language is not overwritten by tracking
        bot.set_lang(777101, "fr")
        bot.track_user(SimpleNamespace(
            id=777101, username=None, first_name="T", language_code="am"))
        self.assertEqual(bot.get_lang(777101), "fr")

    def test_missing_key_and_language_fall_back_to_english(self):
        self.assertEqual(bot.t("xx", "welcome", bot="B"),
                         bot.t("en", "welcome", bot="B"))
        saved = bot.TEXT["om"].pop("welcome")
        try:
            self.assertEqual(bot.t("om", "welcome", bot="B"),
                             bot.t("en", "welcome", bot="B"))
        finally:
            bot.TEXT["om"]["welcome"] = saved

    def test_language_callback_sets_language(self):
        answers, sent = [], []

        class FakeMsg:
            async def edit_text(self, text, **kw):
                sent.append(("edit", text))

            async def answer(self, text, **kw):
                sent.append(("answer", text))

        class FakeCb:
            data = "lang:om"
            from_user = SimpleNamespace(id=777201, username=None,
                                        first_name="T", language_code="en")
            message = FakeMsg()

            async def answer(self, text=None, **kw):
                answers.append(text)

        asyncio.run(bot.language_cb(FakeCb()))
        self.assertEqual(bot.get_lang(777201), "om")
        self.assertIn("Afaan Oromoo", answers[0])
        self.assertTrue(any("Afaan Oromoo" in text for _k, text in sent))

    def test_main_keyboard_in_each_language(self):
        for code in bot.LANGUAGE_CODES:
            kb = bot.main_keyboard(code, admin=True)
            texts = [b.text for row in kb.keyboard for b in row]
            self.assertIn(bot.TEXT[code]["add"], texts)
            self.assertIn(bot.TEXT[code]["lang_btn"], texts)
            self.assertIn(bot.TEXT[code]["admin_btn"], texts)
        # button labels from any language are recognized by handlers
        self.assertIn(bot.TEXT["om"]["add"], bot.button_texts("add"))
        self.assertIn(bot.TEXT["zh"]["lang_btn"],
                      bot.button_texts("lang_btn"))

    def test_welcome_text_all_languages(self):
        # /start welcome in every language: friendly Voice Fun greeting,
        # inline example, and a guide naming the real buttons below.
        for code in bot.LANGUAGE_CODES:
            welcome = bot.t(code, "welcome", bot="Voice_Funbot")
            self.assertIn("👋", welcome, code)
            self.assertIn("Voice Fun", welcome, code)
            self.assertIn("@Voice_Funbot laugh", welcome, code)
            self.assertIn("👇", welcome, code)
            for key in ("add", "mine", "popular", "internet_btn",
                        "help_btn", "lang_btn"):
                self.assertIn(bot.TEXT[code][key], welcome,
                              f"{code}:{key} in welcome")
            self.assertLess(len(welcome), 1000, code)  # stays concise
        en = bot.t("en", "welcome", bot="Voice_Funbot")
        for phrase in ("Welcome to", "every chat", "Internet sounds",
                       "automatically", "video → audio", "public"):
            self.assertIn(phrase, en)


class MemeShelfTests(unittest.TestCase):
    def setUp(self):
        bot._internet_cache.clear()
        self._orig = bot._fetch_myinstants_html

    def tearDown(self):
        bot._fetch_myinstants_html = self._orig
        bot._internet_cache.clear()

    def test_clean_title_strips_domain(self):
        self.assertEqual(
            bot.clean_internet_title("Perfect Dark (myinstants.com)"),
            "Perfect Dark")
        self.assertEqual(bot.clean_internet_title("Bruh - myinstants.com"),
                         "Bruh")

    def test_internet_result_no_domain(self):
        # Voice-only: CachedVoice, no caption/performer/audio title.
        r = bot._internet_inline_result(
            {"title": "Bruh (myinstants.com)",
             "url": "https://www.myinstants.com/media/sounds/bruh.mp3"},
            0, "VOICE_FID")
        self.assertEqual(type(r).__name__, "InlineQueryResultCachedVoice")
        self.assertEqual(r.voice_file_id, "VOICE_FID")
        self.assertFalse(getattr(r, "caption", None))
        self.assertNotIn("myinstants", r.title)
        self.assertFalse(hasattr(r, "performer"))

    def test_local_audio_result_is_voice_only(self):
        r = bot._local_inline_result(
            {"id": 7, "title": "Human Crowd", "file_type": "audio",
             "file_id": "OLD_AUDIO"}, "NEW_VOICE")
        self.assertEqual(type(r).__name__, "InlineQueryResultCachedVoice")
        self.assertEqual(r.voice_file_id, "NEW_VOICE")

    def test_meme_query_ethiopian_first_then_world(self):
        def fake(q):
            slug = q.replace(" ", "-")
            return (f"<a onclick=\"play('/media/sounds/{slug}.mp3')\">x</a>"
                    f'<div class="instant-link"><a href="/en/instant/x/">'
                    f"{q} sound (myinstants.com)</a></div>")
        bot._fetch_myinstants_html = fake
        rows = asyncio.run(bot.search_internet_smart("meme", limit=50))
        kinds = [r["kind"] for r in rows]
        self.assertIn("ethiopian", kinds)
        self.assertIn("world", kinds)
        self.assertLess(max(i for i, k in enumerate(kinds)
                            if k == "ethiopian"),
                        min(i for i, k in enumerate(kinds)
                            if k == "world"))
        self.assertTrue(all("myinstants" not in r["title"] for r in rows))

class EthiopianTikTokShelf(unittest.TestCase):
    def test_motta_and_tiktok_queries(self):
        self.assertIn("ethiopian tiktok", bot.ETHIOPIAN_MEME_QUERIES)
        self.assertIn("amharic tiktok", bot.ETHIOPIAN_MEME_QUERIES)
        self.assertTrue(bot._is_ethiopian_query("motta bayes"))
        self.assertTrue(bot._is_meme_query("tiktok"))
