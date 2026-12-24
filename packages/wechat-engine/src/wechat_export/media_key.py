"""微信 4.x 图片 `.dat` V2 密钥纯离线自动推导与验真模块。

原理（经本机 macOS 微信 4.2.1 实测 20/20 V2 样本验证）：
1. 从 `<Documents>/app_data/{net,ilink}/kvcomm/key_(?:reportnow_)?(\\d+)_*` 文件名提取整数 `code`。
2. `xor_key = code & 0xFF`
3. `aes_key = md5(f"{code}{cleaned_wxid}").hexdigest()[:16].encode("ascii")`
4. 使用真实 `msg/attach/` 下的 V2 `.dat` 样本试解并校验常见图片魔数（jpg/png/gif/webp/wxgf/bmp），
   验真通过才返回，零调试、零重启微信、零 SIP 依赖。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from wechat_export.media import DAT_V2_MAGIC, decrypt_dat_bytes
from wechat_export.reader import self_id_candidates

_KVCOMM_KEY_RE = re.compile(r"^(?:key_(?:reportnow_)?|monitordata_)(\d+)_")


@dataclass(slots=True)
class DerivedMediaKey:
    aes_key: bytes
    xor_key: int
    verified_ok: int
    verified_total: int

    @property
    def aes_key_hex(self) -> str:
        return self.aes_key.hex()

    @property
    def xor_key_hex(self) -> str:
        return f"{self.xor_key:02x}"


def discover_kvcomm_codes(db_storage_dir: Path) -> list[int]:
    """从微信容器 `app_data/{net,ilink}/kvcomm` 文件名提取候选整数 code（不读取文件内容）。"""
    db_storage_dir = Path(db_storage_dir).resolve()
    # 常见结构: <Documents>/xwechat_files/<account>/db_storage
    doc_candidates = [
        db_storage_dir.parent.parent.parent,
        Path.home() / "Library" / "Containers" / "com.tencent.xinWeChat" / "Data" / "Documents",
    ]
    codes: set[int] = set()
    for doc_root in doc_candidates:
        app_data = doc_root / "app_data"
        kv_dirs = [doc_root / "app_data/net/kvcomm", doc_root / "app_data/ilink/kvcomm"]
        if app_data.is_dir():
            try:
                kv_dirs.extend(p for p in app_data.rglob("kvcomm") if p.is_dir())
            except OSError:
                pass
        seen: set[Path] = set()
        for d in kv_dirs:
            if not d.is_dir() or d in seen:
                continue
            seen.add(d)
            try:
                for entry in d.iterdir():
                    m = _KVCOMM_KEY_RE.match(entry.name)
                    if m:
                        codes.add(int(m.group(1)))
            except OSError:
                continue
    return sorted(codes)


def collect_v2_dat_samples(account_root: Path, max_samples: int = 8) -> list[bytes]:
    """采集少量真实 V2 `.dat` 文件用于校验推导出的密钥。"""
    attach_dir = Path(account_root) / "msg" / "attach"
    if not attach_dir.is_dir():
        return []
    samples: list[bytes] = []
    for p in attach_dir.rglob("*.dat"):
        try:
            with p.open("rb") as fp:
                if fp.read(6) != DAT_V2_MAGIC:
                    continue
            samples.append(p.read_bytes())
            if len(samples) >= max_samples:
                break
        except OSError:
            continue
    return samples


def derive_aes_xor_from_code(code: int, wxid: str) -> tuple[bytes, int]:
    aes_key = hashlib.md5(f"{code}{wxid}".encode("utf-8")).hexdigest()[:16].encode("ascii")
    xor_key = code & 0xFF
    return aes_key, xor_key


def derive_emoticon_key(db_storage_dir: Path, account_id: str) -> bytes | None:
    """纯离线推导微信 4.x `business/emoticon/` 表情包的 AES-128-CBC 密钥（Key == IV）。"""
    from wechat_export.crypto import aes128_cbc_decrypt
    from wechat_export.media import detect_image_ext
    from wechat_export.wxgf import is_wxgf

    cand_codes = discover_kvcomm_codes(db_storage_dir)
    wxid_cands = sorted(self_id_candidates(account_id))
    emo_dir = Path(db_storage_dir).parent / "business" / "emoticon"
    if not cand_codes or not wxid_cands or not emo_dir.is_dir():
        return None
    samples: list[bytes] = []
    for f in emo_dir.rglob("*"):
        if f.is_file() and f.suffix == "" and f.stat().st_size >= 32 and f.stat().st_size % 16 == 0:
            samples.append(f.read_bytes())
            if len(samples) >= 4:
                break
    if not samples:
        return None
    for code in cand_codes:
        for wx in wxid_cands:
            key = hashlib.md5(f"{code}{wx}EMOTICON".encode("utf-8")).digest()
            ok = 0
            for raw in samples:
                try:
                    pl = aes128_cbc_decrypt(key, key, raw, pkcs7=True)
                    if detect_image_ext(pl) != "bin" or is_wxgf(pl):
                        ok += 1
                except Exception:
                    continue
            if ok >= max(1, len(samples) // 2):
                return key
    return None


def auto_derive_media_key(
    db_storage_dir: Path,
    account_id: str,
    *,
    codes: list[int] | None = None,
    samples: list[bytes] | None = None,
) -> DerivedMediaKey | None:
    """纯离线推导并验真微信 4.x `.dat` V2 图片 AES-128 与 XOR 密钥；失败返回 None。"""
    db_storage_dir = Path(db_storage_dir)
    cand_codes = codes if codes is not None else discover_kvcomm_codes(db_storage_dir)
    if not cand_codes:
        return None
    wxid_cands = sorted(self_id_candidates(account_id))
    if not wxid_cands:
        return None
    v2_samples = samples if samples is not None else collect_v2_dat_samples(db_storage_dir.parent)
    if not v2_samples:
        return None

    best: DerivedMediaKey | None = None
    for code in cand_codes:
        for wx in wxid_cands:
            aes_k, xor_k = derive_aes_xor_from_code(code, wx)
            ok = 0
            for raw in v2_samples:
                try:
                    dec = decrypt_dat_bytes(raw, v2_aes_key=aes_k, xor_key=xor_k)
                    if dec.ext != "bin":
                        ok += 1
                except Exception:
                    continue
            if ok == len(v2_samples):
                return DerivedMediaKey(aes_k, xor_k, ok, len(v2_samples))
            if ok > 0 and (best is None or ok > best.verified_ok):
                best = DerivedMediaKey(aes_k, xor_k, ok, len(v2_samples))
    if best is not None and best.verified_ok >= max(1, best.verified_total // 2):
        return best
    return None
