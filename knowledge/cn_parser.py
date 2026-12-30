"""
单一真源中文数词、复合量词、人民币整数分与防脏切分食材解析器（V3.1）：
- 统一解析：一百二(120)、二百五十(250)、一斤二两(600克)、两个半西红柿(2.5个)、50块整(5000分)、五毛(50分)
- 彻底消灭脏切分（绝不再产出 “半西红柿 / 二两鲈鱼 / 牛肉二百 / 西红柿两个和黄瓜”）
- 未明说存放区时继承 knowledge.ingredients.default_storage_zone，绝不硬覆盖为“冷藏”
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from .ingredients import default_storage_zone, is_known_food, normalize_ingredient_name

_CN_DIGIT_CHAR = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "俩": 2,
    "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT_CHAR = {"十": 10, "百": 100, "千": 1000, "万": 10000}

_NUM_CHARS = r"0-9零〇一二两俩三四五六七八九十百千万半点\."
_UNIT_PAT = r"(?:千克|公斤|毫升|ml|kg|克|g|升|l|斤|两|个|颗|根|把|盒|块|条|袋|包|份|只|枚|棵|瓣|片|朵|瓶|罐|棒|节|段|桶|板|卷|杯)"
_ZONE_FREEZE_RE = re.compile(r"(?:冷冻室?|速冻|冻肉|冻着)")
_ZONE_AMBIENT_RE = re.compile(r"(?:常温|室温|橱柜|柜子)")
_ZONE_FRIDGE_RE = re.compile(r"(?:冷藏室?|保鲜室?)")
_DIRTY_NAME_CHARS = re.compile(r"[0-9零〇一二两三四五六七八九十百千万半和跟与及、，,]")


def parse_cn_number(expr: str, *, allow_colloquial_hundreds: bool = True) -> Optional[float]:
    """
    统一中文与阿拉伯数字解析器：
    - 支持 '18.5'、'半'(0.5)、'两'(2)、'十二'(12)、'三十五'(35)、'二百五十'(250)
    - 支持口语省略（allow_colloquial_hundreds=True）：'一百二' -> 120、'二百五' -> 250、'一千五' -> 1500
    - 支持 '一点五' / '三点二五'
    """
    s = re.sub(r"\s+", "", unicodedata.normalize("NFKC", expr or ""))
    if not s:
        return None
    if s == "半":
        return 0.5
    # 纯阿拉伯数字或小数
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)

    # 中文小数：如 三点五 / 十八点五
    if "点" in s or "." in s:
        parts = re.split(r"[点.]", s, maxsplit=1)
        if len(parts) != 2 or not parts[1]:
            return None
        whole = parse_cn_number(parts[0], allow_colloquial_hundreds=allow_colloquial_hundreds) if parts[0] else 0.0
        if whole is None:
            return None
        frac_digits = []
        for ch in parts[1]:
            if ch.isdigit():
                frac_digits.append(ch)
            elif ch in _CN_DIGIT_CHAR:
                frac_digits.append(str(_CN_DIGIT_CHAR[ch]))
            else:
                return None
        return float(f"{int(whole)}.{''.join(frac_digits)}")

    # 仅含中文数字（如 "二五" 拒绝，除非含单位）
    if all(ch in _CN_DIGIT_CHAR for ch in s):
        if len(s) == 1:
            return float(_CN_DIGIT_CHAR[s])
        return None

    # 递归处理 “万”
    if "万" in s:
        hi_s, lo_s = s.split("万", 1)
        hi = parse_cn_number(hi_s, allow_colloquial_hundreds=False) if hi_s else None
        if hi is None or hi <= 0:
            return None
        if not lo_s:
            return hi * 10000.0
        if len(lo_s) == 1 and lo_s in _CN_DIGIT_CHAR and allow_colloquial_hundreds:
            return hi * 10000.0 + _CN_DIGIT_CHAR[lo_s] * 1000.0
        lo = parse_cn_number(lo_s, allow_colloquial_hundreds=allow_colloquial_hundreds)
        if lo is None:
            return None
        return hi * 10000.0 + lo

    total = 0
    current: Optional[int] = None
    last_unit = 10000
    saw_zero = False

    for ch in s:
        if ch.isdigit():
            d = int(ch)
            current = d if current is None else current * 10 + d
        elif ch in _CN_DIGIT_CHAR:
            d = _CN_DIGIT_CHAR[ch]
            if d == 0:
                saw_zero = True
                current = 0
            else:
                if current is not None and current != 0:
                    return None
                current = d
        elif ch in ("十", "百", "千"):
            unit = _CN_UNIT_CHAR[ch]
            if unit >= last_unit:
                return None
            if current is None:
                if unit == 10 and total == 0:
                    val = 1
                else:
                    return None
            else:
                if current == 0:
                    return None
                val = current
            total += val * unit
            last_unit = unit
            current = None
            saw_zero = False
        else:
            return None

    if current is not None:
        if last_unit > 10 and not saw_zero:
            if allow_colloquial_hundreds and 1 <= current <= 9:
                # 一百二 -> 120, 一千五 -> 1500
                total += current * (last_unit // 10)
            else:
                return None
        else:
            total += current

    return float(total) if total > 0 or s in ("零", "〇", "0") else None


def parse_money_cents(raw: str, *, allow_colloquial_hundreds: bool = False) -> int:
    """
    统一人民币金额转整数分（严禁浮点误差）：
    支持：18.5、18块5、18元5角、50块整、50元整、五毛、五毛钱、三块五、两块八毛五、¥128.00。
    """
    s = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw or ""))
    s = re.sub(r"^(?:人民币)?[￥¥]?", "", s)
    s = re.sub(r"(?:整|正|钱)$", "", s)
    if not s:
        raise ValueError("请提供精确到分的人民币金额。")

    # 纯角/毛/分：如 五毛 / 5角 / 八毛五 / 5分
    m_small = re.fullmatch(r"([0-9零〇一二两三四五六七八九])(?:毛|角)(?:([0-9零〇一二两三四五六七八九])分?)?", s)
    if m_small:
        jiao = int(m_small.group(1)) if m_small.group(1).isdigit() else _CN_DIGIT_CHAR[m_small.group(1)]
        fen = 0
        if m_small.group(2):
            fen = int(m_small.group(2)) if m_small.group(2).isdigit() else _CN_DIGIT_CHAR[m_small.group(2)]
        cents = jiao * 10 + fen
        if cents <= 0:
            raise ValueError("金额必须大于 0。")
        return cents

    m_fen = re.fullmatch(r"([0-9零〇一二两三四五六七八九]{1,2})分", s)
    if m_fen:
        val = parse_cn_number(m_fen.group(1), allow_colloquial_hundreds=False)
        if val is None or val <= 0 or val >= 100:
            raise ValueError("请核对金额。")
        return int(round(val))

    # 阿拉伯小数（可选单位）：18.5 / 18.50元 / 18块
    s_dot = s.replace("点", ".")
    m_dec = re.fullmatch(r"([0-9零〇一二两三四五六七八九十百千万]{1,16})(?:\.([0-9零〇一二两三四五六七八九]{1,2}))?(?:元|块|圆)?(?:整|正)?", s_dot)
    if m_dec:
        whole_val = parse_cn_number(m_dec.group(1), allow_colloquial_hundreds=allow_colloquial_hundreds)
        if whole_val is None or whole_val != int(whole_val):
            raise ValueError("请提供精确到分的人民币金额。")
        frac_str = ""
        if m_dec.group(2):
            for ch in m_dec.group(2):
                frac_str += ch if ch.isdigit() else str(_CN_DIGIT_CHAR[ch])
        frac_cents = int(frac_str.ljust(2, "0")) if frac_str else 0
        cents = int(whole_val) * 100 + frac_cents
        if cents <= 0 or cents > 99_999_999_999:
            raise ValueError("请核对金额。")
        return cents

    # 元/块 + 角/毛/分：18块5、18块5毛、18元5角2分、18元5分、三块半
    m_mixed = re.fullmatch(
        r"([0-9零〇一二两三四五六七八九十百千万]{1,16})(?:元|块|圆)(?:(半)|([0-9零〇一二两三四五六七八九])分|([0-9零〇一二两三四五六七八九])(?:毛|角)?(?:([0-9零〇一二两三四五六七八九])分?)?)",
        s,
    )
    if m_mixed:
        whole_val = parse_cn_number(m_mixed.group(1), allow_colloquial_hundreds=allow_colloquial_hundreds)
        if whole_val is None or whole_val != int(whole_val):
            raise ValueError("请提供精确到分的人民币金额。")
        if m_mixed.group(2) == "半":
            frac_cents = 50
        elif m_mixed.group(3):
            f_ch = m_mixed.group(3)
            frac_cents = int(f_ch) if f_ch.isdigit() else _CN_DIGIT_CHAR[f_ch]
        else:
            j_ch = m_mixed.group(4)
            jiao = int(j_ch) if j_ch.isdigit() else _CN_DIGIT_CHAR[j_ch]
            fen = 0
            if m_mixed.group(5):
                f_ch = m_mixed.group(5)
                fen = int(f_ch) if f_ch.isdigit() else _CN_DIGIT_CHAR[f_ch]
            frac_cents = jiao * 10 + fen
        cents = int(whole_val) * 100 + frac_cents
        if cents <= 0 or cents > 99_999_999_999:
            raise ValueError("请核对金额。")
        return cents

    raise ValueError("请提供精确到分的人民币金额。")


def _extract_zone(seg: str) -> Optional[str]:
    if _ZONE_FREEZE_RE.search(seg):
        return "冷冻"
    if _ZONE_AMBIENT_RE.search(seg):
        return "常温"
    if _ZONE_FRIDGE_RE.search(seg):
        return "冷藏"
    return None


def _clean_food_name(raw: str) -> Optional[str]:
    name = re.sub(r"^(?:新鲜|冰鲜|冷冻|冷藏|有机|精选|鲜活)", "", raw.strip())
    if not name or len(name) > 10:
        return None
    # 已知标准食材（如 五花肉 / 三文鱼 / 四季豆 / 千张）直接放行，避免被食材本身自带的数字字符误拦
    if is_known_food(name):
        return name
    if _DIRTY_NAME_CHARS.search(name):
        return None
    if any(w in name for w in ("今天", "明天", "买了", "吃了", "怎么", "录入", "添加", "送人", "花了")):
        return None
    return name


def _parse_single_segment(seg: str) -> Optional[Dict[str, Any]]:
    explicit_zone = _extract_zone(seg)
    s = re.sub(r"^(?:冷冻室里?有|冷藏室里?有|常温有|冰箱里?还有|冰箱里?有|家里还有|还有|有)", "", seg).strip()
    if not s:
        return None

    def _build(name_raw: str, qty: float, unit: str) -> Optional[Dict[str, Any]]:
        name = name_raw.strip()
        # 仅当剥离“儿/的”后属于已知食材才去儿化（保留“儿童…”）
        if name.startswith("儿"):
            cand = name[1:].removeprefix("的")
            if is_known_food(cand):
                name = cand
        name = _clean_food_name(name)
        if not name or qty <= 0:
            return None
        zone = explicit_zone or default_storage_zone(name)
        return {"name": name, "quantity": qty, "unit": unit, "storage_zone": zone}

    num_expr = rf"(?:\d+(?:\.\d+)?|[零〇一二两俩三四五六七八九十百千万半点]+)"

    # 1. 复合重量：一斤二两鲈鱼 / 鲈鱼一斤二两 / 1斤3两牛肉 -> 换算为精确克重
    m_jl_pre = re.fullmatch(rf"({num_expr})\s*斤\s*({num_expr})\s*两(?:的)?\s*([\u4e00-\u9fa5A-Za-z]+)", s)
    if m_jl_pre:
        j = parse_cn_number(m_jl_pre.group(1))
        l = parse_cn_number(m_jl_pre.group(2))
        if j is not None and l is not None and j > 0 and 0 < l < 10:
            return _build(m_jl_pre.group(3), j * 500.0 + l * 50.0, "克")

    m_jl_post = re.fullmatch(rf"([\u4e00-\u9fa5A-Za-z]+?)\s*({num_expr})\s*斤\s*({num_expr})\s*两", s)
    if m_jl_post:
        j = parse_cn_number(m_jl_post.group(2))
        l = parse_cn_number(m_jl_post.group(3))
        if j is not None and l is not None and j > 0 and 0 < l < 10:
            return _build(m_jl_post.group(1), j * 500.0 + l * 50.0, "克")

    # 2. 复合带半量词：两个半西红柿 / 西红柿两个半 / 一斤半排骨 / 排骨一斤半
    m_hb_pre = re.fullmatch(rf"({num_expr})\s*({_UNIT_PAT})半(?:的)?\s*([\u4e00-\u9fa5A-Za-z]+)", s, re.I)
    if m_hb_pre:
        qv = parse_cn_number(m_hb_pre.group(1))
        if qv is not None and qv > 0:
            return _build(m_hb_pre.group(3), qv + 0.5, m_hb_pre.group(2))

    m_hb_post = re.fullmatch(rf"([\u4e00-\u9fa5A-Za-z]+?)\s*({num_expr})\s*({_UNIT_PAT})半", s, re.I)
    if m_hb_post:
        qv = parse_cn_number(m_hb_post.group(2))
        if qv is not None and qv > 0:
            return _build(m_hb_post.group(1), qv + 0.5, m_hb_post.group(3))

    # 3. 名称 + 数量 + 单位（如 牛肉二百五十克 / 牛腩500克 / 菠菜一把 / 西红柿两个）
    m_post = re.fullmatch(rf"([\u4e00-\u9fa5A-Za-z]+?)\s*({num_expr})\s*({_UNIT_PAT})儿?", s, re.I)
    if m_post:
        qv = parse_cn_number(m_post.group(2))
        if qv is not None and qv > 0:
            res = _build(m_post.group(1), qv, m_post.group(3))
            if res:
                return res

    # 4. 数量 + 单位 + 名称（如 4个西红柿 / 两盒儿豆腐 / 半斤猪肉 / 10只鲜虾）
    m_pre = re.fullmatch(rf"({num_expr})\s*({_UNIT_PAT})(?:儿?的|儿|的)?\s*([\u4e00-\u9fa5A-Za-z]+)", s, re.I)
    if m_pre:
        qv = parse_cn_number(m_pre.group(1))
        if qv is not None and qv > 0:
            res = _build(m_pre.group(3), qv, m_pre.group(2))
            if res:
                return res

    # 5. 纯短食材名：已知标准食材（如 五花肉/三文鱼/四季豆/千张）直接放行，避免被自带数词误杀
    if is_known_food(s):
        return _build(s, 1.0, "份")
    if (
        re.fullmatch(r"[\u4e00-\u9fa5]{2,5}", s)
        and not re.search(r"[半一二两三四五六七八九十百千万斤克两升把盒块条袋包瓶罐颗枚只个根]", s)
    ):
        return _build(s, 1.0, "份")

    return None


def parse_inventory_items(text: str) -> Optional[List[Dict[str, Any]]]:
    """
    防脏切分的口语食材清单解析器：
    - 先按标点切分，并在安全连词（“和/以及/还有/跟/加上”）后跟数字或已知食材时自动拆分
      （如 “西红柿两个和黄瓜一根” -> [西红柿2个, 黄瓜1根]）；
    - 任一片段存在歧义或脏切分风险时整体返回 None，交由 AI 或澄清，绝不静默造出脏食材名。
    """
    cleaned = re.sub(
        r"^(?:食材|库存|加菜|买菜|录入|添加|冰箱里还有|冰箱还有|冰箱里有|冰箱有|家里还有)[：:\s]*",
        "",
        (text or "").strip(),
    )
    if not cleaned:
        return None

    # 安全拆分连词：如 “西红柿两个和黄瓜一根” / “6个鸡蛋和两盒豆腐” / “菠菜一把还有排骨一斤”
    # 使用捕获组保留量词，避免变长 look-behind 报错
    split_conj = re.sub(
        rf"({_UNIT_PAT}儿?)\s*(?:以及|还有|加上|和|跟|与)\s*",
        r"\1，",
        cleaned,
        flags=re.I,
    )
    split_conj = re.sub(
        r"(?:以及|还有|加上|和|跟)\s*(?=[半一二两三四五六七八九十0-9])",
        "，",
        split_conj,
    )

    raw_parts = [p.strip() for p in re.split(r"[,，、;；\n]+", split_conj) if p.strip()]
    if not raw_parts:
        return None

    # 跨标点合并“食材名 + 标点 + 纯量词数量”（如语音断句 “五花肉，一斤” -> “五花肉一斤”）
    num_only = rf"(?:\d+(?:\.\d+)?|[零〇一二两俩三四五六七八九十百千万半点]+)"
    pure_qty_re = re.compile(rf"^{num_only}\s*(?:斤\s*{num_only}\s*两|{_UNIT_PAT}半|{_UNIT_PAT}儿?)$", re.I)
    merged_parts: List[str] = []
    idx = 0
    while idx < len(raw_parts):
        cur = raw_parts[idx]
        if (
            idx + 1 < len(raw_parts)
            and re.fullmatch(r"[\u4e00-\u9fa5A-Za-z]{2,8}", cur)
            and not pure_qty_re.fullmatch(cur)
            and pure_qty_re.fullmatch(raw_parts[idx + 1])
        ):
            merged_parts.append(cur + raw_parts[idx + 1])
            idx += 2
            continue
        merged_parts.append(cur)
        idx += 1
    raw_parts = merged_parts

    parsed: List[Dict[str, Any]] = []
    for seg in raw_parts:
        item = _parse_single_segment(seg)
        if item is None:
            return None
        parsed.append(item)

    return parsed if parsed else None
