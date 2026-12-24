"""增量游标管理：按 (account_id, talker) 记录 timestamp 与 server_id 实现幂等去重。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from wechat_export.models import Message

MAX_TRACKED_IDS = 5000


@dataclass(slots=True)
class SessionCursor:
    last_timestamp: int = 0
    last_server_id: int = 0
    last_db_mtime: float = 0.0
    seen_server_ids: list[int] = field(default_factory=list)


class IncrementalCursorStore:
    """管理每个账号与会话的增量导出游标（权限 0600，不含任何聊天正文或密钥）。"""

    def __init__(self, cursor_file: Path) -> None:
        self.cursor_file = Path(cursor_file)

    def _load_all(self) -> dict[str, dict[str, dict[str, object]]]:
        if not self.cursor_file.is_file():
            return {}
        try:
            data = json.loads(self.cursor_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_all(self, data: dict[str, dict[str, dict[str, object]]]) -> None:
        # 父目录不存在时按 0700 新建；已存在的目录（可能是用户当前目录）不改权限
        from wechat_export.exporters import ensure_private_dir

        ensure_private_dir(self.cursor_file.parent)
        fd = os.open(self.cursor_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def get(self, account_id: str, talker: str) -> SessionCursor:
        raw = self._load_all().get(account_id, {}).get(talker)
        if not isinstance(raw, dict):
            return SessionCursor()
        return SessionCursor(
            last_timestamp=int(raw.get("last_timestamp", 0)),
            last_server_id=int(raw.get("last_server_id", 0)),
            last_db_mtime=float(raw.get("last_db_mtime", 0.0)),
            seen_server_ids=[int(x) for x in raw.get("seen_server_ids", [])],
        )

    def filter_new(
        self,
        account_id: str,
        talker: str,
        messages: Iterable[Message],
    ) -> list[Message]:
        """按 timestamp 与 server_id 过滤出尚未导出的新消息（支持重叠回溯窗口去重）。"""
        cur = self.get(account_id, talker)
        seen = set(cur.seen_server_ids)
        result: list[Message] = []
        for msg in messages:
            if msg.server_id and msg.server_id in seen:
                continue
            if not msg.server_id and msg.timestamp < cur.last_timestamp:
                continue
            if (
                msg.server_id
                and cur.last_timestamp > 0
                and msg.timestamp < cur.last_timestamp
                and not seen
            ):
                continue
            result.append(msg)
        return result

    def advance(
        self,
        account_id: str,
        talker: str,
        exported_messages: Iterable[Message],
        *,
        db_mtime: float = 0.0,
    ) -> SessionCursor:
        """导出完成后推进游标并持久化。"""
        all_data = self._load_all()
        cur = self.get(account_id, talker)

        seen_list = list(cur.seen_server_ids)
        seen_set = set(seen_list)
        max_ts = cur.last_timestamp
        max_sid = cur.last_server_id

        for msg in exported_messages:
            if msg.timestamp > max_ts:
                max_ts = msg.timestamp
                max_sid = msg.server_id
            elif msg.timestamp == max_ts and msg.server_id > max_sid:
                max_sid = msg.server_id
            if msg.server_id and msg.server_id not in seen_set:
                seen_list.append(msg.server_id)
                seen_set.add(msg.server_id)

        if len(seen_list) > MAX_TRACKED_IDS:
            seen_list = seen_list[-MAX_TRACKED_IDS:]

        updated = SessionCursor(
            last_timestamp=max_ts,
            last_server_id=max_sid,
            last_db_mtime=max(cur.last_db_mtime, db_mtime),
            seen_server_ids=seen_list,
        )
        all_data.setdefault(account_id, {})[talker] = {
            "last_timestamp": updated.last_timestamp,
            "last_server_id": updated.last_server_id,
            "last_db_mtime": updated.last_db_mtime,
            "seen_server_ids": updated.seen_server_ids,
        }
        self._save_all(all_data)
        return updated
