"""媒体处理模块：图片 `.dat` 解密（XOR 与 4.x V1/V2 AES-128-ECB+XOR）、媒体导出与 SILK→WAV 转换。

微信 4.x `.dat` V1/V2 格式定义参考 pandorafuture/wx-cli (MIT License)。
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from wechat_export.crypto import aes128_ecb_decrypt, aes128_ecb_encrypt

DAT_V1_MAGIC = b"\x07\x08V1\x08\x07"
DAT_V2_MAGIC = b"\x07\x08V2\x08\x07"
DAT_V1_FIXED_KEY = b"cfcd208495d565ef"  # md5("0")[:16]
DAT_HEADER_SIZE = 15  # 6B magic + 4B aes_size + 4B xor_size + 1B padding

SILK_MAGIC = b"#!SILK_V3"

_IMAGE_MAGICS: list[tuple[bytes, str]] = [
    (b"\x89PNG", "png"),
    (b"GIF8", "gif"),
    (b"RIFF", "webp"),
    (b"\xff\xd8\xff", "jpg"),
    (b"wxgf", "wxgf"),
    (b"BM", "bmp"),
]


class MediaError(RuntimeError):
    """媒体解码或导出失败。"""


@dataclass(slots=True)
class DecodedImage:
    data: bytes
    ext: str
    scheme: str  # "xor" | "v1" | "v2"


def detect_image_ext(data: bytes) -> str:
    """根据图片文件头魔数推断扩展名。"""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    for magic, ext in _IMAGE_MAGICS:
        if ext == "webp":
            continue
        if len(data) >= len(magic) and data[: len(magic)] == magic:
            return ext
    return "bin"


def detect_dat_scheme(data: bytes) -> str:
    if len(data) >= 6 and data[:6] == DAT_V1_MAGIC:
        return "v1"
    if len(data) >= 6 and data[:6] == DAT_V2_MAGIC:
        return "v2"
    return "xor"


def decrypt_dat_xor(data: bytes) -> DecodedImage:
    """解密旧版单字节 XOR `.dat` 图片，自动探测单字节异或密钥。"""
    if len(data) < 3:
        raise MediaError("XOR .dat 数据长度过短")
    for magic, _ in _IMAGE_MAGICS:
        if len(data) < len(magic):
            continue
        key = data[0] ^ magic[0]
        if all((data[i] ^ key) == magic[i] for i in range(len(magic))):
            plain = bytes(b ^ key for b in data)
            return DecodedImage(data=plain, ext=detect_image_ext(plain), scheme="xor")
    raise MediaError("无法通过常见图片魔数识别 XOR 密钥")


def decrypt_dat_v1_v2(
    data: bytes,
    aes_key: bytes,
    xor_key: int | None = None,
    scheme: str = "v1",
) -> DecodedImage:
    """解密微信 4.x V1/V2（AES-128-ECB 头部 + 可选明文中段 + 可选 XOR 尾段）`.dat` 图片。"""
    if len(data) < DAT_HEADER_SIZE:
        raise MediaError(f"V1/V2 .dat 头部长度不足: {len(data)}")
    aes_size, xor_size = struct.unpack("<II", data[6:14])
    aligned_aes_size = (aes_size // 16 + 1) * 16
    payload = data[DAT_HEADER_SIZE:]
    if aligned_aes_size > len(payload):
        raise MediaError(
            f"AES 段长度 ({aligned_aes_size}) 超过负载长度 ({len(payload)})"
        )

    aes_plain = aes128_ecb_decrypt(aes_key, payload[:aligned_aes_size], pkcs7=True)[:aes_size]
    rest = payload[aligned_aes_size:]
    if xor_size > len(rest):
        raise MediaError(f"XOR 段长度 ({xor_size}) 超过剩余长度 ({len(rest)})")

    if xor_size > 0:
        mid_plain = rest[: len(rest) - xor_size]
        tail_enc = rest[len(rest) - xor_size :]
        key_byte = (xor_key if xor_key is not None else 0) & 0xFF
        tail_plain = bytes(b ^ key_byte for b in tail_enc)
    else:
        mid_plain = rest
        tail_plain = b""

    full_plain = aes_plain + mid_plain + tail_plain
    return DecodedImage(data=full_plain, ext=detect_image_ext(full_plain), scheme=scheme)


def decrypt_dat_bytes(
    data: bytes,
    *,
    v2_aes_key: bytes | None = None,
    xor_key: int | None = None,
) -> DecodedImage:
    """统一入口：自动识别并解密 XOR / V1 / V2 `.dat` 图片。"""
    scheme = detect_dat_scheme(data)
    if scheme == "v1":
        return decrypt_dat_v1_v2(data, DAT_V1_FIXED_KEY, xor_key=xor_key, scheme="v1")
    if scheme == "v2":
        if v2_aes_key is None or len(v2_aes_key) != 16:
            raise MediaError("解密 V2 .dat 需要提供 16 字节 AES-128 密钥")
        return decrypt_dat_v1_v2(data, v2_aes_key, xor_key=xor_key, scheme="v2")
    return decrypt_dat_xor(data)


def encrypt_dat_xor(plain_image: bytes, xor_key: int) -> bytes:
    """构造旧版单字节 XOR `.dat` 测试数据。"""
    k = xor_key & 0xFF
    return bytes(b ^ k for b in plain_image)


def encrypt_dat_v1_v2(
    plain_image: bytes,
    *,
    version: str = "v1",
    v2_aes_key: bytes | None = None,
    aes_size: int | None = None,
    xor_size: int = 0,
    xor_key: int = 0x5A,
) -> bytes:
    """构造微信 4.x V1/V2（AES-128-ECB + 原文中段 + XOR 尾段）`.dat` 测试数据。"""
    if version == "v1":
        magic = DAT_V1_MAGIC
        aes_key = DAT_V1_FIXED_KEY
    elif version == "v2":
        if v2_aes_key is None or len(v2_aes_key) != 16:
            raise MediaError("构造 V2 .dat 需要 16 字节 AES-128 密钥")
        magic = DAT_V2_MAGIC
        aes_key = v2_aes_key
    else:
        raise MediaError(f"未知版本: {version}")

    actual_aes_size = min(len(plain_image), aes_size if aes_size is not None else min(1024, len(plain_image)))
    remaining = len(plain_image) - actual_aes_size
    actual_xor_size = min(remaining, max(0, xor_size))

    aes_part = plain_image[:actual_aes_size]
    mid_end = len(plain_image) - actual_xor_size
    mid_part = plain_image[actual_aes_size:mid_end]
    tail_part = plain_image[mid_end:]

    aes_cipher = aes128_ecb_encrypt(aes_key, aes_part, pkcs7=True)
    tail_cipher = bytes(b ^ (xor_key & 0xFF) for b in tail_part)
    header = magic + struct.pack("<IIB", actual_aes_size, actual_xor_size, 0)
    return header + aes_cipher + mid_part + tail_cipher


# --- SILK v3 -> PCM -> 16kHz 单声道 WAV ---


def strip_tencent_silk_header(silk_bytes: bytes) -> bytes:
    """剥离微信语音开头的单字节 `0x02` 前缀并校验 `#!SILK_V3` 魔数。"""
    if silk_bytes.startswith(b"\x02" + SILK_MAGIC):
        return silk_bytes[1:]
    if silk_bytes.startswith(SILK_MAGIC):
        return silk_bytes
    raise MediaError("不是有效的微信 SILK v3 音频数据（缺少 #!SILK_V3 头）")


def pcm_to_wav(pcm_bytes: bytes, wav_path: Path, sample_rate: int = 16000) -> Path:
    """将 16-bit 小端单声道 PCM 封装为标准 WAV 文件。"""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 16-bit
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    os.chmod(wav_path, 0o600)
    return wav_path


class SilkDecoder(Protocol):
    """SILK v3 解码器协议：输入已剥离腾讯头的 SILK 字节，输出 16-bit 单声道 PCM 字节与采样率。"""

    def decode_to_pcm(self, silk_bytes: bytes) -> tuple[bytes, int]: ...


SILK_PCM_RATE = 16000  # Whisper 需要 16kHz，直接按该采样率解码，不依赖 ffmpeg 重采样
_MIN_PCM_BYTES = SILK_PCM_RATE // 10 * 2  # 0.1 秒；pilk 遇到损坏数据可能不报错只吐出几十毫秒


def _check_pcm(pcm: bytes) -> tuple[bytes, int]:
    if len(pcm) < _MIN_PCM_BYTES:
        raise MediaError("SILK 解码结果过短，语音数据可能已损坏")
    return pcm, SILK_PCM_RATE


class SystemSilkDecoder:
    """按优先级尝试本机 `pilk` 或 `silk_v3_decoder` 解码 SILK 音频。"""

    def decode_to_pcm(self, silk_bytes: bytes) -> tuple[bytes, int]:
        try:
            import pilk  # type: ignore[import-not-found]

            import tempfile

            with tempfile.TemporaryDirectory(prefix="wx_silk_") as td:
                in_path = Path(td) / "in.silk"
                out_path = Path(td) / "out.pcm"
                in_path.write_bytes(silk_bytes)
                pilk.decode(str(in_path), str(out_path), pcm_rate=SILK_PCM_RATE)
                return _check_pcm(out_path.read_bytes())
        except ImportError:
            pass

        decoder_bin = shutil.which("silk_v3_decoder")
        if decoder_bin:
            import tempfile

            with tempfile.TemporaryDirectory(prefix="wx_silk_") as td:
                in_path = Path(td) / "in.silk"
                out_path = Path(td) / "out.pcm"
                in_path.write_bytes(silk_bytes)
                res = subprocess.run(
                    [decoder_bin, str(in_path), str(out_path), "-Fs_API", str(SILK_PCM_RATE)],
                    capture_output=True,
                    check=False,
                )
                if res.returncode == 0 and out_path.is_file():
                    return _check_pcm(out_path.read_bytes())

        raise MediaError(
            "未检测到 SILK 解码器（需安装 `pilk` 或 `silk_v3_decoder`）"
        )


def silk_to_wav(
    raw_silk: bytes,
    wav_path: Path,
    *,
    decoder: SilkDecoder | None = None,
    target_sample_rate: int = 16000,
) -> Path:
    """将微信 SILK v3 音频转换为 16kHz 单声道 WAV（供 Whisper 转写）。"""
    clean_silk = strip_tencent_silk_header(raw_silk)
    dec = decoder or SystemSilkDecoder()
    pcm_bytes, src_rate = dec.decode_to_pcm(clean_silk)

    if src_rate == target_sample_rate or not shutil.which("ffmpeg"):
        return pcm_to_wav(pcm_bytes, wav_path, sample_rate=src_rate)

    # 若本机有 ffmpeg 且采样率非 16kHz，重采样至 16kHz 单声道 WAV
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "s16le",
            "-ar",
            str(src_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-ar",
            str(target_sample_rate),
            "-ac",
            "1",
            str(wav_path),
        ],
        input=pcm_bytes,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        return pcm_to_wav(pcm_bytes, wav_path, sample_rate=src_rate)
    os.chmod(wav_path, 0o600)
    return wav_path


# --- 媒体导出目录组织 ---


class MediaExporter:
    """将图片（自动解密 .dat）、视频、文件、表情、语音导出至规范化的 `media/` 子目录。"""

    SUBDIRS = ("images", "videos", "files", "stickers", "voices")

    def __init__(
        self,
        output_root: Path,
        *,
        v2_aes_key: bytes | None = None,
        xor_key: int | None = None,
        silk_decoder: SilkDecoder | None = None,
    ) -> None:
        self.output_root = Path(output_root)
        self.media_root = self.output_root / "media"
        self.v2_aes_key = v2_aes_key
        self.xor_key = xor_key
        self.silk_decoder = silk_decoder

    def _ensure_subdir(self, category: str) -> Path:
        target = self.media_root / category
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(self.media_root, 0o700)
        os.chmod(target, 0o700)
        return target

    def export_image(self, src_path: Path, stem: str) -> Path:
        """导出图片：若为 `.dat` 或非明文图片头则自动解密并按真实图片扩展名保存，否则直接复制。"""
        dest_dir = self._ensure_subdir("images")
        raw = src_path.read_bytes()
        raw_ext = detect_image_ext(raw)
        if src_path.suffix.lower() == ".dat" or raw_ext == "bin":
            decoded = decrypt_dat_bytes(
                raw,
                v2_aes_key=self.v2_aes_key,
                xor_key=self.xor_key,
            )
            dst = dest_dir / f"{stem}.{decoded.ext}"
            dst.write_bytes(decoded.data)
            os.chmod(dst, 0o600)
            return dst.relative_to(self.output_root)

        ext = src_path.suffix.lstrip(".") or raw_ext
        dst = dest_dir / f"{stem}.{ext}"
        shutil.copy2(src_path, dst)
        os.chmod(dst, 0o600)
        return dst.relative_to(self.output_root)

    def export_video(self, src_path: Path, stem: str) -> Path:
        dest_dir = self._ensure_subdir("videos")
        ext = src_path.suffix or ".mp4"
        dst = dest_dir / f"{stem}{ext}"
        shutil.copy2(src_path, dst)
        os.chmod(dst, 0o600)
        return dst.relative_to(self.output_root)

    def export_file(self, src_path: Path, filename: str | None = None) -> Path:
        dest_dir = self._ensure_subdir("files")
        safe_name = Path(filename or src_path.name).name
        dst = dest_dir / safe_name
        shutil.copy2(src_path, dst)
        os.chmod(dst, 0o600)
        return dst.relative_to(self.output_root)

    def export_sticker(self, src_path: Path, stem: str) -> Path:
        dest_dir = self._ensure_subdir("stickers")
        raw = src_path.read_bytes()
        ext = src_path.suffix.lstrip(".") or detect_image_ext(raw)
        dst = dest_dir / f"{stem}.{ext}"
        shutil.copy2(src_path, dst)
        os.chmod(dst, 0o600)
        return dst.relative_to(self.output_root)

    def export_voice(self, raw_silk: bytes, stem: str) -> Path:
        dest_dir = self._ensure_subdir("voices")
        dst = dest_dir / f"{stem}.wav"
        silk_to_wav(raw_silk, dst, decoder=self.silk_decoder)
        return dst.relative_to(self.output_root)
