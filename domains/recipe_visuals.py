"""V3.1 老人做法步骤图库（recipe_visual_steps）。

设计要点：
- 本地永久缓存目录：`db.data_dir / "recipe_media" / <recipe_slug> / step-<idx>.webp`；
- 首次缺少真实步骤图时：后台任务调用 OpenAI `gpt-image-2` 异步生成并转 WebP 落库永久复用（之后 $0 成本）；
- 离线 / 未开启生图 / 生图任务未完成时：自动生成高对比度适老化 PIL 步骤插画卡（`source='pil_fallback'`），老人端秒开不白屏；
- 支持用户上传实拍图替换（`source='user_photo'` 优先级最高，后续绝不被 AI 覆盖）。
"""
from __future__ import annotations

import hashlib
import io
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from PIL import Image, ImageDraw

from elder_delivery.media_pipeline import load_cjk_font
from storage.db import Database

log = logging.getLogger("kb-bot")


def recipe_slug(dish_name: str) -> str:
    """为菜名生成稳定、跨平台、防路径穿越的唯一 slug（使用前缀 + 短 SHA1 确保中文菜名零碰撞）。"""
    clean = re.sub(r"\s+", "", str(dish_name or "").strip()) or "dish"
    digest = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:12]
    ascii_part = re.sub(r"[^a-zA-Z0-9_-]+", "", clean)[:16]
    return f"{ascii_part}_{digest}" if ascii_part else f"dish_{digest}"


def build_step_prompt(dish_name: str, step_index: int, step_title: str, ingredients: Sequence[str] = ()) -> str:
    """构建清晰、无文字杂音、适老化俯拍家常菜步骤图提示词。"""
    ing_str = "、".join(str(x) for x in list(ingredients)[:6] if x)
    ing_clause = f"Main ingredients visible: {ing_str}. " if ing_str else ""
    return (
        f"Overhead bright clean Chinese home-kitchen cooking step illustration for dish '{dish_name}'. "
        f"Step {step_index}: {step_title}. "
        f"{ing_clause}"
        "Warm natural daylight, clean ceramic bowl or non-stick wok on light wooden countertop, "
        "realistic appetizing home cooking photography style, high clarity, zero text, zero watermark, no logos."
    )


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _wrap_text(text: str, max_chars: int) -> List[str]:
    out: List[str] = []
    s = (text or "").strip()
    while len(s) > max_chars:
        out.append(s[:max_chars])
        s = s[max_chars:]
    if s:
        out.append(s)
    return out


