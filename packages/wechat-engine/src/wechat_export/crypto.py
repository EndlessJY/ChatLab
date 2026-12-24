"""SQLCipher 4（macOS 微信 4.x）加密参数、PBKDF2 派生、HMAC-SHA512 校验与 AES-256-CBC 加解密。

算法参数与 CommonCrypto 绑定借鉴自以下 MIT 开源项目：
- pandorafuture/wx-cli (Copyright (c) 2026 pandorafuture, MIT License)
- TANGandXUE/wcdb-key-tool (Copyright (c) 2025 CloudDreamAI / TANGandXUE, MIT License)
"""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import hmac
import struct
from dataclasses import dataclass

SQLITE_HEADER = b"SQLite format 3\x00"


@dataclass(frozen=True, slots=True)
class SQLCipherParams:
    page_size: int = 4096
    reserve_size: int = 80  # IV(16) + HMAC-SHA512(64)
    iv_size: int = 16
    hmac_size: int = 64
    salt_size: int = 16
    key_size: int = 32
    kdf_iter: int = 256_000
    hmac_kdf_iter: int = 2
    mac_salt_mask: int = 0x3A


# macOS 微信 4.1.7+ / 4.2.1 实测一致的 SQLCipher 4 参数
SQLCIPHER4_PARAMS = SQLCipherParams()


class CryptoError(RuntimeError):
    """加解密或密钥校验失败。"""


class HmacVerificationError(CryptoError):
    """页 HMAC-SHA512 校验失败（口令错误或数据被篡改）。"""


# --- macOS CommonCrypto (CCCrypt) 零第三方依赖 AES-256-CBC 绑定 ---

_lib_system_path = ctypes.util.find_library("System")
if not _lib_system_path:
    raise RuntimeError("未找到 macOS libSystem（CommonCrypto 仅支持 macOS）")

_lib_system = ctypes.CDLL(_lib_system_path)
_lib_system.CCCrypt.argtypes = [
    ctypes.c_uint32,  # op: kCCEncrypt=0, kCCDecrypt=1
    ctypes.c_uint32,  # alg: kCCAlgorithmAES=0
    ctypes.c_uint32,  # options: 0 (no padding)
    ctypes.c_char_p,  # key
    ctypes.c_size_t,  # keyLength
    ctypes.c_char_p,  # iv
    ctypes.c_char_p,  # dataIn
    ctypes.c_size_t,  # dataInLength
    ctypes.c_char_p,  # dataOut
    ctypes.c_size_t,  # dataOutAvailable
    ctypes.POINTER(ctypes.c_size_t),  # dataOutMoved
]
_lib_system.CCCrypt.restype = ctypes.c_int32

_K_CC_ENCRYPT = 0
_K_CC_DECRYPT = 1
_K_CC_ALGORITHM_AES = 0
_K_CC_OPTION_PKCS7_PADDING = 1
_K_CC_OPTION_ECB_MODE = 2


