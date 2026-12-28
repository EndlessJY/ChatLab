"""加密数据库的本地安全增量解密缓存（权限 0700/0600）。

设计目的：
- macOS 微信 4.x 真实消息库（如 100MB+ 分片）每次全量执行 256,000 轮 PBKDF2 + 逐页解密
  需要数秒到十余秒；做桌面 GUI、全文搜索、统计分析时必须缓存已解密快照。
- 按每个源库文件的 `(size, mtime_ns, wal_size, wal_mtime_ns)` 自动判断失效并增量重解，
  不修改任何微信原始库文件。
- 仅锁在本机 `~/.config/wechat-export/cache/<account_id>/`（目录 0700、文件 0600），
  且支持随时 `clear` 彻底清理。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

from wechat_export.crypto import SQLCIPHER4_PARAMS, SQLCipherParams
from wechat_export.decrypt import decrypt_database
from wechat_export.keychain import default_config_dir

_MANIFEST_NAME = "manifest.json"
_CACHE_VERSION = 1


@dataclass(slots=True)
class CacheStats:
    account_id: str
    cache_dir: Path
    db_count: int
    total_bytes: int


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return (-1, -1)


def source_signature(enc_db_path: Path) -> tuple[int, int, int, int]:
    """返回加密库及其 `-wal` 的轻量文件签名 `(db_size, db_mtime_ns, wal_size, wal_mtime_ns)`。"""
    resolved = Path(enc_db_path).resolve()
    db_size, db_mtime = _file_sig(resolved)
    wal_size, wal_mtime = _file_sig(Path(f"{resolved}-wal"))
    return (db_size, db_mtime, wal_size, wal_mtime)


def _ensure_dir_0700(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _safe_account_slug(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]


class DecryptedDbCache:
    """线程安全的按账号持久化解密库缓存。"""

    def __init__(
        self,
        account_id: str,
        *,
        cache_root: Path | None = None,
    ) -> None:
        self.account_id = account_id
        root = Path(cache_root) if cache_root is not None else default_config_dir() / "cache"
        self.cache_root = root
        self.account_dir = root / _safe_account_slug(account_id)
        self.manifest_path = self.account_dir / _MANIFEST_NAME
        self._lock = threading.Lock()

    def _load_manifest(self) -> dict[str, dict[str, object]]:
        if not self.manifest_path.is_file():
            return {}
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("version") == _CACHE_VERSION:
                entries = raw.get("entries")
                if isinstance(entries, dict):
                    return entries
        except Exception:
            return {}
        return {}

    def _save_manifest(self, entries: dict[str, dict[str, object]]) -> None:
        _ensure_dir_0700(self.cache_root)
        _ensure_dir_0700(self.account_dir)
        tmp = self.manifest_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        payload = {"version": _CACHE_VERSION, "entries": entries}
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.manifest_path)

    def get_or_decrypt(
        self,
        enc_db_path: Path,
        passphrase: str | bytes,
        *,
        params: SQLCipherParams = SQLCIPHER4_PARAMS,
    ) -> Path:
        """若源库及对应 `-wal` 未变化且缓存完好，直接返回缓存明文库路径；否则重解并原子替换。"""
        enc_db_path = Path(enc_db_path).resolve()
        wal_path = Path(f"{enc_db_path}-wal")
        db_size, db_mtime = _file_sig(enc_db_path)
        wal_size, wal_mtime = _file_sig(wal_path)
        if db_size < 0:
            raise FileNotFoundError(f"加密数据库不存在: {enc_db_path}")

        key = hashlib.sha256(str(enc_db_path).encode("utf-8")).hexdigest()[:20]
        cached_name = f"{key}_{enc_db_path.name}"
        cached_path = self.account_dir / cached_name
        sig = {
            "db_size": db_size,
            "db_mtime_ns": db_mtime,
            "wal_size": wal_size,
            "wal_mtime_ns": wal_mtime,
            "file": cached_name,
        }

        with self._lock:
            entries = self._load_manifest()
            prev = entries.get(key)
            if (
                prev is not None
                and prev.get("db_size") == db_size
                and prev.get("db_mtime_ns") == db_mtime
                and prev.get("wal_size") == wal_size
                and prev.get("wal_mtime_ns") == wal_mtime
                and prev.get("file") == cached_name
                and cached_path.is_file()
            ):
                return cached_path

            _ensure_dir_0700(self.cache_root)
            _ensure_dir_0700(self.account_dir)

            snap_src = self.account_dir / f".src_{cached_name}"
            snap_wal = self.account_dir / f".src_{cached_name}-wal"
            tmp_out = self.account_dir / f".tmp_{cached_name}"
            try:
                shutil.copy2(enc_db_path, snap_src)
                if wal_path.is_file():
                    shutil.copy2(wal_path, snap_wal)
                decrypt_database(
                    snap_src,
                    tmp_out,
                    passphrase,
                    wal_path=snap_wal,
                    params=params,
                )
                os.chmod(tmp_out, 0o600)
                os.replace(tmp_out, cached_path)
                Path(f"{cached_path}-wal").unlink(missing_ok=True)
                Path(f"{cached_path}-shm").unlink(missing_ok=True)
                entries[key] = sig
                self._save_manifest(entries)
                return cached_path
            finally:
                snap_src.unlink(missing_ok=True)
                snap_wal.unlink(missing_ok=True)
                tmp_out.unlink(missing_ok=True)

    def stats(self) -> CacheStats:
        if not self.account_dir.is_dir():
            return CacheStats(self.account_id, self.account_dir, 0, 0)
        db_files = [p for p in self.account_dir.glob("*.db") if p.is_file()]
        total = sum(p.stat().st_size for p in db_files)
        return CacheStats(self.account_id, self.account_dir, len(db_files), total)

    def clear(self) -> int:
        """删除该账号全部解密缓存文件，返回释放字节数。"""
        with self._lock:
            st = self.stats()
            if self.account_dir.is_dir():
                shutil.rmtree(self.account_dir, ignore_errors=True)
            return st.total_bytes
