"""极简每日学习任务清单（V3.1，替代旧 907 行排程/冲突/AI规划体系）。单表 study_tasks + 4 动作 + Obsidian Checkbox 投影。"""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from storage.db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL,
    task_date TEXT NOT NULL,
    title TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '日常',
    status TEXT NOT NULL DEFAULT 'todo' CHECK(status IN ('todo', 'done')),
    source TEXT NOT NULL DEFAULT 'chat',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_study_tasks_day ON study_tasks(household_id, task_date, status);
"""

SUBJECT_PATTERNS = (
    ("数学", r"数学|口算|算术|计算|加减法|数字|练习册|应用题|题卡"),
    ("语文", r"语文|课文|古诗|生字|识字|汉字|拼音|拼读|笔顺|朗读|背诵|抄写|听写|默写|作文|日记|阅读|读书|绘本"),
    ("英语", r"英语|英文|单词|自然拼读|听力|绘本英文|abc|english"),
    ("编程", r"编程|代码|scratch|python"),
    ("美术", r"美术|画画|绘画|手工|素描"),
    ("音乐", r"音乐|钢琴|练琴|小提琴|古筝|吉他|唱歌"),
    ("体育", r"体育|跳绳|跑步|仰卧起坐|体能"),
    ("科学", r"科学|实验|自然|观察"),
)

# 自动过滤老师通知/作业截图里的无关废话行与周计划表空白表头
_NOISE_LINE_RE = re.compile(
    r"(?:没有作业|无书面作业|暂无作业|不布置作业|作业已取消|不用做|免做|"
    r"完成后(?:请)?打卡|请(?:各位)?家长(?:签字|督促|群里打卡|接龙)|"
    r"收到请回复|辛苦家长|谢谢配合|通知如下|作业通知|各位家长(?:好|晚上好|下午好)|"
    r"^群公告|^温馨提示|^友情提示|^[0-9]{1,2}:[0-9]{2}$|"
    r"^DATE\.?$|^(?:周[一二三四五六日天]|星期[一二三四五六日天])$|"
    r"^(?:\d{1,2}\s*月\s*\d{1,2}\s*日?|月\s*日)$)"
)
_STUDY_TRIGGER_RE = re.compile(
    r"(?:作业|练习册|口算|加减法|古诗|课文|识字|汉字|拼音|拼读|笔顺|读书|单词|听写|默写|背诵|朗读|绘本|跳绳|练琴|钢琴|题卡|学习任务|学习清单|今日学习|明天学习|/学习|/作业)"
)


def infer_subject(text: str) -> str:
    low = (text or "").lower()
    for subj, pat in SUBJECT_PATTERNS:
        if re.search(pat, low, re.I):
            return subj
    return "日常"


def extract_clean_homework_items(raw_text: str) -> List[Dict[str, str]]:
    """
    从老师文字/OCR/作业图文本中清洗并拆分出干净的每日任务项：
    - 自动过滤“英语没有作业”、“完成后请家长打卡”等无效语句；
    - 支持按换行、序号（1. / 2、/ ①）、分号切分。
    """
    if not raw_text:
        return []
    # 把内联序号 “1.数学第12页 2.英语没有作业” 拆为多行
    normalized = re.sub(r"\s+(?=(?:\d+[.、)）]|[①②③④⑤⑥⑦⑧⑨]))", "\n", raw_text.strip())
    lines = re.split(r"[\n；;]+", normalized)
    items: List[Dict[str, str]] = []
    seen = set()
    for line in lines:
        s = re.sub(r"^(?:\d+[.、)）]|[①②③④⑤⑥⑦⑧⑨]|[-•*·])\s*", "", line.strip())
        s = re.sub(r"^(?:请完成|完成|今天|今日|明天|明日|孩子|宝宝)[：:\s]*", "", s).strip("。，, ")
        if not s or len(s) < 2 or _NOISE_LINE_RE.search(s):
            continue
        # 过滤小票价格行
        if re.search(r"(?:实付|总计|合计|单价|￥|¥)\s*\d", s):
            continue
        if s not in seen:
            seen.add(s)
            items.append({"title": s[:120], "subject": infer_subject(s)})
    return items


class StudyTasksService:
    """极简每日学习任务清单服务（4 动作：add / list / toggle / edit）。"""

    def __init__(self, db: Database, household_id: str):
        self.db = db
        self.hid = household_id
        with db.tx() as conn:
            conn.executescript(_SCHEMA)

    def _assert_actor_allowed(self, conn: sqlite3.Connection, member_id: str) -> None:
        row = conn.execute(
            "SELECT role, age_group FROM members WHERE household_id=? AND id=?",
            (self.hid, member_id),
        ).fetchone()
        if not row or row["age_group"] == "child" or row["role"] not in ("admin", "co_admin", "member"):
            raise PermissionError("仅家庭成年成员可管理学习任务清单。")

    def pwa_list_tasks(self, task_date: Optional[str] = None, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """供 PWA 端读取学习任务清单（默认当日，可按 status 过滤）。"""
        d_str = task_date or date.today().isoformat()
        tasks = self.list_tasks(d_str)
        if status in ("todo", "done"):
            tasks = [t for t in tasks if t["status"] == status]
        for t in tasks:
            t["due_date"] = t["task_date"]
        return tasks

    def pwa_add_task(self, title: str, *, subject: str = "其他", due_date: Optional[str] = None, created_by: str = "me") -> Dict[str, Any]:
        """供 PWA 已鉴权会话（含管理员授权的帮手）新增学习任务。"""
        d_str = due_date or date.today().isoformat()
        clean_title = str(title or "").strip()[:120]
        if not clean_title:
            raise ValueError("任务标题不能为空")
        subj = str(subject or "").strip() or infer_subject(clean_title)
        now = self.db.now_iso()
        with self.db.tx() as conn:
            cur = conn.execute(
                """INSERT INTO study_tasks(household_id, task_date, title, subject, status, source, created_by, created_at, completed_at, updated_at)
                   VALUES (?, ?, ?, ?, 'todo', 'pwa', ?, ?, '', ?)""",
                (self.hid, d_str, clean_title, subj, created_by, now, now),
            )
            tid = int(cur.lastrowid)
        return {"id": tid, "task_date": d_str, "due_date": d_str, "title": clean_title, "subject": subj, "status": "todo"}

    def pwa_toggle_task(self, task_id: int) -> Optional[Dict[str, Any]]:
        """供 PWA 已鉴权会话一键打勾/取消打勾学习任务。"""
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT * FROM study_tasks WHERE household_id=? AND id=?",
                (self.hid, int(task_id)),
            ).fetchone()
            if not row:
                return None
            new_status = "done" if row["status"] != "done" else "todo"
            now = self.db.now_iso()
            completed_at = now if new_status == "done" else ""
            conn.execute(
                "UPDATE study_tasks SET status=?, completed_at=?, updated_at=? WHERE household_id=? AND id=?",
                (new_status, completed_at, now, self.hid, int(task_id)),
            )
            res = dict(row)
            res["status"] = new_status
            res["completed_at"] = completed_at
            res["due_date"] = res["task_date"]
            return res

    def pwa_delete_task(self, task_id: int) -> Optional[str]:
        """删除学习任务并返回其所属日期（便于同步投影 Obsidian）。"""
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT task_date FROM study_tasks WHERE household_id=? AND id=?",
                (self.hid, int(task_id)),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "DELETE FROM study_tasks WHERE household_id=? AND id=?",
                (self.hid, int(task_id)),
            )
            return str(row["task_date"])

    def list_tasks(self, task_date: str, *, conn: Optional[sqlite3.Connection] = None) -> List[Dict[str, Any]]:
        sql = """SELECT id, household_id, task_date, title, subject, status, source,
                        created_by, created_at, completed_at, updated_at
                 FROM study_tasks WHERE household_id=? AND task_date=? ORDER BY id ASC"""
        if conn is not None:
            return [dict(r) for r in conn.execute(sql, (self.hid, task_date)).fetchall()]
        with self.db.read() as c:
            return [dict(r) for r in c.execute(sql, (self.hid, task_date)).fetchall()]

    def add_tasks(
        self,
        conn: sqlite3.Connection,
        actor_member: str,
        task_date: str,
        items: Sequence[Dict[str, Any]],
        *,
        source: str = "chat",
    ) -> List[Dict[str, Any]]:
        self._assert_actor_allowed(conn, actor_member)
        now = self.db.now_iso()
        existing = {
            r["title"] for r in conn.execute(
                "SELECT title FROM study_tasks WHERE household_id=? AND task_date=?",
                (self.hid, task_date),
            ).fetchall()
        }
        added: List[Dict[str, Any]] = []
        for it in items:
            title = str(it.get("title") or "").strip()[:120]
            if not title or title in existing:
                continue
            subject = str(it.get("subject") or "").strip() or infer_subject(title)
            cur = conn.execute(
                """INSERT INTO study_tasks(household_id, task_date, title, subject, status, source, created_by, created_at, completed_at, updated_at)
                   VALUES (?, ?, ?, ?, 'todo', ?, ?, ?, '', ?)""",
                (self.hid, task_date, title, subject, source, actor_member, now, now),
            )
            existing.add(title)
            added.append({"id": cur.lastrowid, "task_date": task_date, "title": title, "subject": subject, "status": "todo"})
        return added

    def toggle_task(
        self,
        conn: sqlite3.Connection,
        actor_member: str,
        *,
        task_id: Optional[int] = None,
        task_date: Optional[str] = None,
        keyword: str = "",
        done: Optional[bool] = None,
    ) -> Dict[str, Any]:
        self._assert_actor_allowed(conn, actor_member)
        row = None
        if task_id is not None:
            row = conn.execute(
                "SELECT * FROM study_tasks WHERE household_id=? AND id=?",
                (self.hid, int(task_id)),
            ).fetchone()
        elif keyword:
            params: List[Any] = [self.hid]
            sql = "SELECT * FROM study_tasks WHERE household_id=?"
            if task_date:
                sql += " AND task_date=?"
                params.append(task_date)
            rows = conn.execute(sql + " ORDER BY id ASC", params).fetchall()
            hits = [r for r in rows if keyword in r["title"] or keyword == r["subject"]]
            if len(hits) == 1:
                row = hits[0]
            elif len(hits) > 1:
                todo_hits = [r for r in hits if r["status"] == "todo"]
                row = todo_hits[0] if len(todo_hits) == 1 else hits[0]
        if row is None:
            raise ValueError("未找到匹配的学习任务，请先查看当日清单。")
        new_status = ("done" if done else "todo") if done is not None else ("done" if row["status"] != "done" else "todo")
        now = self.db.now_iso()
        completed_at = now if new_status == "done" else ""
        conn.execute(
            "UPDATE study_tasks SET status=?, completed_at=?, updated_at=? WHERE household_id=? AND id=?",
            (new_status, completed_at, now, self.hid, row["id"]),
        )
        res = dict(row)
        res["status"] = new_status
        res["completed_at"] = completed_at
        return res

    def edit_task(
        self,
        conn: sqlite3.Connection,
        actor_member: str,
        task_id: int,
        *,
        title: Optional[str] = None,
        subject: Optional[str] = None,
        delete: bool = False,
    ) -> Optional[Dict[str, Any]]:
        self._assert_actor_allowed(conn, actor_member)
        row = conn.execute(
            "SELECT * FROM study_tasks WHERE household_id=? AND id=?",
            (self.hid, int(task_id)),
        ).fetchone()
        if not row:
            raise ValueError(f"未找到编号 #{task_id} 的学习任务。")
        if delete:
            conn.execute("DELETE FROM study_tasks WHERE household_id=? AND id=?", (self.hid, int(task_id)))
            return None
        new_title = (title.strip()[:120] if title is not None and title.strip() else row["title"])
        new_subject = (subject.strip() if subject is not None and subject.strip() else infer_subject(new_title))
        now = self.db.now_iso()
        conn.execute(
            "UPDATE study_tasks SET title=?, subject=?, updated_at=? WHERE household_id=? AND id=?",
            (new_title, new_subject, now, self.hid, int(task_id)),
        )
        res = dict(row)
        res.update(title=new_title, subject=new_subject, updated_at=now)
        return res

    def format_day_list(self, task_date: str, *, conn: Optional[sqlite3.Connection] = None) -> str:
        tasks = self.list_tasks(task_date, conn=conn)
        if not tasks:
            return f"📚 {task_date} 暂无学习任务。"
        done_cnt = sum(1 for t in tasks if t["status"] == "done")
        lines = [f"📚 {task_date} 每日学习清单（已完成 {done_cnt}/{len(tasks)}）"]
        for i, t in enumerate(tasks, 1):
            mark = "☑️" if t["status"] == "done" else "⬜"
            lines.append(f"{i}. {mark} [{t['subject']}] {t['title']}（#{t['id']}）")
        return "\n".join(lines)

    def project_day_to_obsidian(self, vault_root: Path, task_date: str) -> Path:
        """单向投影当日学习任务清单到 Obsidian Markdown Checkbox 文件（兼容 exFAT/SMB）。"""
        tasks = self.list_tasks(task_date)
        base = (
            Path(vault_root).expanduser() / "10-家庭共享" / "学习清单"
            if self.hid == "home_default"
            else Path(vault_root).expanduser() / "10-家庭共享" / self.hid / "学习清单"
        )
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"{task_date}.md"
        done_cnt = sum(1 for t in tasks if t["status"] == "done")
        lines = [
            "---",
            f"date: {task_date}",
            f"household: {self.hid}",
            "type: study_tasks",
            "---",
            "",
            f"# 📚 {task_date} 学习任务清单（{done_cnt}/{len(tasks)}）",
            "",
        ]
        for t in tasks:
            box = "x" if t["status"] == "done" else " "
            lines.append(f"- [{box}] [{t['subject']}] {t['title']}")
        if not tasks:
            lines.append("- （当日暂无学习任务）")
        content = "\n".join(lines) + "\n"
        fd, tmp = tempfile.mkstemp(dir=base, prefix=".study-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return path

    def apply(self, conn: sqlite3.Connection, actor_member: str, action: Dict[str, Any],
              source_id: str, now: datetime) -> str:
        """统一执行入口，供 FamilyAssistant / Tool Calling / PWA 共同调用。"""
        op = action.get("op") or {
            "study_add": "add", "study_plan": "add", "study_list": "list",
            "study_query": "list", "study_toggle": "toggle", "study_progress": "toggle",
            "study_edit": "edit",
        }.get(action.get("kind", ""), "list")
        task_date = str(action.get("date") or action.get("day") or now.date().isoformat())

        if op == "list":
            return self.format_day_list(task_date, conn=conn)
        if op == "add":
            raw_items = action.get("items") or []
            norm_items = [
                {"title": it["title"], "subject": it.get("subject", "")} if isinstance(it, dict)
                else {"title": str(it), "subject": ""}
                for it in raw_items
            ]
            added = self.add_tasks(conn, actor_member, task_date, norm_items, source=str(action.get("source") or "chat"))
            if not added:
                return f"📚 {task_date} 这些任务已在清单中。\n" + self.format_day_list(task_date, conn=conn)
            return f"✓ 已记录 {len(added)} 项学习任务：\n" + self.format_day_list(task_date, conn=conn)
        if op == "toggle":
            done_flag = action.get("done")
            updated = self.toggle_task(
                conn, actor_member,
                task_id=action.get("task_id"),
                task_date=task_date,
                keyword=str(action.get("keyword") or action.get("title") or ""),
                done=done_flag if isinstance(done_flag, bool) else True,
            )
            state_txt = "已完成" if updated["status"] == "done" else "未完成"
            return f"✓ 已标记「{updated['title']}」为{state_txt}。\n" + self.format_day_list(updated["task_date"], conn=conn)
        if op == "edit":
            tid = action.get("task_id")
            if tid is None:
                raise ValueError("修改或删除学习任务需要提供任务编号。")
            res = self.edit_task(
                conn, actor_member, int(tid),
                title=action.get("title"), subject=action.get("subject"), delete=bool(action.get("delete")),
            )
            if res is None:
                return f"✓ 已删除学习任务 #{tid}。\n" + self.format_day_list(task_date, conn=conn)
            return f"✓ 已更新学习任务 #{tid} 为「{res['title']}」。\n" + self.format_day_list(res["task_date"], conn=conn)
        raise ValueError(f"不支持的学习任务操作：{op}")

    def parse_rule(self, text: str, now: datetime, *, source: str = "chat") -> List[Dict[str, Any]]:
        """轻量规则解析（用于 /学习 指令、作业图清洗或离线降级，复杂口语由 Layer 1 GPT Tool Calling 处理）。"""
        s = (text or "").strip()
        if not s:
            return []
        day = now.date()
        if "明天" in s or "明日" in s or "明早" in s:
            day = now.date() + timedelta(days=1)
        elif "后天" in s:
            day = now.date() + timedelta(days=2)
        elif "昨天" in s:
            day = now.date() - timedelta(days=1)
        day_str = day.isoformat()

        if source == "ocr":
            items = extract_clean_homework_items(s)
            if not items:
                return []
            return [{
                "kind": "study_add", "op": "add", "date": day_str, "items": items, "source": "ocr",
                "needs_confirmation": True,
                "summary": f"{day_str} 学习清单新增 {len(items)} 项：" + "、".join(i["title"] for i in items),
            }]

        # 显式 /学习 /作业 指令
        m_cmd = re.match(r"^/(?:学习|作业)(?:\s+(.*))?$", s)
        if m_cmd:
            arg = (m_cmd.group(1) or "").strip()
            if not arg or arg in ("今天", "今日", "明天", "明日", "昨天"):
                return [{"kind": "study_list", "op": "list", "date": day_str, "needs_confirmation": False, "summary": f"查看 {day_str} 学习清单"}]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
                return [{"kind": "study_list", "op": "list", "date": arg, "needs_confirmation": False, "summary": f"查看 {arg} 学习清单"}]
            m_del = re.match(r"^(?:删除|删掉|移除)\s*#?(\d+)$", arg)
            if m_del:
                return [{"kind": "study_edit", "op": "edit", "date": day_str, "task_id": int(m_del.group(1)), "delete": True, "needs_confirmation": False, "summary": f"删除任务 #{m_del.group(1)}"}]
            m_done = re.match(r"^(?:完成|勾选|打勾)\s*#?(\d+)$", arg)
            if m_done:
                return [{"kind": "study_toggle", "op": "toggle", "date": day_str, "task_id": int(m_done.group(1)), "done": True, "needs_confirmation": False, "summary": f"完成任务 #{m_done.group(1)}"}]
            items = extract_clean_homework_items(arg)
            if items:
                return [{"kind": "study_add", "op": "add", "date": day_str, "items": items, "source": "chat", "needs_confirmation": True, "summary": f"{day_str} 学习清单新增：" + "、".join(i["title"] for i in items)}]
            return []

        if not _STUDY_TRIGGER_RE.search(s):
            return []

        # 查看清单问句（严禁把“截图内容是本周一和今天的学习任务”或“今天的学习任务是…”陈述句误判为查询清单）
        is_statement_desc = bool(re.search(r"(?:截图|图片|照片|上面|下面|内容是|任务是|作业是)", s))
        is_explicit_query = bool(
            re.search(r"(?:有什么作业|有哪些作业|作业有哪些|做完了吗|完成没有|查一下|看看|查看|列出|有哪些|\?|？)", s)
            or re.fullmatch(r"(?:今天|今日|明天|明日|昨天)?的?(?:学习清单|学习任务|作业|作业清单)", s)
        )
        if is_explicit_query and not is_statement_desc:
            return [{"kind": "study_list", "op": "list", "date": day_str, "needs_confirmation": False, "summary": f"查看 {day_str} 学习清单"}]

        # 勾选完成汇报：如 “数学做完了”、“古诗背完了”、“课文又读了一遍”、“课文读完了”、“口算完成了”
        m_fin = re.search(r"([\u4e00-\u9fa5A-Za-z0-9]{1,12}?)(?:已经|都|又)?(?:做完了|写完了|背完了|读完了|背过了|读了一遍|背了两遍|练完了|完成了|打勾)", s)
        if m_fin and not re.search(r"没做完|还没|未完成", s):
            kw = re.sub(r"^(?:孩子|宝宝|今天|今日|把)", "", m_fin.group(1)).strip()
            if kw:
                return [{
                    "kind": "study_toggle", "op": "toggle", "date": day_str, "keyword": kw, "done": True,
                    "needs_confirmation": False, "summary": f"勾选完成「{kw}」",
                }]

        # 新增学习任务口语：如 “孩子明天口算十分钟” / “今天作业数学练习册第12页”
        if not is_statement_desc and re.search(r"(?:孩子|宝宝|作业|练习册|口算|加减法|古诗|课文|识字|汉字|拼音|拼读|笔顺|读书|单词|听写|默写|绘本|题卡)", s):
            body = re.sub(r"^(?:今天|明天|后天|孩子|宝宝|老师布置了?|作业[：:是]?|学习任务[：:是]?)+", "", s).strip()
            items = extract_clean_homework_items(body)
            if items:
                return [{
                    "kind": "study_add", "op": "add", "date": day_str, "items": items, "source": "chat",
                    "needs_confirmation": True,
                    "summary": f"{day_str} 学习清单新增：" + "、".join(i["title"] for i in items),
                }]
        return []