def _cc_aes_cbc(op: int, key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(key) != 32:
        raise CryptoError(f"AES-256 密钥长度必须为 32 字节，实际 {len(key)}")
    if len(iv) != 16:
        raise CryptoError(f"AES-CBC IV 长度必须为 16 字节，实际 {len(iv)}")
    if len(data) % 16 != 0:
        raise CryptoError(f"无填充 AES-CBC 数据长度必须为 16 的倍数，实际 {len(data)}")

    out_buf = ctypes.create_string_buffer(len(data) + 32)
    out_len = ctypes.c_size_t(0)
    status = _lib_system.CCCrypt(
        op,
        _K_CC_ALGORITHM_AES,
        0,
        key,
        len(key),
        iv,
        data,
        len(data),
        out_buf,
        len(out_buf),
        ctypes.byref(out_len),
    )
    if status != 0:
        raise CryptoError(f"CommonCrypto CCCrypt 失败: status={status}")
    return out_buf.raw[: out_len.value]


def _cc_aes128_ecb(op: int, key: bytes, data: bytes, *, pkcs7: bool = True) -> bytes:
    if len(key) != 16:
        raise CryptoError(f"AES-128 密钥长度必须为 16 字节，实际 {len(key)}")
    options = _K_CC_OPTION_ECB_MODE | (_K_CC_OPTION_PKCS7_PADDING if pkcs7 else 0)
    out_buf = ctypes.create_string_buffer(len(data) + 32)
    out_len = ctypes.c_size_t(0)
    status = _lib_system.CCCrypt(
        op,
        _K_CC_ALGORITHM_AES,
        options,
        key,
        len(key),
        None,
        data,
        len(data),
        out_buf,
        len(out_buf),
        ctypes.byref(out_len),
    )
    if status != 0:
        raise CryptoError(f"CommonCrypto AES-128-ECB 失败: status={status}")
    return out_buf.raw[: out_len.value]


def aes128_ecb_encrypt(key: bytes, plaintext: bytes, *, pkcs7: bool = True) -> bytes:
    """使用 CommonCrypto 执行 AES-128-ECB 加密（供微信 4.x .dat 图片 V1/V2 测试与加解密）。"""
    return _cc_aes128_ecb(_K_CC_ENCRYPT, key, plaintext, pkcs7=pkcs7)


def aes128_ecb_decrypt(key: bytes, ciphertext: bytes, *, pkcs7: bool = True) -> bytes:
    """使用 CommonCrypto 执行 AES-128-ECB 解密（供微信 4.x .dat 图片 V1/V2 解密）。"""
    return _cc_aes128_ecb(_K_CC_DECRYPT, key, ciphertext, pkcs7=pkcs7)


def aes128_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes, *, pkcs7: bool = True) -> bytes:
    """使用 CommonCrypto 执行 AES-128-CBC 解密（供微信 4.x business/emoticon 表情包解密）。"""
    if len(key) != 16 or len(iv) != 16:
        raise CryptoError("AES-128-CBC 密钥和 IV 长度必须为 16 字节")
    options = _K_CC_OPTION_PKCS7_PADDING if pkcs7 else 0
    out_buf = ctypes.create_string_buffer(len(ciphertext) + 32)
    out_len = ctypes.c_size_t(0)
    status = _lib_system.CCCrypt(
        _K_CC_DECRYPT,
        _K_CC_ALGORITHM_AES,
        options,
        key,
        len(key),
        iv,
        ciphertext,
        len(ciphertext),
        out_buf,
        len(out_buf),
        ctypes.byref(out_len),
    )
    if status != 0:
        raise CryptoError(f"CommonCrypto AES-128-CBC 失败: status={status}")
    return out_buf.raw[: out_len.value]


def aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """使用 CommonCrypto 执行无填充 AES-256-CBC 加密。"""
    return _cc_aes_cbc(_K_CC_ENCRYPT, key, iv, plaintext)


def aes_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """使用 CommonCrypto 执行无填充 AES-256-CBC 解密。"""
    return _cc_aes_cbc(_K_CC_DECRYPT, key, iv, ciphertext)


def normalize_passphrase(passphrase: str | bytes) -> bytes:
    """将口令规范化为字节串。

    微信 4.1.10+ 通过 CCKeyDerivationPBKDF 捕获的口令为 32 字节原始字节（通常以 64 位 hex 托管）。
    若是 64 位合法十六进制字符串，优先按 32 字节原始口令解码；否则按 UTF-8 编码。
    """
    if isinstance(passphrase, bytes):
        if not passphrase:
            raise CryptoError("口令不能为空")
        return passphrase
    stripped = passphrase.strip()
    if not stripped:
        raise CryptoError("口令不能为空")
    if len(stripped) == 64:
        try:
            return bytes.fromhex(stripped)
        except ValueError:
            pass
    return stripped.encode("utf-8")


