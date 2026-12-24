"""`verify` 子命令：用钥匙串中的口令只读解开 db_storage 下的每个库，只报“库名 → 表名 → 行数”与 HMAC 结果。

- 原始库先复制到 0700 临时目录再解密（含 -wal），原文件只读不改，退出时清理临时文件。
- 绝不输出任何消息正文、联系人或口令，只输出库的相对路径、表名和行数。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from wechat_export.crypto import (
    SQLCIPHER4_PARAMS,
    CryptoError,
    HmacVerificationError,
    SQLCipherParams,
    verify_passphrase,
)
from wechat_export.decrypt import decrypted_db_snapshot


@dataclass(slots=True)
class TableCount:
    name: str
    rows: int | None
    note: str = ""


@dataclass(slots=True)
class DbVerifyReport:
    db_rel: str
    status: str  # "ok" | "hmac_failed" | "plain" | "error"
    pages: int = 0
    detail: str = ""
    tables: list[TableCount] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status == "ok"


def iter_db_files(db_storage: Path) -> list[Path]:
    """递归列出 db_storage 下所有 `.db` 文件（不含 -wal / -shm）。"""
    db_storage = Path(db_storage)
    return sorted(p for p in db_storage.rglob("*.db") if p.is_file())


def _count_tables(db_path: Path) -> list[TableCount]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        out: list[TableCount] = []
        for name in names:
            quoted = name.replace('"', '""')
            try:
                row = conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()
                out.append(TableCount(name, int(row[0]) if row else 0))
            except sqlite3.Error as exc:
                # 例如微信自定义分词器的 FTS 虚拟表，在标准 sqlite3 中无法读取
                out.append(TableCount(name, None, f"无法统计（{type(exc).__name__}）"))
        return out
    finally:
        conn.close()


def verify_db(
    db_path: Path,
    db_storage: Path,
    passphrase: str | bytes,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> DbVerifyReport:
    rel = str(Path(db_path).relative_to(db_storage))
    size = db_path.stat().st_size
    if size == 0:
        return DbVerifyReport(rel, "error", detail="空文件")
    with db_path.open("rb") as f:
        page0 = f.read(params.page_size)
    if page0.startswith(b"SQLite format 3\x00"):
        return DbVerifyReport(rel, "plain", detail="未加密的普通 SQLite 库，已跳过")
    if size % params.page_size != 0:
        return DbVerifyReport(rel, "error", detail=f"文件大小不是 {params.page_size} 的整数倍")
    if not verify_passphrase(passphrase, page0, params):
        return DbVerifyReport(rel, "hmac_failed", detail="首页 HMAC 不匹配（口令不对或不是本账号的库）")

    pages = size // params.page_size
    try:
        with decrypted_db_snapshot(db_path, passphrase, params=params) as plain:
            tables = _count_tables(plain)
    except HmacVerificationError as exc:
        return DbVerifyReport(rel, "hmac_failed", pages=pages, detail=f"首页通过，但{exc}")
    except (CryptoError, sqlite3.Error, OSError) as exc:
        return DbVerifyReport(rel, "error", pages=pages, detail=f"解密或读取失败（{type(exc).__name__}）")
    return DbVerifyReport(rel, "ok", pages=pages, tables=tables)


def verify_storage(
    db_storage: Path,
    passphrase: str | bytes,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> list[DbVerifyReport]:
    db_storage = Path(db_storage)
    return [verify_db(p, db_storage, passphrase, params) for p in iter_db_files(db_storage)]


_STATUS_LABEL = {
    "ok": "HMAC 通过",
    "hmac_failed": "HMAC 未通过",
    "plain": "未加密（跳过）",
    "error": "错误",
}


def format_reports(reports: list[DbVerifyReport]) -> str:
    lines: list[str] = []
    for r in reports:
        head = f"{r.db_rel}  [{_STATUS_LABEL[r.status]}]"
        if r.status == "ok":
            head += f"  全部 {r.pages} 页校验通过"
        if r.detail:
            head += f"  {r.detail}"
        lines.append(head)
        for t in r.tables:
            count = str(t.rows) if t.rows is not None else "-"
            suffix = f"  {t.note}" if t.note else ""
            lines.append(f"  {t.name}  {count}{suffix}")
    encrypted = [r for r in reports if r.status != "plain"]
    passed = sum(1 for r in encrypted if r.passed)
    lines.append("")
    lines.append(f"汇总: 共 {len(reports)} 个库，加密库 {len(encrypted)} 个，HMAC 通过 {passed} 个，未通过 {len(encrypted) - passed} 个")
    return "\n".join(lines)
