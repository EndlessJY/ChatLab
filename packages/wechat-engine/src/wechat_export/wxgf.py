"""微信私有 `.wxgf`（HEVC/H.265 容器）转标准 `.jpg` / `.mp4` 模块。

经本机 macOS 微信 4.2.1 真实 V2 `.dat` 样本验证：
- 剥离 `wxgf` 私有头，定位 Annex-B HEVC 起始码（`00 00 00 01` 或 `00 00 01`）
- 调用本机 `ffmpeg -f hevc -i pipe:0` 秒级导出静态 JPG（或检测到多帧动图时转 H.264 MP4）
"""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

WXGF_MAGIC = b"wxgf"


def is_wxgf(data: bytes) -> bool:
    return len(data) >= 8 and data[:4] == WXGF_MAGIC


def find_hevc_offset(data: bytes) -> int | None:
    """在 wxgf 容器中查找首个 HEVC Annex-B 起始码位置。"""
    if len(data) < 10:
        return None
    idx4 = data.find(b"\x00\x00\x00\x01", 5)
    if idx4 != -1:
        return idx4
    idx3 = data.find(b"\x00\x00\x01", 5)
    if idx3 != -1:
        return idx3
    return None


def parse_wxgf_frame_count(data: bytes) -> int:
    """读取 wxgf 私有头部中的帧数（偏移 11..13，uint16 BE，存 `frame_count - 1`）。"""
    if len(data) < 13 or data[:4] != WXGF_MAGIC:
        return 1
    hdr_len = data[4]
    if hdr_len < 0x10 or hdr_len > 0x40:
        return 1
    return max(1, struct.unpack_from(">H", data, 11)[0] + 1)


def estimate_sticker_fps(frame_count: int) -> int:
    """原始 HEVC 裸流不含容器时间戳；按帧数估算贴近微信原速的播放帧率。"""
    if frame_count <= 25:
        return 10
    if frame_count <= 60:
        return 12
    return 15


def convert_wxgf_bytes(
    data: bytes,
    *,
    prefer_mp4: bool = False,
    allow_animation: bool = True,
    cache_dir: Path | None = None,
) -> tuple[bytes, str]:
    """将 wxgf 字节转换为标准图片/视频字节，返回 `(bytes, ext)`（如 `("jpg")` 或 `("mp4")`）。

    当 `allow_animation=False`（静态照片模式）时，永远输出最高质量静态 JPG，
    防止多 slice/tile 高清 HEVC 照片因 NAL 单元较多被误判为动图转成 MP4。
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return data, "wxgf"
    off = find_hevc_offset(data)
    if off is None:
        return data, "wxgf"

    digest = hashlib.sha256(data).hexdigest()[:24]
    cache_tag = "v3s" if not allow_animation else "v2"
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        exts = ("jpg",) if not allow_animation else (("mp4", "jpg") if prefer_mp4 else ("jpg", "mp4"))
        for ext in exts:
            cp = cache_dir / f"{digest}_{cache_tag}.{ext}"
            if cp.is_file() and cp.stat().st_size > 100:
                return cp.read_bytes(), ext

    hevc = data[off:]
    hdr_frames = parse_wxgf_frame_count(data)
    nal_cnt = hevc.count(b"\x00\x00\x00\x01")
    is_anim = allow_animation and (prefer_mp4 or hdr_frames >= 2 or nal_cnt > 6)
    target_ext = "mp4" if is_anim else "jpg"
    fps = estimate_sticker_fps(hdr_frames if hdr_frames >= 2 else nal_cnt)

    with tempfile.TemporaryDirectory(prefix="wx_wxgf_") as td:
        out_path = Path(td) / f"out.{target_ext}"
        if target_ext == "mp4":
            cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-r", str(fps),
                "-f", "hevc", "-i", "pipe:0",
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(out_path),
            ]
        else:
            cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-f", "hevc", "-i", "pipe:0",
                "-frames:v", "1", "-q:v", "1",
                str(out_path),
            ]
        res = subprocess.run(cmd, input=hevc, capture_output=True, timeout=20, check=False)
        if res.returncode != 0 or not out_path.is_file() or out_path.stat().st_size < 100:
            if target_ext == "mp4":
                jpg_path = Path(td) / "out.jpg"
                res2 = subprocess.run(
                    [ffmpeg, "-y", "-loglevel", "error", "-f", "hevc", "-i", "pipe:0", "-frames:v", "1", "-q:v", "1", str(jpg_path)],
                    input=hevc,
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                if res2.returncode == 0 and jpg_path.is_file() and jpg_path.stat().st_size >= 100:
                    out_bytes = jpg_path.read_bytes()
                    if cache_dir is not None:
                        cp = cache_dir / f"{digest}_{cache_tag}.jpg"
                        cp.write_bytes(out_bytes)
                        os.chmod(cp, 0o600)
                    return out_bytes, "jpg"
            return data, "wxgf"

        out_bytes = out_path.read_bytes()
        if cache_dir is not None:
            cp = cache_dir / f"{digest}_{cache_tag}.{target_ext}"
            cp.write_bytes(out_bytes)
            os.chmod(cp, 0o600)
        return out_bytes, target_ext
