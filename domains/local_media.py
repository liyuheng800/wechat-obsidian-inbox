"""可选的本地原音补转、照片规范化、视频抽帧和文字提取。没有依赖时不调用网络。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import wave
from pathlib import Path

from PIL import Image, ImageOps

from core.observability import emit_obs_event, sanitize_text


_MAX_FRAMES = 8
_MAX_INPUTS = 8
_MAX_PIXELS = 24_000_000
_MAX_SILK = 4 * 1024 * 1024
_MAX_VOICE_SECONDS = 120
_MAX_IMAGE = 16 * 1024 * 1024
_MAX_VIDEO = 64 * 1024 * 1024

# 可选原生解码器放在单独进程，限制解码时间及写盘量。无需导入用户的当前工作目录。
_DECODE = """
import resource, sys
resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[3]), int(sys.argv[3])))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
import pilk
pilk.decode(sys.argv[1], sys.argv[2], pcm_rate=16000)
"""


def _jpeg(src: Path, dest: Path) -> bool:
    """转正方向、限制解码尺寸、去掉定位等原始元数据（长边 ≤ 1280 兼顾手写清晰度与本地视觉编码速度）。"""
    try:
        with Image.open(src, formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as im:
            if im.width * im.height > _MAX_PIXELS:
                return False
            im.thumbnail((1280, 1280))
            fixed = ImageOps.exif_transpose(im)
            clean = Image.new("RGB", fixed.size, "white")
            if "A" in fixed.getbands() or "transparency" in fixed.info:
                fixed = fixed.convert("RGBA")
                clean.paste(fixed, mask=fixed.getchannel("A"))
            else:
                clean.paste(fixed.convert("RGB"))
            clean.save(dest, format="JPEG", quality=85, optimize=False)
        return True
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError, RuntimeError):
        return False


def _trusted_wav(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as src:
            return (src.getsampwidth() == 2 and src.getnchannels() == 1 and src.getframerate() == 16000
                    and 0 < src.getnframes() <= _MAX_VOICE_SECONDS * 16000)
    except (OSError, EOFError, wave.Error):
        return False


def _read_text(path: Path, limit: int) -> str:
    if path.is_file() and not path.is_symlink() and path.stat().st_size <= limit:
        return path.read_text("utf-8", errors="replace").strip()
    return ""


def _binary(name: str) -> str:
    exe = shutil.which(str(name)) if name else None
    return str(Path(exe).absolute()) if exe else ""


async def _run(args: list[str], work: Path, timeout: float, *, tag: str = "") -> bool:
    if not args[0] or timeout <= 0:
        return False
    # 不透传 API key 等应用环境变量，仅保留极短脱敏 stderr 诊断信息，绝不输出家庭材料正文。
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    env["TMPDIR"] = str(work)
    cmd_name = tag or Path(args[0]).name
    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(work), env=env, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        emit_obs_event("local_media.spawn_error", level="WARNING", cmd=cmd_name, error=type(exc).__name__)
        return False
    try:
        _, err_bytes = await asyncio.wait_for(proc.communicate(), timeout)
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        if proc.returncode != 0:
            err_snip = sanitize_text((err_bytes or b"")[:240].decode("utf-8", errors="replace")).strip()
            emit_obs_event(
                "local_media.exit_error",
                level="WARNING",
                cmd=cmd_name,
                returncode=proc.returncode,
                latency_ms=ms,
                stderr_hint=err_snip[:160],
            )
            return False
        return True
    except asyncio.TimeoutError:
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        emit_obs_event("local_media.timeout", level="WARNING", cmd=cmd_name, latency_ms=ms, timeout_s=round(timeout, 1))
        return False
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass


class LocalMedia:
    """调用者先尝试微信自带转写，只有原音须补转或复核时才调用 transcribe。"""

    def __init__(self, cfg: dict, work_dir: Path):
        self.work_dir = Path(work_dir).expanduser().absolute()
        self.ffmpeg = _binary(cfg.get("ffmpeg", "ffmpeg"))
        self.whisper = _binary(cfg.get("whisper_cli", "whisper-cli"))
        self.model = Path(cfg.get("whisper_model") or "").expanduser().absolute()
        self.vision = bool(cfg.get("vision_ocr", True)) and sys.platform == "darwin"
        self.timeout = min(120.0, max(1.0, float(cfg.get("media_timeout", 30))))
        self.seconds = min(60, max(1, int(cfg.get("video_seconds", 30))))

    @property
    def can_transcribe(self) -> bool:
        return bool(self.whisper and self.model.is_file())

    async def _asr(self, wav: Path, deadline: float) -> str:
        if not self.can_transcribe or not _trusted_wav(wav):
            return ""
        output = wav.with_suffix(".transcript")
        ok = await _run([
            self.whisper, "-m", str(self.model), "-f", str(wav), "-l", "zh",
            "-otxt", "-of", str(output), "-t", "2",
        ], wav.parent, deadline - asyncio.get_running_loop().time())
        return _read_text(Path(str(output) + ".txt"), 32_768) if ok else ""

    async def transcribe(self, silk: bytes) -> str:
        if not self.can_transcribe or not silk or len(silk) > _MAX_SILK:
            return ""
        deadline = asyncio.get_running_loop().time() + self.timeout
        try:
            self.work_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.work_dir.is_symlink():
                return ""
            with tempfile.TemporaryDirectory(prefix="voice-", dir=self.work_dir) as tmp:
                work = Path(tmp)
                wav = work / "voice.wav"
                if silk.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
                    voice, pcm = work / "voice.silk", work / "voice.pcm"
                    voice.write_bytes(silk)
                    limit = _MAX_VOICE_SECONDS * 16000 * 2
                    if not await _run([sys.executable, "-I", "-c", _DECODE, str(voice), str(pcm), str(limit)],
                                      work, min(12.0, self.timeout)):
                        return ""
                    if not pcm.is_file() or not 0 < pcm.stat().st_size <= limit:
                        return ""
                    with wave.open(str(wav), "wb") as dst:
                        dst.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                        dst.writeframes(pcm.read_bytes())
                elif silk[:4] == b"RIFF" and silk[8:12] == b"WAVE":
                    wav.write_bytes(silk)
                else:
                    return ""
                return await self._asr(wav, deadline)
        except (OSError, ValueError, wave.Error):
            return ""

    def _video_args(self, src: Path) -> list[str]:
        # 只解封本地 MP4/MOV，禁止列表、远程 URL、外部媒体引用和交互式输入。
        return [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-threads", "1",
                "-max_alloc", "67108864", "-max_pixels", str(_MAX_PIXELS),
                "-protocol_whitelist", "file", "-f", "mov",
                "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(src), "-t", str(self.seconds)]

    async def _video(self, src: Path, tmp: Path, budget: int, deadline: float) -> tuple[str, list[Path]]:
        if not self.ffmpeg:
            return "", []
        clock = asyncio.get_running_loop().time
        gap = max(1, self.seconds // budget)
        filters = ("scale='min(iw,1280)':'min(ih,1280)':force_original_aspect_ratio=decrease,"
                   f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{gap})+"
                   "gt(scene,0.45)*gte(t-prev_selected_t,1)'")
        ok = await _run(self._video_args(src) + [
            "-map", "0:v:0", "-an", "-vf", filters, "-frames:v", str(budget), "-threads", "1",
            "-fps_mode", "vfr", "-q:v", "4", str(tmp / "frame-%02d.jpg")
        ], tmp, deadline - clock())
        frames = sorted(tmp.glob("frame-*.jpg"))[:budget] if ok else []
        transcript = ""
        if self.can_transcribe:
            wav = tmp / "clip.wav"
            ok = await _run(self._video_args(src) + [
                "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)
            ], tmp, deadline - clock())
            if ok:
                transcript = await self._asr(wav, deadline)
        return transcript, frames

    async def _ocr(self, images: list[Path], tmp: Path, deadline: float) -> list[str]:
        if not self.vision or not images:
            return []
        output = tmp / "vision.json"
        swift_script = Path(__file__).with_name("vision_ocr.swift").resolve()
        swift_bin = _binary("swift")
        if not swift_bin:
            emit_obs_event("local_media.ocr_skip", level="WARNING", reason="swift_missing", images=len(images))
            return []
        t0 = time.monotonic()
        ok = await _run(
            [swift_bin, str(swift_script), str(output), *map(str, images)],
            tmp,
            deadline - asyncio.get_running_loop().time(),
            tag="vision_ocr",
        )
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        if not ok:
            emit_obs_event("local_media.ocr_done", level="WARNING", ok=False, images=len(images), latency_ms=ms)
            return []
        try:
            lines = json.loads(_read_text(output, 256 * 1024))
        except ValueError:
            emit_obs_event("local_media.ocr_done", level="WARNING", ok=False, reason="bad_json", images=len(images), latency_ms=ms)
            return []
        if not isinstance(lines, list) or len(lines) != len(images):
            emit_obs_event("local_media.ocr_done", level="WARNING", ok=False, reason="count_mismatch", images=len(images), latency_ms=ms)
            return []
        out = [f"图{i}文字：{line.strip()}" for i, line in enumerate(lines, 1)
               if isinstance(line, str) and line.strip()]
        emit_obs_event("local_media.ocr_done", ok=True, images=len(images), non_empty=len(out), latency_ms=ms)
        return out

    async def extract(self, paths: list[Path], work: Path) -> tuple[str, list[Path]]:
        """work 应为当前消息的专用临时目录，由调用方在本地推理结束后连同规范化图片清理。"""
        try:
            work = Path(work).absolute()
            work.mkdir(mode=0o700, parents=True, exist_ok=True)
            if work.is_symlink():
                return "", []
            folder = Path(tempfile.mkdtemp(dir=work, prefix="images-"))
            clock = asyncio.get_running_loop().time
            deadline = clock() + self.timeout
            parts, images, seen = [], [], set()
            with tempfile.TemporaryDirectory(dir=work, prefix="decode-") as tmp:
                scratch = Path(tmp)
                for idx, path in enumerate(paths[:_MAX_INPUTS]):
                    remaining = _MAX_FRAMES - len(images)
                    if not remaining or clock() >= deadline:
                        break
                    src = Path(path).absolute()
                    if src.is_symlink() or not src.is_file():
                        continue
                    try:
                        size = src.stat().st_size
                        if not 0 < size <= _MAX_VIDEO:
                            continue
                        with src.open("rb") as stream:
                            header = stream.read(12)
                        if header[4:8] == b"ftyp":
                            clip = scratch / str(idx)
                            clip.mkdir()
                            transcript, inputs = await self._video(src, clip, remaining, deadline)
                            if transcript:
                                parts.append(f"视频{idx + 1}语音：{transcript}")
                        elif size <= _MAX_IMAGE:
                            inputs = [src]
                        else:
                            continue
                        for frame in inputs:
                            dest = folder / f"{len(images) + 1}.jpg"
                            if not await asyncio.to_thread(_jpeg, frame, dest):
                                continue
                            digest = hashlib.sha256(dest.read_bytes()).digest()
                            if digest in seen:
                                dest.unlink()
                                continue
                            seen.add(digest)
                            images.append(dest)
                    except OSError:
                        continue
                parts.extend(await self._ocr(images, scratch, deadline))
            return "\n".join(parts)[:8192], images
        except (OSError, ValueError):
            return "", []
