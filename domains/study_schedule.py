"""Allocate one local day's tasks. All intervals use integer minutes, [start, end)."""
from __future__ import annotations

import re
import uuid

from .study_language import clock, number

_SOURCE = {"teacher": "老师", "parent": "家长", "ai": "AI 建议", "goal": "家庭目标"}


def _key(title: str) -> str:
    compact = re.sub(r"[\s第:：。，.,、]+", "", title)
    return re.sub(r"[〇零一二两三四五六七八九十百]+(?=页|遍|次|道|题)",
                  lambda m: str(number(m[0])), compact)


def add(state: dict, item: dict) -> bool:
    """Merge equivalent notices but never overwrite or reopen recorded progress."""
    if (not isinstance(item.get("title"), str) or not 1 <= len(item["title"]) <= 80
            or item.get("source") not in _SOURCE
            or type(item.get("minutes")) is not int or not 1 <= item["minutes"] <= 600
            or type(item.get("target")) is not int or not 1 <= item["target"] <= 999):
        raise ValueError("学习内容、时长或数量无效。")
    tasks = state["tasks"]
    found = [t for t in tasks if _key(t["title"]) == _key(item["title"])]
    if found:
        prev = found[0]
        if prev["due"] and item["due"] and (prev["due"], prev["due_min"]) != (item["due"], item["due_min"]):
            raise ValueError("同一任务的截止要求有变化，请核对原通知。")
        if item["source"] == "teacher" and prev["source"] != "teacher":
            prev.update(source="teacher", required=item["required"])
        if item["due"] and not prev["due"]:
            prev.update(due=item["due"], due_note=item["due_note"], due_min=item["due_min"])
        return False
    if len(tasks) >= 50:
        raise ValueError("当天任务过多，请先核对已有安排。")
    tasks.append(dict(item, id=uuid.uuid4().hex, done=0, start=None, locked=False, reason=""))
    return True


def find(tasks: list[dict], target: str) -> dict:
    key = _key(target)
    page = re.fullmatch(r"(.*?)([0-9]+)页", key)
    if page:
        page_number = re.compile(rf"(?<![0-9]){page[2]}页")
        matches = [t for t in tasks if page[1] in _key(t["title"])
                   and page_number.search(_key(t["title"]))]
    else:
        matches = [t for t in tasks if key and key in _key(t["title"])]
    if len(matches) > 1:
        raise ValueError(f"有多项{target}任务，请带上页码或更具体的任务。")
    if not matches:
        raise ValueError(f"当天没有找到{target}任务，请先核对日期和任务。")
    return matches[0]


def update_progress(task: dict, report: dict) -> None:
    mode = report["mode"]
    n = report["value"]
    if mode == "finish":
        value = task["target"]
    else:
        if report["unit"] != task["unit"] or type(n) is not int or n < 0:
            raise ValueError("反馈的单位或数量与任务要求不一致。")
        if mode == "remaining":
            value = task["target"] - n
        elif mode == "increment":
            value = task["done"] + n
        elif mode == "total":
            value = n
        else:
            raise ValueError("进度类型无效。")
    if not task["done"] <= value <= task["target"]:
        raise ValueError("数量超过目标或少于已确认进度，请先核对累计数量。")
    task["done"] = value
    task["reason"] = ""


def change_window(state: dict, changes: dict) -> None:
    win = state["window"]
    if "minutes" in changes:
        win["end"] = min(changes.get("end", win["latest"]), win["latest"],
                         changes.get("start", win["start"]) + changes["minutes"])
    elif "end" in changes:
        if changes["end"] > win["latest"]:
            raise ValueError(f"不能超过已设的最晚结束时间 {clock(win['latest'])}。")
        win["end"] = changes["end"]
    for name in ("start", "rest", "paused"):
        if name in changes:
            win[name] = changes[name]
    if not (0 <= win["start"] < win["end"] <= win["latest"] <= 1440 and 0 <= win["rest"] <= 60):
        raise ValueError("可用时段或休息时间有冲突，请核对起止时间和间隔。")


def _occupied(task: dict) -> tuple[int, int]:
    return task["start"], task["start"] + task["minutes"]


def _limit(task: dict, day: str, end: int) -> int:
    if task["due"] and task["due"] < day:
        return 0
    if task["due"] == day:
        if task["due_min"] is not None:
            return min(end, task["due_min"])
        if "明早" in task["due_note"]:
            # A morning deadline with no exact time requires review on the final day.
            return 0
    return end


