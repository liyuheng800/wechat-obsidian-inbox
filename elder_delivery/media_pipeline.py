from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("kb-bot")

FONT_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)

FFMPEG_CANDIDATES = (
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/Users/lyh/work/tool/ffmpeg",
)


def resolve_ffmpeg(custom_bin: str = "") -> str:
    if custom_bin and Path(custom_bin).exists() and os.access(custom_bin, os.X_OK):
        return custom_bin
    found = shutil.which("ffmpeg")
    if found:
        return found
    for p in FFMPEG_CANDIDATES:
        if Path(p).exists() and os.access(p, os.X_OK):
            return p
    return ""


def load_cjk_font(size: int) -> ImageFont.FreeTypeFont:
    for fp in FONT_CANDIDATES:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def detect_macos_zh_voice() -> str:
    """动态探测当前 macOS 系统支持的简体中文离线语音（如 Tingting / Flo (中文（中国大陆）)）。"""
    if not Path("/usr/bin/say").exists():
        return ""
    try:
        r = subprocess.run(["/usr/bin/say", "-v", "?"], capture_output=True, text=True, timeout=5)
        lines = (r.stdout or "").splitlines()
        zh_cn_voices: List[str] = []
        zh_any_voices: List[str] = []
        for line in lines:
            if "#" in line:
                left = line.split("#", 1)[0].rstrip()
            else:
                left = line.rstrip()
            if "zh_CN" in left:
                v_name = left.split("zh_CN", 1)[0].strip()
                if v_name:
                    zh_cn_voices.append(v_name)
            elif "zh_" in left:
                parts = left.rsplit(None, 1)
                if len(parts) == 2:
                    zh_any_voices.append(parts[0].strip())
        for preferred in ("Tingting", "Ting-Ting", "Flo (中文（中国大陆）)", "Eddy (中文（中国大陆）)"):
            if preferred in zh_cn_voices:
                return preferred
        if zh_cn_voices:
            return zh_cn_voices[0]
        if zh_any_voices:
            return zh_any_voices[0]
    except Exception:
        pass
    return ""


def _wrap_cjk_lines(text: str, max_chars: int) -> List[str]:
    lines: List[str] = []
    for raw_line in (text or "").splitlines():
        s = raw_line.strip()
        if not s:
            continue
        while len(s) > max_chars:
            lines.append(s[:max_chars])
            s = s[max_chars:]
        if s:
            lines.append(s)
    return lines


def build_meal_spoken_script(meal_item: Dict[str, Any]) -> str:
    """将结构化单餐菜谱转化为温暖、清晰、适合老花眼长辈收听的口语播报文案。"""
    wk = meal_item.get("weekday_cn", "")
    mc = meal_item.get("meal_cn", "")
    diners = meal_item.get("diners") or []
    who = "、".join(diners)
    dishes = meal_item.get("dishes") or []
    parts = [f"{wk}{mc}，家里{who}一共{len(diners)}个人吃饭。"]
    if len(dishes) == 1:
        parts.append(f"这顿做一道营养餐：{dishes[0].get('name', '')}。")
    else:
        names = "，还有".join([ "、".join(d.get("name", "") for d in dishes[:-1]), dishes[-1].get("name", "") ])
        parts.append(f"一共做{len(dishes)}道菜：{names}。")

    for idx, d in enumerate(dishes, start=1):
        steps = "，".join(str(s).rstrip("。.") for s in (d.get("steps") or [])[:3])
        if steps:
            prefix = f"第{idx}道，{d.get('name', '')}：" if len(dishes) > 1 else "做法提示："
            parts.append(f"{prefix}{steps}。")

    tip = (meal_item.get("elder_kid_tip") or "").strip()
    if tip:
        parts.append(f"特别提醒：{tip.rstrip('。.')}。")
    return "".join(parts)


