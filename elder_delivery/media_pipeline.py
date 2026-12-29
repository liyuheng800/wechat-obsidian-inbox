from __future__ import annotations

import asyncio
import logging
import math
import os
import secrets
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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
    "/usr/bin/ffmpeg",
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
    if not Path("/usr/bin/say").exists():
        return ""
    try:
        r = subprocess.run(["/usr/bin/say", "-v", "?"], capture_output=True, text=True, timeout=5)
        lines = (r.stdout or "").splitlines()
        zh_cn_voices: List[str] = []
        zh_any_voices: List[str] = []
        for line in lines:
            left = line.split("#", 1)[0].rstrip() if "#" in line else line.rstrip()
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


def _fmt_spoken_qty(ing: Dict[str, Any]) -> str:
    name = str(ing.get("name") or "").strip()
    q_raw = ing.get("quantity", 1)
    unit = str(ing.get("unit") or "").strip()
    try:
        qf = float(q_raw)
        q_txt = str(int(qf)) if qf.is_integer() else str(round(qf, 1))
    except Exception:
        q_txt = str(q_raw)
    return f"{name}{q_txt}{unit}"


def build_meal_spoken_script(meal_item: Dict[str, Any]) -> str:
    """
    构建完整的适老化口语播报文案（服务端 TTS 与浏览器降级朗读共用同一完整文本）：
    包含：餐次与用餐人数 + 菜品总览 + 每道菜主要配料与实际用量 + 极简步骤 + 老幼分餐提醒。
    """
    wk = meal_item.get("weekday_cn", "")
    mc = meal_item.get("meal_cn", "")
    diners = meal_item.get("diners") or []
    who = "、".join(diners)
    dishes = meal_item.get("dishes") or []
    parts = [f"{wk}{mc}，家里{who}一共{len(diners)}个人吃饭。" if diners else f"{wk}{mc}。"]
    if len(dishes) == 1:
        parts.append(f"这顿做一道营养餐：{dishes[0].get('name', '')}。")
    elif len(dishes) > 1:
        names = "，还有".join(["、".join(d.get("name", "") for d in dishes[:-1]), dishes[-1].get("name", "")])
        parts.append(f"一共做{len(dishes)}道菜：{names}。")

    for idx, d in enumerate(dishes, start=1):
        d_name = str(d.get("name") or "")
        ings = [_fmt_spoken_qty(i) for i in (d.get("ingredients") or [])[:5] if i.get("name")]
        ing_clause = f"配料准备{'、'.join(ings)}。" if ings else ""
        steps = "，".join(str(s).rstrip("。.") for s in (d.get("steps") or [])[:3])
        step_clause = f"做法：{steps}。" if steps else ""
        head = f"第{idx}道，{d_name}。" if len(dishes) > 1 else ""
        parts.append(f"{head}{ing_clause}{step_clause}")

    tip = (meal_item.get("elder_kid_tip") or "").strip()
    if tip:
        parts.append(f"特别提醒：{tip.rstrip('。.')}。")
    return "".join(parts)


