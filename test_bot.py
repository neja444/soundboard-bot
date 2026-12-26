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


def msg(**kw):
    base = dict(voice=None, audio=None, video=None, video_note=None,
                animation=None, document=None, caption=None)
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

    def test_video_saved_as_audio_not_video(self):
        with tempfile.TemporaryDirectory() as td:
            sample = Path(td) / "in.mp4"
            self._sample_mp4(sample)
            uploaded = {}

            class FakeBot:
                async def download(self, file_id, destination):
                    shutil.copy(sample, destination)

            class FakeMessage:
                from_user = SimpleNamespace(id=444)
                bot = FakeBot()

                async def answer(self, text, **kw):
                    return SimpleNamespace(
                        edit_text=lambda t: asyncio.sleep(0),
                        delete=lambda: asyncio.sleep(0))

                async def answer_audio(self, file, **kw):
                    uploaded["path"] = file.path
                    uploaded["exists"] = Path(file.path).exists()
                    uploaded["suffix"] = Path(file.path).suffix
                    return SimpleNamespace(audio=media(file_id="mp3fid"))

            ok = asyncio.run(bot.save_media_sound(
                FakeMessage(), "meme sound", "meme",
                media(file_id="videofid"), "video"))
            self.assertTrue(ok)
            self.assertTrue(uploaded["exists"])
            self.assertEqual(uploaded["suffix"], ".mp3")
            rows = bot.search_sounds("meme sound")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["file_type"], "audio")
            self.assertEqual(rows[0]["file_id"], "mp3fid")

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
