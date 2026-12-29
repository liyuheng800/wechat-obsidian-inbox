"""Net shortages from confirmed menus and real purchases, scoped to a household."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from typing import Optional

from .kitchen import KitchenService, normalize_ingredient_name, to_base_amount, try_fast_parse_inventory_text
from elder_delivery.delivery import MenuDelivery

_PREFIX = re.compile(r"^(?:/已购|(?:我|今天|刚刚|刚才)*(?:已购(?:入)?|买到(?:了)?|采购到(?:了)?))[：: ]*")
_OTHER_DOMAIN = re.compile(r"花了|花费|付了|(?<=[0-9一二两三四五六七八九十百])元|块钱|支出|记账|报销|退款|不吃|学习|作业|口算|孩子|听写|读书|改到|挪到")
_MISSING = re.compile(r"(?:没买到|缺货)(.+)|(.+?)(?:没买到|缺货)(?:了)?")
_QTY = re.compile("[0-9半一二三四五六七八九十两]")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS shopping_receipts (
    household_id TEXT NOT NULL, member_id TEXT NOT NULL, source_id TEXT NOT NULL,
    created_at TEXT NOT NULL, action_hash TEXT NOT NULL,
    received_items TEXT NOT NULL, missing_items TEXT NOT NULL, stock_event_ids TEXT NOT NULL,
    reply TEXT NOT NULL, PRIMARY KEY(household_id,member_id,source_id),
    FOREIGN KEY(household_id,member_id) REFERENCES members(household_id,id)
)"""


