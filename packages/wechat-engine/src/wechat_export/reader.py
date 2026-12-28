"""微信 4.x 数据库解析器：读取联系人、会话与跨分片消息表。

表结构与查询逻辑参考 pandorafuture/wx-cli (MIT License)。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import tempfile
import os
from contextlib import closing
from pathlib import Path
from typing import Iterable

from wechat_export.cache import DecryptedDbCache, source_signature
from wechat_export.crypto import SQLCIPHER4_PARAMS, SQLCipherParams
from wechat_export.decrypt import decrypt_database
from wechat_export.media_index import MediaIndex
from wechat_export.message_parser import decode_raw_content, parse_message_content
from wechat_export.models import Contact, Message, Session, classify_username


_ACCOUNT_DIR_SUFFIX = re.compile(r"^(.+)_[0-9a-zA-Z]{4}$")


def _extract_label_ids_from_extra_buffer(extra_buffer: object) -> list[str]:
    """解析微信 4.x `contact.extra_buffer` protobuf 中存放标签 ID 列表的字段（field 30，ASCII CSV）。"""
    if not extra_buffer:
        return []
    buf = bytes(extra_buffer) if isinstance(extra_buffer, (bytes, bytearray, memoryview)) else b""
    if not buf:
        return []
    idx = 0
    n = len(buf)
    while idx < n:
        tag = 0
        shift = 0
        while idx < n:
            b = buf[idx]
            idx += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        field_num = tag >> 3
        if field_num == 0:
            break
        wire_type = tag & 7
        if wire_type == 0:
            while idx < n and (buf[idx] & 0x80):
                idx += 1
            idx += 1
        elif wire_type == 2:
            length = 0
            shift = 0
            while idx < n:
                b = buf[idx]
                idx += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if idx + length > n:
                break
            val = buf[idx : idx + length]
            idx += length
            if field_num == 30 and val:
                text = val.decode("ascii", errors="ignore").strip().strip(",")
                if text and all(ch.isdigit() or ch == "," for ch in text):
                    return [p for p in text.split(",") if p]
        elif wire_type == 5:
            idx += 4
        elif wire_type == 1:
            idx += 8
        else:
            break
    return []


def self_id_candidates(account_id: str) -> frozenset[str]:
    """本人 wxid 的候选集合。

    macOS 微信 4.x 的账号目录名通常是 `<wxid>_<4 位后缀>`；`init --import-key` 默认用目录名做账号标识，
    因此判断“是否本人发送”时同时接受原值与去掉 4 位后缀后的值。
    """
    if not account_id:
        return frozenset()
    ids = {account_id}
    m = _ACCOUNT_DIR_SUFFIX.match(account_id)
    if m:
        ids.add(m.group(1))
    return frozenset(ids)


def msg_table_name(username: str) -> str:
    """根据会话 username 计算 4.x 消息表名 `Msg_<md5(username)>`。"""
    digest = hashlib.md5(username.encode("utf-8")).hexdigest()
    return f"Msg_{digest}"


def _strip_group_prefix(username: str, content: str) -> tuple[str | None, str]:
    """剥离群聊消息或摘要中的 `sender_wxid:\\n` 前缀。"""
    if not username.endswith("@chatroom"):
        return None, content
    idx = content.find("\n")
    if idx > 0:
        prefix = content[:idx]
        if prefix.endswith(":") and " " not in prefix:
            return prefix[:-1], content[idx + 1 :]
    return None, content


def _decode_text_field(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return any(r[1] == column_name for r in rows)


_HIDDEN_SYSTEM_SESSIONS = frozenset({
    "@placeholder_foldgroup",
    "brandservicesessionholder",
    "brandsessionholder",
    "notifymessage",
    "floatbottle",
    "fmessage",
    "medianote",
    "qmessage",
    "newsapp",
    "feedsapp",
    "tmessage",
    "masssendapp",
})


def _is_hidden_system_session(username: str) -> bool:
    low = username.lower()
    return low in _HIDDEN_SYSTEM_SESSIONS or low.startswith("@placeholder_") or low.endswith("sessionholder")


class WeChatDBReader:
    """给定账号 `db_storage` 目录与口令，在 0700 临时工作区中解密并只读查询 4.x 数据库。"""

    def __init__(
        self,
        db_storage_dir: Path,
        passphrase: str | bytes,
        self_wxid: str = "",
        params: SQLCipherParams = SQLCIPHER4_PARAMS,
        *,
        use_cache: bool = False,
        cache: DecryptedDbCache | None = None,
    ) -> None:
        self.db_storage_dir = Path(db_storage_dir)
        self._passphrase = passphrase
        self.self_wxid = self_wxid
        self._self_ids = self_id_candidates(self_wxid)
        self.params = params
        self._tmp_dir: Path | None = None
        self._decrypted_cache: dict[Path, Path] = {}
        self._source_sigs: dict[Path, tuple[int, int, int, int]] = {}
        self._broken_media: dict[Path, tuple[tuple[int, int, int, int], Exception]] = {}
        self._db_cache = cache if cache is not None else (DecryptedDbCache(self_wxid or str(self.db_storage_dir)) if use_cache else None)
        self.media_index = MediaIndex(self.db_storage_dir, self._open_readonly, use_cache=self._db_cache is not None)
        self._avatars_loaded = False
        self._avatar_cache: dict[str, bytes] = {}
        self._avatar_source_sig: tuple[int, int, int, int] | None = None
        self._contacts_cache: list[Contact] | None = None
        self._name_map_cache: dict[str, str] | None = None
        self._contacts_source_sig: tuple[int, int, int, int] | None = None
        self._talker_shards_cache: dict[str, list[Path]] = {}
        self._shards_snapshot: tuple[tuple[Path, tuple[int, int, int, int]], ...] | None = None

    def __enter__(self) -> WeChatDBReader:
        tmp = Path(tempfile.mkdtemp(prefix="wechat_export_work_"))
        os.chmod(tmp, 0o700)
        self._tmp_dir = tmp
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._tmp_dir is not None:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None
        self._decrypted_cache.clear()
        self._source_sigs.clear()
        self._broken_media.clear()
        self._talker_shards_cache.clear()
        self._shards_snapshot = None

    def _ensure_work_dir(self) -> Path:
        if self._tmp_dir is None:
            tmp = Path(tempfile.mkdtemp(prefix="wechat_export_work_"))
            os.chmod(tmp, 0o700)
            self._tmp_dir = tmp
        return self._tmp_dir

    def _decrypt_cached(self, enc_db_path: Path) -> Path:
        enc_db_path = enc_db_path.resolve()

        if self._db_cache is not None:
            sig = source_signature(enc_db_path)
            cached = self._decrypted_cache.get(enc_db_path)
            if cached is not None and self._source_sigs.get(enc_db_path) == sig and cached.is_file():
                return cached
            out_db = self._db_cache.get_or_decrypt(
                enc_db_path,
                self._passphrase,
                params=self.params,
            )
            self._decrypted_cache[enc_db_path] = out_db
            self._source_sigs[enc_db_path] = sig
            return out_db

        if enc_db_path in self._decrypted_cache:
            return self._decrypted_cache[enc_db_path]

        work_dir = self._ensure_work_dir()
        rel_hash = hashlib.sha256(str(enc_db_path).encode("utf-8")).hexdigest()[:12]
        out_db = work_dir / f"{rel_hash}_{enc_db_path.name}"

        # 先做文件级拷贝（含 -wal），再在临时目录中解密，避免锁冲突
        snap_src = work_dir / f"src_{rel_hash}_{enc_db_path.name}"
        shutil.copy2(enc_db_path, snap_src)
        orig_wal = Path(f"{enc_db_path}-wal")
        snap_wal = work_dir / f"src_{rel_hash}_{enc_db_path.name}-wal"
        if orig_wal.is_file():
            shutil.copy2(orig_wal, snap_wal)

        decrypt_database(
            snap_src,
            out_db,
            self._passphrase,
            wal_path=snap_wal,
            params=self.params,
        )
        snap_src.unlink(missing_ok=True)
        snap_wal.unlink(missing_ok=True)

        self._decrypted_cache[enc_db_path] = out_db
        return out_db

    def _open_readonly(self, enc_db_path: Path) -> sqlite3.Connection:
        dec_path = self._decrypt_cached(enc_db_path)
        conn = sqlite3.connect(f"file:{dec_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def list_contacts(self, category: str | None = None) -> list[Contact]:
        """读取 `contact/contact.db` 中的联系人列表（内存缓存，源库变更时自动失效）。"""
        contact_db = self.db_storage_dir / "contact" / "contact.db"
        contact_sig = source_signature(contact_db) if self._db_cache is not None and contact_db.is_file() else None
        if self._contacts_cache is not None and (self._db_cache is None or self._contacts_source_sig == contact_sig):
            if category is None:
                return self._contacts_cache
            return [c for c in self._contacts_cache if c.category == category]
        if not contact_db.is_file():
            return []

        with self._open_readonly(contact_db) as conn:
            if not _table_exists(conn, "contact"):
                return []

            label_map: dict[str, str] = {}
            if _table_exists(conn, "contact_label"):
                for row in conn.execute("SELECT label_id_, label_name_ FROM contact_label"):
                    label_map[str(row["label_id_"])] = _decode_text_field(row["label_name_"])

            has_small = _column_exists(conn, "contact", "small_head_url")
            has_big = _column_exists(conn, "contact", "big_head_url")
            if has_small and has_big:
                avatar_expr = "COALESCE(NULLIF(small_head_url, ''), NULLIF(big_head_url, ''))"
            elif has_small:
                avatar_expr = "NULLIF(small_head_url, '')"
            elif has_big:
                avatar_expr = "NULLIF(big_head_url, '')"
            else:
                avatar_expr = "NULL"

            has_desc = _column_exists(conn, "contact", "description")
            desc_expr = "description" if has_desc else "''"
            has_extra = _column_exists(conn, "contact", "extra_buffer")
            extra_expr = "extra_buffer" if has_extra else "NULL"

            sql = (
                f"SELECT username, alias, remark, nick_name, {desc_expr} AS description, "
                f"{avatar_expr} AS avatar_url, {extra_expr} AS extra_buffer FROM contact ORDER BY username ASC"
            )
            contacts: list[Contact] = []
            for row in conn.execute(sql):
                username = _decode_text_field(row["username"])
                if not username:
                    continue
                lids = _extract_label_ids_from_extra_buffer(row["extra_buffer"])
                labels = [label_map[lid] for lid in lids if lid in label_map]
                contact = Contact(
                    username=username,
                    alias=_decode_text_field(row["alias"]),
                    remark=_decode_text_field(row["remark"]),
                    nick_name=_decode_text_field(row["nick_name"]),
                    description=_decode_text_field(row["description"]),
                    avatar_url=row["avatar_url"] or None,
                    labels=labels,
                )
                contacts.append(contact)
            self._contacts_cache = contacts
            self._name_map_cache = {c.username: c.display_name for c in contacts}
            self._contacts_source_sig = contact_sig
            if category is None:
                return contacts
            return [c for c in contacts if c.category == category]

    def get_name_map(self) -> dict[str, str]:
        if self._db_cache is not None:
            self.list_contacts()
        elif self._name_map_cache is None:
            self.list_contacts()
        return self._name_map_cache or {}

    def _shards_for_talker(self, talker: str) -> list[Path]:
        if self._db_cache is not None:
            all_shards = self.list_message_shards(include_biz=True)
            snapshot = tuple((p.resolve(), source_signature(p)) for p in all_shards)
            if self._shards_snapshot != snapshot:
                self._talker_shards_cache.clear()
                self._shards_snapshot = snapshot
        if talker in self._talker_shards_cache:
            return self._talker_shards_cache[talker]
        table = msg_table_name(talker)
        include_biz = classify_username(talker) == "following"
        hits: list[Path] = []
        for shard in self.list_message_shards(include_biz=include_biz):
            with closing(self._open_readonly(shard)) as conn:
                if _table_exists(conn, table):
                    hits.append(shard)
        self._talker_shards_cache[talker] = hits
        return hits

    @staticmethod
    def _extract_packed_hex(packed_info: object) -> str:
        if not packed_info:
            return ""
        raw = bytes(packed_info) if isinstance(packed_info, (bytes, bytearray, memoryview)) else b""
        if not raw:
            return ""
        m = re.search(rb"[0-9a-fA-F]{32}", raw)
        return m.group(0).decode("ascii").lower() if m else ""

    # 消息类型名 → SQL 级 local_type 精确下推表（4.x 64 位 local_type = (sub_type << 32) | main_type）
    _TYPE_SQL_EXACT: dict[str, tuple[int, ...]] = {
        "文本": (1,),
        "图片": (3,),
        "语音": (34,),
        "邮件": (35,),
        "好友验证": (37,),
        "名片": (42,),
        "视频": (43,),
        "表情": (47,),
        "位置": (48,),
        "音视频通话": (50,),
        "撤回": (10002,),
    }
    _TYPE_SQL_APPMSG: dict[str, tuple[int, ...]] = {
        "引用回复": ((57 << 32) | 49,),
        "文件": ((6 << 32) | 49,),
        "链接": ((3 << 32) | 49, (4 << 32) | 49, (5 << 32) | 49),
        "合并转发": ((19 << 32) | 49,),
        "笔记": ((24 << 32) | 49,),
        "小程序": ((33 << 32) | 49, (36 << 32) | 49),
        "视频号": ((50 << 32) | 49, (51 << 32) | 49, (53 << 32) | 49),
        "转账": ((2000 << 32) | 49,),
        "红包": ((2001 << 32) | 49,),
    }

    def _sql_type_predicate(self, type_filter: str) -> tuple[str, list[object], bool]:
        """返回 `(sql_clause, params, is_exact_without_python_check)`。"""
        if not type_filter:
            return "", [], True
        if type_filter in self._TYPE_SQL_EXACT:
            vals = self._TYPE_SQL_EXACT[type_filter]
            if len(vals) == 1:
                return "(m.local_type = ? OR (m.local_type & 4294967295) = ?)", [vals[0], vals[0]], True
            ph = ",".join("?" * len(vals))
            return f"(m.local_type & 4294967295) IN ({ph})", list(vals), True
        if type_filter in self._TYPE_SQL_APPMSG:
            vals = self._TYPE_SQL_APPMSG[type_filter]
            # 同时包含未打包高 32 位的兼容值 49
            all_vals = [*vals, 49]
            ph = ",".join("?" * len(all_vals))
            return f"m.local_type IN ({ph})", all_vals, False
        return "", [], False

    def query_messages_page(
        self,
        talker: str,
        *,
        page: int = 1,
        page_size: int = 80,
        type_filter: str = "",
        keyword: str = "",
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> tuple[list[Message], int, bool]:
        """真 SQL 分页查询（含消息类型 SQL 下推；仅解压解析当前页，大群/长会话毫秒级响应）。"""
        table = msg_table_name(talker)
        is_group = classify_username(talker) == "group"
        shards = self._shards_for_talker(talker)
        if not shards:
            return [], 0, False

        type_sql, type_params, type_exact = self._sql_type_predicate(type_filter)

        # 若为 49 子类且所有分片均无未打包的 local_type=49 兼容行，则可直接走纯 SQL 极速分页！
        if type_filter and not keyword and not type_exact and type_sql:
            has_unpacked_49 = False
            for shard in shards:
                with closing(self._open_readonly(shard)) as conn:
                    r49 = conn.execute(f'SELECT 1 FROM "{table}" WHERE local_type = 49 LIMIT 1').fetchone()
                    if r49 is not None:
                        has_unpacked_49 = True
                        break
            if not has_unpacked_49:
                # 纯打包 64 位 local_type，去除 49 兼容值即可 100% SQL 精确分页
                exact_vals = list(self._TYPE_SQL_APPMSG[type_filter])
                ph = ",".join("?" * len(exact_vals))
                type_sql = f"m.local_type IN ({ph})"
                type_params = exact_vals
                type_exact = True

        if keyword or (type_filter and not type_exact):
            # 带关键词或非精确类型时，仍先通过 SQL 类型/时间谓词剔除 90%+ 无关行，再在内存精筛
            where_clauses: list[str] = []
            sql_params: list[object] = []
            if start_time is not None:
                where_clauses.append("m.create_time >= ?")
                sql_params.append(start_time)
            if end_time is not None:
                where_clauses.append("m.create_time <= ?")
                sql_params.append(end_time)
            if type_sql:
                where_clauses.append(type_sql)
                sql_params.extend(type_params)
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

            matched: list[Message] = []
            kw = keyword.lower()
            for shard in shards:
                with closing(self._open_readonly(shard)) as conn:
                    has_name2id = _table_exists(conn, "Name2Id")
                    has_local_id = _column_exists(conn, table, "local_id")
                    has_ct_col = _column_exists(conn, table, "WCDB_CT_message_content")
                    has_packed = _column_exists(conn, table, "packed_info_data")
                    lid_expr = "m.local_id" if has_local_id else "m.rowid"
                    ct_expr = "m.WCDB_CT_message_content" if has_ct_col else "NULL"
                    pk_expr = "m.packed_info_data" if has_packed else "NULL"
                    join_sql = "LEFT JOIN Name2Id n ON m.real_sender_id = n.rowid" if has_name2id else ""
                    sender_expr = "COALESCE(n.user_name, '')" if has_name2id else "''"
                    sql = (
                        f"SELECT {lid_expr} AS local_id, m.server_id, m.sort_seq, m.local_type, "
                        f"{sender_expr} AS sender_name, m.create_time, m.message_content, m.status, "
                        f"{ct_expr} AS wcdb_ct, {pk_expr} AS packed_info "
                        f'FROM "{table}" m {join_sql} {where_sql}'
                    )
                    for row in conn.execute(sql, sql_params):
                        wcdb_ct = int(row["wcdb_ct"]) if row["wcdb_ct"] is not None else None
                        raw_content = decode_raw_content(row["message_content"], wcdb_ct=wcdb_ct)
                        sender = _decode_text_field(row["sender_name"])
                        if is_group:
                            prefix_sender, body_text = _strip_group_prefix(talker, raw_content)
                            if not sender and prefix_sender:
                                sender = prefix_sender
                        else:
                            body_text = raw_content
                        local_type_val = int(row["local_type"] or 0)
                        parsed = parse_message_content(local_type_val, body_text)
                        if type_filter and parsed.type_name != type_filter:
                            continue
                        extra = dict(parsed.extra)
                        if kw:
                            hit = kw in parsed.content.lower()
                            if not hit:
                                for ek in ("reply", "ref_content", "title", "des", "filename", "announcement"):
                                    val = extra.get(ek)
                                    if val and kw in str(val).lower():
                                        hit = True
                                        break
                            if not hit:
                                continue
                        if (local_type_val & 0xFFFFFFFF) in (3, 43):
                            phex = self._extract_packed_hex(row["packed_info"])
                            if phex:
                                extra["packed_hex"] = phex
                        matched.append(
                            Message(
                                server_id=int(row["server_id"] or 0),
                                local_id=int(row["local_id"] or 0),
                                sort_seq=int(row["sort_seq"] or 0),
                                timestamp=int(row["create_time"] or 0),
                                local_type=local_type_val,
                                sender_username=sender,
                                is_sender=bool(sender) and sender in self._self_ids,
                                content=parsed.content,
                                talker=talker,
                                status=int(row["status"] or 0),
                                parsed_type_name=parsed.type_name,
                                extra=extra,
                            )
                        )
            matched.sort(key=lambda m: (m.timestamp, m.sort_seq, m.server_id, m.local_id))
            total = len(matched)
            start_idx = max(0, total - page * page_size)
            end_idx = max(0, total - (page - 1) * page_size)
            page_slice = matched[start_idx:end_idx]
            for m in page_slice:
                if (m.local_type & 0xFFFFFFFF) == 47 and m.extra.get("md5") and not m.extra.get("caption"):
                    cap = self.media_index.find_emoticon_caption(str(m.extra["md5"]))
                    if cap:
                        m.extra["caption"] = cap
            return page_slice, total, start_idx > 0

        where_clauses = []
        sql_params = []
        if start_time is not None:
            where_clauses.append("m.create_time >= ?")
            sql_params.append(start_time)
        if end_time is not None:
            where_clauses.append("m.create_time <= ?")
            sql_params.append(end_time)
        if type_sql:
            where_clauses.append(type_sql)
            sql_params.extend(type_params)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        # 统计每分片条数（极快 B-Tree COUNT），并从各分片只取 top-(page*page_size) 行归并切片
        total = 0
        need_desc = page * page_size
        collected: list[Message] = []
        for shard in shards:
            with closing(self._open_readonly(shard)) as conn:
                row_cnt = conn.execute(f'SELECT COUNT(*) FROM "{table}" m {where_sql}', sql_params).fetchone()
                total += int(row_cnt[0] if row_cnt else 0)
                has_name2id = _table_exists(conn, "Name2Id")
                has_local_id = _column_exists(conn, table, "local_id")
                has_ct_col = _column_exists(conn, table, "WCDB_CT_message_content")
                has_packed = _column_exists(conn, table, "packed_info_data")
                lid_expr = "m.local_id" if has_local_id else "m.rowid"
                ct_expr = "m.WCDB_CT_message_content" if has_ct_col else "NULL"
                pk_expr = "m.packed_info_data" if has_packed else "NULL"
                join_sql = "LEFT JOIN Name2Id n ON m.real_sender_id = n.rowid" if has_name2id else ""
                sender_expr = "COALESCE(n.user_name, '')" if has_name2id else "''"
                sql = (
                    f"SELECT {lid_expr} AS local_id, m.server_id, m.sort_seq, m.local_type, "
                    f"{sender_expr} AS sender_name, m.create_time, m.message_content, m.status, "
                    f"{ct_expr} AS wcdb_ct, {pk_expr} AS packed_info "
                    f'FROM "{table}" m {join_sql} {where_sql} '
                    f"ORDER BY m.create_time DESC, m.sort_seq DESC, m.server_id DESC "
                    f"LIMIT ?"
                )
                for row in conn.execute(sql, [*sql_params, need_desc]):
                    wcdb_ct = int(row["wcdb_ct"]) if row["wcdb_ct"] is not None else None
                    raw_content = decode_raw_content(row["message_content"], wcdb_ct=wcdb_ct)
                    sender = _decode_text_field(row["sender_name"])
                    if is_group:
                        prefix_sender, body_text = _strip_group_prefix(talker, raw_content)
                        if not sender and prefix_sender:
                            sender = prefix_sender
                    else:
                        body_text = raw_content
                    local_type_val = int(row["local_type"] or 0)
                    parsed = parse_message_content(local_type_val, body_text)
                    extra = dict(parsed.extra)
                    if (local_type_val & 0xFFFFFFFF) in (3, 43):
                        phex = self._extract_packed_hex(row["packed_info"])
                        if phex:
                            extra["packed_hex"] = phex
                    if (local_type_val & 0xFFFFFFFF) == 47 and extra.get("md5"):
                        cap = self.media_index.find_emoticon_caption(extra["md5"])
                        if cap:
                            extra["caption"] = cap
                    collected.append(
                        Message(
                            server_id=int(row["server_id"] or 0),
                            local_id=int(row["local_id"] or 0),
                            sort_seq=int(row["sort_seq"] or 0),
                            timestamp=int(row["create_time"] or 0),
                            local_type=local_type_val,
                            sender_username=sender,
                            is_sender=bool(sender) and sender in self._self_ids,
                            content=parsed.content,
                            talker=talker,
                            status=int(row["status"] or 0),
                            parsed_type_name=parsed.type_name,
                            extra=extra,
                        )
                    )

        collected.sort(key=lambda m: (m.timestamp, m.sort_seq, m.server_id, m.local_id), reverse=True)
        offset = (page - 1) * page_size
        page_slice = collected[offset : offset + page_size]
        page_slice.reverse()  # 恢复正序时间展示
        has_more = total > offset + page_size
        return page_slice, total, has_more

    def read_avatar_bytes(self, username: str) -> bytes | None:
        """从 `head_image/head_image.db` 读取指定用户的本地头像字节（PNG/JPG）。"""
        if not username:
            return None
        head_db = self.db_storage_dir / "head_image" / "head_image.db"
        head_sig = source_signature(head_db) if self._db_cache is not None and head_db.is_file() else None
        if self._db_cache is not None and self._avatars_loaded and self._avatar_source_sig != head_sig:
            self._avatars_loaded = False
            self._avatar_cache.clear()
        if not self._avatars_loaded:
            self._avatars_loaded = True
            self._avatar_source_sig = head_sig
            if head_db.is_file():
                try:
                    with closing(self._open_readonly(head_db)) as conn:
                        if _table_exists(conn, "head_image"):
                            for uname, buf in conn.execute(
                                "SELECT username, image_buffer FROM head_image WHERE image_buffer IS NOT NULL"
                            ):
                                if uname and buf:
                                    self._avatar_cache[str(uname)] = bytes(buf)
                except Exception:
                    pass
        return self._avatar_cache.get(username)

    def get_chatroom_info(self, room_username: str) -> dict[str, object]:
        """读取群公告与群成员数（不存在时返回空信息）。"""
        contact_db = self.db_storage_dir / "contact" / "contact.db"
        if not contact_db.is_file() or not room_username.endswith("@chatroom"):
            return {}
        try:
            with closing(self._open_readonly(contact_db)) as conn:
                info: dict[str, object] = {"username": room_username}
                if _table_exists(conn, "chat_room_info_detail"):
                    row = conn.execute(
                        "SELECT announcement_, announcement_publish_time_ FROM chat_room_info_detail WHERE username_ = ?",
                        (room_username,),
                    ).fetchone()
                    if row:
                        info["announcement"] = _decode_text_field(row[0])
                        info["announcement_time"] = int(row[1] or 0)
                if _table_exists(conn, "chat_room") and _table_exists(conn, "chatroom_member"):
                    row = conn.execute(
                        "SELECT COUNT(*) FROM chatroom_member cm "
                        "JOIN chat_room cr ON cr.id = cm.room_id WHERE cr.username = ?",
                        (room_username,),
                    ).fetchone()
                    if row:
                        info["member_count"] = int(row[0] or 0)
                return info
        except Exception:
            return {}

    def search_messages(
        self,
        keyword: str,
        *,
        category: str | None = None,
        talker: str | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        type_filter: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        """跨会话全文搜索（支持 zstd 压缩内容、时间窗、会话分类与消息类型筛选）。"""
        kw = keyword.strip().lower()
        if not kw:
            return []
        sessions = (
            [s for s in self.list_sessions(category=category, with_message_count=False) if s.username == talker]
            if talker
            else self.list_sessions(category=category, with_message_count=False)
        )
        name_map = {c.username: c.display_name for c in self.list_contacts()}
        results: list[dict[str, object]] = []
        for s in sessions:
            msgs = self.query_messages(s.username, start_time=start_time, end_time=end_time)
            for m in reversed(msgs):
                if type_filter and m.type_name != type_filter:
                    continue
                if kw in m.content.lower():
                    results.append(
                        {
                            "talker": s.username,
                            "session_name": s.display_name,
                            "category": s.category,
                            "sender": m.sender_username,
                            "sender_name": "我" if m.is_sender else name_map.get(m.sender_username, m.sender_username or s.display_name),
                            "is_sender": m.is_sender,
                            "timestamp": m.timestamp,
                            "type_name": m.type_name,
                            "content": m.content,
                            "server_id": m.server_id,
                            "local_id": m.local_id,
                        }
                    )
                    if len(results) >= limit:
                        return results
        results.sort(key=lambda x: int(x["timestamp"]), reverse=True)
        return results[:limit]

    def list_message_shards(self, include_biz: bool = True) -> list[Path]:
        """发现 `message/` 下全部消息分片库（`message_*.db` 与可选 `biz_message_*.db`）。"""
        msg_dir = self.db_storage_dir / "message"
        if not msg_dir.is_dir():
            return []
        shards: list[Path] = []
        for pattern in ("message_*.db", "biz_message_*.db") if include_biz else ("message_*.db",):
            for path in sorted(msg_dir.glob(pattern)):
                # 排除 message_fts.db / message_resource.db 等非分片库
                stem = path.stem
                suffix = stem.rsplit("_", 1)[-1]
                if suffix.isdigit():
                    shards.append(path)
        return shards

    def list_media_shards(self) -> list[Path]:
        """发现 `message/` 下全部语音分片库（`media_*.db`）。"""
        msg_dir = self.db_storage_dir / "message"
        if not msg_dir.is_dir():
            return []
        return [p for p in sorted(msg_dir.glob("media_*.db")) if p.stem.rsplit("_", 1)[-1].isdigit()]

    def read_voice_data(self, message: Message) -> bytes | None:
        """从 `media_*.db` 的 `VoiceInfo` 表取一条语音消息的原始 SILK 数据，找不到返回 None。

        先按 `(会话, server_id)` 匹配，匹配不到再按 `(会话, create_time, local_id)`。
        某个分片解不开时只尝试一次；其他分片里也没找到才抛出该错误。
        """
        error: Exception | None = None
        for shard in self.list_media_shards():
            sig = source_signature(shard) if self._db_cache is not None else (-1, -1, -1, -1)
            broken = self._broken_media.get(shard)
            if broken is not None and broken[0] == sig:
                error = broken[1]
                continue
            try:
                data = self._query_voice(shard, message)
            except Exception as exc:
                self._broken_media[shard] = (sig, exc)
                error = exc
                continue
            self._broken_media.pop(shard, None)
            if data:
                return data
        if error is not None:
            raise error
        return None

    def _query_voice(self, shard: Path, message: Message) -> bytes | None:
        with closing(self._open_readonly(shard)) as conn:
            if not (_table_exists(conn, "VoiceInfo") and _table_exists(conn, "Name2Id")):
                return None
            chat = conn.execute(
                "SELECT rowid FROM Name2Id WHERE user_name = ?", (message.talker,)
            ).fetchone()
            if chat is None:
                return None
            select = "SELECT voice_data FROM VoiceInfo WHERE chat_name_id = ? AND "
            row = None
            if message.server_id:
                row = conn.execute(
                    f"{select}svr_id = ? ORDER BY data_index", (chat[0], message.server_id)
                ).fetchone()
            if row is None:
                row = conn.execute(
                    f"{select}create_time = ? AND local_id = ? ORDER BY data_index",
                    (chat[0], message.timestamp, message.local_id),
                ).fetchone()
            return bytes(row[0]) if row and row[0] else None

    def count_messages(self, talker: str) -> int:
        """统计某个会话在全部分片库中的总消息数。"""
        table = msg_table_name(talker)
        include_biz = classify_username(talker) == "following"
        total = 0
        for shard in self.list_message_shards(include_biz=include_biz):
            with self._open_readonly(shard) as conn:
                if not _table_exists(conn, table):
                    continue
                row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
                total += int(row[0]) if row else 0
        return total

    def list_sessions(
        self,
        category: str | None = None,
        with_message_count: bool = True,
    ) -> list[Session]:
        """读取 `session/session.db` 中的会话，并关联联系人显示名与消息数。"""
        session_db = self.db_storage_dir / "session" / "session.db"
        if not session_db.is_file():
            return []

        contact_map = {c.username: c for c in self.list_contacts()}
        sessions: list[Session] = []
        with self._open_readonly(session_db) as conn:
            if not _table_exists(conn, "SessionTable"):
                return []

            rows = conn.execute(
                "SELECT username, sort_timestamp, summary, last_msg_type, "
                "last_msg_sender, last_sender_display_name "
                "FROM SessionTable ORDER BY sort_timestamp DESC, username ASC"
            ).fetchall()

            for row in rows:
                username = _decode_text_field(row["username"])
                if not username or _is_hidden_system_session(username):
                    continue
                if category is not None and classify_username(username) != category:
                    continue
                raw_summary = decode_raw_content(row["summary"])
                _, summary = _strip_group_prefix(username, raw_summary)
                contact = contact_map.get(username)
                display_name = contact.display_name if contact else username
                msg_count = self.count_messages(username) if with_message_count else 0
                sessions.append(
                    Session(
                        username=username,
                        sort_timestamp=int(row["sort_timestamp"] or 0),
                        summary=summary,
                        last_msg_type=(
                            int(row["last_msg_type"])
                            if row["last_msg_type"] is not None
                            else None
                        ),
                        last_msg_sender=row["last_msg_sender"],
                        last_sender_display_name=row["last_sender_display_name"],
                        display_name=display_name,
                        message_count=msg_count,
                    )
                )

        if with_message_count:
            sessions.sort(key=lambda s: (-s.message_count, -s.sort_timestamp, s.username))
        return sessions

    def query_messages(
        self,
        talker: str,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[Message]:
        """跨全部分片库读取指定会话的消息，按 `(create_time, sort_seq, server_id)` 升序归并。"""
        table = msg_table_name(talker)
        is_group = classify_username(talker) == "group"
        include_biz = classify_username(talker) == "following"
        messages: list[Message] = []

        for shard in self.list_message_shards(include_biz=include_biz):
            with self._open_readonly(shard) as conn:
                if not _table_exists(conn, table):
                    continue
                has_name2id = _table_exists(conn, "Name2Id")
                has_local_id = _column_exists(conn, table, "local_id")
                has_ct_col = _column_exists(conn, table, "WCDB_CT_message_content")
                has_packed = _column_exists(conn, table, "packed_info_data")
                local_id_expr = "m.local_id" if has_local_id else "m.rowid"
                ct_expr = "m.WCDB_CT_message_content" if has_ct_col else "NULL"
                pk_expr = "m.packed_info_data" if has_packed else "NULL"

                where_clauses: list[str] = []
                sql_params: list[object] = []
                if start_time is not None:
                    where_clauses.append("m.create_time >= ?")
                    sql_params.append(start_time)
                if end_time is not None:
                    where_clauses.append("m.create_time <= ?")
                    sql_params.append(end_time)
                where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

                if has_name2id:
                    sql = (
                        f"SELECT {local_id_expr} AS local_id, m.server_id, m.sort_seq, "
                        f"m.local_type, COALESCE(n.user_name, '') AS sender_name, "
                        f"m.create_time, m.message_content, m.status, {ct_expr} AS wcdb_ct, {pk_expr} AS packed_info "
                        f'FROM "{table}" m '
                        f"LEFT JOIN Name2Id n ON m.real_sender_id = n.rowid "
                        f"{where_sql} "
                        f"ORDER BY m.create_time ASC, m.sort_seq ASC, m.server_id ASC"
                    )
                else:
                    sql = (
                        f"SELECT {local_id_expr} AS local_id, m.server_id, m.sort_seq, "
                        f"m.local_type, '' AS sender_name, "
                        f"m.create_time, m.message_content, m.status, {ct_expr} AS wcdb_ct, {pk_expr} AS packed_info "
                        f'FROM "{table}" m '
                        f"{where_sql} "
                        f"ORDER BY m.create_time ASC, m.sort_seq ASC, m.server_id ASC"
                    )

                for row in conn.execute(sql, sql_params):
                    wcdb_ct = int(row["wcdb_ct"]) if row["wcdb_ct"] is not None else None
                    raw_content = decode_raw_content(row["message_content"], wcdb_ct=wcdb_ct)
                    sender = _decode_text_field(row["sender_name"])
                    if is_group:
                        prefix_sender, body_text = _strip_group_prefix(talker, raw_content)
                        if not sender and prefix_sender:
                            sender = prefix_sender
                    else:
                        body_text = raw_content

                    local_type_val = int(row["local_type"] or 0)
                    parsed = parse_message_content(local_type_val, body_text)
                    extra = dict(parsed.extra)
                    if (local_type_val & 0xFFFFFFFF) in (3, 43):
                        phex = self._extract_packed_hex(row["packed_info"])
                        if phex:
                            extra["packed_hex"] = phex
                    is_sender = bool(sender) and sender in self._self_ids
                    messages.append(
                        Message(
                            server_id=int(row["server_id"] or 0),
                            local_id=int(row["local_id"] or 0),
                            sort_seq=int(row["sort_seq"] or 0),
                            timestamp=int(row["create_time"] or 0),
                            local_type=local_type_val,
                            sender_username=sender,
                            is_sender=is_sender,
                            content=parsed.content,
                            talker=talker,
                            status=int(row["status"] or 0),
                            parsed_type_name=parsed.type_name,
                            extra=extra,
                        )
                    )

        messages.sort(key=lambda m: (m.timestamp, m.sort_seq, m.server_id, m.local_id))
        return messages

    def resolve_sessions(
        self,
        names: Iterable[str] = (),
        wxids: Iterable[str] = (),
        select_all: bool = False,
        category: str | None = None,
    ) -> list[Session]:
        """按 `-n` / `-w` / `--all` / `--category` 规则匹配目标会话（完全匹配优先）。"""
        all_sessions = self.list_sessions(category=category, with_message_count=False)
        if select_all:
            return all_sessions

        contact_map = {c.username: c for c in self.list_contacts()}
        matched: dict[str, Session] = {}

        for target_wxid in wxids:
            for s in all_sessions:
                if s.username == target_wxid:
                    matched[s.username] = s
                    break

        for name in names:
            # 1. 完全匹配优先（remark / nick_name / display_name）
            exact = [
                s
                for s in all_sessions
                if s.display_name == name
                or (
                    s.username in contact_map
                    and name in (contact_map[s.username].remark, contact_map[s.username].nick_name)
                )
            ]
            if exact:
                for s in exact:
                    matched[s.username] = s
                continue
            # 2. 模糊匹配兜底
            name_lower = name.lower()
            for s in all_sessions:
                c = contact_map.get(s.username)
                candidates = [s.display_name]
                if c:
                    candidates.extend([c.remark, c.nick_name, c.alias])
                if any(name_lower in cand.lower() for cand in candidates if cand):
                    matched[s.username] = s

        return list(matched.values())
