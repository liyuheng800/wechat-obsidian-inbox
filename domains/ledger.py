"""按家庭及所有者隔离的个人流水。鉴权、补问与确认由调用方在同一会话中完成。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from domains.ledger_parse import (
    CATEGORIES, EVENTS, LEDGER_KINDS, MAX_CENTS, MONEY_TYPES, MUTATIONS,
    clarify, correct_pending, money, parse_cents, parse_ledger,
)
from storage.db import Database


# 不推断旧版 REAL 金额和默认 family 权限的含义。新代码只读取以下显式版本的记录。
# 不绑定 members 的删除级联，避免移除家庭成员时连带删除个人账务。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_records_v3 (
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    id INTEGER NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('event','expense','income','advance','reimbursement','transfer','ledger_refund')),
    category TEXT NOT NULL,
    amount_cents INTEGER,
    evidence TEXT NOT NULL,
    original_id INTEGER,
    created_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    shared INTEGER NOT NULL DEFAULT 0 CHECK(shared IN (0,1)),
    PRIMARY KEY(household_id, member_id, id),
    FOREIGN KEY(household_id) REFERENCES households(id),
    FOREIGN KEY(household_id, member_id, original_id) REFERENCES ledger_records_v3(household_id, member_id, id),
    CHECK((kind='event' AND amount_cents IS NULL) OR
          (kind!='event' AND typeof(amount_cents)='integer' AND amount_cents>0)),
    CHECK(shared=0 OR (active=1 AND kind='expense')),
    CHECK((kind='ledger_refund')=(original_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ledger_private_day ON ledger_records_v3(household_id,member_id,day,active);
CREATE INDEX IF NOT EXISTS ledger_shared_day ON ledger_records_v3(household_id,day) WHERE shared=1;
CREATE INDEX IF NOT EXISTS ledger_refunds ON ledger_records_v3(household_id,member_id,original_id);
CREATE TABLE IF NOT EXISTS ledger_changes_v3 (
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    record_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    operation TEXT NOT NULL,
    previous_cents INTEGER,
    current_cents INTEGER,
    confirmation TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    receipt TEXT NOT NULL,
    PRIMARY KEY(household_id,member_id,source_id),
    FOREIGN KEY(household_id,member_id,record_id) REFERENCES ledger_records_v3(household_id,member_id,id)
);
CREATE TABLE IF NOT EXISTS ledger_daily_jobs_v3 (
    household_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    day TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(household_id,member_id,day)
);
"""


def _positive(value, limit: int = MAX_CENTS) -> int:
    if type(value) is not int or not 0 < value <= limit:
        raise ValueError("金额或编号格式有误。")
    return value


def _iso(value: str) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("请核对日期。")
    return value


def _validate_day(a: dict, now: datetime) -> str:
    day = _iso(a["date"])
    if day > now.date().isoformat():
        raise ValueError("不能将未来计划当作已发生的账目。")
    return day