def _dump(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _digest(data) -> str:
    return hashlib.sha256(_dump(data).encode()).hexdigest()


def _describe(items, missing):
    result = "实购入库 " + "、".join(f"{i['name']}{i['quantity']:g}{i['unit']}" for i in items)
    if missing:
        result += "；仍缺 " + "、".join(missing) + "，不入库"
    return result


class ShoppingService:
    def __init__(self, kitchen: KitchenService, deliveries: MenuDelivery, cfg: dict):
        self.kitchen, self.deliveries = kitchen, deliveries
        self.db, self.hid = kitchen.db, kitchen.hid
        ids = cfg.get("shopping_member_ids")
        self.buyers = {s for s in ids if isinstance(s, str) and s} if isinstance(ids, list) else set()
        with self.db.tx() as conn:
            conn.execute(_SCHEMA)

    def _authorized(self, conn, member_id) -> bool:
        row = conn.execute("SELECT age_group,role FROM members WHERE household_id=? AND id=?",
                           (self.hid, member_id)).fetchone()
        return bool(row and row["age_group"] == "adult" and
                    (row["role"] in ("admin", "co_admin") or (member_id in self.buyers and row["role"] == "member")))

    def _targets(self, conn):
        if not self.buyers or not self.deliveries.broadcaster.wxpusher_configured:
            return []
        # No household topic or shared UID can carry the procurement list.
        members = conn.execute("SELECT id,wxpusher_uid FROM members WHERE household_id=?", (self.hid,)).fetchall()
        uids = [(row["wxpusher_uid"] or "").strip() for row in members]
        return [("uid", uid) for row, uid in zip(members, uids)
                if row["id"] in self.buyers and uid.startswith("UID_") and uids.count(uid) == 1
                and self._authorized(conn, row["id"])]

    def _shortages(self, conn, day: date) -> list:
        rows = conn.execute("""SELECT p.id AS plan_id,p.revision,p.week_start,p.week_key,
            s.std_name,s.needed_qty,s.in_stock_qty,s.to_buy_qty,s.unit,s.display_buy_qty,s.display_unit,s.aisle_category,
            s.first_shortage_date,s.buy_timing
            FROM shopping_list_items s JOIN meal_plans p ON p.id=s.plan_id
            WHERE p.household_id=? AND p.status='published' AND p.week_end>=?
            AND s.to_buy_qty>0 AND s.is_staple_check=0 AND s.first_shortage_date>=?
            ORDER BY s.first_shortage_date,s.aisle_category,s.std_name,s.unit""",
                            (self.hid, day.isoformat(), day.isoformat()))
        by_week = {}
        for row in rows:
            by_week.setdefault(row["week_start"], []).append(row)
        return [item for week, group in by_week.items()
                for item in self.kitchen.classify_shopping(group, self.kitchen._available_before_week(conn, week))]

    def _version(self, conn, rows):
        versions = conn.execute("SELECT inventory_ver,schedule_ver FROM households WHERE id=?",
                                (self.hid,)).fetchone()
        return _digest([self.hid, list(versions), rows])

    def _snapshot(self, day):
        with self.db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.kitchen.refresh_shopping_lists(conn)
            rows = self._shortages(conn, day)
            return rows, self._version(conn, rows)

    def waiting(self, day: date, week_hint: str = "") -> str:
        rows, _ = self._snapshot(day)
        if week_hint:
            start = self.kitchen.target_monday(day, week_hint=week_hint).isoformat()
            rows = [r for r in rows if r["week_start"] == start]
        if not rows:
            return "已定稿菜单暂无待买食材。"
        lines = ["已定稿菜单待买清单"] + self._lines(rows)
        if any(not r["stock_check"] for r in rows):
            lines.append("买到后请说“已购鸡蛋两个”，按实际到货数量入库。")
        return "\n".join(lines)

    @staticmethod
    def _lines(rows):
        lines, last = [], None
        for row in rows:
            if row["stock_check"]:
                continue
            header = (row["first_shortage_date"], row["aisle_category"])
            if header != last:
                lines.append(" · ".join(header))
                last = header
            timing = row["buy_timing"]
            amount = row["display_buy_qty"] or row["to_buy_qty"]
            unit = row["display_unit"] or row["unit"]
            lines.append(f"{row['std_name']} 建议买{amount:g}{unit}（净缺{row['to_buy_qty']:g}{row['unit']}，{timing}）")
        checks = [f"{r['first_shortage_date']} · {r['stock_check']}" for r in rows if r["stock_check"]]
        if checks:
            lines.extend(["待核重，核对后再决定是否购买", *checks])
        return lines

    def parse_purchase(self, text: str, day: date) -> Optional[dict]:
        """Handle only explicit procurement reports. Leave mixed messages to the general router."""
        text = text.strip().rstrip("。！!")
        match = _PREFIX.match(text)
        if not match or _OTHER_DOMAIN.search(text):
            return None
        clarify = dict(kind="shopping_clarify", needs_confirmation=True,
                       summary="请说待买食材的实际到货数量和单位，例如“已购鸡蛋两个”。")
        parts = [s.strip() for s in re.split(r"[,，、;；\n]+", text[match.end():]) if s.strip()]
        if not parts or len(parts) > 30 or re.search(r"[?？]|没买到[吗么]|没有买|别记|不要|准备|打算|如果", text):
            return clarify
        items, missing = [], []
        for part in parts:
            if neg := _MISSING.fullmatch(part):
                missing.append(normalize_ingredient_name(neg[1] or neg[2]))
                continue
            parsed = try_fast_parse_inventory_text(part)
            if not _QTY.search(part) or not parsed or len(parsed) != 1:
                return clarify
            items.append(parsed[0])
        if not items:
            return clarify
        rows, version = self._snapshot(day)
        try:
            self._validate(rows, items, missing)
        except ValueError as error:
            return dict(clarify, summary=str(error))
        return dict(kind="shopping", household_id=self.hid, day=day.isoformat(), version=version,
                    items=items, missing=missing, summary=_describe(items, missing), needs_confirmation=True)

    @staticmethod
    def _validate(rows, items, missing):
        deficits = {(r["std_name"], r["unit"]) for r in rows}
        seen = set()
        for item in items:
            name = normalize_ingredient_name(item["name"])
            amount, unit = to_base_amount(name, item["quantity"], item["unit"])
            if not 0 < round(amount, 2) <= 1000000 or name in seen or name in missing:
                raise ValueError("采购数量异常或同一食材重复，请合并实际购买量后再说。")
            if (name, unit) not in deficits:
                raise ValueError(f"待买清单中没有与{name}匹配的缺口或单位，请核对 /待买。其他补货可用 /库存。")
            seen.add(name)
        if not items or any(not any(item == name for name, _ in deficits) for item in missing):
            raise ValueError("请核对待买清单和实际到货的食材。")

    def purchase(self, member_id: str, text: str, source_id: str) -> str:
        """Explicit /已购 command. Replays read the original receipt before re-evaluating shortages."""
        with self.db.read() as conn:
            if not self._authorized(conn, member_id):
                raise PermissionError("限家庭管理员和指定采购人登记。")
            old = conn.execute("""SELECT reply FROM shopping_receipts
                WHERE household_id=? AND member_id=? AND source_id=?""",
                               (self.hid, member_id, source_id)).fetchone()
        if old:
            return old["reply"]
        action = self.parse_purchase("/已购 " + text, date.today())
        if not action or action["kind"] != "shopping":
            raise ValueError(action["summary"] if action else "请单独说明到货食材和数量。")
        with self.db.tx() as conn:
            return self.record(conn, member_id, action, source_id)

    def record(self, conn, member_id: str, action: dict, source_id: str) -> str:
        """Use the caller's transaction so a receipt and its stock events commit together."""
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if action.get("household_id") != self.hid or not self._authorized(conn, member_id):
            raise PermissionError("限家庭管理员和指定采购人登记。")
        if not source_id or action.get("kind") != "shopping":
            raise ValueError("采购记录缺少来源或内容。")
        key = (self.hid, member_id, source_id)
        row = conn.execute("""SELECT action_hash,reply FROM shopping_receipts
            WHERE household_id=? AND member_id=? AND source_id=?""", key).fetchone()
        if row:
            if row["action_hash"] != _digest(action):
                raise ValueError("该来源已登记其他采购记录。")
            return row["reply"]
        day = date.today()
        if action["day"] != day.isoformat():
            raise ValueError("采购日期已改变，请重新核对。")
        rows = self._shortages(conn, day)
        if self._version(conn, rows) != action["version"]:
            raise ValueError("待买清单或库存已变动，请重新核对。")
        items, missing = action["items"], action["missing"]
        self._validate(rows, items, missing)
        last = conn.execute("SELECT COALESCE(MAX(id),0) FROM kitchen_stock_events").fetchone()[0]
        if not self.kitchen.upsert_inventory_items(items, conn=conn):
            raise ValueError("未能确认采购数量。")
        links = [r[0] for r in conn.execute("SELECT id FROM kitchen_stock_events WHERE household_id=? AND id>?",
                                           (self.hid, last))]
        reply = "已登记" + _describe(items, missing) + "。待买清单已重算。"
        conn.execute("INSERT INTO shopping_receipts VALUES(?,?,?,?,?,?,?,?,?)",
                     key + (self.db.now_iso(), _digest(action), _dump(items), _dump(missing), _dump(links), reply))
        return reply

    def remind(self, day: date, published: Optional[dict] = None) -> bool:
        """Send a publication list or an imminent shortage reminder to designated adults only."""
        with self.db.read() as conn:
            targets = self._targets(conn)
        if not targets:
            return False
        rows, version = self._snapshot(day)
        if published:
            due = [r for r in rows if r["plan_id"] == published["id"] and r["revision"] == published["revision"]]
        else:
            cutoff = (day + timedelta(days=1)).isoformat()
            due = [r for r in rows if r["first_shortage_date"] <= cutoff]
        if not due:
            return False
        for pid in {r["plan_id"] for r in due}:
            plan = self.kitchen.get_plan_bundle(pid)
            if not plan or self.kitchen.validate_bundle(plan):
                return False

        def current(conn, target):
            return target in self._targets(conn) and version == self._version(conn, self._shortages(conn, day))

        fingerprint = _digest([(r["first_shortage_date"], r["std_name"], r["to_buy_qty"], r["unit"],
                                r["buy_timing"], r["stock_check"]) for r in due])
        return self.deliveries.send_shopping(day, fingerprint, targets,
                                             ["已定稿菜单待买清单"] + self._lines(due), current)
