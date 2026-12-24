"""会话多媒体打包导出器：将图片(.dat 解密)、视频、文件、语音(.wav) 打包至 output/media/。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from wechat_export.media import MediaError, MediaExporter, SilkDecoder
from wechat_export.models import Message
from wechat_export.reader import WeChatDBReader
from wechat_export.wxgf import convert_wxgf_bytes, is_wxgf


@dataclass(slots=True)
class MediaBundleStats:
    images_ok: int = 0
    images_v2_skipped: int = 0
    images_missing: int = 0
    videos_ok: int = 0
    files_ok: int = 0
    voices_ok: int = 0
    errors: int = 0

    def summary_text(self) -> str:
        parts = [
            f"图片 {self.images_ok}",
            f"视频 {self.videos_ok}",
            f"文件 {self.files_ok}",
            f"语音 {self.voices_ok}",
        ]
        if self.images_v2_skipped:
            parts.append(f"V2加密图片待导密钥跳过 {self.images_v2_skipped}")
        if self.images_missing:
            parts.append(f"未找到本地原图 {self.images_missing}")
        if self.errors:
            parts.append(f"其他失败 {self.errors}")
        return "媒体打包: " + "，".join(parts)


def _is_v2_dat(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(6) == b"\x07\x08V2\x08\x07"
    except OSError:
        return False


def bundle_session_media(
    reader: WeChatDBReader,
    messages: Sequence[Message],
    out_dir: Path,
    *,
    v2_aes_key: bytes | None = None,
    xor_key: int | None = None,
    silk_decoder: SilkDecoder | None = None,
    include_voices: bool = True,
    on_progress: object | None = None,
) -> MediaBundleStats:
    """扫描消息列表并导出关联多媒体文件到 `out_dir/media/`，就地回填 `msg.media_relpath`。"""
    stats = MediaBundleStats()
    exporter = MediaExporter(
        out_dir,
        v2_aes_key=v2_aes_key,
        xor_key=xor_key,
        silk_decoder=silk_decoder,
    )
    total = len(messages)
    for idx, msg in enumerate(messages):
        if on_progress and callable(on_progress) and (idx % 50 == 0 or idx == total - 1):
            on_progress(idx + 1, total)

        stem = f"{msg.timestamp}_{msg.server_id or msg.local_id}"
        try:
            if msg.main_type == 3:
                md5 = msg.extra.get("md5", "")
                phex = msg.extra.get("packed_hex", "")
                cands = reader.media_index.find_image_paths(md5, talker=msg.talker, packed_hex=phex)
                if not cands:
                    stats.images_missing += 1
                    continue
                exported_rel: Path | None = None
                skipped_v2 = False
                for chosen in cands:
                    if _is_v2_dat(chosen) and not v2_aes_key:
                        skipped_v2 = True
                        continue
                    try:
                        rel = exporter.export_image(chosen, stem)
                    except (MediaError, OSError, ValueError):
                        continue
                    abs_out = out_dir / rel
                    # 静态照片强制以最高画质 JPG 转码 wxgf，杜绝多 slice 高清照片被误判成 mp4
                    if (abs_out.suffix.lower() == ".wxgf" or (abs_out.is_file() and is_wxgf(abs_out.read_bytes()[:16]))) and abs_out.is_file():
                        conv_bytes, conv_ext = convert_wxgf_bytes(abs_out.read_bytes(), allow_animation=False)
                        if conv_ext != "wxgf":
                            new_dst = abs_out.with_suffix(f".{conv_ext}")
                            new_dst.write_bytes(conv_bytes)
                            os.chmod(new_dst, 0o600)
                            abs_out.unlink(missing_ok=True)
                            rel = new_dst.relative_to(out_dir)
                    exported_rel = rel
                    break
                if exported_rel is not None:
                    msg.media_relpath = str(exported_rel).replace(os.sep, "/")
                    stats.images_ok += 1
                elif skipped_v2:
                    stats.images_v2_skipped += 1
                else:
                    stats.errors += 1

            elif msg.main_type == 43:
                md5 = msg.extra.get("md5", "")
                phex = msg.extra.get("packed_hex", "")
                video_path, thumb_path = reader.media_index.find_video_path(md5, packed_hex=phex)
                if video_path:
                    rel = exporter.export_video(video_path, stem)
                    msg.media_relpath = str(rel).replace(os.sep, "/")
                    stats.videos_ok += 1
                elif thumb_path:
                    rel = exporter.export_image(thumb_path, f"{stem}_thumb")
                    msg.media_relpath = str(rel).replace(os.sep, "/")
                    stats.videos_ok += 1

            elif msg.main_type == 49 and msg.type_name == "文件":
                md5 = msg.extra.get("md5", "")
                fname = msg.extra.get("filename", "")
                fpath = reader.media_index.find_file_path(md5, filename_hint=fname)
                if fpath:
                    rel = exporter.export_file(fpath, filename=fname or fpath.name)
                    msg.media_relpath = str(rel).replace(os.sep, "/")
                    stats.files_ok += 1

            elif msg.main_type == 34 and include_voices:
                raw_silk = reader.read_voice_data(msg)
                if raw_silk:
                    rel = exporter.export_voice(raw_silk, stem)
                    msg.media_relpath = str(rel).replace(os.sep, "/")
                    stats.voices_ok += 1
        except (MediaError, OSError, ValueError):
            stats.errors += 1
    return stats