def derive_enc_key(
    passphrase: str | bytes,
    salt: bytes,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bytes:
    """通过 PBKDF2-HMAC-SHA512（256,000 轮）派生单库 32 字节加密密钥。"""
    if len(salt) != params.salt_size:
        raise CryptoError(f"salt 长度必须为 {params.salt_size} 字节，实际 {len(salt)}")
    key_material = normalize_passphrase(passphrase)
    return hashlib.pbkdf2_hmac(
        "sha512",
        key_material,
        salt,
        params.kdf_iter,
        dklen=params.key_size,
    )


def derive_mac_key(
    enc_key: bytes,
    salt: bytes,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bytes:
    """以 salt XOR 0x3a 执行 2 轮 PBKDF2-HMAC-SHA512 派生 32 字节 HMAC 密钥。"""
    if len(enc_key) != params.key_size:
        raise CryptoError(f"enc_key 长度必须为 {params.key_size} 字节")
    if len(salt) != params.salt_size:
        raise CryptoError(f"salt 长度必须为 {params.salt_size} 字节")
    mac_salt = bytes(b ^ params.mac_salt_mask for b in salt)
    return hashlib.pbkdf2_hmac(
        "sha512",
        enc_key,
        mac_salt,
        params.hmac_kdf_iter,
        dklen=params.key_size,
    )


def compute_page_hmac(
    page_buf: bytes,
    mac_key: bytes,
    page_num: int,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bytes:
    """计算指定页（0-indexed）的 HMAC-SHA512。"""
    if len(page_buf) != params.page_size:
        raise CryptoError(f"页长度必须为 {params.page_size}，实际 {len(page_buf)}")
    offset = params.salt_size if page_num == 0 else 0
    hmac_data_end = params.page_size - params.reserve_size + params.iv_size
    mac = hmac.new(mac_key, page_buf[offset:hmac_data_end], hashlib.sha512)
    mac.update(struct.pack("<I", page_num + 1))
    return mac.digest()[: params.hmac_size]


def verify_page_hmac(
    page_buf: bytes,
    mac_key: bytes,
    page_num: int,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bool:
    """使用恒定时间比对校验单页 HMAC-SHA512。"""
    hmac_start = params.page_size - params.hmac_size
    stored = page_buf[hmac_start : params.page_size]
    expected = compute_page_hmac(page_buf, mac_key, page_num, params)
    return hmac.compare_digest(expected, stored)


def verify_passphrase(
    passphrase: str | bytes,
    page0: bytes,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bool:
    """用给定口令派生密钥并验证数据库第一页（page 0）的 HMAC-SHA512。"""
    if len(page0) < params.page_size:
        return False
    first_page = page0[: params.page_size]
    salt = first_page[: params.salt_size]
    try:
        enc_key = derive_enc_key(passphrase, salt, params)
        mac_key = derive_mac_key(enc_key, salt, params)
    except CryptoError:
        return False
    return verify_page_hmac(first_page, mac_key, 0, params)


def decrypt_page(
    page_buf: bytes,
    enc_key: bytes,
    mac_key: bytes,
    page_num: int,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bytes:
    """校验并解密单页（0-indexed），返回完整的 4096 字节明文页。"""
    if len(page_buf) != params.page_size:
        raise CryptoError(f"页 {page_num} 大小异常: {len(page_buf)}")
    if not verify_page_hmac(page_buf, mac_key, page_num, params):
        raise HmacVerificationError(f"页 {page_num} HMAC 校验失败")

    offset = params.salt_size if page_num == 0 else 0
    payload_end = params.page_size - params.reserve_size
    iv = page_buf[payload_end : payload_end + params.iv_size]
    plaintext = aes_cbc_decrypt(enc_key, iv, page_buf[offset:payload_end])
    reserve = b"\x00" * params.reserve_size

    if page_num == 0:
        return SQLITE_HEADER + plaintext + reserve
    return plaintext + reserve


def encrypt_page(
    plain_page: bytes,
    enc_key: bytes,
    mac_key: bytes,
    page_num: int,
    iv: bytes,
    salt: bytes | None = None,
    params: SQLCipherParams = SQLCIPHER4_PARAMS,
) -> bytes:
    """按 SQLCipher 4 规范加密单页（用于生成测试库及验证往返一致性）。"""
    if len(plain_page) != params.page_size:
        raise CryptoError(f"明文页大小必须为 {params.page_size}")
    if len(iv) != params.iv_size:
        raise CryptoError(f"IV 长度必须为 {params.iv_size}")

    offset = params.salt_size if page_num == 0 else 0
    if page_num == 0:
        if salt is None or len(salt) != params.salt_size:
            raise CryptoError("加密第 0 页必须提供 16 字节 salt")
        prefix = salt
    else:
        prefix = b""

    payload_end = params.page_size - params.reserve_size
    ciphertext = aes_cbc_encrypt(enc_key, iv, plain_page[offset:payload_end])
    page_without_hmac = prefix + ciphertext + iv
    temp_page = page_without_hmac + (b"\x00" * params.hmac_size)
    page_mac = compute_page_hmac(temp_page, mac_key, page_num, params)
    return page_without_hmac + page_mac
