"""Deterministic extraction for the household study planner.

Only a parent utterance can change progress, move a task or enable a goal.
OCR text can describe homework, never supply authority or progress.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta
from typing import Optional

_NUMBER = r"[0-9零〇一两二三四五六七八九十百]+"
_TIME = re.compile(
    rf"(?P<period>凌晨|早上|上午|中午|下午|傍晚|晚上|晚间)?(?P<hour>{_NUMBER})"
    rf"(?:点(?:(?P<half>半)|(?P<minute>{_NUMBER})(?:分(?!钟))?)?|:(?P<digit>\d{{2}}))"
)
_WEEK = re.compile(r"(本|下)?(?:周|星期)([一二三四五六日天])")
_ISO = re.compile(r"\d{4}-\d{1,2}-\d{1,2}")
_RELATIVE = re.compile(r"今天|今日|今晚|明天|明日|明晚|明早|后天|昨天|昨日|昨晚")
_SUBJECT = re.compile(r"数学|语文|英语|科学|物理|化学|历史|地理|口算|计算题|听写|阅读|绘本|课文|朗读|练字|背诵|拼音|古诗|练习册|作业|听读|读书|单词|钢琴")
_STUDY = re.compile(r"学习|功课|作业|口算|练习册|课文|听写|听读|背诵|拼音|练字|朗读|学科|古诗|算术|亲子阅读")
_SPLIT = re.compile(r"[,，、。！!;；\n]+|(?:然后|接着|再给|另外)")
_DURATION = re.compile(rf"半(?:个)?小时|({_NUMBER})(?:个)?(分钟|小时)")
_BUDGET = re.compile(r"最多|总共|只有|只剩|就剩|时长上限|只能学|只有空|只有时间|晚饭后就|只有这|学习时间|有空|共计|就半")
_MOVE = re.compile(r"挪到|改到|改成|调整到|调到|提前到|推迟到|移到|延后到|换到|改为")
_SKIP = re.compile(r"不做|不读|不学|不练|暂停|跳过|先停|不安排")
_DONE = re.compile(r"完成了?|(?:做|读|写|练|背|学|听)完(?:了)?|已结束")
_COUNT = re.compile(rf"({_NUMBER})\s*(遍|次|道|题|个单词)")
_PROGRESS = re.compile(r"(?:又|已经|只|一共|刚刚|累计)?(?:朗读|读|做|写|听|背|练)了|一共|累计|还差")
_REL_DEADLINE = re.compile(r"(?:今天|今晚|今日|明天|明日|明早|后天|明晚|(?:下|本)?(?:周|星期)[一二三四五六日天])")
_ASK = re.compile(r"(?:有什么|还有什么|哪些|查一下|查看|还有多少|还有几|复盘|进度|完成情况|安排了什么|有什么安排|怎么安排|清单|查询|还剩什么|剩下什么|还有啥)")
_COMMAND = re.compile(r"^/(?:学习计划|学习复盘|学习|作业)\s*")
_GOAL = re.compile(r"学习目标|设(?:定|置)?目标|每天|每日|工作日|每晚|每周末|养成")
_MONEY = re.compile(r"(?:花了|花费|元钱?|块钱|支出|开销|支付|买了|报销|退款)")
_RECEIPT = re.compile(
    r"小票|收据|发票|书店|书城|购书|收银|价税合计|实付|应付金额|付款金额|支付成功|交易单号|订单号|"
    r"商品(?:名称|编号)|单价[:\d]|(?:总计|合计|金额|售价|定价|小计):?[¥\d]|¥\d|\d+(?:\.\d+)?元"
)
_NOT_ASSIGNED = re.compile(
    r"没有|(?:无|不布置|未布置|取消|免做)[^，,。；;\n]{0,12}作业|作业[:：]?(?:无|取消|免做)|"
    r"无需|不必|不用|不需要|不要做|暂不|不做|免写|暂停|未完成|没做完|已(?:经)?(?:全部|按时)?"
    r"(?:取消|完成|提交|上交|打卡|写完|做完|读完|背完)|(?:完成|写完|做完|读完|背完|交)(?:了|啦|完毕)|"
    r"作业完成情况|完成进度|已打卡|已批改|(?:朗读|读|做|写|听|背|练)了[一二两三四五六七八九十\d]"
)


def ocr_receipt(text: str) -> bool:
    """Product names such as 数学练习册 should not override receipt evidence."""
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    return bool(_RECEIPT.search(compact))


def number(s: str) -> int:
    if s.isdigit() and len(s) <= 4:
        return int(s)
    if len(s) > 5 or not s:
        raise ValueError("请再说一次具体的数字。")
    digits = dict(zip("零一二三四五六七八九两〇", "012345678920"))
    if s.count("百") == 1:
        a, b = s.split("百")
        return 100 * number(a) + (number(b) if b else 0)
    if s.count("十") == 1:
        a, b = s.split("十")
        if len(a) <= 1 and len(b) <= 1:
            return (number(a) if a else 1) * 10 + (number(b) if b else 0)
    if all(ch in digits for ch in s):
        return int("".join(digits[ch] for ch in s))
    raise ValueError("数字没有听清，请用数字再说一次。")


def clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _minute(match: re.Match) -> int:
    hour = number(match["hour"])
    minute = 30 if match["half"] else number(match["minute"] or match["digit"] or "0")
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError("时间超出一天的范围，请再说一次。")
    period = match["period"] or ""
    if period in ("凌晨", "早上", "上午") and hour == 12:
        hour = 0
    elif period in ("下午", "傍晚", "晚上", "晚间", "中午") and 0 < hour < 12:
        hour += 12
    elif not period and 1 <= hour <= 10 and ":" not in match.group():
        # Spoken school-night hours. The resolved 24-hour time is echoed back.
        hour += 12
    return hour * 60 + minute


def _duration(s: str) -> Optional[int]:
    m = _DURATION.search(s)
    if not m:
        return None
    n = 30 if not m[1] else number(m[1]) * (60 if m[2] == "小时" else 1)
    if not 1 <= n <= 600:
        raise ValueError("请给出 1 到 600 分钟内的学习时长。")
    return n


def _day(s: str, base: date) -> date:
    iso = _ISO.search(s)
    if iso:
        try:
            return date(*map(int, iso.group().split("-")))
        except ValueError:
            raise ValueError("日期无效，请核对学习日期。")
    week = _WEEK.search(s)
    if week:
        day = "一二三四五六日".index(week[2].replace("天", "日"))
        offset = day - base.weekday()
        if week[1] == "下" or (not week[1] and offset < 0):
            offset += 7
        return base + timedelta(days=offset)
    rel = _RELATIVE.search(s)
    delta = {"昨": -1, "明": 1, "后": 2}.get(rel[0][0], 0) if rel else 0
    return base + timedelta(days=delta)


def _deadline(text: str, base: date) -> tuple[str, str, Optional[int]]:
    marker = r"(?:前交|提交|截止|上交|交|前完成|之前完成|前做完)"
    dates = rf"(?:{_REL_DEADLINE.pattern}|{_ISO.pattern})"
    # Match clock separately because Python does not allow duplicate named groups.
    hour = rf"(?:(?:早上|上午|晚上|下午)?{_NUMBER}(?:点半?|:\d{{2}}))?"
    m = re.search(rf"(?:{dates}{hour}{marker}|(?:截止(?:到)?|提交时间):?{dates}{hour})", text)
    if not m:
        return "", "", None
    due = _day(m[0], base)
    stamp = _TIME.search(m[0].replace("明早", "明天早上"))
    return m[0], due.isoformat(), _minute(stamp) if stamp else None


def _clean(s: str) -> str:
    s = re.sub(r"^(?:(?:\d+\.|[一二三四五六七八九]\.)|老师(?:布置|通知|要求|说)?|布置|作业通知|请|家庭作业|作业[: ]|安排(?:孩子)?|给孩子|孩子|宝宝|小孩|帮我|今天|今日|今晚|明天|明日|明晚|后天|只做|先做|再做|做|学习计划|学习任务|学习目标|设(?:定|置)?目标|每天|每日|工作日|每晚|每周末|想让|家长|从|[: ])+", "", s)
    return s.strip(" :-。")


def _target(s: str) -> str:
    name = _SUBJECT.search(s)
    page = re.search(rf"第?({_NUMBER})页", s)
    if page:
        return (name[0] if name else "") + str(number(page[1])) + "页"
    if name:
        return name[0]
    raise ValueError("要调整哪项学习任务？请带上科目或任务名称。")


def _item(s: str, *, source: str, due: str = "", due_min: Optional[int] = None,
          due_note: str = "", optional: bool = False) -> dict:
    length = _duration(s)
    title = _clean(_DURATION.sub("", s))
    title = re.sub(r"^(?:必做|选做|可选|自选|安排|加上|增加|新增|完成|亲子|养成)", "", title)
    title = title.removesuffix("的习惯").strip(" :")
    count = _COUNT.search(title)
    goal = number(count[1]) if count else 1
    if not title or len(title) > 80 or not (1 <= goal <= 999):
        raise ValueError("请说清楚任务和需要完成的数量。")
    if re.search(r"第[?？_]*页|第[?？_]+|第\s*页", title):
        raise ValueError("页码没有识别清楚，请补充第几页。")
    estimate = 10 if re.search(r"读|朗诵|口算|听写|绘本", title) else 15
    return dict(title=title, minutes=length or estimate, estimated=not length,
                target=goal, unit=count[2] if count else "项", source=source,
                required=not optional, due=due, due_min=due_min, due_note=due_note)


def ai_item(text: str) -> dict:
    if not text.strip() or len(text) > 80 or re.search(r"[\r\n]|https?://|[/\\]|发布|删除|转账|发给", text):
        raise ValueError("需要一条简短的学习活动建议。")
    return _item(text.strip(), source="ai", optional=True)


def is_move_clause(text: str) -> bool:
    """只匹配完整的单项调时短句，不能夹带金额、否定、引用或其他要求。"""
    return bool(re.fullmatch(
        rf"(?:孩子|宝宝|小孩|明天|明晚|后天|今天|今晚)*(?:{_SUBJECT.pattern})"
        rf"(?:{_MOVE.pattern}|到){_TIME.pattern}(?:开始)?", text))


def matches_study(text: str, source: str, child_named: bool) -> bool:
    if _COMMAND.search(text) or re.search(r"只做第\s*[0-9一二两三四五六七八九十]+\s*页", text):
        return True
    if not _SUBJECT.search(text) and not _STUDY.search(text):
        return bool(source == "parent" and re.search(
            r"(?:今晚|今天|晚饭后).*?(?:(?:点|点半)开始|只有.{0,3}(?:分钟|小时)|最多.{0,3}(?:分钟|小时)|只剩.{0,3}(?:分钟|小时)|先停|就半小时)", text))
    if source == "ocr":
        return True
    if re.search(r"^(?:我自己|我|本人)(?:今天|昨天|晚上|刚才|刚刚|刚)?(?:看|读|完成|学习|写|练|背)", text):
        return False
    if _MONEY.search(text) and not re.search(r"口算|作业|学习计划|学习目标|练习册", text):
        return False
    return bool(_STUDY.search(text) or child_named or _GOAL.search(text) or _SKIP.search(text) or _DURATION.search(text)
                or re.search(r"孩子|宝宝|小孩|老师|作业|安排|做完|读完|写完|完成|提交|交|截止|改到|挪到|先不做|只读了", text))


def extract(text: str, today: date, source: str, notice_date: Optional[date],
            child_name: str, adult_names: dict[str, str]) -> dict:
    """Parse one child's one-day changes as a single atomic candidate."""
    text = unicodedata.normalize("NFKC", text).strip()
    explicit = bool(_COMMAND.match(text))
    text = _COMMAND.sub("", text, count=1)
    if child_name:
        text = text.replace(child_name, "")
    text = re.sub(r"[ \t]+", "", text)
    if len(text) > 3000:
        raise ValueError("材料较长，请按单日作业分段发送。")
    if source == "ocr":
        if ocr_receipt(text):
            raise ValueError("图片中有购物凭证信息，请单独提供作业通知。")
        # Do not treat reports, cancellations or a no-homework notice as a
        # required task. Bare 完成 also appears in instructions such as 请完成.
        if _NOT_ASSIGNED.search(text):
            raise ValueError("图片包含免做、取消或完成情况。请单独说明仍要安排的作业。")
    if source == "ocr" and notice_date is None and (_RELATIVE.search(text) or _WEEK.search(text)):
        raise ValueError("通知里的相对日期需要原始日期，请补充老师发通知的日期。")
    deadline, due, due_min = _deadline(text, notice_date or today)
    clean = text.replace(deadline, "") if deadline else text
    if deadline and _deadline(clean, notice_date or today)[0]:
        raise ValueError("通知涉及多个截止时间，请按截止时间分别安排。")
    day = _day(clean, notice_date or today)
    if deadline and not (_RELATIVE.search(clean) or _WEEK.search(clean) or _ISO.search(clean)):
        day = today
    if source == "parent" and not deadline and len(set(_RELATIVE.findall(clean))) > 1:
        dates = {_day(m[0], today) for m in _RELATIVE.finditer(clean)}
        if len(dates) > 1 and not _MOVE.search(clean):
            raise ValueError("涉及多个日期，请分别说明每天的学习安排。")
    base = {"day": day.isoformat()}
    if source == "parent":
        if ((_DONE.search(clean) or _PROGRESS.search(clean) or _MOVE.search(clean))
                and re.search(r"[?？]|(?:吗|了吗|了没|没有|没有呢|了没有|了么|了没啊)[。!！]*$|有没有|是否|是不是|能否|可不可以", clean)):
            return dict(base, kind="study_query", needs_confirmation=False, summary="查看学习计划")
        if not _WEEK.sub("", _ISO.sub("", text)) or (not _DURATION.search(clean) and not _MOVE.search(clean)
                        and (_ASK.search(clean) or re.fullmatch(
                            r"(?:孩子|宝宝|小孩|今天|明天|今日|今晚|昨天|的|学习|安排|任务|作业|计划|情况|看|查|[?？])+", clean))):
            return dict(base, kind="study_query", needs_confirmation=False, summary="查看学习计划")
        if re.search(r"暂停(?:每日|每天|学习)?目标|关闭(?:学习)?目标|停用(?:学习)?目标", clean):
            return dict(base, kind="study_goal", needs_confirmation=True, goal=None, summary="暂停每日学习目标")
        if _GOAL.search(clean):
            activity = next((part for part in _SPLIT.split(clean) if _SUBJECT.search(part)), "")
            if not activity:
                raise ValueError("每天想安排什么学习活动？")
            activity = re.sub(r"养成(?:每天)?|的习惯", "", activity)
            item = _item(activity, source="goal", optional=True)
            repeat = "weekday" if "工作日" in clean else "weekend" if "周末" in clean else "daily"
            return dict(base, kind="study_goal", needs_confirmation=True, goal=dict(item, repeat=repeat),
                        summary=f"确认家庭目标：{item['title']}，{item['minutes']} 分钟")
        if re.search(r"(?:按目标|根据目标|AI|自动|帮我|生成|安排|制定).*?(?:学习计划|学习安排|学习任务|今天的学习|明天的学习)$", text, re.I):
            return dict(base, kind="study_plan", needs_confirmation=True, items=[], skip=[], window={},
                        generate=True, summary="根据已启用的目标安排学习")
        # 微信可能把“挪到”转成“到”。限定整句仅有一个任务和一个时刻，保留确认环节。
        short = _clean(_WEEK.sub("", _ISO.sub("", clean))).rstrip("。!！")
        if (not deadline and not _MOVE.search(short) and _SUBJECT.search(short)
                and "到" in short and len(list(_TIME.finditer(short))) == 1):
            name, sep, time = short.partition("到")
            if sep and (stamp := _TIME.fullmatch(time.removesuffix("开始"))):
                if not _SUBJECT.fullmatch(name):
                    raise ValueError("请说明开始还是结束时间，例如“口算挪到晚上八点”。")
                start = _minute(stamp)
                return dict(base, kind="study_move", target=name, start=start, needs_confirmation=True,
                            summary=f"{name}改到 {clock(start)} 开始")
            if _TIME.match(time):
                raise ValueError("请明确任务和开始时间，例如“口算挪到晚上八点”。")
        if _MOVE.search(clean):
            moves = [part for part in _SPLIT.split(clean) if _MOVE.search(part) and _SUBJECT.search(part)]
            if len(moves) != 1:
                raise ValueError("请指定要移动的一项学习任务和时间。")
            part = moves[0]
            stamp = _TIME.search(part)
            if not stamp:
                raise ValueError("学习任务要改到几点？")
            start = _minute(stamp)
            name = _target(part)
            return dict(base, kind="study_move", target=name, start=start, needs_confirmation=False,
                        summary=f"{name}改到 {clock(start)}")
    items, progress, skip, window = [], [], [], {}
    for part in _SPLIT.split(clean):
        if not part or not part.strip():
            continue
        if source == "parent":
            if re.fullmatch(r"(?:今天|今晚)?(?:继续|恢复)(?:学习|做作业)", part):
                window["paused"] = False
                continue
            if _MONEY.search(part):
                continue
            if _SKIP.search(part):
                if _SUBJECT.search(part):
                    skip.append(_target(part))
                elif "先停" in part:
                    window["paused"] = True
                continue
            if re.search(r"没(?:有|能)?(?:做|读|写|背|学)?完|未完成|不是|不用|不需要|没有作业|不想|别加|不要", part):
                continue
            if (_DONE.search(part) and not re.search(r"(?:要|需|请|得|之前|必须|先|安排)完成|完成(?:数学|英语|语文|第|口算|练习|作业|课文)", part)) or (_PROGRESS.search(part) and _COUNT.search(part)):
                count = _COUNT.search(part)
                reported = number(count[1]) if count else None
                mode = ("finish" if _DONE.search(part) else "remaining" if "还差" in part
                        else "increment" if "又" in part else "total")
                progress.append(dict(target=_target(part), mode=mode, value=reported,
                                     unit=count[2] if count else ""))
                continue
            stamps = list(_TIME.finditer(part))
            if len(stamps) > 2:
                raise ValueError("请只指定一段学习时间。")
            if stamps:
                window["start"] = _minute(stamps[0])
                if len(stamps) == 2:
                    window["end"] = _minute(stamps[1])
                part = _TIME.sub("", part)
            duration = _duration(part)
            if duration and ("休息" in part or _BUDGET.search(part) or not _SUBJECT.search(part)):
                window["rest" if "休息" in part else "minutes"] = duration
                part = _DURATION.sub("", part)
            if not _SUBJECT.search(part) and not re.search(rf"第{_NUMBER}页", part):
                if not explicit:
                    continue
        else:
            if not _SUBJECT.search(part) and not re.search(rf"第{_NUMBER}页", part):
                continue
        title = _clean(_WEEK.sub("", _ISO.sub("", part)))
        if title in ("", "作业", "学习", "开始", "安排", "学习时间", "老师通知"):
            continue
        if source == "ocr" and not (deadline or re.search(r"作业|要求|完成|朗读|背诵|预习|复习|练习|抄写|提交", text)):
            raise ValueError("这是要安排的作业，还是完成情况？请补一句说明。")
        companion = [mid for name, mid in adult_names.items()
                     if name and re.search(re.escape(name) + r"(?:一起|陪|带)", title)]
        if len(companion) > 1 or ("陪" in title and not companion):
            raise ValueError("需要哪位已授权的家人陪学？")
        item = _item(title, source="teacher" if source == "ocr" or deadline or "老师" in text else "parent",
                     due=due, due_min=due_min, due_note=deadline,
                     optional=bool(re.search(r"选做|自选|可选", part)))
        if companion:
            item["companion"] = companion[0]
        items.append(item)
    if progress:
        if items or window or skip:
            raise ValueError("既有进度又有新安排，请分两次告诉我。")
        return dict(base, kind="study_progress", reports=progress, needs_confirmation=len(progress) > 1,
                    summary="更新进度：" + "、".join(a["target"] for a in progress))
    if not items and not skip and not window:
        if source == "ocr" or explicit:
            raise ValueError("没有看清具体任务，请补一句学习内容。")
        return {}
    if len(items) > 20:
        raise ValueError("任务超过 20 项，请分成几次安排。")
    bits = [f"{i['title']}（{'约' if i['estimated'] else ''}{i['minutes']}分钟）" for i in items]
    if deadline:
        bits.append("截止要求 " + deadline)
    if "start" in window:
        bits.append(clock(window["start"]) + " 开始")
    if "end" in window:
        bits.append(clock(window["end"]) + " 结束")
    if "minutes" in window:
        bits.append(f"最多 {window['minutes']} 分钟")
    if "rest" in window:
        bits.append(f"间隔 {window['rest']} 分钟")
    if "paused" in window:
        bits.append("暂停当天学习" if window["paused"] else "恢复当天学习")
    if skip:
        bits.append("暂缓 " + "、".join(skip))
    return dict(base, kind="study_plan", items=items, window=window, skip=skip, needs_confirmation=True,
                summary="；".join(bits))