class RecipeVisualLibrary:
    """菜谱做法步骤图库管理服务。"""

    def __init__(self, db: Database, ai_router: Any = None):
        self.db = db
        self.ai = ai_router
        self.media_root = (db.data_dir / "recipe_media").resolve()
        self.media_root.mkdir(parents=True, exist_ok=True)

    def _rel_to_abs(self, rel_path: str) -> Path:
        p = (self.media_root / rel_path).resolve()
        if p != self.media_root and self.media_root not in p.parents:
            raise ValueError("非法步骤图路径")
        return p

    def render_pil_fallback_card(
        self,
        dish_name: str,
        step_index: int,
        total_steps: int,
        step_title: str,
        ingredients: Sequence[str] = (),
        *,
        out_path: Path,
    ) -> Path:
        """离线 / 降级时绘制 960×540（16:9）适老化高对比度步骤图卡（WebP），清晰直观绝不白屏。"""
        W, H = 960, 540
        palettes = [
            ((255, 248, 232), (242, 169, 59), (124, 65, 0)),
            ((236, 249, 241), (34, 139, 86), (17, 82, 49)),
            ((239, 246, 255), (59, 130, 246), (30, 64, 145)),
            ((254, 242, 242), (220, 88, 66), (138, 36, 22)),
        ]
        bg, accent, dark = palettes[(step_index - 1) % len(palettes)]
        img = Image.new("RGB", (W, H), bg)
        draw = ImageDraw.Draw(img)

        f_badge = load_cjk_font(32)
        f_dish = load_cjk_font(44)
        f_step = load_cjk_font(52)
        f_ing = load_cjk_font(30)

        # 顶部标识栏
        draw.rectangle([(0, 0), (W, 92)], fill=accent)
        draw.text((40, 20), f"第 {step_index} / {max(1, total_steps)} 步", fill=(255, 255, 255), font=f_badge)
        draw.text((280, 18), dish_name[:14], fill=(255, 255, 255), font=f_dish)

        # 中央大号步骤视觉卡片
        draw.rounded_rectangle([(40, 122), (W - 40, 412)], radius=24, fill=(255, 255, 255), outline=accent, width=4)
        # 步骤序号圆徽章
        draw.ellipse([(68, 152), (144, 228)], fill=accent)
        draw.text((92, 162), str(step_index), fill=(255, 255, 255), font=f_dish)

        step_lines = _wrap_text(step_title, 12)[:3]
        sy = 160
        for line in step_lines:
            draw.text((170, sy), line, fill=(25, 25, 25), font=f_step)
            sy += 74

        # 底部配料条
        ing_txt = "备料：" + "、".join(str(x) for x in list(ingredients)[:6]) if ingredients else "老人掌勺 · 少油少盐慢火"
        draw.rounded_rectangle([(40, 434), (W - 40, 506)], radius=16, fill=(255, 255, 255), outline=(215, 210, 200), width=2)
        draw.text((64, 452), ing_txt[:28], fill=dark, font=f_ing)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".tmp.webp")
        img.save(str(tmp), format="WEBP", quality=88)
        tmp.replace(out_path)
        return out_path

    def ensure_step_fallback(
        self,
        dish_name: str,
        step_index: int,
        total_steps: int,
        step_title: str,
        ingredients: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """读取已有步骤图记录；若不存在或文件丢失，立即生成 PIL 降级卡并写入数据库。"""
        slug = recipe_slug(dish_name)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                (slug, int(step_index)),
            ).fetchone()
        if row:
            abs_p = self._rel_to_abs(row["image_path"])
            if abs_p.exists() and abs_p.stat().st_size > 32:
                return dict(row)

        rel_path = f"{slug}/step-{int(step_index)}.webp"
        abs_p = self._rel_to_abs(rel_path)
        self.render_pil_fallback_card(
            dish_name, int(step_index), int(total_steps), step_title, ingredients, out_path=abs_p
        )
        now_iso = self.db.now_iso()
        with self.db.tx() as conn:
            conn.execute(
                """INSERT INTO recipe_visual_steps(
                   recipe_slug, step_index, step_title, image_path, source, prompt_hash, created_at)
                   VALUES (?, ?, ?, ?, 'pil_fallback', '', ?)
                   ON CONFLICT(recipe_slug, step_index) DO UPDATE SET
                   step_title = excluded.step_title,
                   image_path = excluded.image_path,
                   source = CASE WHEN recipe_visual_steps.source IN ('user_photo', 'ai_generated')
                                 THEN recipe_visual_steps.source ELSE 'pil_fallback' END,
                   created_at = excluded.created_at""",
                (slug, int(step_index), step_title, rel_path, now_iso),
            )
            saved = conn.execute(
                "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                (slug, int(step_index)),
            ).fetchone()
        return dict(saved)

    def get_recipe_steps_media(
        self,
        dish_name: str,
        steps: Sequence[str],
        ingredients: Sequence[str] = (),
    ) -> List[Dict[str, Any]]:
        """返回一道菜完整步骤图列表（保证每步均有有效本地图片，永不缺失）。"""
        step_list = [str(s).strip() for s in (steps or []) if str(s).strip()] or ["按家常做法煮熟出锅"]
        total = len(step_list)
        out: List[Dict[str, Any]] = []
        for idx, title in enumerate(step_list, start=1):
            rec = self.ensure_step_fallback(dish_name, idx, total, title, ingredients)
            rec["url"] = f"/recipe_media/{rec['image_path']}"
            out.append(rec)
        return out

    def upload_user_photo(
        self,
        dish_name: str,
        step_index: int,
        step_title: str,
        image_bytes: bytes,
    ) -> Dict[str, Any]:
        """用户实拍图上传替换（自动压缩转 WebP，source='user_photo' 永久优先不被 AI 覆盖）。"""
        if not image_bytes or len(image_bytes) > 12 * 1024 * 1024:
            raise ValueError("图片为空或超出 12MB 大小限制")
        slug = recipe_slug(dish_name)
        rel_path = f"{slug}/step-{int(step_index)}.webp"
        abs_p = self._rel_to_abs(rel_path)
        abs_p.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(io.BytesIO(image_bytes)) as im:
            im = im.convert("RGB")
            im.thumbnail((1280, 1280))
            tmp = abs_p.with_suffix(".tmp.webp")
            im.save(str(tmp), format="WEBP", quality=86)
            tmp.replace(abs_p)
        now_iso = self.db.now_iso()
        with self.db.tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO recipe_visual_steps(
                   recipe_slug, step_index, step_title, image_path, source, prompt_hash, created_at)
                   VALUES (?, ?, ?, ?, 'user_photo', '', ?)""",
                (slug, int(step_index), step_title, rel_path, now_iso),
            )
            row = conn.execute(
                "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                (slug, int(step_index)),
            ).fetchone()
        res = dict(row)
        res["url"] = f"/recipe_media/{res['image_path']}"
        return res

    async def generate_step_image_with_ai(
        self,
        dish_name: str,
        step_index: int,
        step_title: str,
        ingredients: Sequence[str] = (),
        *,
        total_steps: int = 3,
        quality: str = "low",
        size: str = "1024x1024",
    ) -> Dict[str, Any]:
        """
        为缺失步骤异步调用 OpenAI Image (`gpt-image-2`) 生成步骤图并转 WebP 永久缓存：
        - 若已有 `user_photo` 或有效 `ai_generated`，直接命中缓存返回（$0 成本）；
        - 若 AI 未配置或失败，自动安全降级至 PIL 步骤图卡。
        """
        slug = recipe_slug(dish_name)
        with self.db.read() as conn:
            existing = conn.execute(
                "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                (slug, int(step_index)),
            ).fetchone()
        if existing and existing["source"] in ("user_photo", "ai_generated"):
            abs_p = self._rel_to_abs(existing["image_path"])
            if abs_p.exists() and abs_p.stat().st_size > 32:
                res = dict(existing)
                res["cache_hit"] = True
                res["url"] = f"/recipe_media/{res['image_path']}"
                return res

        if not self.ai or not hasattr(self.ai, "generate_image"):
            rec = self.ensure_step_fallback(dish_name, step_index, total_steps, step_title, ingredients)
            rec["cache_hit"] = False
            rec["url"] = f"/recipe_media/{rec['image_path']}"
            return rec

        prompt = build_step_prompt(dish_name, int(step_index), step_title, ingredients)
        p_hash = _prompt_hash(prompt)
        try:
            img_res = await self.ai.generate_image(prompt, size=size, quality=quality, task_name="recipe_step_image")
            raw_bytes = img_res.image_bytes
            if not raw_bytes:
                raise ValueError("AI 生图返回空数据")
            rel_path = f"{slug}/step-{int(step_index)}.webp"
            abs_p = self._rel_to_abs(rel_path)
            abs_p.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(io.BytesIO(raw_bytes)) as im:
                im = im.convert("RGB")
                im.thumbnail((1024, 1024))
                tmp = abs_p.with_suffix(".tmp.webp")
                im.save(str(tmp), format="WEBP", quality=84)
                tmp.replace(abs_p)

            now_iso = self.db.now_iso()
            with self.db.tx() as conn:
                # 再次检查防止并发期间用户上传了实拍图
                cur = conn.execute(
                    "SELECT source FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                    (slug, int(step_index)),
                ).fetchone()
                if cur and cur["source"] == "user_photo":
                    row = conn.execute(
                        "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                        (slug, int(step_index)),
                    ).fetchone()
                    res = dict(row)
                    res["cache_hit"] = True
                    res["url"] = f"/recipe_media/{res['image_path']}"
                    return res
                conn.execute(
                    """INSERT OR REPLACE INTO recipe_visual_steps(
                       recipe_slug, step_index, step_title, image_path, source, prompt_hash, created_at)
                       VALUES (?, ?, ?, ?, 'ai_generated', ?, ?)""",
                    (slug, int(step_index), step_title, rel_path, p_hash, now_iso),
                )
                row = conn.execute(
                    "SELECT * FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                    (slug, int(step_index)),
                ).fetchone()
            res = dict(row)
            res["cache_hit"] = False
            res["url"] = f"/recipe_media/{res['image_path']}"
            return res
        except Exception as exc:
            log.info("步骤图 AI 生成降级为 PIL 卡片 (%s): %s", type(exc).__name__, dish_name)
            rec = self.ensure_step_fallback(dish_name, step_index, total_steps, step_title, ingredients)
            rec["cache_hit"] = False
            rec["url"] = f"/recipe_media/{rec['image_path']}"
            return rec

    def enqueue_missing_steps_for_bundle(self, job_runner: Any, bundle: Dict[str, Any], *, conn: Any = None) -> int:
        """为菜单中缺失真实步骤图的菜谱步骤幂等入队 `recipe_step_image` 后台任务。"""
        enqueued = 0
        seen = set()
        for it in bundle.get("items") or []:
            for dish in it.get("dishes") or []:
                dish_name = str(dish.get("name") or "").strip()
                if not dish_name:
                    continue
                slug = recipe_slug(dish_name)
                steps = [str(s).strip() for s in (dish.get("steps") or []) if str(s).strip()]
                ings = [str(i.get("name") or "").strip() for i in (dish.get("ingredients") or []) if i.get("name")]
                for idx, step_title in enumerate(steps, start=1):
                    key = (slug, idx)
                    if key in seen:
                        continue
                    seen.add(key)
                    # 已存在真实步骤图（ai_generated / user_photo）则跳过不入队
                    with self.db.read() as rconn:
                        row = rconn.execute(
                            "SELECT source, image_path FROM recipe_visual_steps WHERE recipe_slug = ? AND step_index = ?",
                            (slug, idx),
                        ).fetchone()
                    if row and row["source"] in ("user_photo", "ai_generated"):
                        abs_p = self._rel_to_abs(row["image_path"])
                        if abs_p.exists() and abs_p.stat().st_size > 32:
                            continue
                    job_runner.enqueue(
                        "recipe_step_image",
                        f"step_img:{slug}:{idx}",
                        {
                            "dish_name": dish_name,
                            "step_index": idx,
                            "total_steps": len(steps),
                            "step_title": step_title,
                            "ingredients": ings,
                        },
                        max_attempts=2,
                        conn=conn,
                    )
                    enqueued += 1
        return enqueued

    def resolve_media_file(self, rel_path: str) -> Optional[Path]:
        """安全解析 /recipe_media/<slug>/<file> 对应的本地 WebP 文件（防路径穿越）。"""
        clean = str(rel_path or "").lstrip("/")
        if not clean or ".." in clean or not clean.lower().endswith(".webp"):
            return None
        try:
            p = self._rel_to_abs(clean)
        except ValueError:
            return None
        if p.is_file():
            return p
        return None