class ElderMediaPipeline:
    """
    适老化多模态媒体合成管线：
    - 自适应排版确保 4 道菜（2荤1素1汤）及更多菜品 100% 完整绘制，绝不静默丢菜；
    - 双 TTS 均失败时诚实返回空音频路径，让网页直接启用手机原生 speechSynthesis 真人朗读；
    - 硬件编码 h264_videotoolbox 运行时失败自动回退软件编码器，并严格校验全部片段完整性；
    - 按 (household_id / week_key_revN) 独立子目录存放，杜绝并发定稿与多家庭文件覆盖。
    """

    def __init__(self, media_cache_root: Path, cfg: Optional[Dict[str, Any]] = None,
                 audit_tts: Optional[Callable] = None):
        self.cache_root = Path(media_cache_root).expanduser().resolve()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg or {}
        self.audit_tts = audit_tts
        self.allow_online_tts = self.cfg.get("allow_online_tts") is True
        self.tts_voice = str(self.cfg.get("tts_voice", "zh-CN-XiaoxiaoNeural")).strip()
        self.tts_rate = str(self.cfg.get("tts_rate", "-10%")).strip()
        self.prefer_offline_tts = bool(self.cfg.get("prefer_offline_tts", False))
        self.generate_mp4 = bool(self.cfg.get("generate_mp4_video", True))
        self.ffmpeg_bin = resolve_ffmpeg(str(self.cfg.get("ffmpeg_bin", "")))
        self._mac_voice = detect_macos_zh_voice()
        self._video_codec_chain = self._build_video_codec_fallback_chain()

    def _build_video_codec_fallback_chain(self) -> List[List[str]]:
        """构建从硬件加速到纯软件编码的有序回退链，防止后台无图形会话时 VideoToolbox -12908 导致定稿无视频。"""
        chain: List[List[str]] = []
        if not self.ffmpeg_bin:
            return [["-c:v", "libx264", "-pix_fmt", "yuv420p"]]
        try:
            r = subprocess.run([self.ffmpeg_bin, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=5)
            out = r.stdout or ""
            if "h264_videotoolbox" in out:
                chain.append(["-c:v", "h264_videotoolbox", "-b:v", "900k", "-pix_fmt", "yuv420p"])
            if "libx264" in out:
                chain.append(["-c:v", "libx264", "-tune", "stillimage", "-preset", "ultrafast", "-pix_fmt", "yuv420p"])
            if "mpeg4" in out:
                chain.append(["-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p"])
        except Exception:
            pass
        return chain or [["-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p"]]

    def render_meal_poster_pages(self, meal_item: Dict[str, Any], out_first_path: Path, plan_title: str = "") -> List[Path]:
        """
        绘制 1080×1920 竖屏超高对比度护眼大字菜谱卡片：
        - 针对 1~4 道菜（如 2荤1素1汤）自动调整紧凑高可读布局，单张完整容纳全部 4 道菜 + 分餐提醒；
        - 若遇到 5 道及以上大聚餐菜谱单页放不下，自动分页绘制多张海报（page1, page2...），绝不丢弃任何一道菜！
        """
        dishes = list(meal_item.get("dishes") or [])
        if not dishes:
            dishes = [{"name": "家常简餐", "steps": ["按家常口味制作"], "ingredients": []}]

        # 每页最多排 4 道菜（保证老花眼字号始终 >= 34px 清晰可读）
        chunks = [dishes[i:i + 4] for i in range(0, len(dishes), 4)]
        total_pages = len(chunks)
        out_paths: List[Path] = []

        for page_idx, page_dishes in enumerate(chunks):
            if page_idx == 0:
                p_out = out_first_path
            else:
                p_out = out_first_path.with_name(f"{out_first_path.stem}_p{page_idx + 1}{out_first_path.suffix}")
            self._draw_single_poster_page(
                meal_item=meal_item,
                page_dishes=page_dishes,
                dish_start_num=page_idx * 4 + 1,
                page_label=f"（第{page_idx + 1}/{total_pages}页）" if total_pages > 1 else "",
                out_path=p_out,
                plan_title=plan_title,
            )
            out_paths.append(p_out)

        return out_paths

    def render_meal_poster_png(self, meal_item: Dict[str, Any], out_path: Path, plan_title: str = "") -> Path:
        pages = self.render_meal_poster_pages(meal_item, out_path, plan_title=plan_title)
        return pages[0]

    @staticmethod
    def _draw_single_poster_page(
        meal_item: Dict[str, Any],
        page_dishes: Sequence[Dict[str, Any]],
        dish_start_num: int,
        page_label: str,
        out_path: Path,
        plan_title: str,
    ) -> None:
        W, H = 1080, 1920
        img = Image.new("RGB", (W, H), (255, 253, 245))
        draw = ImageDraw.Draw(img)

        n_dishes = len(page_dishes)
        compact = n_dishes >= 4

        f_badge = load_cjk_font(38 if compact else 42)
        f_title = load_cjk_font(62 if compact else 68)
        f_sub = load_cjk_font(40 if compact else 44)
        f_dish = load_cjk_font(46 if compact else 54)
        f_step = load_cjk_font(34 if compact else 40)
        f_tip = load_cjk_font(36 if compact else 42)

        top_h = 220 if compact else 246
        draw.rectangle([(0, 0), (W, top_h)], fill=(23, 107, 69))
        top_sub = plan_title or f"家庭有声大字菜单 · {meal_item.get('meal_date', '')}"
        draw.text((52, 32), top_sub, fill=(220, 247, 232), font=f_badge)
        main_head = f"{meal_item.get('weekday_cn', '')} · {meal_item.get('meal_cn', '')}{page_label}"
        draw.text((52, 98 if compact else 108), main_head[:16], fill=(255, 255, 255), font=f_title)

        diners = "、".join(meal_item.get("diners") or [])
        who_y1 = top_h + 22
        who_y2 = who_y1 + (84 if compact else 98)
        draw.rounded_rectangle([(44, who_y1), (W - 44, who_y2)], radius=18, fill=(235, 247, 239), outline=(23, 107, 69), width=3)
        draw.text(
            (68, who_y1 + (20 if compact else 24)),
            f"👨‍👩‍👧 用餐（{len(meal_item.get('diners') or [])}人）：{diners}"[:23],
            fill=(16, 78, 50),
            font=f_sub,
        )

        # 先为底部分餐提醒计算预留高度，确保上方菜品卡片与底部提醒绝不重叠或挤掉第 4 道菜
        tip = (meal_item.get("elder_kid_tip") or "").strip()
        tip_lines = _wrap_cjk_lines(f"贴心提醒：{tip}", max_chars=23)[:3] if tip else []
        tip_line_h = 46 if compact else 52
        tip_box_h = (38 + tip_line_h * len(tip_lines)) if tip_lines else 0

        y = who_y2 + (18 if compact else 26)
        line_gap = 42 if compact else 50
        card_gap = 16 if compact else 24
        head_offset = 76 if compact else 94

        for offset, d in enumerate(page_dishes):
            idx = dish_start_num + offset
            d_name = str(d.get("name") or "")
            ings = "、".join(_fmt_spoken_qty(i) for i in (d.get("ingredients") or [])[:5] if i.get("name"))
            steps = [str(s) for s in (d.get("steps") or [])[:3]]
            box_h = head_offset + (line_gap if ings else 0) + line_gap * max(1, len(steps)) + (16 if compact else 22)

            draw.rounded_rectangle(
                [(44, y), (W - 44, y + box_h)],
                radius=20,
                fill=(255, 255, 255),
                outline=(210, 205, 190),
                width=3,
            )
            draw.text((68, y + (16 if compact else 22)), f"{idx}. {d_name}"[:18], fill=(20, 20, 20), font=f_dish)
            cy = y + head_offset
            if ings:
                draw.text((72, cy), f"配料：{ings}"[:26], fill=(95, 85, 70), font=f_step)
                cy += line_gap
            for st in steps:
                draw.text((72, cy), f"• {st}"[:27], fill=(40, 40, 40), font=f_step)
                cy += line_gap
            y += box_h + card_gap

        if tip_lines:
            tip_top = max(y + 4, H - 36 - tip_box_h)
            tip_top = min(tip_top, H - 32 - tip_box_h)
            draw.rounded_rectangle(
                [(44, tip_top), (W - 44, tip_top + tip_box_h)],
                radius=20,
                fill=(255, 241, 204),
                outline=(204, 122, 0),
                width=4,
            )
            ty = tip_top + 18
            for tl in tip_lines:
                draw.text((68, ty), tl, fill=(120, 62, 0), font=f_tip)
                ty += tip_line_h

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".tmp.png")
        img.save(str(tmp), format="PNG")
        tmp.replace(out_path)

    async def synthesize_speech_audio(self, text: str, out_base: Path, *, online_text: str = "") -> Optional[Path]:
        """Only an explicit opt-in and an available audit log permit network synthesis."""
        out_base.parent.mkdir(parents=True, exist_ok=True)
        if self.allow_online_tts and not self.prefer_offline_tts and self.audit_tts:
            out_mp3 = out_base.with_suffix(".mp3")
            tmp_mp3 = out_base.with_suffix(".tmp.mp3")
            try:
                import edge_tts  # type: ignore

                with self.audit_tts():
                    comm = edge_tts.Communicate(text=online_text or text, voice=self.tts_voice, rate=self.tts_rate)
                    await asyncio.wait_for(comm.save(str(tmp_mp3)), timeout=20.0)
                    if not tmp_mp3.exists() or tmp_mp3.stat().st_size <= 256:
                        raise ValueError("No audio")
                    tmp_mp3.replace(out_mp3)
                return out_mp3
            except Exception as exc:
                tmp_mp3.unlink(missing_ok=True)
                log.info("在线语音不可用，切换至本地语音 (%s)", type(exc).__name__)

        if self._mac_voice and self.ffmpeg_bin:
            out_m4a = out_base.with_suffix(".m4a")
            tmp_m4a = out_base.with_suffix(".tmp.m4a")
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
                tmp_m4a.unlink(missing_ok=True)
                log.warning("本地语音合成未完成 (%s)", type(e).__name__)

        return None

    def _encode_single_segment_with_fallback(self, img_p: Path, aud_p: Path, seg_out: Path) -> bool:
        """对单个幻灯片片段按 [硬件编码 -> 软件 libx264 -> 软件 mpeg4] 自动降级重试。"""
        for codec_args in self._video_codec_chain:
            seg_out.unlink(missing_ok=True)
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
                *codec_args,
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
                str(seg_out),
            ]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                log.warning("视频编码器 %s 单片段超时（60s），尝试切换备选编码器", codec_args[1])
                continue
            if r.returncode == 0 and seg_out.exists() and seg_out.stat().st_size > 512:
                return True
            log.info("视频编码器 %s 未能在当前环境创建会话，尝试下一备选编码器：%s", codec_args[1], (r.stderr or "")[:120])
        return False

    def compose_slideshow_mp4(
        self,
        slides: Sequence[Tuple[Path, Path]],
        out_mp4: Path,
    ) -> Optional[Path]:
        """
        使用 FFmpeg 合成竖屏有声 MP4 短视频：
        - 自动硬件->软件编码回退（但保持同一视频内所有片段编码器一致，确保 concat -c copy 100% 兼容）；
        - 严格校验全部请求幻灯片均成功生成片段且最终 MP4 文件体积有效，绝不静默输出缺餐残缺视频。
        """
        if not self.ffmpeg_bin or not slides:
            return None
        if any(not img_p.exists() or not aud_p.exists() for img_p, aud_p in slides):
            return None

        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = out_mp4.with_suffix(".tmp.mp4")

        for codec_args in self._video_codec_chain:
            with tempfile.TemporaryDirectory(prefix="kb_vid_") as td:
                td_p = Path(td)
                seg_files: List[Path] = []
                codec_failed = False

                for idx, (img_p, aud_p) in enumerate(slides):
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
                        *codec_args,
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
                    try:
                        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                    except subprocess.TimeoutExpired:
                        log.warning("编码器 %s 在片段 %d 超时（60s），整体切换软件备选编码器", codec_args[1], idx)
                        codec_failed = True
                        break
                    if r.returncode == 0 and seg.exists() and seg.stat().st_size > 512:
                        seg_files.append(seg)
                    else:
                        log.info("编码器 %s 在片段 %d 失败，整体切换软件备选编码器：%s", codec_args[1], idx, (r.stderr or "")[:120])
                        codec_failed = True
                        break

                if codec_failed or len(seg_files) != len(slides):
                    continue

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
                try:
                    r2 = subprocess.run(cmd_concat, capture_output=True, text=True, timeout=60)
                except subprocess.TimeoutExpired:
                    log.warning("视频拼接超时（60s），降级保留文字与轮播页")
                    continue
                if r2.returncode == 0 and tmp_mp4.exists() and tmp_mp4.stat().st_size > 1024:
                    tmp_mp4.replace(out_mp4)
                    return out_mp4

        tmp_mp4.unlink(missing_ok=True)
        return None

    async def build_plan_media_assets(
        self,
        bundle: Dict[str, Any],
        household_id: str = "home_default",
        max_video_meals: int = 9,
    ) -> Dict[str, Any]:
        """
        按 `media_cache/<household_id>/<week_key>_r<revision>/` 隔离生成媒体资产：
        - 重新定稿合成期间绝不覆盖线上旧版本正在播放的音频与视频；
        - 明确返回 `tts_degraded` 与 `video_failed` 标记供控制器诚实反馈管理员。
        """
        week_key = bundle.get("display_id") or bundle.get("week_key") or "plan"
        rev = int(bundle.get("revision") or 1)
        safe_hid = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in household_id) or "home_default"
        # Two processes can start rendering the same revision. A losing render
        # must never replace files already linked by the winning transaction.
        rel_dir = f"{safe_hid}/{week_key}_r{rev}/{secrets.token_hex(8)}"
        plan_dir = self.cache_root / rel_dir
        plan_dir.mkdir(parents=True, exist_ok=True)

        items = bundle.get("items") or []
        item_assets: Dict[int, Tuple[str, str]] = {}
        slides_for_video: List[Tuple[Path, Path]] = []
        tts_degraded_count = 0
        tts_sem = asyncio.Semaphore(4)

        async def _build_one(it: Dict[str, Any]) -> Tuple[int, List[Path], Optional[Path]]:
            slug = f"{it['meal_date']}_{it['meal_type']}"
            img_p = plan_dir / f"{slug}.png"
            aud_base = plan_dir / slug
            async with tts_sem:
                pages = await asyncio.to_thread(
                    self.render_meal_poster_pages,
                    it,
                    img_p,
                    f"{week_key} 家庭大字菜单 · {it['meal_date']}",
                )
                script = build_meal_spoken_script(it)
                online_text = build_meal_spoken_script(dict(it, diners=[], elder_kid_tip=""))
                aud_p = await self.synthesize_speech_audio(script, aud_base, online_text=online_text)
            return int(it["id"]), pages, aud_p

        rendered = await asyncio.gather(*(_build_one(it) for it in items))
        meals_added_to_video = 0
        for item_id, pages, aud_p in rendered:
            rel_img = f"{rel_dir}/{pages[0].name}"
            if aud_p and aud_p.exists():
                rel_aud = f"{rel_dir}/{aud_p.name}"
                if meals_added_to_video < max_video_meals:
                    # 若某餐超 4 道菜拆为多页海报，将首张配语音，附加页各配 3 秒静音阅读帧确保视频也不丢菜
                    slides_for_video.append((pages[0], aud_p))
                    for extra_page in pages[1:]:
                        sil_p = plan_dir / f"{extra_page.stem}_hold.m4a"
                        await asyncio.to_thread(self._write_hold_silent_aac, sil_p, 3.0)
                        if sil_p.exists():
                            slides_for_video.append((extra_page, sil_p))
                    meals_added_to_video += 1
            else:
                rel_aud = ""
                tts_degraded_count += 1
            item_assets[item_id] = (rel_img, rel_aud)

        video_rel = ""
        video_abs = ""
        video_failed = False
        if self.generate_mp4:
            if slides_for_video:
                vid_p = plan_dir / f"{week_key}_elder_menu.mp4"
                res_vid = await asyncio.to_thread(self.compose_slideshow_mp4, slides_for_video, vid_p)
                if res_vid and res_vid.exists():
                    video_abs = str(res_vid)
                    video_rel = f"{rel_dir}/{vid_p.name}"
                else:
                    video_failed = True
            else:
                video_failed = True

        return {
            "plan_id": bundle["id"],
            "item_assets": item_assets,
            "video_rel": video_rel,
            "video_abs": video_abs,
            "tts_degraded_count": tts_degraded_count,
            "video_failed": video_failed,
        }

    def _write_hold_silent_aac(self, dest_m4a: Path, seconds: float = 3.0) -> None:
        if not self.ffmpeg_bin:
            return
        with tempfile.TemporaryDirectory(prefix="kb_hold_") as td:
            wav_p = Path(td) / "hold.wav"
            rate = 16000
            n_frames = int(rate * seconds)
            with wave.open(str(wav_p), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                wf.writeframes(b"\x00\x00" * n_frames)
            subprocess.run(
                [self.ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(wav_p), "-c:a", "aac", "-b:a", "32k", str(dest_m4a)],
                check=False,
                timeout=15,
            )
