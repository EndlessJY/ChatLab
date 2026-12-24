"""手动导入口令（`init --import-key`）：格式校验、按账号数据库首页做 HMAC 验真、定位账号目录。

安全原则：
- 口令只从 stdin 读取（终端里用 getpass，不回显），绝不出现在命令行参数、日志或输出中。
- 只有首页 HMAC-SHA512 校验通过的口令才允许写入钥匙串。
- 校验只读取加密库的第一页（4096 字节），不解密、不修改任何原始文件。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from wechat_export.crypto import SQLCIPHER4_PARAMS, SQLCipherParams, verify_passphrase

# macOS 微信 4.x 账号数据目录的父目录（每个账号一个子目录，内含 db_storage/）
DEFAULT_XWECHAT_ROOT = (
    Path.home() / "Library" / "Containers" / "com.tencent.xinWeChat" / "Data" / "Documents" / "xwechat_files"
)

# xwechat_files 下不是账号的目录
NON_ACCOUNT_DIRS = frozenset({"all_users", "old_backup"})

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_HEX96 = re.compile(r"[0-9a-fA-F]{96}")


class KeyImportError(ValueError):
    """口令格式不合法、找不到可校验的数据库或 HMAC 校验未通过（消息中绝不包含口令本身）。"""


def normalize_key_text(raw: str) -> str:
    """把用户粘贴的口令规范化为 64 位小写十六进制。

    允许前后空白、`0x` 前缀和 `x'...'` 包裹；其余格式一律拒绝。
    """
    text = raw.strip()
    if text.startswith(("x'", "X'")) and text.endswith("'"):
        text = text[2:-1]
    if text[:2].lower() == "0x":
        text = text[2:]
    text = text.strip()
    if not text:
        raise KeyImportError("没有读到口令：请粘贴 64 位十六进制口令后回车")
    if _HEX96.fullmatch(text):
        raise KeyImportError(
            "读到的是 96 位十六进制（单个库的 raw key + 盐），不是账号口令；"
            "请导入 64 位十六进制的账号口令"
        )
    if not _HEX64.fullmatch(text):
        raise KeyImportError(f"口令格式不对：应为 64 位十六进制字符（0-9、a-f），实际读到 {len(text)} 个字符")
    return text.lower()


def candidate_check_dbs(db_storage: Path) -> list[Path]:
    """选出用于首页 HMAC 校验的核心库：contact.db、session.db 与第一个消息分片。"""
    db_storage = Path(db_storage)
    picks: list[Path] = []
    for rel in ("contact/contact.db", "session/session.db"):
        p = db_storage / rel
        if p.is_file():
            picks.append(p)
    msg_dir = db_storage / "message"
    if msg_dir.is_dir():
        shards = sorted(
            p for p in msg_dir.glob("message_*.db") if p.stem.rsplit("_", 1)[-1].isdigit()
        )
        if shards:
            picks.append(shards[0])
    return picks


@dataclass(slots=True)
class KeyCheckResult:
    db_rel: str
    passed: bool
    reason: str = ""


def check_key_against_storage(
    key_hex: str,
    db_storage: Path,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> list[KeyCheckResult]:
    """对核心库逐个读取首页并做 HMAC 校验，返回每个库的结果（不含任何口令信息）。"""
    db_storage = Path(db_storage)
    dbs = candidate_check_dbs(db_storage)
    if not dbs:
        raise KeyImportError(
            f"在 {db_storage} 下没找到 contact/contact.db、session/session.db 或 message/message_N.db，"
            "请确认 --db-dir 指向账号目录下的 db_storage"
        )
    key_bytes = bytes.fromhex(key_hex)
    results: list[KeyCheckResult] = []
    for db in dbs:
        rel = str(db.relative_to(db_storage))
        with db.open("rb") as f:
            page0 = f.read(params.page_size)
        if len(page0) < params.page_size:
            results.append(KeyCheckResult(rel, False, "文件不足一页"))
            continue
        if page0.startswith(b"SQLite format 3\x00"):
            results.append(KeyCheckResult(rel, False, "这是未加密的普通 SQLite 库，不像微信数据库"))
            continue
        ok = verify_passphrase(key_bytes, page0, params)
        results.append(KeyCheckResult(rel, ok, "" if ok else "首页 HMAC 不匹配"))
    return results


def discover_db_storage_dirs(root: Path = DEFAULT_XWECHAT_ROOT) -> list[Path]:
    """列出 xwechat_files 下所有含 db_storage/ 的账号目录（只看目录名，不读任何库内容）。"""
    root = Path(root)
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except PermissionError as exc:
        raise KeyImportError(
            f"没有权限读取 {root}（可能需要给终端“完全磁盘访问权限”），也可以直接用 --db-dir 指定"
        ) from exc
    return [
        p / "db_storage"
        for p in children
        if p.name not in NON_ACCOUNT_DIRS and (p / "db_storage").is_dir()
    ]


def account_id_from_db_dir(db_dir: Path) -> str | None:
    """从 `<账号目录>/db_storage` 推出账号标识（账号目录名）；目录名不是 db_storage 时返回 None。"""
    db_dir = Path(db_dir)
    if db_dir.name == "db_storage" and db_dir.parent.name:
        return db_dir.parent.name
    return None
