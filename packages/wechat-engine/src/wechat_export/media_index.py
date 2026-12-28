"""微信 4.x 媒体索引与资源解析（hardlink.db + attach/<md5(talker)> + packed_info_data + emoticon.db）。

经真实 macOS 微信 4.2.1 db_storage 核实：
1. 图片：优先匹配 `hardlink.db`（覆盖 ~36%），**主力兜底**通过 `packed_info_data` 中的 32 位 hex stem
   直接匹配 `msg/attach/<md5(talker)>/<YYYY-MM>/Img/<stem>{_h,,.t}.dat`（抽样 10/10 = 100% 命中！）
2. 视频：`msg/video/<dir1>/<file_name>`（以及同名 `.jpg` 封面图；无 `.mp4` 时仍返回封面图）
3. 文件：`msg/file/<dir1>/<file_name>`（兜底按文件名在最新目录匹配）
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from wechat_export.cache import source_signature


@dataclass(slots=True)
class HardlinkRecord:
    md5: str
    file_name: str
    dir1_name: str
    dir2_name: str
    file_size: int = 0
    modify_time: int = 0


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _variant_rank(p: Path) -> tuple[int, int]:
    """原图/高清图优先级：_h/_h_m (原图/高清) > plain/_m (标准图) > _t/_t_m/_thumb (缩略图)。"""
    stem = p.stem.lower()
    if stem.endswith(("_h", "_h_m")):
        rank = 0
    elif stem.endswith(("_t", "_t_m", "_thumb")) or "_t_" in stem:
        rank = 2
    else:
        rank = 1
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    return (rank, -size)


def _image_quality_tag(p: Path) -> str:
    stem = p.stem.lower()
    if stem.endswith(("_h", "_h_m")):
        return "original"
    if stem.endswith(("_t", "_t_m", "_thumb")) or "_t_" in stem:
        return "thumb"
    return "standard"


class MediaIndex:
    """按需加载并缓存 `hardlink/hardlink.db`、`attach/<talker_md5>/` 与 `emoticon/emoticon.db` 映射。"""

    def __init__(
        self,
        db_storage_dir: Path,
        open_readonly: Callable[[Path], sqlite3.Connection],
        *,
        use_cache: bool = False,
    ) -> None:
        self.db_storage_dir = Path(db_storage_dir)
        self.account_root = self.db_storage_dir.parent
        self.msg_dir = self.account_root / "msg"
        self._open_readonly = open_readonly
        self._use_cache = use_cache
        self._loaded = False
        self._hardlink_sig: tuple[int, int, int, int] | None = None
        self._images: dict[str, list[HardlinkRecord]] = {}
        self._videos: dict[str, list[HardlinkRecord]] = {}
        self._files: dict[str, list[HardlinkRecord]] = {}
        self._talker_attach_cache: dict[str, dict[str, list[Path]]] = {}
        self._global_attach_loaded = False
        self._global_attach_index: dict[str, list[Path]] = {}
        self._emoticon_loaded = False
        self._emoticon_sig: tuple[int, int, int, int] | None = None
        self._emoticon_captions: dict[str, str] = {}
        self._emoticon_urls: dict[str, str] = {}
        self._emoticon_files_loaded = False
        self._emoticon_files: dict[str, Path] = {}

    def _ensure_loaded(self) -> None:
        hl_db = self.db_storage_dir / "hardlink" / "hardlink.db"
        hl_sig = source_signature(hl_db) if self._use_cache and hl_db.is_file() else None
        if self._loaded and (not self._use_cache or self._hardlink_sig == hl_sig):
            return
        self._loaded = True
        self._hardlink_sig = hl_sig
        self._images.clear()
        self._videos.clear()
        self._files.clear()
        if not hl_db.is_file():
            return
        try:
            with closing(self._open_readonly(hl_db)) as conn:
                dir_map: dict[int, str] = {}
                if _table_exists(conn, "dir2id"):
                    for row in conn.execute("SELECT rowid, username FROM dir2id"):
                        dir_map[int(row[0])] = str(row[1] or "")

                for tbl, bucket in (
                    ("image_hardlink_info_v4", self._images),
                    ("video_hardlink_info_v4", self._videos),
                    ("file_hardlink_info_v4", self._files),
                ):
                    if not _table_exists(conn, tbl):
                        continue
                    for row in conn.execute(
                        f"SELECT md5, file_name, file_size, modify_time, dir1, dir2 FROM {tbl}"
                    ):
                        md5 = str(row[0] or "").lower()
                        fname = str(row[1] or "")
                        if not md5 or not fname:
                            continue
                        rec = HardlinkRecord(
                            md5=md5,
                            file_name=fname,
                            dir1_name=dir_map.get(int(row[4] or 0), ""),
                            dir2_name=dir_map.get(int(row[5] or 0), ""),
                            file_size=int(row[2] or 0),
                            modify_time=int(row[3] or 0),
                        )
                        bucket.setdefault(md5, []).append(rec)
        except Exception:
            return

    def _ensure_emoticon_loaded(self) -> None:
        emo_db = self.db_storage_dir / "emoticon" / "emoticon.db"
        emo_sig = source_signature(emo_db) if self._use_cache and emo_db.is_file() else None
        if self._emoticon_loaded and (not self._use_cache or self._emoticon_sig == emo_sig):
            return
        self._emoticon_loaded = True
        self._emoticon_sig = emo_sig
        self._emoticon_captions.clear()
        self._emoticon_urls.clear()
        if not emo_db.is_file():
            return
        try:
            with closing(self._open_readonly(emo_db)) as conn:
                if _table_exists(conn, "kNonStoreEmoticonTable"):
                    for md5, caption, cdn_url, thumb_url in conn.execute(
                        "SELECT md5, caption, cdn_url, thumb_url FROM kNonStoreEmoticonTable"
                    ):
                        if not md5:
                            continue
                        k = str(md5).lower()
                        if caption:
                            self._emoticon_captions[k] = str(caption)
                        url = str(cdn_url or thumb_url or "").strip()
                        if url:
                            self._emoticon_urls[k] = url
                if _table_exists(conn, "kStoreEmoticonCaptionsTable"):
                    for md5, caption in conn.execute(
                        "SELECT md5_, caption_ FROM kStoreEmoticonCaptionsTable"
                    ):
                        if md5 and caption and str(md5).lower() not in self._emoticon_captions:
                            self._emoticon_captions[str(md5).lower()] = str(caption)
        except Exception:
            return

    def find_emoticon_caption(self, md5: str) -> str | None:
        if not md5:
            return None
        self._ensure_emoticon_loaded()
        return self._emoticon_captions.get(md5.lower())

    def find_emoticon_url(self, md5: str) -> str | None:
        if not md5:
            return None
        self._ensure_emoticon_loaded()
        return self._emoticon_urls.get(md5.lower())

    def find_emoticon_file(self, md5: str) -> Path | None:
        """定位 `<account>/business/emoticon/` 下对应 md5 的加密表情文件（原图优先于 .thumb）。"""
        if not md5:
            return None
        if not self._emoticon_files_loaded:
            self._emoticon_files_loaded = True
            emo_dir = self.account_root / "business" / "emoticon"
            if emo_dir.is_dir():
                for f in emo_dir.rglob("*"):
                    if not f.is_file() or f.suffix == ".icon":
                        continue
                    key = f.stem.lower()
                    if key not in self._emoticon_files or (f.suffix == "" and self._emoticon_files[key].suffix != ""):
                        self._emoticon_files[key] = f
        return self._emoticon_files.get(md5.lower())

    def _get_talker_attach_index(self, talker: str, *, force_refresh: bool = False) -> dict[str, list[Path]]:
        tmd5 = hashlib.md5(talker.encode("utf-8")).hexdigest() if talker else ""
        if not tmd5:
            return {}
        if not force_refresh and tmd5 in self._talker_attach_cache:
            return self._talker_attach_cache[tmd5]
        index: dict[str, list[Path]] = {}
        tdir = self.msg_dir / "attach" / tmd5
        if tdir.is_dir():
            for f in tdir.rglob("Img/*"):
                if not f.is_file():
                    continue
                stem = f.stem.lower()
                base = stem[:32] if len(stem) >= 32 else stem
                index.setdefault(base, []).append(f)
            # 兜底：部分历史目录直接把 .dat 放在日期目录下
            for f in tdir.rglob("*.dat"):
                if f.parent.name == "Img" or not f.is_file():
                    continue
                stem = f.stem.lower()
                base = stem[:32] if len(stem) >= 32 else stem
                index.setdefault(base, []).append(f)
        for lst in index.values():
            lst.sort(key=_variant_rank)
        self._talker_attach_cache[tmd5] = index
        return index

    def _ensure_global_attach_index(self) -> dict[str, list[Path]]:
        """懒加载跨会话 `msg/attach/*/Img/*` 索引，用于在当前会话仅有缩略图时捞回同图原图。"""
        if self._global_attach_loaded:
            return self._global_attach_index
        self._global_attach_loaded = True
        attach_root = self.msg_dir / "attach"
        if attach_root.is_dir():
            for f in attach_root.rglob("Img/*"):
                if not f.is_file():
                    continue
                stem = f.stem.lower()
                base = stem[:32] if len(stem) >= 32 else stem
                self._global_attach_index.setdefault(base, []).append(f)
            for lst in self._global_attach_index.values():
                lst.sort(key=_variant_rank)
        return self._global_attach_index

    def find_image_paths(
        self,
        md5: str,
        *,
        talker: str = "",
        packed_hex: str = "",
    ) -> list[Path]:
        """按优先级返回匹配该图片消息的本地图片文件列表（原图/高清图优先于标准图与缩略图）。"""
        paths: list[Path] = []
        seen: set[Path] = set()

        def _add(p: Path) -> None:
            if p.is_file() and p not in seen:
                seen.add(p)
                paths.append(p)

        # 1. 优先用 talker + packed_hex / md5 直查 msg/attach/<md5(talker)>/<YYYY-MM>/Img/
        if talker and (packed_hex or md5):
            idx = self._get_talker_attach_index(talker)
            for key in (packed_hex.lower(), md5.lower()):
                if not key:
                    continue
                for p in idx.get(key[:32], []):
                    _add(p)
            # 若常驻缓存未命中或仅有缩略图，重扫一次当前会话 attach 目录以发现新接收的图片/原图
            if self._use_cache and (not paths or _image_quality_tag(sorted(paths, key=_variant_rank)[0]) == "thumb"):
                idx = self._get_talker_attach_index(talker, force_refresh=True)
                for key in (packed_hex.lower(), md5.lower()):
                    if not key:
                        continue
                    for p in idx.get(key[:32], []):
                        _add(p)

        # 2. 匹配 hardlink.db（覆盖跨会话去重与历史迁移图，同时尝试 _h/_h_m/plain/_m 升级）
        if md5 or packed_hex:
            self._ensure_loaded()
            for key in (md5.lower(), packed_hex.lower()):
                if not key:
                    continue
                for rec in self._images.get(key, []):
                    candidates = [
                        self.msg_dir / "attach" / rec.dir1_name / rec.dir2_name / "Img" / rec.file_name,
                        self.msg_dir / "attach" / rec.dir1_name / rec.dir2_name / rec.file_name,
                    ]
                    for c in candidates:
                        stem = c.stem
                        base = stem[:32] if len(stem) >= 32 else stem
                        if stem.endswith(("_t", "_t_m")):
                            for up_name in (
                                f"{base}_h.dat",
                                f"{base}_h_m.dat",
                                f"{base}.dat",
                                f"{base}_m.dat",
                                f"{base}_h",
                                f"{base}_m",
                                base,
                            ):
                                _add(c.with_name(up_name))
                        _add(c)

        paths.sort(key=_variant_rank)

        # 3. 若当前会话未命中或仅命中缩略图，跨会话全局 attach 索引捞回原图/高清图
        if not paths or _image_quality_tag(paths[0]) == "thumb":
            gidx = self._ensure_global_attach_index()
            for key in (packed_hex.lower(), md5.lower()):
                if not key:
                    continue
                for p in gidx.get(key[:32], []):
                    _add(p)
            paths.sort(key=_variant_rank)

        return paths

    def find_video_path(
        self,
        md5: str,
        *,
        packed_hex: str = "",
    ) -> tuple[Path | None, Path | None]:
        """返回 `(video_mp4_path, thumb_jpg_path)`；即使没有 `.mp4` 也会尽可能返回 `.jpg` 封面图。"""
        self._ensure_loaded()
        mp4: Path | None = None
        thumb: Path | None = None
        for key in (md5.lower(), packed_hex.lower()):
            if not key:
                continue
            for rec in self._videos.get(key, []):
                cand = self.msg_dir / "video" / rec.dir1_name / rec.file_name
                if not cand.is_file() and rec.dir2_name:
                    cand = self.msg_dir / "video" / rec.dir1_name / rec.dir2_name / rec.file_name
                if cand.is_file():
                    if cand.suffix.lower() == ".mp4":
                        mp4 = cand
                    elif cand.suffix.lower() == ".jpg":
                        thumb = cand
                t1 = cand.with_suffix(".jpg")
                t2 = cand.with_name(f"{cand.stem}_thumb.jpg")
                if not thumb:
                    if t1.is_file():
                        thumb = t1
                    elif t2.is_file():
                        thumb = t2
                if mp4 and thumb:
                    return (mp4, thumb)
        return (mp4, thumb)

    def find_file_path(self, md5: str, filename_hint: str = "") -> Path | None:
        """按 md5 定位明文文件，找不到时兜底在 `msg/file/` 最新子目录按文件名查找。"""
        self._ensure_loaded()
        if md5:
            for rec in self._files.get(md5.lower(), []):
                target = self.msg_dir / "file"
                if rec.dir1_name:
                    target = target / rec.dir1_name
                if rec.dir2_name:
                    target = target / rec.dir2_name
                cand = target / rec.file_name
                if cand.is_file():
                    return cand
        if filename_hint:
            base = self.msg_dir / "file"
            safe_name = Path(filename_hint).name
            if base.is_dir() and safe_name:
                for p in sorted(base.glob(f"*/{safe_name}"), reverse=True):
                    if p.is_file():
                        return p
        return None
