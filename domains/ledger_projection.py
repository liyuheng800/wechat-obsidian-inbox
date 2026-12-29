"""私人日结的可重建副本，保护用户手写内容及已有同名文件（兼容 CRLF 与 exFAT/SMB 卷）。"""
from __future__ import annotations

import hashlib
import html
import os
import re
import tempfile
from pathlib import Path

_END = "<!-- /family-ledger -->"
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def write_day(vault: Path, scope: tuple, day: str, report: str) -> Path:
    if not _DAY_RE.fullmatch(str(day or "")):
        raise ValueError(f"非法日结日期格式：{day!r}")
    directory = vault.expanduser().resolve(strict=True)
    for name in ("20-我的生活", day[:4], day[5:7]):
        directory = directory / name
        if directory.is_symlink():
            raise ValueError("私人流水目录不能是符号链接。")
        directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"{day}.md"
    if path.is_symlink():
        raise ValueError("流水文件不能是符号链接。")

    # 原文只作文本展示，不渲染外部资源、Obsidian 嵌入或可执行代码块。
    content = html.escape(_normalize_lf(report), quote=False)
    content = re.sub(r"([\\\[\]\x60!*_~#|])", r"\\\1", content)
    body = "\n".join(f"- {line}" for line in content.splitlines())
    owner = _digest("\x00".join((*scope, day)))
    prefix = f"# {day} · 我的记录\n\n"
    suffix = "\n\n## 手记\n\n"

    old_raw = path.read_text("utf-8") if path.exists() else None
    old_norm = _normalize_lf(old_raw) if old_raw is not None else None
    if old_norm is not None:
        match = re.search(rf"<!-- family-ledger {owner} ([a-f0-9]{{64}}) -->\n(.*?)\n{_END}", old_norm, re.S)
        if not match or _digest(match[2]) != match[1] or old_norm.count(_END) != 1:
            raise ValueError("日结的自动生成区被编辑或文件同名，已保留原文件，请先核对。")
        prefix, suffix = old_norm[:match.start()], old_norm[match.end():]

    updated = prefix + f"<!-- family-ledger {owner} {_digest(body)} -->\n{body}\n{_END}" + suffix
    if updated != old_norm:
        if old_raw is None:
            # 使用 O_CREAT | O_EXCL 原子独占创建，完全兼容不支持硬链接 os.link 的 exFAT / SMB / iCloud 挂载卷
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                raise ValueError("日结文件在写入前已被其他设备创建，请稍后重试。")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(updated)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                path.unlink(missing_ok=True)
                raise
        else:
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".ledger-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(updated)
                    f.flush()
                    os.fsync(f.fileno())
                if path.is_symlink() or _normalize_lf(path.read_text("utf-8")) != old_norm:
                    raise ValueError("日结文件被同时编辑，请稍后重试。")
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
    return path
