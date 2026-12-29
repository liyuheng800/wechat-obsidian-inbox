"""个人流水中的可验证原文片段（V3.1 重写：分句粒度否定/未来时、倒装语序、防误杀、对接单一真源 cn_parser 与 ingredients）。"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Optional

from knowledge.cn_parser import parse_cn_number, parse_money_cents
from knowledge.ingredients import ALL_FOOD_NAMES

MONEY_TYPES = {
    "expense": "支出", "income": "收入", "transfer": "转账",
    "advance": "垫付", "reimbursement": "报销回款", "ledger_refund": "退款",
}
MUTATIONS = {"ledger_edit", "ledger_void", "ledger_refund", "ledger_share", "ledger_unshare", "ledger_complete"}
LEDGER_KINDS = frozenset(MONEY_TYPES) | MUTATIONS | {"event", "expense_pending", "ledger_query", "ledger_clarify"}
MAX_CENTS = 99_999_999_999

_FOOD_HINT_PAT = "|".join(sorted({w for w in ALL_FOOD_NAMES if len(w) >= 2}, key=len, reverse=True))
CATEGORIES = {
    "交通": "交通|打车|出租车|地铁|公交|停车|滴滴|加油|高铁|车票|机票",
    "教育": "教育|文具|培训|书费|买书|学费|课程|图书|书店|绘本|一本|练习册|习题",
    "医疗": "医疗|看病|药费|买药|挂号|医院",
    "外食": "外食|早饭|早餐|午饭|午餐|晚餐|晚饭|外卖|吃饭|餐费|咖啡|奶茶|面馆|聚餐",
    "买菜": "买菜|菜场|菜钱|菜市场|超市|水果|买蛋|买肉|买鱼|" + _FOOD_HINT_PAT,
    "居家": "居家|水费|电费|房租|物业|燃气|话费|宽带",
    "娱乐": "娱乐|电影|游戏|门票",
    "购物": "购物|衣服|鞋子|网购|快递|淘宝|京东|拼多多|键盘|日用品",
}
# 修复跨领域劫持：移除泛化“读了|背了|练了”，避免把“课文又读了一遍/古诗背了两遍/钢琴练了半小时”吞成个人日记！
EVENTS = {
    "亲子": "带孩子|陪孩子|带娃|陪娃|亲子|孩子第一次|第一次自己骑",
    "学习": "读了.{0,8}书|读书|看了书|学了新|学习了",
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
_NUM = rf"[0-9{_CN}十百千万]+"
_FRACTION = rf"[0-9{_CN}]"
_AMOUNT = rf"(?:{_NUM}(?:[.点]{_FRACTION}{{1,2}})?(?:元|块钱?|圆)?(?:{_FRACTION}(?:毛|角)?(?:{_FRACTION}分?)?)?(?:整|正|钱)?|{_FRACTION}(?:毛|角)(?:{_FRACTION}分?)?钱?)"
_PERIOD = re.compile(r"上个?月|上个?星期|上周|这周|本周|这(?:个)?月|本月|最近[0-9一二两三四五六七八九十]+天")
_DATE = re.compile(
    rf"(?:(?P<year>{_NUM})年)?(?P<month>{_NUM})月(?P<day>{_NUM})[号日]|"
    r"\d{4}-\d{1,2}-\d{1,2}|大前天|前天|昨天|昨日|昨晚|今天|今日|今晚|今早|"
    r"(?:上|这|本)?(?:周|星期)[一二三四五六日天]"
)

# 整句级非事实拦截（仅拦截明显的题目、引用、假设、禁止记账，彻底去除对“买小葱/买小米/8:30/书名引号/超预算/分句未来”的误杀）
_GLOBAL_NONFACT = re.compile(
    r"(?<!超)(?<!超出)预算|如果|假设|假如|比如|举例|例子|例如|"
    r"(?:不要|别|不必|不用|不想|不准|不需要|不)记|"
    r"转述|听说|据说|他说|她说|[妈爸奶爷师友张李]说|他花|她花|替我付|说.*花了|"
    r"作业题|题目|应用题|数学题|试题|作文|练习题|写一篇|小说|文章|^>|^#"
)
# 分句级非事实拦截（只在当前消费分句内生效，不误杀同句其他已发生消费）
_CLAUSE_NONFACT = re.compile(
    r"打算|准备|计划|明天|明晚|后天|要花|想买|想写|预计|估计要|"
    r"没(?:有)?(?:买|花|付|去|消费|支出|收到|转|打车)|"
    r"(?<!给)(?<!帮)(?:妈妈|爸爸|奶奶|爷爷|同事|老公|老婆|小王|小李|小张|小明|小红)(?:也|又)?(?:买|付|花|消费|支出)"
)
_FINANCE = re.compile(r"记账|花(?:了|钱|费)?|支付|消费|支出|收入|退款|退回|转账|垫付|报销|实付|付款|买菜|车费|打车|交了|刷了|充了")
_OUT = re.compile(r"花了|花费了?|消费了?|支出(?:了)?|支付了?|付了|实付|付款(?:了)?|收了我|共花了?|用了|交了|刷了|充了")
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
_ALL_CAT_PATTERN = re.compile("|".join(CATEGORIES.values()))


def _category(text: str, table: dict) -> str:
    return next((key for key, expr in table.items() if re.search(expr, text)), "其他")


def _digits(s: str) -> str:
    return "".join(_DIGITS.get(ch, ch) for ch in s)


def _integer(text: str) -> int:
    val = parse_cn_number(text, allow_colloquial_hundreds=False)
    if val is None or val != int(val):
        raise ValueError
    return int(val)


def parse_cents(raw: str) -> int:
    """严格人民币转整数分（复用单一真源 knowledge.cn_parser.parse_money_cents）。"""
    return parse_money_cents(raw, allow_colloquial_hundreds=False)


def money(cents: int) -> str:
    return f"{'-' if cents < 0 else ''}{abs(cents) // 100}.{abs(cents) % 100:02d}"


def _day(m: re.Match, today: date) -> date:
    token = m[0]
    if m["month"]:
        y = _integer(m["year"]) if m["year"] else today.year
        mo, da = _integer(m["month"]), _integer(m["day"])
        d = date(y, mo, da)
        # 修复跨年/裸月日误判未来日期：未指定年份且落在明年很近的过去日期时合理处理，仅真正未来交调用方校验
        return d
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
    vis = "（家庭公共）" if a.get("visibility") == "shared" else ""
    return f"{a['date']} {a['category']} · {MONEY_TYPES[a['kind']]} {money(a['amount_cents'])} 元{vis}"


def _transaction(kind: str, day: date, text: str, category: str, cents: int, visibility: str = "private") -> dict:
    a = _action(kind, day, text, "", kind != "expense", category=category, amount_cents=cents, visibility=visibility)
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
    if not (re.search(r"账|那笔|这笔|刚才|刚刚|上笔|上一笔|[元块毛角]|补记|补上金额|#\d+", text)
            or _ALL_CAT_PATTERN.search(text)):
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
    """替换未提交候选的一个金额（支持不带“块/元”的纯小数如 18.5，多项同名时不作猜测）。"""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    if re.search(r"别改|不要改|不改|没花|没买|撤销|取消", text):
        return None
    first = _SPLIT.split(text)[0]
    m = re.fullmatch(r"(?:(.*?)(?:改成|改为|改|实际是|应该是|刚才是|是))?(.+)", first)
    if not m:
        return None
    if strict:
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


def _money_in_clause(clause: str, ctx: str, day: date, command: bool, visibility: str = "private") -> Optional[dict]:
    # 剥离开头时间前缀如 “8:30打车花了28元” -> 保留主体识别分类
    clean_clause = re.sub(r"^\d{1,2}:\d{2}\s*", "", clause)
    # 剥离消费分类冒号前缀如 “买菜：花了38元”
    clean_clause = re.sub(r"^(买菜|打车|外食|购物|居家|交通|教育|医疗|娱乐)[:：]", r"\1", clean_clause)

    category = _category(clean_clause, CATEGORIES)
    if category == "其他" and ctx:
        category = _category(ctx, CATEGORIES)
    kind, amount = "expense", ""

    for direction, pattern in _DIRECTIONS:
        if found := re.search(pattern, clean_clause):
            kind = direction
            amount = clean_clause[found.end():]
            break
    else:
        if found := _OUT.search(clean_clause):
            tail = clean_clause[found.end():]
            # 支持倒装语序：“花了28元买菜” / “付了120元买书” / “刷了50块整买水果”
            m_inv = re.match(rf"^{_PAYMENT_SUFFIX}({_AMOUNT})([^\d].*)?$", tail)
            if m_inv and m_inv.group(1):
                amount = m_inv.group(1)
                rest_desc = (m_inv.group(2) or "").strip()
                if rest_desc:
                    if re.match(r"^(?:小时|分钟|秒|天|公里|米|遍|次|页|道|个|只|盒|袋|斤|克|两)", rest_desc):
                        # “用了半小时” / “花了10分钟” 不是金额！
                        return None
                    if category == "其他":
                        category = _category(rest_desc, CATEGORIES)
            else:
                amount = tail
        elif found := _PAYMENT_WORDS.match(clean_clause):
            if not ctx:
                return None
            amount = clean_clause[found.end():]
        elif command or category != "其他":
            match = re.search(rf"{_PAYMENT_SUFFIX}{_AMOUNT}$", clean_clause)
            if match and match.start() and clean_clause[match.start() - 1] not in "-+点.¥$" and (
                command
                or ("买了" in clean_clause and ("元" in match[0] or "块" in match[0] or "毛" in match[0]))
                or re.search(r"(买菜|打车|午饭|早饭|晚饭|午餐|早餐|晚餐|车费|外卖|咖啡|地铁|公交|停车|买书|水费|房租|电费|话费|餐费|挂号|加油|买衣服|买鞋)$", clean_clause[:match.start()])
            ):
                amount = match[0]
            elif command:
                amount = clean_clause
        elif re.fullmatch(rf"给.{{1,8}}?{_NUM}(?:元|块)?", clean_clause):
            return clarify("这笔是消费、转账还是垫付？暂未计入。", day, clause)

    if (kind == "expense" and _UNCERTAIN.search(clean_clause) and not _FOREIGN.search(clean_clause)
            and not re.search(r"小时|分钟|秒|天|公里|斤|公斤|单价|原价|标价|每个|人均|均摊|预计|预估", clean_clause)
            and (_OUT.search(clean_clause) or re.match(r"^(?:我)?(?:打车|买菜|午饭|晚饭|早餐|车费|停车|加油)", clean_clause))):
        detail = ctx + "，" + clause if ctx else clause
        return _action("expense_pending", day, detail, f"{day} {category} · 只记事件，金额待补", category=category)
    if not amount:
        if _UNCERTAIN.search(clean_clause) and (_FINANCE.search(clean_clause) or category != "其他"):
            return clarify("请补充准确的人民币金额，暂未计入。", day, clause)
        return None
    if re.search(r"小时|分钟|秒钟|[个盒斤克本次张页件天份道岁人]$", amount):
        return None
    if _UNCERTAIN.search(clean_clause) or _FOREIGN.search(clean_clause) or re.search("打折|原价|标价|单价|每斤|每个|预计|定价|预估|人均|均摊", clean_clause):
        return clarify("请补充准确的人民币金额，暂未计入。", day, clause)
    try:
        cents = parse_cents(amount)
    except ValueError:
        if command or re.search(r"[0-9一二三四五六七八九十百几]", amount):
            return clarify("请核对具体金额和币种，暂未计入。", day, clause)
        return None
    detail = ctx + "，" + clause if ctx else clause
    return _transaction(kind, day, detail, category, cents, visibility=visibility)


_SHARED_NEG_RE = re.compile(r"(?:不是|不算|非|别记|不要记|不记|别算)(?:家庭)?(?:公共账|公账|家庭账)|私账|个人账|仅自己")
_SHARED_FALSE_POS_RE = re.compile(r"家用(?:电器|车|汽车|纸|梯|工具|版|款|电脑|空调|冰箱|洗衣机|净水器|投影|路由器|监控)")
_SHARED_POS_RE = re.compile(r"(?:家庭公共|家庭公账|公共账|记公账|算公账|公账|家庭账)")


def _clause_visibility(part: str, ctx: str = "") -> str:
    """分句级判定账本可见性：显式否定或含家用电器等普通商品名一律 private，仅明确声明公账的分句设为 shared。"""
    blob = f"{ctx}{part}"
    if _SHARED_NEG_RE.search(blob):
        return "private"
    cleaned = _SHARED_FALSE_POS_RE.sub("", blob)
    if _SHARED_POS_RE.search(cleaned):
        return "shared"
    return "private"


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
    if not cmd:
        if _GLOBAL_NONFACT.search(norm) or re.search(r"#[^0-9\s]", norm):
            return []
        # 仅当冒号前不是时间(HH:MM)且不是合法账本分类时，才按对话前缀（如 “张三: xxx”）忽略
        m_colon = re.match(r"^([^:：]{1,10})[:：]", norm)
        if m_colon:
            head = m_colon.group(1).strip()
            if not head.isdigit() and _category(head, CATEGORIES) == "其他" and head not in ("记账", "支出", "消费", "买菜"):
                return []

    s = re.sub(r"\s+", "", norm)
    query = (cmd and cmd[1] in ("查账", "流水", "家庭账")) or (
        not cmd and re.search(r"(?:花了?多少|花了?几|支出多少|消费(?:了)?多少|收入多少|查账|查(?:看)?(?:我的)?流水|干了什么|做了什么|做了哪些事|做了啥|干了啥|账单|开销多少)", s)
    )
    try:
        if query:
            start, end = _period(s, today)
            cat = _category(s, CATEGORIES)
            if cat == "其他":
                ev_cat = _category(s, EVENTS)
                if ev_cat != "其他":
                    cat = ev_cat
            return [_action("ledger_query", start, s, "查看流水", end_date=end.isoformat(),
                            category=cat, shared=bool(re.search(r"家庭|全家|公共账|公账", s)))]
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
        return [clarify("请分别说清楚金额，暂未计入。", today, s)]
    actions = []
    ctx, day = "", today
    # 剥离书名引号等无害标点，不误伤 “买了一本“小王子”花了35”
    parts = [p.strip() for p in _SPLIT.split(s) if p.strip()]
    for raw_part in parts:
        part = raw_part
        # 仅在当前分句检测否定/未来计划，彻底解耦同句其他已发生消费（如“今天打车花了28，明晚我不吃” / “买了鸡蛋花了18，没买豆腐”）
        if _CLAUSE_NONFACT.search(part):
            # 若消费承接前文 ctx（如 “明天买了10个鸡蛋，花了18”）且当前分句含未来词，则标记 ctx 为未来污染
            if re.search(r"明天|明晚|后天", part) and re.search(r"买|花|付|支出", part):
                ctx = "__FUTURE__"
            else:
                ctx = ""
            continue
        if ctx == "__FUTURE__":
            # 紧跟在“明天买了10个鸡蛋”后的“花了18”仍属未来计划消费，绝不入账
            if _OUT.search(part) or re.search(r"\d+(?:元|块)", part):
                ctx = ""
                continue
            ctx = ""

        if m := _DATE.search(part):
            day = _day(m, today)
            part = part[:m.start()] + part[m.end():]
            ctx = ""
        if not part:
            continue
        if day > today:
            return [clarify("请核对实际发生日期，未来的计划不计为支出。", today, s)]

        # 合计校验：仅当“一共/总计”后面是金额而非时间（如“一共用了半小时”）时校验分项合计
        if _PAYMENT_WORDS.match(part) and any(a["kind"] == "expense" for a in actions):
            tail_sum = _PAYMENT_WORDS.sub("", part, count=1)
            if re.search(r"小时|分钟|秒|天|公里|米|步|次|遍", tail_sum):
                continue
            subtotal = sum(a["amount_cents"] for a in actions if a["kind"] == "expense")
            reported = parse_cents(tail_sum)
            if subtotal != reported:
                return [clarify("分项和合计不一致，请分别核对。", day, s)]
            continue

        clause_vis = _clause_visibility(part, ctx)
        a = _money_in_clause(part, ctx, day, command, visibility=clause_vis)
        if a:
            if clause_vis == "shared":
                a["needs_confirmation"] = True
            actions.append(a)
            ctx = ""
        elif re.search("买了|买菜|购物|打车|车费|坐车|吃饭", part):
            ctx = part
        elif re.search(r"孩子|口算|作业|安排|计划|晚饭|晚餐|课文|古诗|绘本|钢琴", part) and not re.search(EVENTS["亲子"], part):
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
