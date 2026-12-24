"""SQLCipher 4 整库逐页解密与 WAL（Write-Ahead Log）提交边界合并。

WAL 两阶段提交边界合并逻辑借鉴自 pandorafuture/wx-cli (MIT License)。
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from wechat_export.crypto import (
    SQLCIPHER4_PARAMS,
    CryptoError,
    SQLCipherParams,
    decrypt_page,
    derive_enc_key,
    derive_mac_key,
)

WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24
WAL_MAGIC_BE = 0x377F0682
WAL_MAGIC_LE = 0x377F0683
MAX_PAGE_NUMBER = 1_000_000


@dataclass(slots=True)
class DecryptResult:
    source_db: Path
    output_db: Path
    pages_decrypted: int
    wal_frames_patched: int


@dataclass(frozen=True, slots=True)
class _WalHeader:
    salt1: int
    salt2: int

    @classmethod
    def parse(cls, buf: bytes) -> _WalHeader:
        if len(buf) != WAL_HEADER_SIZE:
            raise CryptoError("WAL 文件头长度不足")
        magic = struct.unpack(">I", buf[0:4])[0]
        if magic not in (WAL_MAGIC_BE, WAL_MAGIC_LE):
            raise CryptoError(f"无效的 WAL 魔数: 0x{magic:08x}")
        salt1, salt2 = struct.unpack(">II", buf[16:24])
        return cls(salt1=salt1, salt2=salt2)


@dataclass(frozen=True, slots=True)
class _WalFrameHeader:
    page_number: int
    commit_size: int
    salt1: int
    salt2: int

    @classmethod
    def parse(cls, buf: bytes) -> _WalFrameHeader:
        page_number, commit_size, salt1, salt2 = struct.unpack(">IIII", buf[0:16])
        return cls(
            page_number=page_number,
            commit_size=commit_size,
            salt1=salt1,
            salt2=salt2,
        )

    def is_valid(self, header: _WalHeader) -> bool:
        return (
            0 < self.page_number <= MAX_PAGE_NUMBER
            and self.salt1 == header.salt1
            and self.salt2 == header.salt2
        )


def decrypt_wal_into_db(
    wal_path: Path,
    decrypted_db_path: Path,
    enc_key: bytes,
    mac_key: bytes,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> int:
    """将加密 WAL 文件中已提交事务的帧解密并合并到已解密的 SQLite 数据库文件中。

    采用两阶段策略匹配 SQLite WAL 语义：
    1. 扫描所有帧头，定位最后一个 `commit_size > 0` 的有效帧；
    2. 顺序解密并写回 `0..=last_commit_idx` 范围内的有效帧，跳过末尾未提交事务帧。
    """
    if not wal_path.exists():
        return 0
    wal_size = wal_path.stat().st_size
    if wal_size < WAL_HEADER_SIZE:
        return 0

    frame_size = WAL_FRAME_HEADER_SIZE + params.page_size
    total_frames = (wal_size - WAL_HEADER_SIZE) // frame_size
    if total_frames == 0:
        return 0

    with wal_path.open("rb") as wf:
        header = _WalHeader.parse(wf.read(WAL_HEADER_SIZE))

        # Phase 1: 寻找最后一个已提交事务边界
        last_commit_idx: int | None = None
        for idx in range(total_frames):
            wf.seek(WAL_HEADER_SIZE + idx * frame_size)
            fh = _WalFrameHeader.parse(wf.read(WAL_FRAME_HEADER_SIZE))
            if fh.is_valid(header) and fh.commit_size > 0:
                last_commit_idx = idx

        if last_commit_idx is None:
            return 0

        # Phase 2: 顺序应用 0..=last_commit_idx 的有效帧
        patched = 0
        with decrypted_db_path.open("r+b") as df:
            wf.seek(WAL_HEADER_SIZE)
            for _ in range(last_commit_idx + 1):
                fh = _WalFrameHeader.parse(wf.read(WAL_FRAME_HEADER_SIZE))
                page_buf = wf.read(params.page_size)
                if not fh.is_valid(header):
                    continue
                if not any(page_buf):
                    continue
                page_num_0 = fh.page_number - 1
                plain_page = decrypt_page(page_buf, enc_key, mac_key, page_num_0, params)
                df.seek(page_num_0 * params.page_size)
                df.write(plain_page)
                patched += 1

    return patched


def decrypt_database(
    source_db: Path,
    output_db: Path,
    passphrase: str | bytes,
    wal_path: Path | None = None,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> DecryptResult:
    """解密整个 SQLCipher 4 数据库文件，并在存在对应 `-wal` 时自动合并已提交 WAL 帧。"""
    source_db = Path(source_db)
    output_db = Path(output_db)
    if not source_db.is_file():
        raise FileNotFoundError(f"加密数据库不存在: {source_db}")

    file_size = source_db.stat().st_size
    if file_size < params.page_size or file_size % params.page_size != 0:
        raise CryptoError(
            f"数据库文件大小 ({file_size}) 不是页大小 ({params.page_size}) 的正整数倍"
        )

    total_pages = file_size // params.page_size
    output_db.parent.mkdir(parents=True, exist_ok=True)

    with source_db.open("rb") as sf:
        page0 = sf.read(params.page_size)
        salt = page0[: params.salt_size]
        enc_key = derive_enc_key(passphrase, salt, params)
        mac_key = derive_mac_key(enc_key, salt, params)

        fd = os.open(output_db, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as df:
            df.write(decrypt_page(page0, enc_key, mac_key, 0, params))
            for page_num in range(1, total_pages):
                page_buf = sf.read(params.page_size)
                df.write(decrypt_page(page_buf, enc_key, mac_key, page_num, params))

    resolved_wal = wal_path if wal_path is not None else Path(f"{source_db}-wal")
    wal_patched = decrypt_wal_into_db(
        resolved_wal,
        output_db,
        enc_key,
        mac_key,
        params=params,
    )

    return DecryptResult(
        source_db=source_db,
        output_db=output_db,
        pages_decrypted=total_pages,
        wal_frames_patched=wal_patched,
    )


@contextmanager
def decrypted_db_snapshot(
    source_db: Path,
    passphrase: str | bytes,
    wal_path: Path | None = None,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> Iterator[Path]:
    """在 0700 权限的临时目录中解密只读快照，退出上下文时自动清理。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="wechat_export_dec_"))
    os.chmod(tmp_dir, 0o700)
    try:
        # 先复制源文件与 WAL 到临时目录，避免读取正在运行的数据库时发生冲突
        snap_src = tmp_dir / source_db.name
        shutil.copy2(source_db, snap_src)
        resolved_wal = wal_path if wal_path is not None else Path(f"{source_db}-wal")
        snap_wal = tmp_dir / f"{source_db.name}-wal"
        if resolved_wal.is_file():
            shutil.copy2(resolved_wal, snap_wal)
        else:
            snap_wal = Path(f"{snap_src}-wal")

        out_db = tmp_dir / f"decrypted_{source_db.name}"
        decrypt_database(snap_src, out_db, passphrase, wal_path=snap_wal, params=params)
        yield out_db
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
