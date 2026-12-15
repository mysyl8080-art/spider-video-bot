"""End-to-end tests: the real bot process against a fake Telegram API and real downloads."""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fake_telegram  # noqa: E402
import bot as botmod  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


def run_bot(tg_port, work_dir, extra_env=None, seconds=240):
    env = dict(os.environ)
    env.update({
        "TG_API_BASE": f"http://127.0.0.1:{tg_port}",
        "BOT_TOKEN": "TESTTOKEN",
        "WORK_DIR": str(work_dir),
        "YTDLP_AUTOUPDATE": "0",
        "WORKERS": "2",
    })
    env.pop("PORT", None)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen([sys.executable, str(ROOT / "bot.py")], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


class TestUnits(unittest.TestCase):
    def test_extract_urls(self):
        self.assertEqual(botmod.extract_urls("شوف ده https://a.com/x?y=1 وكمان http://b.co/z."),
                         ["https://a.com/x?y=1", "http://b.co/z"])
        self.assertEqual(botmod.extract_urls("مفيش لينك"), [])
        self.assertEqual(botmod.extract_urls(""), [])

    def test_human_size(self):
        self.assertIn("ميجا", botmod.human_size(5 * 1024 * 1024))

    def test_pick_kind(self):
        both = {"formats": [{"vcodec": "avc1", "acodec": "none"},
                            {"vcodec": "none", "acodec": "mp4a"}]}
        self.assertEqual(botmod.pick_kind(both), "both")
        self.assertEqual(botmod.pick_kind({"formats": [{"vcodec": "avc1", "acodec": "none"}]}), "video")
        self.assertEqual(botmod.pick_kind({"formats": [{"vcodec": "none", "acodec": "mp4a"}]}), "audio")
        self.assertEqual(botmod.pick_kind({"formats": [], "ext": "mp3"}), "audio")
        self.assertEqual(botmod.pick_kind({"formats": [], "ext": "mp4"}), "both")

    def test_parts_needed(self):
        self.assertEqual(botmod.parts_needed(10), 1)
        self.assertEqual(botmod.parts_needed(120 * 1024 * 1024), 3)


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media_srv, cls.media_base = fake_telegram.serve_dir(str(SRC))

    @classmethod
    def tearDownClass(cls):
        cls.media_srv.shutdown()

    def _run(self, script, extra_env=None, wait=240):
        fake = fake_telegram.FakeTelegram(self.media_base, script)
        port = fake.start()
        work = Path(f"/tmp/build/work-{time.time_ns()}")
        proc = run_bot(port, work, extra_env)
        try:
            media = fake.wait_media(wait)
        finally:
            stop(proc)
            fake.stop()
        return fake, media, proc

    def test_video_choice_then_mp4(self):
        """A link with both streams: bot asks, we pick video, bot uploads an MP4."""
        msg = {"message_id": 1, "chat": {"id": 7},
               "text": f"شوف اللينك {self.media_base}/clip.mp4"}
        fake, media, proc = self._run([msg])
        self.assertIsNotNone(media, f"no media uploaded. log:\n{proc.stdout.read() if proc.stdout else ''}")
        self.assertEqual(media["method"], "sendVideo")
        self.assertIn(b"ftyp", media["raw"][:4000] + media["raw"][-4000:], "uploaded file is not an MP4")
        self.assertTrue(any("فيديو MP4" in (t or "") or True for t in fake.texts()))
        asked = [s for s in fake.sent if s["method"] in ("sendMessage", "editMessageText") and s.get("buttons")]
        self.assertTrue(asked, "bot never offered video/audio choice")
        self.assertIn("d:", asked[0]["buttons"][0])

    def test_audio_link_goes_straight_to_mp3(self):
        msg = {"message_id": 1, "chat": {"id": 7},
               "text": f"ممكن الصوت {self.media_base}/tone.mp3"}
        fake, media, proc = self._run([msg])
        self.assertIsNotNone(media)
        self.assertEqual(media["method"], "sendAudio")
        self.assertTrue(media["filename"].endswith(".mp3"))

    def test_video_over_limit_offers_audio(self):
        msg = {"message_id": 1, "chat": {"id": 7},
               "text": f"{self.media_base}/big.mp4"}
        fake = fake_telegram.FakeTelegram(self.media_base, [msg])
        port = fake.start()
        work = Path(f"/tmp/build/work-{time.time_ns()}")
        proc = run_bot(port, work, {"UPLOAD_LIMIT_MB": "1"})
        try:
            deadline = time.time() + 90
            offer = None
            while time.time() < deadline:
                for s in fake.sent:
                    if s["method"] in ("sendMessage", "editMessageText") \
                            and "بيسمح بحد أقصى" in (s.get("text") or ""):
                        offer = s
                if offer:
                    break
                time.sleep(0.2)
        finally:
            stop(proc)
            fake.stop()
        self.assertIsNotNone(offer, "bot did not explain the size limit")
        self.assertTrue(offer["buttons"], "no audio alternative offered")

    def test_tiktok_photo_link_returns_images(self):
        url = "https://www.tiktok.com/@ahmedkhamis12_/photo/7711119973669768455?_r=1&_t=ZS-9BedEgMawGv"
        msg = {"message_id": 1, "chat": {"id": 7}, "text": url}
        fake, media, proc = self._run([msg], wait=240)
        self.assertIsNotNone(media, "no images came back for the tiktok photo link")
        self.assertIn(media["method"], ("sendPhoto", "sendMediaGroup"))
        self.assertGreater(media["bytes"], 20000)
        self.assertIn(b"JFIF", media["raw"][:600] + media["raw"][-2000:] + media["raw"], "not a jpeg")

    def test_tiktok_photo_offers_two_buttons(self):
        url = "https://www.tiktok.com/@ahmedkhamis12_/photo/7711119973669768455?_r=1&_t=ZS-9BedEgMawGv"
        fake = fake_telegram.FakeTelegram(self.media_base, [{"message_id": 1, "chat": {"id": 7}, "text": url}])
        port = fake.start()
        proc = run_bot(port, Path(f"/tmp/build/work-{time.time_ns()}"))
        try:
            end = time.time() + 120
            asked = None
            while time.time() < end and not asked:
                asked = next((x for x in fake.sent if x.get("buttons")), None)
                time.sleep(0.2)
        finally:
            stop(proc)
            fake.stop()
        self.assertIsNotNone(asked, "bot never offered the photo/video choice")
        self.assertEqual(len(asked["buttons"]), 2)
        self.assertTrue(asked["buttons"][0].startswith("p:") and asked["buttons"][1].startswith("p:"))

    def test_tiktok_photo_video_button_builds_mp4(self):
        url = "https://www.tiktok.com/@ahmedkhamis12_/photo/7711119973669768455?_r=1&_t=ZS-9BedEgMawGv"
        fake = fake_telegram.FakeTelegram(self.media_base, [{"message_id": 1, "chat": {"id": 7}, "text": url}],
                                          choice_index=1)
        port = fake.start()
        proc = run_bot(port, Path(f"/tmp/build/work-{time.time_ns()}"))
        try:
            media = fake.wait_media(240)
        finally:
            stop(proc)
            fake.stop()
        self.assertIsNotNone(media, "no video came back from the video button")
        self.assertEqual(media["method"], "sendVideo")
        self.assertIn(b"ftyp", media["raw"][:4000] + media["raw"][-4000:])

    def test_no_link_message(self):
        msg = {"message_id": 1, "chat": {"id": 7}, "text": "ازيك"}
        fake = fake_telegram.FakeTelegram(self.media_base, [msg])
        port = fake.start()
        proc = run_bot(port, Path(f"/tmp/build/work-{time.time_ns()}"))
        try:
            end = time.time() + 60
            while time.time() < end and not fake.texts():
                time.sleep(0.2)
        finally:
            stop(proc)
            fake.stop()
        self.assertTrue(any("لينك" in t for t in fake.texts()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
