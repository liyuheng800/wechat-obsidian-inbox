"""离线媒体链路。不用真实语音、微信、外部模型。"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from domains.local_media import LocalMedia


class MediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.work = self.home / "scratch"
        self.audio = self.home / "clip.wav"
        with wave.open(str(self.audio), "wb") as dst:
            dst.setparams((1, 2, 16000, 0, "NONE", "none"))
            dst.writeframes(b"\x00\x00" * 16000)
        self.model = self.home / "fake.bin"
        self.model.write_bytes(b"test")
        self.cli = self.home / "fake whisper-cli"
        self.cli.write_text(f"""#!{sys.executable}
import sys, wave, pathlib
args = sys.argv
with wave.open(args[args.index('-f') + 1], 'rb') as stream:
    assert stream.getframerate() == 16000 and stream.getnchannels() == 1
pathlib.Path(args[args.index('-of') + 1] + '.txt').write_text('试音', 'utf-8')
""")
        self.cli.chmod(0o700)
        self.cfg = {"whisper_model": str(self.model), "whisper_cli": str(self.cli), "vision_ocr": False}
        self.media = LocalMedia(self.cfg, self.work)

    async def test_local_voice(self):
        self.assertEqual(await self.media.transcribe(self.audio.read_bytes()), "试音")
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(await self.media.transcribe(b"bad"), "")
        self.assertEqual(await self.media.transcribe(b"#!SILK_V3" + b"\0" * (4 * 1024 * 1024)), "")
        self.assertEqual(await LocalMedia({}, self.work).transcribe(self.audio.read_bytes()), "")

    async def test_optional_silk(self):
        # 模拟原生解码器，验证补转和不可用时两条分支。
        from domains.local_media import _run

        async def simulated(args, work, timeout):
            if "-I" in args:
                self.assertIn("pcm_rate=16000", args[3])
                Path(args[5]).write_bytes(b"\0\0" * 16000)
                return True
            return await _run(args, work, timeout)

        with patch("domains.local_media._run", side_effect=simulated):
            self.assertEqual(await self.media.transcribe(b"\x02#!SILK_V3"), "试音")
        with patch("domains.local_media._run", return_value=False):
            self.assertEqual(await self.media.transcribe(b"#!SILK_V3"), "")
        self.assertEqual(list(self.work.iterdir()), [])

    async def test_images(self):
        p = self.home / "input.jpg"
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "secret"
        Image.new("RGB", (4000, 1000), "red").save(p, exif=exif)
        bad = self.home / "bad.jpg"
        bad.write_text("fake")
        alias = self.home / "alias"
        alias.symlink_to(p)
        text, images = await self.media.extract([p, p, bad, alias], self.work)
        self.assertEqual(text, "")
        self.assertEqual(len(images), 1)
        with Image.open(images[0]) as result:
            self.assertLessEqual(result.height, 1536)
            self.assertGreater(result.height, result.width)
            self.assertFalse(result.getexif())
        self.assertTrue(images[0].is_relative_to(self.work))
        self.assertNotIn(b"secret", images[0].read_bytes())
        self.assertEqual(await self.media.extract([alias], self.work), ("", []))

    async def test_no_network_sources(self):
        source = self.home / "clip.mp4"
        source.write_bytes(b"#EXTM3U\nhttps://example.invalid/part1")
        with patch("domains.local_media._run") as run:
            self.assertEqual(await self.media.extract([source], self.work), ("", []))
            run.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg"), "未安装 ffmpeg")
    async def test_video(self):
        for i, color in enumerate(("red", "blue", "green")):
            Image.new("RGB", (128, 128), color).save(self.home / f"test-{i}.jpg")
        for voice in (False, True):
            clip = self.home / f"clip-{voice}.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-framerate", "1", "-i",
                            str(self.home / "test-%d.jpg"), *(["-i", str(self.audio), "-c:a", "aac"] if voice else []),
                            "-c:v", "mpeg4", str(clip)], check=True, timeout=15)
            text, images = await self.media.extract([clip], self.work)
            self.assertGreaterEqual(len(images), 1)
            self.assertLessEqual(len(images), 8)
            self.assertEqual("试音" in text, voice)
            self.assertEqual(await LocalMedia({"ffmpeg": "no-such-ffmpeg"}, self.work).extract([clip], self.work), ("", []))

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swift") and Path("/System/Library/Fonts/STHeiti Medium.ttc").exists(), "需要 Apple Vision、Swift 与中文字体")
    async def test_mac_ocr(self):
        frame = Image.new("RGB", (600, 180), "white")
        font = ImageFont.truetype("/System/Library/Fonts/STHeiti Medium.ttc", 60)
        ImageDraw.Draw(frame).text((30, 30), "语文 第 18 页", font=font, fill="black")
        p = self.home / "test.jpg"
        frame.save(p)
        text, images = await LocalMedia({"vision_ocr": True}, self.work).extract([p], self.work)
        self.assertIn("18", text)
        self.assertEqual(len(images), 1)


if __name__ == "__main__":
    unittest.main()
