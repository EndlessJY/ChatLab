"""本地 SQLite FTS5 trigram 全文检索索引（权限 0700/0600，毫秒级检索几十万条中英文消息）。

策略：
- 使用 SQLite 3.34+ 内置 `fts5` + `tokenize="trigram"`：
  - 关键词长度 >= 3 时直接走 FTS5 `MATCH` 倒排索引（毫秒级响应）
  - 关键词长度 1-2 时走 `LIKE` 扫描已落盘的 `messages_fts` 表（仍免除 zstd 解压与解密开销）
- 索引文件存放于 `~/.config/wechat-export/cache/<account_slug>/search_fts.db`（权限 0600），
  可通过 `fts clear` 或 `cache clear` 彻底清理。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from wechat_export.keychain import default_config_dir
from wechat_export.reader import WeChatDBReader


@dataclass(slots=True)
class FTSIndexStats:
    db_path: Path
    exists: bool
    indexed_messages: int
    indexed_sessions: int
    size_bytes: int
    updated_at: int


def _safe_slug(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]


def _escape_fts_phrase(text: str) -> str:
    escaped = text.replace('"', '""')
    return f'"{escaped}"'


class MessageFTSIndex:
    """线程安全的本地 SQLite FTS5 全文检索索引。"""

    def __init__(
        self,
        account_id: str,
        *,
        cache_root: Path | None = None,
    ) -> None:
        self.account_id = account_id
        root = Path(cache_root) if cache_root is not None else default_config_dir() / "cache"
        self.dir = root / _safe_slug(account_id)
        self.db_path = self.dir / "search_fts.db"
        self._lock = threading.Lock()

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages_meta (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                talker TEXT NOT NULL,
                category TEXT NOT NULL,
                session_name TEXT NOT NULL,
                sender TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                is_sender INTEGER NOT NULL,
                timestamp INTEGER NOT NULL,
                type_name TEXT NOT NULL,
                server_id INTEGER NOT NULL,
                local_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                content,
                sender_name,
                session_name,
                tokenize='trigram'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta_kv (
                key TEXT PRIMARY KEY,
                val TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_ts ON messages_meta(timestamp DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_talker ON messages_meta(talker)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_cat ON messages_meta(category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_type ON messages_meta(type_name)")

    def build(
        self,
        reader: WeChatDBReader,
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
    ) -> FTSIndexStats:
        """全量原子重建本地 FTS5 索引（临时库写完后原子替换，不影响并发读取）。"""
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.dir.parent, 0o700)
            os.chmod(self.dir, 0o700)
            tmp_path = self.dir / ".search_fts_building.db"
            tmp_path.unlink(missing_ok=True)

            sessions = reader.list_sessions(with_message_count=False)
            name_map = {c.username: c.display_name for c in reader.list_contacts()}
            total_sess = len(sessions)
            total_msgs = 0

            conn = sqlite3.connect(str(tmp_path))
            try:
                self._init_schema(conn)
                conn.execute("BEGIN")
                for idx, s in enumerate(sessions):
                    if on_progress:
                        on_progress(idx + 1, total_sess, s.display_name)
                    msgs = reader.query_messages(s.username)
                    if not msgs:
                        continue
                    meta_rows = []
                    fts_rows = []
                    for m in msgs:
                        sender_name = "我" if m.is_sender else name_map.get(m.sender_username, m.sender_username or s.display_name)
                        meta_rows.append((
                            s.username,
                            s.category,
                            s.display_name,
                            m.sender_username,
                            sender_name,
                            1 if m.is_sender else 0,
                            m.timestamp,
                            m.type_name,
                            m.server_id,
                            m.local_id,
                        ))
                        fts_rows.append((m.content, sender_name, s.display_name))
                    cur = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages_meta")
                    base_id = int(cur.fetchone()[0])
                    conn.executemany(
                        "INSERT INTO messages_meta(talker, category, session_name, sender, sender_name, is_sender, timestamp, type_name, server_id, local_id) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        meta_rows,
                    )
                    conn.executemany(
                        "INSERT INTO messages_fts(rowid, content, sender_name, session_name) VALUES (?,?,?,?)",
                        [(base_id + i + 1, *row) for i, row in enumerate(fts_rows)],
                    )
                    total_msgs += len(msgs)
                conn.execute(
                    "INSERT OR REPLACE INTO meta_kv(key, val) VALUES ('updated_at', ?), ('sessions', ?)",
                    (str(int(time.time())), str(total_sess)),
                )
                conn.commit()
            finally:
                conn.close()

            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.db_path)
            # 清理可能残留的旧 WAL/SHM
            Path(f"{tmp_path}-wal").unlink(missing_ok=True)
            Path(f"{tmp_path}-shm").unlink(missing_ok=True)
            return self.stats()

    def stats(self) -> FTSIndexStats:
        if not self.db_path.is_file():
            return FTSIndexStats(self.db_path, False, 0, 0, 0, 0)
        size = self.db_path.stat().st_size
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            cnt = int(conn.execute("SELECT COUNT(*) FROM messages_meta").fetchone()[0])
            kv = dict(conn.execute("SELECT key, val FROM meta_kv").fetchall())
            return FTSIndexStats(
                db_path=self.db_path,
                exists=True,
                indexed_messages=cnt,
                indexed_sessions=int(kv.get("sessions", "0")),
                size_bytes=size,
                updated_at=int(kv.get("updated_at", "0")),
            )
        except sqlite3.Error:
            return FTSIndexStats(self.db_path, True, 0, 0, size, 0)
        finally:
            conn.close()

    def search(
        self,
        keyword: str,
        *,
        category: str | None = None,
        talker: str | None = None,
        type_filter: str | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        kw = keyword.strip()
        if not kw or not self.db_path.is_file():
            return []

        where: list[str] = []
        params: list[object] = []
        use_match = len(kw) >= 3
        if use_match:
            where.append("messages_fts MATCH ?")
            params.append(_escape_fts_phrase(kw))
        else:
            where.append("messages_fts.content LIKE ?")
            params.append(f"%{kw}%")

        if category:
            where.append("m.category = ?")
            params.append(category)
        if talker:
            where.append("m.talker = ?")
            params.append(talker)
        if type_filter:
            where.append("m.type_name = ?")
            params.append(type_filter)
        if start_time is not None:
            where.append("m.timestamp >= ?")
            params.append(start_time)
        if end_time is not None:
            where.append("m.timestamp <= ?")
            params.append(end_time)

        sql = (
            "SELECT m.talker, m.session_name, m.category, m.sender, m.sender_name, "
            "m.is_sender, m.timestamp, m.type_name, m.server_id, m.local_id, messages_fts.content "
            "FROM messages_fts JOIN messages_meta m ON m.id = messages_fts.rowid "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY m.timestamp DESC LIMIT ?"
        )
        params.append(limit)

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "talker": r[0],
                    "session_name": r[1],
                    "category": r[2],
                    "sender": r[3],
                    "sender_name": r[4],
                    "is_sender": bool(r[5]),
                    "timestamp": int(r[6]),
                    "type_name": r[7],
                    "server_id": int(r[8]),
                    "local_id": int(r[9]),
                    "content": r[10],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def clear(self) -> int:
        with self._lock:
            total = 0
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{self.db_path}{suffix}")
                if p.is_file():
                    total += p.stat().st_size
                    p.unlink(missing_ok=True)
            return total
