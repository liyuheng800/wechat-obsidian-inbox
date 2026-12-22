"""个人流水中的可验证原文片段。只产生候选，不能代表本人确认、推断付款人或扩大可见范围。"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Optional

MONEY_TYPES = {
    "expense": "支出", "income": "收入", "transfer": "转账",
    "advance": "垫付", "reimbursement": "报销回款", "ledger_refund": "退款",
}
MUTATIONS = {"ledger_edit", "ledger_void", "ledger_refund", "ledger_share", "ledger_unshare", "ledger_complete"}
LEDGER_KINDS = frozenset(MONEY_TYPES) | MUTATIONS | {"event", "expense_pending", "ledger_query", "ledger_clarify"}
MAX_CENTS = 99_999_999_999
CATEGORIES = {
    "交通": "交通|打车|出租车|地铁|公交|停车|滴滴|加油|高铁|车票|机票",
    "教育": "教育|文具|培训|书费|买书|学费|课程",
    "医疗": "医疗|看病|药费|买药|挂号|医院",
    "外食": "外食|早饭|早餐|午饭|午餐|晚餐|晚饭|外卖|吃饭|餐费|咖啡|奶茶|面馆",
    "买菜": "买菜|菜场|菜钱|菜市场|超市|水果|鸡蛋|豆腐|菠菜|番茄|青菜|牛奶|猪肉|小葱|买蛋|买肉|买鱼|土豆",
    "居家": "居家|水费|电费|房租|物业|燃气|话费",
    "娱乐": "娱乐|电影|游戏|门票",
    "购物": "购物|衣服|鞋子|网购|快递|淘宝",
}
EVENTS = {
    "亲子": "带孩子|陪孩子|带娃|陪娃|亲子|孩子第一次|第一次自己骑",
    "学习": "读了|读书|看书|看了书|背了|学了|学习了|练了",
    "运动": "跑步|跑了|骑车|健身|游泳|打球|锻炼|运动了",
    "家务": "打扫|做饭|收拾|拖地|洗衣|洗碗",
    "工作": "加班|开会|开了会|出差|上班|下班",
    "出行": "去公园|去了|逛了|旅游|旅行|到家|打车|坐车|坐地铁",
    "休闲": "看电影|看了电影|追剧|散步",
    "社交": "见了|聚餐|聚会",
    "心情": "心情|很开心|不开心|很难过",
}

_CN = "零〇一二两三四五六七八九"
_DIGITS = dict(zip(_CN, "001223456789"))
_UNITS = {"十": 10, "百": 100, "千": 1000}
_NUM = rf"[0-9{_CN}十百千万]+"
_FRACTION = rf"[0-9{_CN}]"
_AMOUNT = rf"{_NUM}(?:[.点]{_FRACTION}{{1,2}})?(?:元|块钱?|圆)?(?:{_FRACTION}(?:毛|角)?(?:{_FRACTION}分?)?)?(?:钱)?"
_PERIOD = re.compile(r"上个?月|上个?星期|上周|这周|本周|这(?:个)?月|本月|最近[0-9一二两三四五六七八九十]+天")
_DATE = re.compile(
    rf"(?:(?P<year>{_NUM})年)?(?P<month>{_NUM})月(?P<day>{_NUM})[号日]|"
    r"\d{4}-\d{1,2}-\d{1,2}|大前天|前天|昨天|昨日|昨晚|今天|今日|今晚|今早|"
    r"(?:上|这|本)?(?:周|星期)[一二三四五六日天]"
)
# 这些内容中出现的数字不能直接当作已经发生的个人交易。
_NONFACT = re.compile(
    r"预算|如果|假设|假如|比如|举例|例子|例如|打算|准备|计划|明天|明晚|后天|要花|想买|想写|预计|估计要|"
    r"没(?:有)?(?:买|花|付|去|消费|支出|收到|转|打车)|(?:不要|别|不必|不用|不想|不准|不需要|不)记|"
    r"转述|听说|据说|他说|她说|[妈爸奶爷师友张李]说|他花|她花|替我付|说.*花了|(?<!给)(?<!帮)(?:小[\u4e00-\u9fff]|妈妈|爸爸|奶奶|爷爷|孩子|同事|老公|老婆)(?:也|又)?(?:买|付|花|消费|支出)|"
    r"作业题|题目|应用题|数学题|试题|作文|练习题|写一篇|小说|文章|[「」“”\"]|^>|^#"
)
_FINANCE = re.compile(r"记账|花(?:了|钱|费)?|支付|消费|支出|收入|退款|退回|转账|垫付|报销|实付|付款|买菜|车费|打车")
_OUT = re.compile(r"花了|花费了?|消费了?|支出(?:了)?|支付了?|付了|实付|付款(?:了)?|收了我|共花了?")
_DIRECTIONS = (
    ("ledger_refund", r"退回(?:了)?|收到退款|退款(?:到账)?"),
    ("reimbursement", r"收到报销(?:款)?|报销(?:到账|回款)"),
    ("advance", r"垫付(?:了)?"),
    ("transfer", r"转账(?:了)?|转给[^0-9一二三四五六七八九十]{1,6}"),
    ("income", r"收入(?:了)?|赚了|工资到账|收到工资|收款(?:了)?"),
)
_UNCERTAIN = re.compile(r"大约|大概|差不多|左右|将近|估计|多块|多元|几十|几百|十几|[0-9一二三四五六七八九十百]多$|约\d")
_FOREIGN = re.compile(r"[$€£]|美元|美金|港币|港元|日元|欧元|英镑|外币|USD|EUR|JPY|HKD", re.I)
_PAYMENT_SUFFIX = r"(?:人民币)?[￥¥]?"
_PAYMENT_WORDS = re.compile(r"(?:一共|总共|总计|合计|共计|共)(?:花费?了?|支付了?|计)?")
_SPLIT = re.compile(r"[，,。；;！!、\n]+|(?=又(?:花|打车|买菜))")


def _category(text: str, table: dict) -> str:
    return next((key for key, expr in table.items() if re.search(expr, text)), "其他")


def _digits(s: str) -> str:
    return "".join(_DIGITS.get(ch, ch) for ch in s)


def _integer(text: str) -> int:
    """中文按位或按十百千展开。拒绝“一百二”等口语省略，以免误记 102 或 120。"""
    text = _digits(text)
    if text.isascii() and text.isdigit():
        return int(text)
    if "万" in text:
        hi, lo = text.split("万")
        if not hi or (len(lo) == 1 and lo != "0"):
            raise ValueError
        return _integer(hi) * 10000 + (_integer(lo) if lo else 0)
    result, last, buf = 0, 10000, ""
    for ch in text:
        if "0" <= ch <= "9":
            buf += ch
        elif ch in _UNITS:
            unit = _UNITS[ch]
            if unit >= last or (not buf and (unit != 10 or result)):
                raise ValueError
            if len(buf.lstrip("0")) > 1 or (buf and int(buf) == 0):
                raise ValueError
            result += (int(buf) if buf else 1) * unit
            last, buf = unit, ""
        else:
            raise ValueError
    if not result or (buf and last > 10 and not buf.startswith("0")) or len(buf.lstrip("0")) > 1:
        raise ValueError
    return result + int(buf or "0")


def parse_cents(raw: str) -> int:
    """不使用浮点数。非法精度、范围、方向或币种一律交给本人核对。"""
    value = _digits(re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw))).replace("点", ".")
    match = re.fullmatch(r"(?:人民币)?¥?([0-9十百千万]{1,16})(?:\.([0-9]{1,2}))?"
                         r"(?:(?:元|块|圆)(?:(\d)分|(\d)(?:毛|角)?(?:(\d)分?)?)?钱?)?", value)
    if not match:
        raise ValueError("请提供精确到分的人民币金额。")
    whole, decimal, fen_only, jiao, fen = match.groups()
    if decimal and (jiao or fen_only):
        raise ValueError("小数和角分不能混用。")
    fraction = decimal.ljust(2, "0") if decimal else (jiao or "0") + (fen_only or fen or "0")
    cents = _integer(whole) * 100 + int(fraction)
    if not 1 <= cents <= MAX_CENTS:
        raise ValueError("请核对金额。")
    return cents


def money(cents: int) -> str:
    return f"{'-' if cents < 0 else ''}{abs(cents) // 100}.{abs(cents) % 100:02d}"


def _day(m: re.Match, today: date) -> date:
    token = m[0]
    if m["month"]:
        return date(_integer(m["year"]) if m["year"] else today.year, _integer(m["month"]), _integer(m["day"]))
    if "-" in token:
        return date(*map(int, token.split("-")))
    if "周" in token or "星期" in token:
        idx = "一二三四五六日".index(token[-1].replace("天", "日"))
        return today + timedelta(days=idx - today.weekday() - (7 if token.startswith("上") else 0))
    offset = {"大前天": 3, "前天": 2}.get(token, int(token.startswith("昨")))
    return today - timedelta(days=offset)


def _period(text: str, today: date) -> tuple[date, date]:
    if m := _DATE.search(text):
        d = _day(m, today)
        return d, d
    p = _PERIOD.search(text)
    if not p:
        return today, today
    if p[0].startswith("最近"):
        n = _integer(p[0][2:-1])
        if not 1 <= n <= 366:
            raise ValueError
        return today - timedelta(days=n - 1), today
    if "月" in p[0]:
        end = today.replace(day=1) - timedelta(days=1) if p[0].startswith("上") else today
        return end.replace(day=1), end
    monday = today - timedelta(days=today.weekday())
    if p[0].startswith("上"):
        return monday - timedelta(days=7), monday - timedelta(days=1)
    return monday, today


def _action(kind: str, day: date, text: str, summary: str, confirm: bool = False, **fields) -> dict:
    return dict(kind=kind, date=day.isoformat(), text=text, summary=summary, needs_confirmation=confirm, **fields)


def clarify(message: str, day: date, text: str) -> dict:
    return _action("ledger_clarify", day, text, message)


def transaction_summary(a: dict) -> str:
    return f"{a['date']} {a['category']} · {MONEY_TYPES[a['kind']]} {money(a['amount_cents'])} 元"


def _transaction(kind: str, day: date, text: str, category: str, cents: int) -> dict:
    a = _action(kind, day, text, "", kind != "expense", category=category, amount_cents=cents)
    a["summary"] = transaction_summary(a)
    return a


def _amend(text: str, today: date) -> Optional[dict]:
    cmd = re.fullmatch(r"/(改账|撤账|退款|共享账|取消共享)\s*#?(\d+)(?:\s+(.+))?", text)
    if cmd:
        kind = {"改账": "ledger_edit", "撤账": "ledger_void", "退款": "ledger_refund",
                "共享账": "ledger_share", "取消共享": "ledger_unshare"}[cmd[1]]
        a = _action(kind, today, text, "", True, id=int(cmd[2]))
        if kind in ("ledger_edit", "ledger_refund"):
            a["amount_cents"] = parse_cents(cmd[3] or "")
        elif cmd[3]:
            raise ValueError
        return a
    if text.startswith("/"):
        return None
    correction = re.search(r"(?:改成|改为|实际是|应该是|刚才(?:那笔)?是|刚刚是|多记了?|少记了?|补记(?:金额)?|补上金额)(.+)$", text)
    undo = re.search(r"(?:撤销|撤回|作废|撤掉|撤账|只留日记|只记日记|只存日记)", text)
    if not (correction or undo):
        return None
    if not re.search(r"账|那笔|这笔|刚才|刚刚|上笔|上一笔|[元块]|打车|买菜|补记|补上金额|#\d+", text):
        return None
    if correction and not re.match(rf"^{_PAYMENT_SUFFIX}{_NUM}", correction[1]):
        return None
    if correction and re.search(r"点钟|点半|[点页道个本份斤克]$|分钟|小时", correction[1]):
        return None
    a = _action("ledger_void" if undo else "ledger_edit", today, text, "", True)
    if undo and undo[0].startswith("只"):
        a["keep_diary"] = True
    elif correction and correction[0].startswith("补"):
        a["kind"] = "ledger_complete"
    if m := re.search(r"#(\d+)", text):
        a["id"] = int(m[1])
    if m := _DATE.search(text):
        a["target_date"] = _day(m, today).isoformat()
    if re.search("刚才|刚刚|上笔|上一笔", text):
        a["recent"] = True
    a["category"] = _category(text, CATEGORIES)
    if correction:
        a["amount_cents"] = parse_cents(correction[1])
        if correction[0].startswith(("多记", "少记")):
            a["adjust"] = -1 if correction[0].startswith("多") else 1
        if m := re.search(rf"(?:那笔|这笔)({_AMOUNT})$", text[:correction.start()]):
            a["previous_cents"] = parse_cents(m[1])
    return a


def correct_pending(actions: list[dict], text: str, *, strict: bool = False) -> Optional[list[dict]]:
    """仅替换未提交候选的一个金额，多项同名时不作猜测。"""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    if re.search(r"别改|不要改|不改|没花|没买|撤销|取消", text):
        return None
    first = _SPLIT.split(text)[0]
    m = re.fullmatch(r"(?:(.*?)(?:改成|改为|实际是|应该是|刚才是|是))?(.+)", first)
    if not m:
        return None
    if strict:
        # 整句可能直接触发确认。金额前只接受明确的笔序或类别，不能吞掉否定和转述。
        prefix = m[1] or ""
        if first != text or (prefix and not re.fullmatch(r"第[一二三四五六七八九1-9]笔", prefix)
                             and not any(re.fullmatch(expr, prefix) for expr in CATEGORIES.values())):
            return None
    try:
        cents = parse_cents(m[2])
    except ValueError:
        return None
    cat = _category(m[1] or "", CATEGORIES)
    targets = [i for i, a in enumerate(actions) if a["kind"] in MONEY_TYPES and a["kind"] != "ledger_refund"]
    if idx := re.search(r"第([一二三四五六七八九1-9])笔", m[1] or ""):
        targets = targets[int(_digits(idx[1])) - 1:int(_digits(idx[1]))]
    elif cat != "其他":
        targets = [i for i in targets if actions[i].get("category") == cat]
    if len(targets) != 1:
        return None
    revised = list(actions)
    changed = revised[targets[0]] = dict(actions[targets[0]], amount_cents=cents, needs_confirmation=True)
    changed["summary"] = transaction_summary(changed)
    return revised


def _money_in_clause(clause: str, ctx: str, day: date, command: bool) -> Optional[dict]:
    category = _category(clause, CATEGORIES)
    if category == "其他" and ctx:
        category = _category(ctx, CATEGORIES)
    kind, amount = "expense", ""
    for direction, pattern in _DIRECTIONS:
        if found := re.search(pattern, clause):
            kind = direction
            amount = clause[found.end():]
            break
    else:
        if found := _OUT.search(clause):
            amount = clause[found.end():]
        elif found := _PAYMENT_WORDS.match(clause):
            if not ctx:
                return None
            amount = clause[found.end():]
        elif command or category != "其他":
            match = re.search(rf"{_PAYMENT_SUFFIX}{_AMOUNT}$", clause)
            if match and match.start() and clause[match.start()-1] not in "-+点.¥$" and (
                command or ("买了" in clause and "元" in match[0]) or re.search(r"(买菜|打车|午饭|早饭|晚饭|午餐|早餐|晚餐|车费|外卖|咖啡|地铁|公交|停车|买书|水费|房租|电费|话费|餐费|挂号|加油)$", clause[:match.start()])
            ):
                amount = match[0]
            elif command:
                amount = clause
        elif re.fullmatch(rf"给.{{1,8}}?{_NUM}(?:元|块)?", clause):
            return clarify("这笔是消费、转账还是垫付？暂未计入。", day, clause)
    # 只在已明确发生消费、币种无疑问时保留事件。时间、数量、假设和转账不得据此补记。
    if (kind == "expense" and _UNCERTAIN.search(clause) and not _FOREIGN.search(clause)
            and not re.search(r"小时|分钟|秒|天|公里|斤|公斤|单价|原价|标价|每个|人均|均摊|预计|预估", clause)
            and (_OUT.search(clause) or re.match(r"^(?:我)?(?:打车|买菜|午饭|晚饭|早餐|车费|停车|加油)", clause))):
        detail = ctx + "，" + clause if ctx else clause
        return _action("expense_pending", day, detail, f"{day} {category} · 只记事件，金额待补", category=category)
    if not amount:
        if _UNCERTAIN.search(clause) and (_FINANCE.search(clause) or category != "其他"):
            return clarify("请补充准确的人民币金额，暂未计入。", day, clause)
        return None
    if re.search(r"小时|分钟|秒钟|[个盒斤克本次张页件天份道岁人]$", amount):
        return None
    if _UNCERTAIN.search(clause) or _FOREIGN.search(clause) or re.search("打折|原价|标价|单价|每斤|每个|预计|定价|预估|人均|均摊", clause):
        return clarify("请补充准确的人民币金额，暂未计入。", day, clause)
    try:
        cents = parse_cents(amount)
    except ValueError:
        if command or re.search(r"[0-9一二三四五六七八九十百几]", amount):
            return clarify("请核对具体金额和币种，暂未计入。", day, clause)
        return None
    detail = ctx + "，" + clause if ctx else clause
    return _transaction(kind, day, detail, category, cents)


def parse_ledger(text: str, now: datetime) -> list[dict]:
    today = now.date()
    norm = unicodedata.normalize("NFKC", text).strip().rstrip("。!！")
    if not norm or len(norm) > 4096:
        return []
    cmd = re.match(r"^/(记账|查账|流水|家庭账|记事|日记|改账|撤账|退款|共享账|取消共享)(?:\s+|$)", norm)
    if norm.startswith("/") and not cmd:
        return []
    if cmd and cmd[1] in ("日记", "记事"):
        event = norm[cmd.end():].strip()
        if not event:
            return [clarify("请说要记录的事情。", today, norm)]
        return [_action("event", today, event, f"日记 · {event}", category=_category(event, EVENTS))]
    if not cmd and (_NONFACT.search(norm) or re.match(r"^[^:]{1,10}:", norm) or re.search(r"#[^0-9\s]", norm)):
        return []
    s = re.sub(r"\s+", "", norm)
    query = (cmd and cmd[1] in ("查账", "流水", "家庭账")) or (
        not cmd and re.search(r"(?:花了?多少|花了?几|支出多少|消费(?:了)?多少|收入多少|查账|查(?:看)?(?:我的)?流水|干了什么|做了什么|做了哪些事|做了啥|干了啥|账单|开销多少)", s)
    )
    try:
        if query:
            start, end = _period(s, today)
            return [_action("ledger_query", start, s, "查看流水", end_date=end.isoformat(),
                            category=_category(s, CATEGORIES), shared=bool(re.search(r"家庭|全家", s)))]
        if "?" in s or re.search("吗$|呢$|多少钱|是不是|多少元", s):
            return []
        if change := _amend(norm if cmd else s, today):
            return [change]
        if cmd and cmd[1] != "记账":
            return [clarify("请提供账目编号，需要改金额或退款时在编号后加空格和金额。", today, norm)]
        if cmd:
            s = s[3:]
        if _PERIOD.search(s) and not _DATE.search(s) and _FINANCE.search(s):
            return [clarify("这是哪天发生的？请说具体日期。", today, s)]
        return _parse_statements(s, today, bool(cmd))
    except (ValueError, OverflowError):
        return [clarify("请核对日期、账目编号和具体人民币金额。", today, s)]


def _parse_statements(s: str, today: date, command: bool) -> list[dict]:
    if re.search(r"[0-9],[0-9]", s):
        # 千分号或两个并列金额不应由程序擅自拼接。
        return [clarify("请分别说清楚金额，暂未计入。", today, s)]
    actions = []
    ctx, day = "", today
    for part in _SPLIT.split(s):
        if m := _DATE.search(part):
            day = _day(m, today)
            part = part[:m.start()] + part[m.end():]
            ctx = ""
        if not part:
            continue
        if day > today:
            return [clarify("请核对实际发生日期，未来的计划不计为支出。", today, s)]
        if _PAYMENT_WORDS.match(part) and any(a["kind"] == "expense" for a in actions):
            subtotal = sum(a["amount_cents"] for a in actions if a["kind"] == "expense")
            reported = parse_cents(_PAYMENT_WORDS.sub("", part, count=1))
            if subtotal != reported:
                return [clarify("分项和合计不一致，请分别核对。", day, s)]
            continue
        a = _money_in_clause(part, ctx, day, command)
        if a:
            actions.append(a)
            ctx = ""
        elif re.search("买了|买菜|购物|打车|车费|坐车|吃饭", part):
            ctx = part
        elif re.search(r"孩子|口算|作业|安排|计划|晚饭|晚餐", part) and not re.search(EVENTS["亲子"], part):
            ctx = ""
        elif (cat := _category(part, EVENTS)) != "其他":
            actions.append(_action("event", day, part, f"{day} {cat} · {part}", category=cat))
            ctx = ""
    if sum(a["kind"] in MONEY_TYPES for a in actions) > 1:
        for a in actions:
            a["needs_confirmation"] = True
    if not actions and command:
        return [clarify("请说明消费内容和准确金额，例如“打车 28 元”。", today, s)]
    return actions