class ElderMediaPipeline:
    """
    适老化多模态媒体合成管线（单源数据 -> 超大字高清海报 PNG + 慢速温暖语音 MP3 + 竖屏有声轮播 MP4 短视频）。
    所有媒体产物严格存放在 Obsidian Vault 之外的 `~/.kb-data/media_cache/<plan_id>/`，14 天自动回收。
    """

    def __init__(self, media_cache_root: Path, cfg: Optional[Dict[str, Any]] = None):
        self.cache_root = Path(media_cache_root).expanduser()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg or {}
        self.tts_voice = str(self.cfg.get("tts_voice", "zh-CN-XiaoxiaoNeural")).strip()
        self.tts_rate = str(self.cfg.get("tts_rate", "-10%")).strip()
        self.prefer_offline_tts = bool(self.cfg.get("prefer_offline_tts", False))
        self.generate_mp4 = bool(self.cfg.get("generate_mp4_video", True))
        self.ffmpeg_bin = resolve_ffmpeg(str(self.cfg.get("ffmpeg_bin", "")))
        self._mac_voice = detect_macos_zh_voice()
        self._video_codec_args = self._detect_video_codec_args()

    def _detect_video_codec_args(self) -> List[str]:
        if not self.ffmpeg_bin:
            return ["-c:v", "libx264"]
        try:
            r = subprocess.run([self.ffmpeg_bin, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=5)
            out = r.stdout or ""
            if "h264_videotoolbox" in out:
                return ["-c:v", "h264_videotoolbox", "-b:v", "900k", "-pix_fmt", "yuv420p"]
            if "libx264" in out:
                return ["-c:v", "libx264", "-tune", "stillimage", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
        except Exception:
            pass
        return ["-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p"]

    def render_meal_poster_png(self, meal_item: Dict[str, Any], out_path: Path, plan_title: str = "") -> Path:
        """绘制 1080×1920 竖屏超高对比度护眼超大字菜谱卡片（专为老花眼老人定制）。"""
        W, H = 1080, 1920
        # 暖米白护眼底色 (#FFFDF5)，深黑高对比度文字 (#141414)
        img = Image.new("RGB", (W, H), (255, 253, 245))
        draw = ImageDraw.Draw(img)

        f_badge = load_cjk_font(42)
        f_title = load_cjk_font(68)
        f_sub = load_cjk_font(44)
        f_dish = load_cjk_font(56)
        f_step = load_cjk_font(40)
        f_tip = load_cjk_font(42)

        # 顶部墨绿护眼标题栏
        draw.rectangle([(0, 0), (W, 250)], fill=(23, 107, 69))
        top_sub = plan_title or f"家庭有声大字菜单 · {meal_item.get('meal_date', '')}"
        draw.text((56, 38), top_sub, fill=(220, 247, 232), font=f_badge)
        main_head = f"{meal_item.get('weekday_cn', '')} · {meal_item.get('meal_cn', '')}"
        draw.text((56, 112), main_head, fill=(255, 255, 255), font=f_title)

        # 用餐人员高亮条
        diners = "、".join(meal_item.get("diners") or [])
        draw.rounded_rectangle([(44, 282), (W - 44, 386)], radius=20, fill=(235, 247, 239), outline=(23, 107, 69), width=3)
        draw.text((72, 308), f"👨‍👩‍👧 用餐（{len(meal_item.get('diners') or [])}人）：{diners}"[:22], fill=(16, 78, 50), font=f_sub)

        y = 425
        dishes = meal_item.get("dishes") or []
        for idx, d in enumerate(dishes[:4], start=1):
            if y > 1520:
                break
            d_name = str(d.get("name") or "")
            ings = "、".join(
                f"{i.get('name')}{int(i['quantity']) if float(i.get('quantity', 1)).is_integer() else i.get('quantity')}{i.get('unit', '')}"
                for i in (d.get("ingredients") or [])[:5]
            )
            steps = [str(s) for s in (d.get("steps") or [])[:3]]
            box_h = 120 + (56 if ings else 0) + 56 * max(1, len(steps))
            draw.rounded_rectangle([(44, y), (W - 44, y + box_h)], radius=24, fill=(255, 255, 255), outline=(210, 205, 190), width=3)
            draw.text((72, y + 24), f"{idx}. {d_name}"[:16], fill=(20, 20, 20), font=f_dish)
            cy = y + 102
            if ings:
                draw.text((76, cy), f"配料：{ings}"[:23], fill=(95, 85, 70), font=f_step)
                cy += 54
            for s_idx, st in enumerate(steps, start=1):
                draw.text((76, cy), f"• {st}"[:24], fill=(45, 45, 45), font=f_step)
                cy += 52
            y += box_h + 26

        # 底部老幼同源分盛醒目提醒栏
        tip = (meal_item.get("elder_kid_tip") or "").strip()
        if tip:
            tip_lines = _wrap_cjk_lines(f"贴心提醒：{tip}", max_chars=21)[:3]
            tip_y = max(y + 10, 1580)
            tip_bottom = min(H - 44, tip_y + 50 + 56 * len(tip_lines))
            draw.rounded_rectangle(
                [(44, tip_y), (W - 44, tip_bottom)],
                radius=24,
                fill=(255, 241, 204),
                outline=(204, 122, 0),
                width=4,
            )
            ty = tip_y + 24
            for tl in tip_lines:
                draw.text((72, ty), tl, fill=(120, 62, 0), font=f_tip)
                ty += 54

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".tmp.png")
        img.save(str(tmp), format="PNG")
        tmp.replace(out_path)
        return out_path

    async def synthesize_speech_audio(self, text: str, out_base: Path) -> Path:
        """
        双引擎语音合成（输出 .m4a AAC 或 .mp3，全平台 iPhone/安卓微信原生支持）：
        1. 优先尝试高自然度 `edge-tts`（`zh-CN-XiaoxiaoNeural`, `-10%` 适老化慢速）；
        2. 若未开启外网或请求异常，自动降级至 macOS 原生 `/usr/bin/say` + `ffmpeg -c:a aac` 离线合成 .m4a；
        3. 极端无声卡沙箱生成短提示音频兜底。
        """
        out_base.parent.mkdir(parents=True, exist_ok=True)

        if not self.prefer_offline_tts:
            out_mp3 = out_base.with_suffix(".mp3")
            tmp_mp3 = out_base.with_suffix(".tmp.mp3")
            try:
                import edge_tts  # type: ignore

                comm = edge_tts.Communicate(text=text, voice=self.tts_voice, rate=self.tts_rate)
                await asyncio.wait_for(comm.save(str(tmp_mp3)), timeout=20.0)
                if tmp_mp3.exists() and tmp_mp3.stat().st_size > 256:
                    tmp_mp3.replace(out_mp3)
                    return out_mp3
            except Exception as e:
                tmp_mp3.unlink(missing_ok=True)
                log.info("edge-tts 在线语音不可用，自动切换至 macOS 本地离线语音：%s", e)

        out_m4a = out_base.with_suffix(".m4a")
        tmp_m4a = out_base.with_suffix(".tmp.m4a")
        if self._mac_voice and self.ffmpeg_bin:
            try:
                with tempfile.TemporaryDirectory(prefix="kb_tts_") as td:
                    aiff_p = Path(td) / "speech.aiff"
                    await asyncio.to_thread(
                        subprocess.run,
                        ["/usr/bin/say", "-v", self._mac_voice, "-r", "160", "-o", str(aiff_p), text],
                        check=True,
                        timeout=30,
                    )
                    await asyncio.to_thread(
                        subprocess.run,
                        [
                            self.ffmpeg_bin,
                            "-y",
                            "-loglevel",
                            "error",
                            "-i",
                            str(aiff_p),
                            "-c:a",
                            "aac",
                            "-ac",
                            "1",
                            "-ar",
                            "24000",
                            "-b:a",
                            "64k",
                            str(tmp_m4a),
                        ],
                        check=True,
                        timeout=30,
                    )
                    if tmp_m4a.exists() and tmp_m4a.stat().st_size > 128:
                        tmp_m4a.replace(out_m4a)
                        return out_m4a
            except Exception as e:
                log.warning("macOS say 离线语音合成失败，使用静音兜底帧：%s", e)

        out_fallback = out_m4a if self.ffmpeg_bin else out_base.with_suffix(".wav")
        tmp_fb = out_fallback.with_name(f".{out_fallback.name}.tmp")
        await asyncio.to_thread(self._write_fallback_audio, tmp_fb, 1.5, bool(self.ffmpeg_bin))
        tmp_fb.replace(out_fallback)
        return out_fallback

    def _write_fallback_audio(self, dest_audio: Path, seconds: float = 1.5, encode_aac: bool = True) -> None:
        with tempfile.TemporaryDirectory(prefix="kb_sil_") as td:
            wav_p = Path(td) / "silent.wav"
            rate = 16000
            n_frames = int(rate * seconds)
            with wave.open(str(wav_p), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                tone = b"".join(
                    struct.pack("<h", int(1200 * math.sin(2 * math.pi * 440 * i / rate)) if i < 2000 else 0)
                    for i in range(n_frames)
                )
                wf.writeframes(tone)
            if encode_aac and self.ffmpeg_bin:
                subprocess.run(
                    [
                        self.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(wav_p),
                        "-c:a", "aac", "-b:a", "48k", "-f", "ipod", str(dest_audio),
                    ],
                    check=True,
                    timeout=15,
                )
            else:
                shutil.copy2(wav_p, dest_audio)

    def compose_slideshow_mp4(
        self,
        slides: Sequence[Tuple[Path, Path]],
        out_mp4: Path,
    ) -> Optional[Path]:
        """使用 FFmpeg 将多组 (1080×1920 大字海报 PNG, 对应餐次播报音频) 合成为微信高兼容竖屏有声 MP4 短视频。"""
        if not self.ffmpeg_bin or not slides:
            return None

        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = out_mp4.with_suffix(".tmp.mp4")

        with tempfile.TemporaryDirectory(prefix="kb_vid_") as td:
            td_p = Path(td)
            seg_files: List[Path] = []
            for idx, (img_p, aud_p) in enumerate(slides):
                if not img_p.exists() or not aud_p.exists():
                    continue
                seg = td_p / f"seg_{idx:03d}.mp4"
                cmd = [
                    self.ffmpeg_bin,
                    "-y",
                    "-loglevel",
                    "error",
                    "-loop",
                    "1",
                    "-framerate",
                    "10",
                    "-i",
                    str(img_p),
                    "-i",
                    str(aud_p),
                    *self._video_codec_args,
                    "-r",
                    "10",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    "-shortest",
                    str(seg),
                ]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if r.returncode == 0 and seg.exists():
                    seg_files.append(seg)
                else:
                    log.warning("合成单餐视频片段失败：%s", r.stderr[:200])

            if not seg_files:
                return None

            concat_txt = td_p / "concat.txt"
            concat_txt.write_text(
                "\n".join(f"file '{sf.as_posix()}'" for sf in seg_files) + "\n",
                "utf-8",
            )
            cmd_concat = [
                self.ffmpeg_bin,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(tmp_mp4),
            ]
            r2 = subprocess.run(cmd_concat, capture_output=True, text=True, timeout=60)
            if r2.returncode != 0 or not tmp_mp4.exists():
                log.warning("拼接整周菜单短视频失败：%s", r2.stderr[:200])
                return None

        tmp_mp4.replace(out_mp4)
        return out_mp4

    async def build_plan_media_assets(
        self,
        bundle: Dict[str, Any],
        max_video_slides: int = 9,
    ) -> Dict[str, Any]:
        """
        为定稿的一周菜单批量生成：
        1. 每一餐的高清 1080×1920 超大字菜谱卡片 PNG；
        2. 每一餐的适老化慢速口语语音 MP3；
        3. 精选有声大字轮播 MP4 短视频（控制总片长在 30~90 秒，体积 1~4 MB，适合微信秒开）。
        """
        plan_id = bundle["id"]
        plan_dir = self.cache_root / plan_id
        plan_dir.mkdir(parents=True, exist_ok=True)

        items = bundle.get("items") or []
        item_assets: Dict[int, Tuple[str, str]] = {}
        slides_for_video: List[Tuple[Path, Path]] = []
        tts_sem = asyncio.Semaphore(4)

        async def _build_one(it: Dict[str, Any]) -> Tuple[int, Path, Path]:
            slug = f"{it['meal_date']}_{it['meal_type']}"
            img_p = plan_dir / f"{slug}.png"
            aud_base = plan_dir / slug
            async with tts_sem:
                await asyncio.to_thread(
                    self.render_meal_poster_png,
                    it,
                    img_p,
                    f"{plan_id} 家庭大字菜单 · {it['meal_date']}",
                )
                script = build_meal_spoken_script(it)
                aud_p = await self.synthesize_speech_audio(script, aud_base)
            return int(it["id"]), img_p, aud_p

        rendered = await asyncio.gather(*(_build_one(it) for it in items))
        for item_id, img_p, aud_p in rendered:
            rel_img = f"{plan_id}/{img_p.name}"
            rel_aud = f"{plan_id}/{aud_p.name}"
            item_assets[item_id] = (rel_img, rel_aud)
            if len(slides_for_video) < max_video_slides:
                slides_for_video.append((img_p, aud_p))

        video_rel = ""
        video_abs: Optional[Path] = None
        if self.generate_mp4 and slides_for_video:
            vid_p = plan_dir / f"{plan_id}_elder_menu.mp4"
            res_vid = await asyncio.to_thread(self.compose_slideshow_mp4, slides_for_video, vid_p)
            if res_vid and res_vid.exists():
                video_abs = res_vid
                video_rel = f"{plan_id}/{vid_p.name}"

        return {
            "plan_id": plan_id,
            "item_assets": item_assets,
            "video_rel": video_rel,
            "video_abs": str(video_abs) if video_abs else "",
        }