def _slot(task: dict, day: str, start: int, end: int, rest: int,
          occupied: list[tuple[int, int]], busy: dict, child_id: str) -> int | None:
    latest = _limit(task, day, end)
    blocked = [(lo - rest, hi + rest) for lo, hi in occupied]
    blocked.extend(busy.get(child_id, []))
    if task.get("companion"):
        blocked.extend(busy.get(task["companion"], []))
    for low, high in sorted(blocked):
        if start + task["minutes"] <= low:
            break
        if high > start:
            start = high
    return start if start + task["minutes"] <= latest else None


def allocate(state: dict, day: str, child_id: str, now, busy: dict, move: dict | None = None) -> None:
    """Preserve fixed tasks and progress. A move cannot silently displace another task."""
    win = state["window"]
    tasks = state["tasks"]
    start = win["start"]
    if day == now.date().isoformat():
        start = max(start, now.hour * 60 + now.minute)
    end, rest = win["end"], win["rest"]
    if move:
        task = find(tasks, move["target"])
        if task["done"] or task.get("skip") or win["paused"]:
            raise ValueError("该任务已开始、完成或暂缓，不能直接调时。")
        at = move["start"]
        occupied = [_occupied(t) for t in tasks if t is not task and t["start"] is not None]
        if (type(at) is not int or at < start or
                _slot(task, day, at, end, rest, occupied, busy, child_id) != at):
            raise ValueError("调课与可用时段、截止时间、其他安排或休息冲突，原计划保留。")
        task.update(start=at, locked=True, reason="")
        return

    occupied = []
    flexible = []
    for t in tasks:
        if t["done"] or t["locked"]:
            if t["start"] is not None:
                if not t["done"] and (win["paused"] or t.get("skip")):
                    t.update(start=None, locked=False)
                else:
                    if (not t["done"] and (t["start"] < win["start"] or
                            _slot(t, day, t["start"], end, rest, occupied, busy, child_id) != t["start"])):
                        raise ValueError("新时段与已锁定的任务冲突，请先调整该项时间。")
                    occupied.append(_occupied(t))
                    continue
            elif t["done"]:
                continue
        t["start"] = None
        if win["paused"] or t.get("skip"):
            t["reason"] = "已暂缓，必做仍保留" if t["required"] else "今天跳过"
            continue
        flexible.append(t)
    # Python's stable sort preserves the ordering provided by the parent for ties.
    flexible.sort(key=lambda t: (not t["required"], t["due"] or "9999-12-31",
                                  t["due_min"] if t["due_min"] is not None else 1440))
    for task in flexible:
        slot = _slot(task, day, start, end, rest, occupied, busy, child_id)
        if slot is None:
            task["reason"] = ("截止时间已过或不明确" if _limit(task, day, end) <= start and task["due"]
                              else "没有共同空闲时段" if task.get("companion") else "剩余时间不足或冲突")
        else:
            task.update(start=slot, reason="")
            occupied.append(_occupied(task))


def report(state: dict, day: str, name: str) -> str:
    tasks = state["tasks"]
    win = state["window"]
    n = sum(t["done"] == t["target"] for t in tasks)
    lines = [f"{name} · {day} 学习计划（已完成 {n}/{len(tasks)}）",
             f"可用 {clock(win['start'])}–{clock(win['end'])}，间隔 {win['rest']} 分钟"]
    if win["paused"]:
        lines.append("当日安排已暂停。")
    if not tasks:
        lines.append("没有学习任务，可说“孩子今天口算十分钟”。")
    for task in sorted(tasks, key=lambda t: t["start"] if t["start"] is not None else 1440):
        if task["done"] == task["target"]:
            time = "已完成"
        elif task["start"] is None:
            time = "未排" + (f"（{task['reason']}）" if task["reason"] else "")
        else:
            low, high = _occupied(task)
            time = f"{clock(low)}–{clock(high)}"
        status = "必做" if task["required"] else "可选"
        duration = f"{'预计' if task['estimated'] else ''}{task['minutes']} 分钟"
        progress = f" {task['done']}/{task['target']}{task['unit']}" if task["target"] > 1 else ""
        deadline = f"，截止 {task['due']}" if task["due"] else ""
        if task["due_min"] is not None:
            deadline += " " + clock(task["due_min"])
        elif "明早" in task["due_note"]:
            deadline += " 早上"
        lines.append(f"{time} {task['title']}{progress}（{_SOURCE[task['source']]}·{status}，{duration}{deadline}）")
    return "\n".join(lines)