class LedgerService:
    parse = staticmethod(parse_ledger)
    correct_pending = staticmethod(correct_pending)

    def __init__(self, db: Database, household_id: str):
        self.db = db
        self.hid = household_id
        with db.tx() as conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            # 口述金额不精确时只记录事件。未补齐金额前，绝不进入消费汇总。
            db._ensure_column(conn, "ledger_records_v3", "pending_amount",
                              "INTEGER NOT NULL DEFAULT 0 CHECK(pending_amount=0 OR (pending_amount=1 AND kind='event'))")
            db._ensure_column(conn, "ledger_records_v3", "visibility",
                              "TEXT NOT NULL DEFAULT 'private' CHECK(visibility IN ('private','shared'))")
            # 历史已分享记录同步为 visibility='shared'
            conn.execute("UPDATE ledger_records_v3 SET visibility='shared' WHERE shared=1 AND visibility!='shared'")
            conn.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES ('ledger_version','3.1')")

    def _scope(self, conn: sqlite3.Connection, member_id: str) -> tuple[str, str]:
        scope = self.hid, member_id
        if not member_id or not conn.execute(
            """SELECT 1 FROM members WHERE household_id=? AND id=?
               AND age_group!='child' AND role IN ('admin','co_admin','member')""", scope
        ).fetchone():
            raise ValueError("当前身份未绑定该家庭。")
        return scope

    @staticmethod
    def _duplicates(conn, scope: tuple, a: dict, now: datetime) -> bool:
        return bool(conn.execute(
            """SELECT 1 FROM ledger_records_v3 WHERE household_id=? AND member_id=?
               AND kind='expense' AND active=1 AND day=? AND category=? AND amount_cents=?
               AND created_at>=? LIMIT 1""",
            (*scope, a["date"], a["category"], a["amount_cents"], (now - timedelta(minutes=5)).isoformat())
        ).fetchone())

    @staticmethod
    def _refunded(conn, scope: tuple, target_id: int) -> int:
        return conn.execute(
            """SELECT COALESCE(SUM(amount_cents),0) FROM ledger_records_v3
               WHERE household_id=? AND member_id=? AND original_id=? AND active=1""",
            (*scope, target_id)
        ).fetchone()[0]

    def _target(self, conn, scope: tuple, a: dict, now: datetime) -> sqlite3.Row:
        sql = "SELECT * FROM ledger_records_v3 WHERE household_id=? AND member_id=? AND active=1"
        if a["kind"] == "ledger_complete":
            sql += " AND pending_amount=1"
        elif a["kind"] == "ledger_void" and "id" in a:
            # 支持按编号撤销普通日记（kind='event'）及财务账目
            pass
        else:
            sql += " AND (kind!='event' OR pending_amount=1)"
        args = list(scope)
        if "id" in a:
            sql += " AND id=?"
            args.append(_positive(a["id"], 2**63 - 1))
        else:
            if a.get("recent"):
                sql += " AND created_at>=?"
                args.append((now - timedelta(minutes=5)).isoformat())
            if a.get("target_date"):
                sql += " AND day=?"
                args.append(_iso(a["target_date"]))
            if "previous_cents" in a:
                sql += " AND amount_cents=?"
                args.append(_positive(a["previous_cents"]))
            if a.get("category", "其他") != "其他":
                sql += " AND category=?"
                args.append(a["category"])
            if len(args) == 2:
                raise ValueError("请用流水中的账目编号指定原记录。")
        if a["kind"] == "ledger_refund":
            sql += " AND kind='expense' AND day<=?"
            args.append(a["date"])
        targets = conn.execute(sql + " LIMIT 2", args).fetchall()
        if len(targets) != 1:
            raise ValueError("没有唯一匹配的有效账目，请先查流水，再指定账目编号。")
        return targets[0]

    def _validate_change(self, conn, scope, a: dict, old: sqlite3.Row):
        kind = a["kind"]
        amount = old["amount_cents"]
        refunded = self._refunded(conn, scope, old["id"])
        if old["pending_amount"] and kind not in ("ledger_complete", "ledger_void"):
            raise ValueError("请先补齐待补金额。")
        if kind == "ledger_complete":
            if not old["pending_amount"]:
                raise ValueError("只能为待补事件补记金额。")
            _positive(a["amount_cents"])
        if a.get("keep_diary") and (kind != "ledger_void" or (old["kind"] != "expense" and not old["pending_amount"])):
            raise ValueError("只能将支出转为日记。")
        if kind in ("ledger_share", "ledger_unshare") and old["kind"] != "expense":
            raise ValueError("仅支持分享本人支出摘要。")
        if kind == "ledger_share" and refunded:
            raise ValueError("已有退款的账目不能直接分享。")
        if kind == "ledger_refund":
            if old["kind"] != "expense" or old["day"] > a["date"] or _positive(a["amount_cents"]) + refunded > amount:
                raise ValueError("退款须关联先前的本人支出，且累计不能超过原额。")
        if kind == "ledger_void" and refunded:
            raise ValueError("请先单独核对并撤回所关联的退款。")
        if kind == "ledger_edit":
            if old["kind"] == "ledger_refund":
                raise ValueError("请先撤回原退款，再用准确金额重新记录。")
            if _positive(a["amount_cents"]) < refunded:
                raise ValueError("新金额不能低于已退总额。")

    def prepare(self, member_id: str, action: dict, now: datetime) -> dict:
        """向本人展示变更之前，先唯一定位账目并锁定预期版本。"""
        a = dict(action)
        try:
            day = _validate_day(a, now)
            with self.db.read() as conn:
                scope = self._scope(conn, member_id)
                if a.get("owner_scope", list(scope)) != list(scope):
                    raise ValueError("流水候选不属于当前账号。")
                a["owner_scope"] = list(scope)
                if a["kind"] == "expense" and self._duplicates(conn, scope, a, now):
                    a.update(needs_confirmation=True, duplicate=True)
                    a["summary"] += "（近期有同额同类支出，仅在确为另一笔时确认）"
                if a["kind"] not in MUTATIONS:
                    return a
                old = self._target(conn, scope, a, now)
                if "version" in a and a["version"] != old["version"]:
                    raise ValueError("原记录已变更，请重新核对。")
                if old["pending_amount"] and a["kind"] == "ledger_edit":
                    if a.get("adjust"):
                        raise ValueError("这笔金额尚待补充，请直接说准确金额。")
                    a["kind"] = "ledger_complete"
                a.update(id=old["id"], version=old["version"], category=old["category"], needs_confirmation=True)
                if adj := a.pop("adjust", None):
                    a["amount_cents"] = old["amount_cents"] + adj * a["amount_cents"]
                self._validate_change(conn, scope, a, old)
                label = self._label(old)
                if a["kind"] == "ledger_edit":
                    message = f"{label} 改为 {money(a['amount_cents'])} 元"
                elif a["kind"] == "ledger_complete":
                    message = f"{label}，补记支出 {money(a['amount_cents'])} 元"
                elif a["kind"] == "ledger_void":
                    message = f"撤销 {label}" + ("，只保留私人日记" if a.get("keep_diary") else "")
                elif a["kind"] == "ledger_refund":
                    message = f"{label} 于 {day} 退回 {money(a['amount_cents'])} 元"
                elif a["kind"] == "ledger_share":
                    message = f"向家庭分享 {label} 的日期、类别和金额"
                else:
                    message = f"停止分享 {label}"
                if old["shared"] and a["kind"] in {"ledger_void", "ledger_refund", "ledger_edit"}:
                    message += "，同时停止分享此笔"
                a["summary"] = message
        except (ValueError, OverflowError) as exc:
            return clarify(str(exc), now.date(), a.get("text", ""))
        return a

    @staticmethod
    def _label(row):
        if row["pending_amount"]:
            amount = "金额待补"
        elif row["amount_cents"] is None:
            amount = "日记"
        else:
            amount = f"{money(row['amount_cents'])} 元"
        return f"#{row['id']} {row['day']} {row['category']} {amount}"

    @staticmethod
    def _mark_dirty(conn, scope: tuple, day: str):
        conn.execute(
            """INSERT INTO ledger_daily_jobs_v3(household_id,member_id,day) VALUES (?,?,?)
               ON CONFLICT(household_id,member_id,day) DO UPDATE SET generation=generation+1""",
            (*scope, day)
        )

    @staticmethod
    def _insert(conn, scope: tuple, a: dict, now: datetime, original: Optional[int] = None) -> int:
        cat = a["category"]
        allowed = EVENTS if a["kind"] == "event" else CATEGORIES
        if cat not in allowed and cat != "其他":
            raise ValueError("未知分类，请核对。")
        pending = a["kind"] == "expense_pending"
        kind = "event" if pending else a["kind"]
        amount = None if kind == "event" else _positive(a["amount_cents"])
        evidence = a.get("text", "")
        if not isinstance(evidence, str) or not 0 < len(evidence.strip()) <= 4096:
            raise ValueError("缺少可核对的流水原文。")
        # 编号只在自己的记录里递增，不向成员暴露全家的流水数量。
        # 公共支出同时置 shared=1 与 visibility='shared'；
        # 公共事情记录（kind='event' 且非 pending_amount）仅置 visibility='shared'（保持 shared=0 兼容存量 SQLite CHECK 约束）。
        is_shared_expense = (a.get("visibility") == "shared" and kind == "expense")
        is_shared_event = (a.get("visibility") == "shared" and kind == "event" and not pending)
        vis = "shared" if (is_shared_expense or is_shared_event) else "private"
        shared_flag = 1 if is_shared_expense else 0
        conn.execute(
            """INSERT INTO ledger_records_v3(household_id,member_id,id,day,kind,category,amount_cents,
               evidence,original_id,created_at,pending_amount,shared,visibility)
               SELECT ?,?,COALESCE(MAX(id),0)+1,?,?,?,?,?,?,?,?,?,? FROM ledger_records_v3
               WHERE household_id=? AND member_id=?""",
            (*scope, a["date"], kind, cat, amount, evidence, original, now.isoformat(), int(pending), shared_flag, vis, *scope)
        )
        return conn.execute("SELECT id FROM ledger_records_v3 WHERE rowid=last_insert_rowid()").fetchone()[0]

    def _change(self, conn, scope: tuple, a: dict, now: datetime) -> tuple[int, int, Optional[int], Optional[int], str]:
        if "id" not in a or "version" not in a:
            raise ValueError("请先核对目标账目和版本。")
        old = self._target(conn, scope, a, now)
        if old["version"] != a["version"]:
            raise ValueError("原记录已变更，请重新核对。")
        self._validate_change(conn, scope, a, old)
        kind = a["kind"]
        amount = old["amount_cents"]
        new_amount = a["amount_cents"] if kind in ("ledger_edit", "ledger_complete") else amount
        shared = int(kind == "ledger_share")
        vis = "shared" if shared else "private"
        record_type = "expense" if kind == "ledger_complete" else old["kind"]
        active, category = kind != "ledger_void", old["category"]
        if a.get("keep_diary"):
            record_type, new_amount, active = "event", None, True
            category = {"交通": "出行", "买菜": "家务"}.get(category, "其他")
        updated = conn.execute(
            """UPDATE ledger_records_v3 SET active=?, shared=?, visibility=?, amount_cents=?, version=version+1,
               pending_amount=0, kind=?, category=?
               WHERE household_id=? AND member_id=? AND id=? AND version=? AND active=1""",
            (int(active), shared, vis, new_amount, record_type, category, *scope, old["id"], old["version"])
        )
        if updated.rowcount != 1:
            raise ValueError("账目版本已变化，请重新核对。")
        self._mark_dirty(conn, scope, old["day"])
        label = self._label(old)
        if kind == "ledger_refund":
            refund = dict(a, category=old["category"])
            rid = self._insert(conn, scope, refund, now, original=old["id"])
            self._mark_dirty(conn, scope, a["date"])
            receipt = f"已记退款 #{rid} {money(a['amount_cents'])} 元，关联 {label}"
            if old["shared"]:
                receipt += "，已停止分享"
            return rid, 1, amount, a["amount_cents"], receipt
        if kind == "ledger_edit":
            receipt = f"已将 {label} 改为 {money(new_amount)} 元"
        elif kind == "ledger_complete":
            receipt = f"已补记 #{old['id']} {old['day']} {category} · 支出 {money(new_amount)} 元"
        elif kind == "ledger_void":
            receipt = f"已撤销 {label}" + ("，已保留私人日记" if a.get("keep_diary") else "")
            if old["original_id"]:
                conn.execute(
                    """UPDATE ledger_records_v3 SET version=version+1
                       WHERE household_id=? AND member_id=? AND id=?""",
                    (*scope, old["original_id"])
                )
        else:
            receipt = ("已向家庭分享 " if shared else "已停止分享 ") + label
        if old["shared"] and kind in ("ledger_edit", "ledger_void"):
            receipt += "，已停止分享"
        return old["id"], old["version"] + 1, amount, None if kind == "ledger_void" else new_amount, receipt

    def apply(self, conn: sqlite3.Connection, member_id: str, action: dict, source_id: str, now: datetime) -> str:
        """在上层授权/确认后，对单个稳定来源动作执行写入。异常须向上抛出并回滚整笔事务。"""
        scope = self._scope(conn, member_id)
        if action.get("owner_scope", list(scope)) != list(scope):
            raise ValueError("流水候选不属于当前账号。")
        kind = action["kind"]
        day = _validate_day(action, now)
        if kind == "ledger_query":
            return self._report(conn, scope, day, _iso(action["end_date"]), action.get("category", "其他"),
                                shared=action.get("shared") is True)
        if kind == "ledger_clarify":
            raise ValueError("需要本人补充，暂不写账。")
        if kind not in LEDGER_KINDS or not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("无效的记录动作或来源。")
        stable = {k: action[k] for k in ("kind", "date", "id", "category", "amount_cents", "text", "keep_diary")
                  if k in action}
        fingerprint = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute(
            "SELECT fingerprint,receipt FROM ledger_changes_v3 WHERE household_id=? AND member_id=? AND source_id=?",
            (*scope, source_id)
        ).fetchone()
        if prior:
            if prior["fingerprint"] != fingerprint:
                raise ValueError("同一来源动作已处理，内容发生变化，请单独更正。")
            return prior["receipt"]
        if kind in MUTATIONS:
            rid, version, previous, current, receipt = self._change(conn, scope, action, now)
        else:
            if (kind == "expense" and not action.get("needs_confirmation")
                    and self._duplicates(conn, scope, action, now)):
                raise ValueError("有一笔相同金额和分类的近期支出，请确认是否另一笔。")
            rid = self._insert(conn, scope, action, now)
            version, previous = 1, None
            current = None if kind in ("event", "expense_pending") else action["amount_cents"]
            content = action["text"] if current is None else f"{MONEY_TYPES[kind]} {money(current)} 元"
            if kind == "expense_pending":
                content += f"（金额待补，未计消费，可说“{action['category']}补记”加金额或用 /改账 {rid} 金额）"
            is_pub_visible = (
                action.get("visibility") == "shared"
                and (kind == "expense" or (kind == "event" and action["kind"] != "expense_pending"))
            )
            vis_note = "，家庭公共可见" if is_pub_visible else "，仅自己可见"
            receipt = f"已记 #{rid} {day} {action['category']} · {content}{vis_note}"
            self._mark_dirty(conn, scope, day)
        conn.execute(
            """INSERT INTO ledger_changes_v3(household_id,member_id,source_id,fingerprint,record_id,
               version,operation,previous_cents,current_cents,confirmation,changed_at,receipt)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (*scope, source_id, fingerprint, rid, version, kind, previous, current,
             "user" if action.get("needs_confirmation") else "auto", now.isoformat(), receipt)
        )
        return receipt

    @staticmethod
    def _report(conn, scope: tuple, start: str, end: str, category: str = "其他", shared: bool = False,
                *, full: bool = False) -> str:
        if date.fromisoformat(end) < date.fromisoformat(start):
            raise ValueError("查询起止日期有误。")
        # 共享查询只选择获准的四列，不返回短号、原话、所有者或同组其它账目。
        if shared:
            sql = """SELECT day,kind,category,amount_cents FROM ledger_records_v3
                     WHERE household_id=? AND shared=1 AND active=1 AND kind='expense'"""
            args = [scope[0]]
        else:
            sql = """SELECT day,kind,category,amount_cents,id,evidence,original_id,pending_amount FROM ledger_records_v3
                     WHERE household_id=? AND member_id=? AND active=1"""
            args = list(scope)
        sql += " AND day BETWEEN ? AND ?"
        args.extend([start, end])
        if category != "其他":
            if category not in CATEGORIES and category not in EVENTS:
                raise ValueError("查询分类无效。")
            sql += " AND category=?"
            args.append(category)
        title = "家庭已共享消费" if shared else "我的记录"
        title += f" · {start}" + (f" 至 {end}" if end != start else "")
        if category != "其他":
            title += f" · {category}"
        totals, cats = Counter(), Counter()
        details = []
        count = 0
        for row in conn.execute(sql + " ORDER BY day DESC,id DESC", args):
            kind, cents = row["kind"], row["amount_cents"]
            if kind != "event":
                totals[kind] += cents
                if kind in ("expense", "ledger_refund"):
                    cats[row["category"]] += cents if kind == "expense" else -cents
            count += 1
            if full or count <= 20:
                prefix = "" if shared else f"#{row['id']} "
                if start != end:
                    prefix += f"{row['day']} "
                desc = row["evidence"] if kind == "event" else f"{MONEY_TYPES[kind]} {money(cents)} 元"
                if kind == "event" and row["pending_amount"]:
                    desc += "（金额待补，未计消费）"
                if kind == "ledger_refund":
                    desc += f"（原单 #{row['original_id']}）"
                details.append(f"{prefix}{row['category']} · {desc}")
        if not count:
            return title + "\n暂无记录。"
        if count > len(details):
            details.append(f"另有 {count - len(details)} 条；请缩短查询范围查看。")
        stats = []
        if totals:
            stats.append(f"净消费 {money(totals['expense'] - totals['ledger_refund'])} 元")
            stats.extend(f"{cat} {money(total)} 元" for cat, total in sorted(cats.items()))
            stats.extend(f"{MONEY_TYPES[k]} {money(v)} 元" for k, v in totals.items() if k != "expense")
        return "\n".join([title, *details] + ([" · ".join(stats)] if stats else []))

    def query_entries_for_actor(
        self,
        member_id: str,
        *,
        view: str = "mine",
        owner_filter: Optional[str] = None,
        record_type: str = "all",
        keyword: str = "",
        limit: int = 100,
    ) -> list[dict]:
        """
        服务端强约束行级记录查询（供 PWA「记录」与内部 API 调用）：
        - 若请求查看他人私密记录（owner_filter != member_id 且 view in ('private','mine')），直接抛出 PermissionError (403)；
        - view='shared' 仅返回 visibility='shared' 的家庭公共账目与家庭公共事情记录：
          * 财务支出严禁暴露配偶消费原话（evidence 仍脱敏为 category）；
          * 显式公开的事情记录（kind='event' 且非待补金额）展示完整事件描述供全家追溯；
        - view='mine' 返回本人全部有效记录（私密 + 本人公共），绝不返回配偶私密记录；
        - record_type 支持 'all' | 'finance'（账本记录）| 'event'（事情记录）；
        - keyword 支持按日期/分类/可见内容关键词检索追溯。
        """
        if owner_filter and owner_filter != member_id and view in ("private", "mine"):
            raise PermissionError("禁止访问家庭其他成员的私人账本。")
        clean_type = str(record_type or "all").strip().lower()
        if clean_type not in ("all", "finance", "event"):
            clean_type = "all"
        type_clause = ""
        if clean_type == "finance":
            type_clause = " AND r.kind != 'event'"
        elif clean_type == "event":
            type_clause = " AND r.kind = 'event'"

        kw = str(keyword or "").strip()
        kw_like = f"%{kw}%" if kw else ""

        with self.db.read() as conn:
            scope = self._scope(conn, member_id)
            if view == "shared":
                # 共享视图：财务类严格只返回分类摘要不暴露原话；显式共享的事情记录展示事件原文供全家追溯
                sql = (
                    """SELECT r.id, r.member_id, m.display_name AS actor_name, r.day, r.kind, r.category,
                              r.amount_cents,
                              CASE WHEN r.kind='event' AND r.pending_amount=0 THEN r.evidence ELSE r.category END AS evidence,
                              'shared' AS visibility, r.created_at,
                              CASE WHEN r.kind='event' THEN 'event' ELSE 'finance' END AS record_type
                       FROM ledger_records_v3 r
                       LEFT JOIN members m ON m.household_id=r.household_id AND m.id=r.member_id
                       WHERE r.household_id=? AND (r.visibility='shared' OR r.shared=1) AND r.active=1
                         AND NOT (r.kind='event' AND r.pending_amount=1)"""
                    + type_clause
                )
                params: list = [scope[0]]
                if kw:
                    sql += (
                        " AND (r.category LIKE ? OR r.day LIKE ?"
                        " OR (r.kind='event' AND r.pending_amount=0 AND r.evidence LIKE ?))"
                    )
                    params.extend([kw_like, kw_like, kw_like])
                sql += " ORDER BY r.day DESC, r.id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
            elif view == "private":
                sql = (
                    """SELECT r.id, r.member_id, m.display_name AS actor_name, r.day, r.kind, r.category,
                              r.amount_cents, r.evidence, r.visibility, r.created_at,
                              CASE WHEN r.kind='event' THEN 'event' ELSE 'finance' END AS record_type
                       FROM ledger_records_v3 r
                       LEFT JOIN members m ON m.household_id=r.household_id AND m.id=r.member_id
                       WHERE r.household_id=? AND r.member_id=? AND r.visibility='private' AND r.active=1"""
                    + type_clause
                )
                params = [*scope]
                if kw:
                    sql += " AND (r.category LIKE ? OR r.day LIKE ? OR r.evidence LIKE ?)"
                    params.extend([kw_like, kw_like, kw_like])
                sql += " ORDER BY r.day DESC, r.id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
            else:
                sql = (
                    """SELECT r.id, r.member_id, m.display_name AS actor_name, r.day, r.kind, r.category,
                              r.amount_cents, r.evidence, r.visibility, r.created_at,
                              CASE WHEN r.kind='event' THEN 'event' ELSE 'finance' END AS record_type
                       FROM ledger_records_v3 r
                       LEFT JOIN members m ON m.household_id=r.household_id AND m.id=r.member_id
                       WHERE r.household_id=? AND r.member_id=? AND r.active=1"""
                    + type_clause
                )
                params = [*scope]
                if kw:
                    sql += " AND (r.category LIKE ? OR r.day LIKE ? OR r.evidence LIKE ?)"
                    params.extend([kw_like, kw_like, kw_like])
                sql += " ORDER BY r.day DESC, r.id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def project_pending(
        self,
        member_id: str,
        vault_root: Path,
        *,
        owner_id: str = "me",
        raise_on_error: bool = True,
    ) -> list[Path]:
        """逐日独立事务 + 锁外写盘投影；单日文件异常写入 background_jobs 死信队列，绝不阻塞次日及后续日期正常投影。"""
        from core.jobs import JobRunner
        from domains.ledger_projection import write_day

        if member_id != owner_id:
            raise ValueError("只有已绑定的私人库所有者可以投影流水。")
        with self.db.read() as conn:
            scope = self._scope(conn, member_id)
            days = conn.execute(
                "SELECT day FROM ledger_daily_jobs_v3 WHERE household_id=? AND member_id=? ORDER BY day",
                scope,
            ).fetchall()

        paths: list[Path] = []
        errors: list[Exception] = []
        runner = JobRunner(self.db)

        for item in days:
            day = _iso(item["day"])
            # 先在短读事务内拉取当日报表快照与当前 generation，绝不在 SQLite 写锁内执行慢速磁盘/网盘 IO
            with self.db.read() as conn:
                pending_row = conn.execute(
                    "SELECT generation FROM ledger_daily_jobs_v3 WHERE household_id=? AND member_id=? AND day=?",
                    (*scope, day),
                ).fetchone()
                if not pending_row:
                    continue
                captured_gen = int(pending_row["generation"])
                report = self._report(conn, scope, day, day, full=True)
            try:
                written = write_day(Path(vault_root), scope, day, report)
            except Exception as exc:
                errors.append(exc)
                runner.record_dead_letter(
                    "ledger_project",
                    f"ledger_proj:{scope[0]}:{scope[1]}:{day}",
                    {"household_id": scope[0], "member_id": scope[1], "day": day, "vault_root": str(vault_root)},
                    f"{type(exc).__name__}: {exc}",
                )
                continue
            # 仅当 generation 仍与快照一致时才清理队列，防止删掉写盘期间并发新记的账目投影需求
            with self.db.tx() as conn:
                conn.execute(
                    "DELETE FROM ledger_daily_jobs_v3 WHERE household_id=? AND member_id=? AND day=? AND generation=?",
                    (*scope, day, captured_gen),
                )
            paths.append(written)

        if errors and raise_on_error:
            raise errors[0]
        return paths
