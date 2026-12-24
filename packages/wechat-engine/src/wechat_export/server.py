"""纯本地 127.0.0.1 HTTP API 服务（供 WeChatExport.app 原生 WKWebView 桌面壳调用）。"""

from __future__ import annotations

import datetime
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from wechat_export import __version__
from wechat_export.ai_analysis import (
    AIConfig,
    compute_ai_cache_key,
    compute_ai_session_fallback_key,
    get_ai_config,
    load_cached_ai_insight,
    normalize_edited_ai_insight,
    parse_pin_dates,
    relabel_ai_insight_speakers,
    run_deep_ai_analysis,
    save_cached_ai_insight,
    set_ai_config,
    test_ai_connection,
)
from wechat_export.analytics import compute_session_stats, render_annual_report_html, render_chatlab_jsonl
from wechat_export.cache import DecryptedDbCache
from wechat_export.emoji_map import render_inline_emojis
from wechat_export.exporters import VALID_EXPORT_FORMATS, ensure_private_dir, export_session, write_secure_text
from wechat_export.fts_index import MessageFTSIndex
from wechat_export.key_capture import CaptureMode, KeyCaptureWorkflow, detect_devtools_enabled, detect_sip_status
from wechat_export.key_import import (
    DEFAULT_XWECHAT_ROOT,
    KeyImportError,
    account_id_from_db_dir,
    check_key_against_storage,
    discover_db_storage_dirs,
    normalize_key_text,
)
from wechat_export.keychain import KeychainError, MacOSKeychainStore, default_config_dir, get_media_keys, set_media_keys
from wechat_export.media import MediaError, decrypt_dat_bytes, detect_image_ext, silk_to_wav
from wechat_export.media_bundle import bundle_session_media
from wechat_export.media_key import auto_derive_media_key, derive_emoticon_key
from wechat_export.crypto import aes128_cbc_decrypt
from wechat_export.reader import WeChatDBReader
from wechat_export.share import (
    ShareRecord,
    ShareRegistry,
    build_recap_payload,
    encode_avatar_data_uri,
    encrypt_recap_payload,
    generate_qr_svg,
    get_share_config,
    publish_encrypted_share,
    revoke_remote_share,
    set_share_config,
)
from wechat_export.tz import bj_dt, bj_parse_date_ts
from wechat_export.v2t import (
    DEFAULT_V2T_BUDGET_SECONDS,
    DEFAULT_V2T_MODEL,
    VoiceTranscriptionRun,
    create_transcriber,
    detect_whisper_backend,
    find_missing_components,
)
from wechat_export.verify import format_reports, verify_storage
from wechat_export.wechat_emoji import get_wechat_emoji_bundle
from wechat_export.wxgf import convert_wxgf_bytes, is_wxgf

UI_DIR = Path(__file__).parent / "ui"


@dataclass
class ExportJob:
    job_id: str
    status: str = "running"
    out_dir: str = ""
    fmt: str = "html"
    total_sessions: int = 0
    done_sessions: int = 0
    total_messages: int = 0
    current_session: str = ""
    files: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    error: str = ""
    cancelled: bool = False
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "out_dir": self.out_dir,
            "fmt": self.fmt,
            "total_sessions": self.total_sessions,
            "done_sessions": self.done_sessions,
            "total_messages": self.total_messages,
            "current_session": self.current_session,
            "files": self.files,
            "logs": self.logs[-40:],
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class AppState:
    def __init__(self, auth_token: str) -> None:
        self.auth_token = auth_token
        self.store = MacOSKeychainStore()
        self.jobs: dict[str, ExportJob] = {}
        self.app_logs: list[str] = []
        self._lock = threading.Lock()
        self._reader_cache: tuple[str, WeChatDBReader] | None = None
        self.fts_build_state: dict[str, Any] = {"running": False, "done": 0, "total": 0, "error": ""}
        self.capture_state: dict[str, Any] = {"running": False, "stage": "", "error": "", "done": False}
        self._capture_cancel: threading.Event | None = None
        self._media_cache_dir = default_config_dir() / "cache" / "media_preview"
        self._emoticon_key_cache: dict[str, bytes | None] = {}
        self._allow_sticker_cdn: bool = False
        self.share_registry = ShareRegistry()
        self.share_previews: dict[str, tuple[float, dict[str, Any]]] = {}
        self.ai_jobs: dict[str, dict[str, Any]] = {}

    def log(self, text: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.app_logs.append(f"[{ts}] {text}")
            if len(self.app_logs) > 200:
                self.app_logs = self.app_logs[-200:]

    def close(self) -> None:
        with self._lock:
            if self._reader_cache is not None:
                self._reader_cache[1].close()
                self._reader_cache = None

    def _resolve_media_keys(self, acc: str, db_dir: Path) -> tuple[bytes | None, int | None]:
        aes_k, xor_k = get_media_keys(acc)
        if aes_k:
            return aes_k, xor_k
        derived = auto_derive_media_key(db_dir, acc)
        if derived:
            try:
                set_media_keys(acc, derived.aes_key_hex, derived.xor_key_hex)
            except KeychainError:
                pass
            self.log(f"已自动推导并验真图片 V2 密钥（{derived.verified_ok}/{derived.verified_total} 样本通过）")
            return derived.aes_key, derived.xor_key
        return None, None

    def get_reader(self, account: str | None = None) -> WeChatDBReader:
        with self._lock:
            acc = account or self.store.get_current_account()
            if not acc:
                raise RuntimeError("尚未初始化任何账号，请先在「设置」中导入口令")
            pw = self.store.get_passphrase(acc)
            if not pw:
                raise RuntimeError("钥匙串中未找到该账号的口令，请重新导入口令")
            db_dir_str = self.store.get_db_dir(acc)
            if not db_dir_str or not Path(db_dir_str).is_dir():
                raise RuntimeError("数据库目录不存在，请检查账号设置或完全磁盘访问权限")
            cache_key = f"{acc}::{db_dir_str}"
            if self._reader_cache is not None and self._reader_cache[0] == cache_key:
                return self._reader_cache[1]
            if self._reader_cache is not None:
                self._reader_cache[1].close()
            reader = WeChatDBReader(Path(db_dir_str), pw, self_wxid=acc, use_cache=True)
            self._reader_cache = (cache_key, reader)
            return reader

    def invalidate_reader(self) -> None:
        with self._lock:
            if self._reader_cache is not None:
                self._reader_cache[1].close()
                self._reader_cache = None

    def start_export_job(self, params: dict[str, Any]) -> ExportJob:
        wxids = [str(x) for x in params.get("wxids") or [] if str(x).strip()]
        fmt = str(params.get("fmt") or "html").lower()
        if fmt not in VALID_EXPORT_FORMATS:
            raise ValueError(f"不支持的导出格式: {fmt}")
        out_dir = Path(str(params.get("out_dir") or (Path.home() / "Desktop" / "WeChatExport"))).expanduser()
        with_media = bool(params.get("with_media", False))
        use_v2t = bool(params.get("v2t", False))
        start_ts = _parse_ts_opt(str(params.get("start_time") or "").strip(), end_of_day=False)
        end_ts = _parse_ts_opt(str(params.get("end_time") or "").strip(), end_of_day=True)

        job = ExportJob(job_id=uuid.uuid4().hex[:12], out_dir=str(out_dir), fmt=fmt)
        with self._lock:
            self.jobs[job.job_id] = job

        def _worker() -> None:
            try:
                acc = self.store.get_current_account()
                if not acc:
                    raise RuntimeError("尚未初始化账号")
                pw = self.store.get_passphrase(acc)
                db_dir = self.store.get_db_dir(acc)
                if not pw or not db_dir:
                    raise RuntimeError("账号口令或库目录缺失")
                v2_aes, xor_key = self._resolve_media_keys(acc, Path(db_dir))
                ensure_private_dir(out_dir)

                voice_run: VoiceTranscriptionRun | None = None
                if use_v2t:
                    env = detect_whisper_backend()
                    missing = find_missing_components(env)
                    if missing:
                        job.logs.append(f"提示: --v2t 缺少组件 ({'、'.join(missing)})，保留占位")
                    else:
                        voice_run = VoiceTranscriptionRun(
                            create_transcriber(DEFAULT_V2T_MODEL, env),
                            budget_seconds=DEFAULT_V2T_BUDGET_SECONDS,
                        )

                with WeChatDBReader(Path(db_dir), pw, self_wxid=acc, use_cache=True) as reader:
                    sessions = reader.resolve_sessions(wxids=wxids, select_all=not wxids)
                    job.total_sessions = len(sessions)
                    name_map = reader.get_name_map()
                    for s in sessions:
                        if job.cancelled:
                            job.status = "cancelled"
                            job.logs.append("任务已取消")
                            break
                        job.current_session = s.display_name
                        msgs = reader.query_messages(s.username, start_time=start_ts, end_time=end_ts)
                        if voice_run is not None:
                            voice_run.apply(msgs, reader.read_voice_data)
                        if with_media:
                            sess_dir = out_dir / _safe_folder_name(s.display_name, s.username) if len(sessions) > 1 else out_dir
                            ensure_private_dir(sess_dir)
                            bstats = bundle_session_media(
                                reader, msgs, sess_dir, v2_aes_key=v2_aes, xor_key=xor_key, include_voices=True
                            )
                            job.logs.append(f"{s.display_name} — {bstats.summary_text()}")
                            out_path = export_session(s, msgs, sess_dir, fmt, name_map=name_map)
                        else:
                            out_path = export_session(s, msgs, out_dir, fmt, name_map=name_map)
                        job.files.append(str(out_path))
                        job.total_messages += len(msgs)
                        job.done_sessions += 1
                        job.logs.append(f"已导出 {s.display_name}（{len(msgs)} 条）→ {out_path.name}")
                    if voice_run is not None and voice_run.stats.total:
                        job.logs.append(voice_run.summary())

                if not job.cancelled:
                    job.status = "done"
                    self.log(f"导出完成：{job.done_sessions} 个会话，{job.total_messages} 条消息 ({fmt})")
            except Exception as exc:
                job.status = "error"
                job.error = str(exc)
                job.logs.append(f"错误: {exc}")
                self.log(f"导出失败：{exc}")
            finally:
                job.finished_at = time.time()

        threading.Thread(target=_worker, daemon=True).start()
        return job


def _parse_ts_opt(raw: str, *, end_of_day: bool) -> int | None:
    return bj_parse_date_ts(raw, end_of_day=end_of_day)


def _safe_folder_name(display_name: str, username: str) -> str:
    clean = "".join(ch if ch not in '/\\:*?"<>|' else "_" for ch in (display_name or username)).strip()
    return (clean[:40] or username.replace("/", "_"))


def _load_share_session_and_msgs(
    state: AppState, body: dict[str, Any]
) -> tuple[Any, list[Any], dict[str, str], int | None, bool]:
    talker = str(body.get("talker") or "").strip()
    scope_raw = str(body.get("year") or "").strip()
    year: int | None = int(scope_raw) if scope_raw.isdigit() else None
    recent_1y = scope_raw == "recent_1y"

    reader = state.get_reader()
    name_map = reader.get_name_map()
    if talker:
        sessions = reader.resolve_sessions(wxids=[talker])
        if not sessions:
            raise ValueError("未找到要分享的目标会话")
        s = sessions[0]
        msgs = reader.query_messages(s.username)
    else:
        from wechat_export.models import Session as SModel
        s = SModel(username="all_sessions", sort_timestamp=0, display_name="全部会话汇总")
        msgs = []
        for sess in reader.list_sessions(with_message_count=False)[:30]:
            if sess.category in ("friend", "group"):
                msgs.extend(reader.query_messages(sess.username))
        msgs.sort(key=lambda m: (m.timestamp, m.sort_seq, m.server_id, m.local_id))

    if recent_1y and msgs:
        max_ts = max((m.timestamp for m in msgs if m.timestamp > 0), default=int(time.time()))
        # 按北京时间自然日 00:00:00 往前推 365 天（完整包含一年前当天全天，绝不因时分秒切丢起点日）
        end_day = bj_dt(max_ts).date()
        start_day = end_day - datetime.timedelta(days=365)
        cutoff = int(datetime.datetime(
            start_day.year, start_day.month, start_day.day, 0, 0, 0,
            tzinfo=bj_dt(max_ts).tzinfo,
        ).timestamp())
        msgs = [m for m in msgs if m.timestamp >= cutoff]
    return s, msgs, name_map, year, recent_1y


def _read_share_avatars(reader: WeChatDBReader, state: AppState, session: Any) -> tuple[str, str]:
    """读取自己与对方（或群聊）的真实微信头像，兼容微信 4.x 账号目录带 _xxxx 后缀的情况。"""
    self_uri = ""
    peer_uri = ""
    try:
        acc = (state.store.get_current_account() or "").strip()
        if acc:
            raw_self = reader.read_avatar_bytes(acc)
            if not raw_self and "_" in acc:
                raw_self = reader.read_avatar_bytes(acc.rsplit("_", 1)[0])
            self_uri = encode_avatar_data_uri(raw_self)
    except Exception:
        self_uri = ""
    try:
        uname = str(getattr(session, "username", "") or "").strip()
        if uname and uname != "all_sessions":
            raw_peer = reader.read_avatar_bytes(uname)
            peer_uri = encode_avatar_data_uri(raw_peer)
    except Exception:
        peer_uri = ""
    return self_uri, peer_uri


def _load_ai_insight_any(
    cfg: AIConfig,
    *,
    talker: str,
    scope_label: str,
    total_messages: int,
    last_ts: int,
    self_name: str,
    peer_name: str,
    orig_peer: str = "",
    pin_dates: list[str] | None = None,
    custom_guidance: str = "",
) -> dict[str, Any] | None:
    """按精确键 → 不带备注键 → 同会话稳定回退键三级查找缓存，确保微调昵称不丢已精读内容。"""
    ck_exact = compute_ai_cache_key(
        talker, scope_label, total_messages, last_ts, self_name, peer_name, cfg.model,
        pin_dates=pin_dates, custom_guidance=custom_guidance,
    )
    ins = load_cached_ai_insight(ck_exact)
    if ins is not None:
        return ins
    if pin_dates or custom_guidance:
        ck_base = compute_ai_cache_key(talker, scope_label, total_messages, last_ts, self_name, peer_name, cfg.model)
        ins = load_cached_ai_insight(ck_base)
        if ins is not None:
            return ins
    ck_sess = compute_ai_session_fallback_key(talker, scope_label, cfg.model)
    ins = load_cached_ai_insight(ck_sess)
    if ins is not None:
        return relabel_ai_insight_speakers(ins, self_name=self_name, peer_name=peer_name, orig_peer=orig_peer)
    return None


def _attach_ai_insight_if_enabled(
    state: AppState,
    payload: dict[str, Any],
    body: dict[str, Any],
    *,
    talker_key: str,
    orig_peer: str = "",
) -> None:
    if not body.get("include_ai", False):
        return
    insight: dict[str, Any] | None = None
    jid = str(body.get("ai_job_id") or "").strip()
    if jid:
        with state._lock:
            job = state.ai_jobs.get(jid)
            if job and job.get("status") == "done" and isinstance(job.get("result"), dict):
                insight = job["result"]
    if insight is None:
        cfg, _ = get_ai_config(state.store)
        pins = parse_pin_dates(body.get("pin_dates"))
        guide = str(body.get("custom_guidance") or "").strip()
        insight = _load_ai_insight_any(
            cfg,
            talker=talker_key,
            scope_label=str(payload.get("scope_label") or ""),
            total_messages=int(payload.get("total_messages") or 0),
            last_ts=int(payload.get("last_ts") or 0),
            self_name=str(payload.get("self_name") or "我"),
            peer_name=str(payload.get("peer_name") or ""),
            orig_peer=orig_peer,
            pin_dates=pins,
            custom_guidance=guide,
        )
    if insight is None:
        return
    out = dict(insight)
    # 始终剥离原话下的多余副文案 note，保持纯粹留白
    if isinstance(out.get("special_quotes"), list):
        out["special_quotes"] = [
            {k: v for k, v in q.items() if k in ("date", "speaker", "quote")}
            for q in out["special_quotes"]
            if isinstance(q, dict)
        ]
    # 默认不展示「特别的事情」AI 改写卡片页（除非显式开启）
    if not body.get("include_ai_events", False):
        out["special_events"] = []
    if not body.get("include_ai_problems", True):
        out["deep_insights"] = []
    if not body.get("include_ai_quiz", True):
        out["memory_quiz"] = []
    if not body.get("include_ai_envelope", True):
        out["secret_envelope"] = {}
    payload["ai_insights"] = out


def _resolve_share_ai_cache_ctx(state: AppState, body: dict[str, Any]) -> dict[str, Any]:
    cfg, _ = get_ai_config(state.store)
    s, msgs, _name_map, year, recent_1y = _load_share_session_and_msgs(state, body)
    scope_lbl = "近一年时光" if recent_1y else (f"{year} 年度" if year else "全量时光")
    self_name = str(body.get("self_name") or "我").strip() or "我"
    peer_name = str(body.get("peer_name") or "").strip() or s.display_name or "好友"
    last_ts = max((m.timestamp for m in msgs if m.timestamp > 0), default=0)
    pins = parse_pin_dates(body.get("pin_dates"))
    guide = str(body.get("custom_guidance") or "").strip()
    ck = compute_ai_cache_key(
        s.username, scope_lbl, len(msgs), last_ts, self_name, peer_name, cfg.model,
        pin_dates=pins, custom_guidance=guide,
    )
    ck_sess = compute_ai_session_fallback_key(s.username, scope_lbl, cfg.model)
    return {
        "ck": ck,
        "ck_sess": ck_sess,
        "cfg": cfg,
        "talker": s.username,
        "orig_peer": s.display_name or "",
        "scope_label": scope_lbl,
        "total_messages": len(msgs),
        "last_ts": last_ts,
        "self_name": self_name,
        "peer_name": peer_name,
        "pins": pins,
        "guide": guide,
    }


def _ai_insight_summary(ins: dict[str, Any], default_model: str, default_msgs: int) -> dict[str, Any]:
    meta = ins.get("meta") or {}
    return {
        "theme_title": ins.get("theme_title", ""),
        "events": len(ins.get("special_events") or []),
        "quotes": len(ins.get("special_quotes") or []),
        "moments": len(ins.get("special_moments") or []),
        "insights": len(ins.get("deep_insights") or []),
        "quiz": len(ins.get("memory_quiz") or []),
        "has_envelope": bool((ins.get("secret_envelope") or {}).get("body")),
        "has_svg": bool((ins.get("ai_design") or {}).get("scene_svg")),
        "edited_by_user": bool(meta.get("edited_by_user", False)),
        "model": meta.get("model", default_model),
        "thought_tokens": meta.get("thought_tokens", 0),
        "analyzed_messages": meta.get("analyzed_messages", default_msgs),
    }


def _build_share_payload_from_body(state: AppState, body: dict[str, Any]) -> dict[str, Any]:
    s, msgs, name_map, year, recent_1y = _load_share_session_and_msgs(state, body)
    self_av, peer_av = _read_share_avatars(state.get_reader(), state, s)
    payload = build_recap_payload(
        s,
        msgs,
        name_map=name_map,
        year=year,
        theme=str(body.get("theme") or "nebula"),
        self_name=str(body.get("self_name") or "我"),
        peer_name=str(body.get("peer_name") or "").strip() or None,
        self_avatar=self_av,
        peer_avatar=peer_av,
        subtitle=str(body.get("subtitle") or ""),
        hide_catchphrases=bool(body.get("hide_catchphrases", False)),
        hide_words=bool(body.get("hide_words", False)),
    )
    if recent_1y:
        payload["scope_label"] = "近一年时光"
    _attach_ai_insight_if_enabled(state, payload, body, talker_key=s.username, orig_peer=s.display_name or "")
    return payload


def _store_share_preview(state: AppState, payload: dict[str, Any]) -> str:
    now = time.time()
    pid = secrets.token_urlsafe(12)
    with state._lock:
        # 清理超时或过多预览条目
        expired = [k for k, (ts, _) in state.share_previews.items() if now - ts > 1800]
        for k in expired:
            state.share_previews.pop(k, None)
        while len(state.share_previews) >= 16:
            oldest = min(state.share_previews.items(), key=lambda kv: kv[1][0])[0]
            state.share_previews.pop(oldest, None)
        state.share_previews[pid] = (now, payload)
    return pid


def _check_fda_access() -> bool:
    try:
        list(DEFAULT_XWECHAT_ROOT.iterdir())
        return True
    except PermissionError:
        return False
    except FileNotFoundError:
        return True


def _make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _check_auth(self, query: dict[str, list[str]]) -> bool:
            tok = self.headers.get("X-Auth-Token", "")
            if not tok and "token" in query:
                tok = query["token"][0]
            return bool(tok) and secrets.compare_digest(tok, state.auth_token)

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, code: int, data: bytes, ctype: str, cache: str = "private, max-age=3600", extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    if hk.lower() != "cross-origin-resource-policy":
                        self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _serve_ui(self, rel_path: str) -> None:
            clean = (rel_path or "/").lstrip("/")
            if not clean:
                clean = "index.html"
            elif clean == "chatlab" or clean == "chatlab/":
                clean = "chatlab/index.html"
            target = (UI_DIR / clean).resolve()
            if not str(target).startswith(str(UI_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif target.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            elif target.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif target.suffix == ".wasm":
                ctype = "application/wasm"
            elif target.suffix == ".svg":
                ctype = "image/svg+xml"
            cache_hdr = "private, max-age=86400" if "/assets/" in f"/{clean}" else "no-store"
            coop_headers = {
                "Cross-Origin-Opener-Policy": "same-origin",
                "Cross-Origin-Embedder-Policy": "require-corp",
                "Cross-Origin-Resource-Policy": "same-origin",
            }
            self._send_bytes(200, data, ctype or "application/octet-stream", cache=cache_hdr, extra_headers=coop_headers)

        def _send_range_bytes(self, data: bytes, content_type: str, *, cache: str = "private, max-age=3600") -> None:
            total = len(data)
            rng = (self.headers.get("Range") or "").strip()
            if rng.startswith("bytes="):
                spec = rng[6:].split(",", 1)[0].strip()
                s_raw, _, e_raw = spec.partition("-")
                try:
                    if s_raw == "":
                        suffix = int(e_raw)
                        start = max(0, total - suffix)
                        end = total - 1
                    else:
                        start = int(s_raw)
                        end = int(e_raw) if e_raw else total - 1
                    if 0 <= start <= end < total:
                        chunk = data[start : end + 1]
                        self.send_response(206)
                        self.send_header("Content-Type", content_type)
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Cache-Control", cache)
                        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                except ValueError:
                    pass
            self._send_bytes(200, data, content_type, cache=cache, extra_headers={"Accept-Ranges": "bytes"})

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            # 公开只读微信内置通用表情精灵路由（仅含通用系统图标，零用户数据，供内置 ChatLab iframe 渲染）
            if path == "/wechat-emoji/map":
                eb = get_wechat_emoji_bundle()
                mp = eb.export_client_map()
                self._send_json(200, {
                    "available": eb.available,
                    "count": eb.count(),
                    "tokens": mp["tokens"],
                    "codes": mp["codes"],
                })
                return
            if path.startswith("/wechat-emoji/"):
                fname = unquote(path[len("/wechat-emoji/") :])
                png = get_wechat_emoji_bundle().get_png(fname)
                if not png:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._send_bytes(200, png, "image/png", cache="public, max-age=604800")
                return
            if not path.startswith("/api/"):
                self._serve_ui(path)
                return
            if not self._check_auth(query):
                self._send_json(401, {"error": "未授权访问"})
                return

            try:
                if path == "/api/status":
                    acc = state.store.get_current_account()
                    accounts = state.store.list_accounts()
                    fda = _check_fda_access()
                    sip = detect_sip_status().value
                    devtools_ok = detect_devtools_enabled()
                    has_lldb = shutil.which("lldb") is not None
                    has_codesign = shutil.which("codesign") is not None
                    v2t_env = detect_whisper_backend()
                    v2t_missing = find_missing_components(v2t_env)
                    cache_info = None
                    fts_info = None
                    has_media_key = False
                    if acc:
                        c = DecryptedDbCache(acc).stats()
                        cache_info = {"db_count": c.db_count, "total_bytes": c.total_bytes}
                        fst = MessageFTSIndex(acc).stats()
                        fts_info = {
                            "exists": fst.exists,
                            "indexed_messages": fst.indexed_messages,
                            "indexed_sessions": fst.indexed_sessions,
                            "size_bytes": fst.size_bytes,
                            "updated_at": fst.updated_at,
                            "building": state.fts_build_state["running"],
                        }
                        aes_k, _ = get_media_keys(acc)
                        if not aes_k:
                            db_dir_s = state.store.get_db_dir(acc)
                            if db_dir_s and Path(db_dir_s).is_dir():
                                aes_k, _ = state._resolve_media_keys(acc, Path(db_dir_s))
                        has_media_key = bool(aes_k)
                    discovered = []
                    if fda:
                        try:
                            discovered = [str(p) for p in discover_db_storage_dirs()]
                        except KeyImportError:
                            discovered = []
                    self._send_json(200, {
                        "version": __version__,
                        "current_account": acc,
                        "accounts": accounts,
                        "fda_ok": fda,
                        "sip_status": sip,
                        "devtools_ok": devtools_ok,
                        "has_lldb": has_lldb,
                        "has_codesign": has_codesign,
                        "v2t_ready": len(v2t_missing) == 0,
                        "v2t_missing": v2t_missing,
                        "has_media_key": has_media_key,
                        "allow_sticker_cdn": state._allow_sticker_cdn,
                        "wechat_emoji_ready": get_wechat_emoji_bundle().available,
                        "wechat_emoji_count": get_wechat_emoji_bundle().count(),
                        "chatlab_wasm_ready": (UI_DIR / "chatlab" / "index.html").is_file(),
                        "cache": cache_info,
                        "fts": fts_info,
                        "discovered_db_dirs": discovered,
                        "formats": list(VALID_EXPORT_FORMATS),
                        "default_out_dir": str(Path.home() / "Desktop" / "WeChatExport"),
                    })
                    return

                if path == "/api/logs":
                    self._send_json(200, {"logs": list(state.app_logs)})
                    return

                if path == "/api/report/chatlab-stream":
                    talker = (query.get("talker", [""])[0] or "").strip()
                    year_raw = (query.get("year", [""])[0] or "").strip()
                    year = int(year_raw) if year_raw.isdigit() else None
                    reader = state.get_reader()
                    name_map = reader.get_name_map()
                    if talker:
                        sessions = reader.resolve_sessions(wxids=[talker])
                        if not sessions:
                            self._send_json(404, {"error": "未找到会话"})
                            return
                        s = sessions[0]
                        msgs = reader.query_messages(s.username)
                    else:
                        from wechat_export.models import Session as SModel
                        s = SModel(username="all_sessions", sort_timestamp=0, display_name="全部会话汇总")
                        msgs = []
                        for sess in reader.list_sessions(with_message_count=False)[:25]:
                            if sess.category in ("friend", "group"):
                                msgs.extend(reader.query_messages(sess.username))
                        msgs.sort(key=lambda m: (m.timestamp, m.sort_seq, m.server_id, m.local_id))
                    if year is not None:
                        msgs = [m for m in msgs if m.timestamp > 0 and bj_dt(m.timestamp).year == year]
                    payload = render_chatlab_jsonl(s, msgs, name_map=name_map).encode("utf-8")
                    self._send_bytes(
                        200,
                        payload,
                        "application/x-ndjson; charset=utf-8",
                        cache="no-store",
                        extra_headers={"Cross-Origin-Resource-Policy": "same-origin"},
                    )
                    return

                if path == "/api/accounts/auto-capture/status":
                    self._send_json(200, dict(state.capture_state))
                    return

                if path == "/api/wechat-emoji/map":
                    eb = get_wechat_emoji_bundle()
                    mp = eb.export_client_map()
                    self._send_json(200, {
                        "available": eb.available,
                        "count": eb.count(),
                        "tokens": mp["tokens"],
                        "codes": mp["codes"],
                    })
                    return

                if path.startswith("/api/wechat-emoji/"):
                    fname = unquote(path[len("/api/wechat-emoji/") :])
                    png = get_wechat_emoji_bundle().get_png(fname)
                    if not png:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(200, png, "image/png", cache="private, max-age=604800")
                    return

                if path == "/api/sessions":
                    cat = query.get("category", [None])[0] or None
                    q = (query.get("q", [""])[0] or "").strip().lower()
                    with_counts = query.get("counts", ["0"])[0] == "1"
                    raw_emoji = query.get("emoji_mode", [""])[0] == "token"
                    reader = state.get_reader()
                    sessions = reader.list_sessions(category=cat, with_message_count=with_counts)
                    contacts = {c.username: c for c in reader.list_contacts()}
                    out = []
                    for s in sessions:
                        c = contacts.get(s.username)
                        labels = c.labels if c else []
                        if q and q not in s.display_name.lower() and q not in s.username.lower():
                            continue
                        out.append({
                            "username": s.username,
                            "display_name": s.display_name,
                            "category": s.category,
                            "message_count": s.message_count,
                            "sort_timestamp": s.sort_timestamp,
                            "summary": s.summary if raw_emoji else render_inline_emojis(s.summary),
                            "labels": labels,
                        })
                    self._send_json(200, {"sessions": out})
                    return

                if path.startswith("/api/avatar/"):
                    username = unquote(path[len("/api/avatar/") :])
                    reader = state.get_reader()
                    buf = reader.read_avatar_bytes(username)
                    if not buf:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    ext = detect_image_ext(buf)
                    mime = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
                    self._send_bytes(200, buf, mime)
                    return

                if path == "/api/messages":
                    talker = query.get("talker", [""])[0]
                    if not talker:
                        self._send_json(400, {"error": "缺少 talker 参数"})
                        return
                    page = max(1, int(query.get("page", ["1"])[0]))
                    page_size = min(500, max(20, int(query.get("page_size", ["80"])[0])))
                    kw = (query.get("q", [""])[0] or "").strip()
                    tfilter = (query.get("type", [""])[0] or "").strip()
                    st_ts = _parse_ts_opt((query.get("start_time", [""])[0] or "").strip(), end_of_day=False)
                    et_ts = _parse_ts_opt((query.get("end_time", [""])[0] or "").strip(), end_of_day=True)
                    raw_emoji = query.get("emoji_mode", [""])[0] == "token"
                    t0 = time.monotonic()
                    reader = state.get_reader()
                    name_map = reader.get_name_map()
                    page_msgs, total, has_more = reader.query_messages_page(
                        talker,
                        page=page,
                        page_size=page_size,
                        type_filter=tfilter,
                        keyword=kw,
                        start_time=st_ts,
                        end_time=et_ts,
                    )
                    room_info = reader.get_chatroom_info(talker) if talker.endswith("@chatroom") else {}
                    items = []
                    for m in page_msgs:
                        d = m.to_ew_json()
                        d["local_id"] = m.local_id
                        d["content"] = m.content if raw_emoji else render_inline_emojis(m.content)
                        d["sender_name"] = "我" if m.is_sender else name_map.get(m.sender_username, m.sender_username or "对方")
                        ex = dict(m.extra)
                        if not raw_emoji:
                            for ek in ("reply", "ref_content", "title", "des", "announcement"):
                                if ex.get(ek):
                                    ex[ek] = render_inline_emojis(str(ex[ek]))
                        d["extra"] = ex
                        items.append(d)
                    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                    self._send_json(200, {
                        "talker": talker,
                        "total": total,
                        "page": page,
                        "page_size": page_size,
                        "has_more": has_more,
                        "elapsed_ms": elapsed_ms,
                        "types": ["文本", "引用回复", "图片", "表情", "语音", "视频", "文件", "链接", "小程序", "视频号", "合并转发", "红包", "转账", "音视频通话", "邮件", "位置"],
                        "room_info": room_info,
                        "messages": items,
                    })
                    return

                if path == "/api/media":
                    kind = query.get("kind", [""])[0]
                    md5 = (query.get("md5", [""])[0] or "").strip().lower()
                    phex = (query.get("packed_hex", [""])[0] or "").strip().lower()
                    talker = query.get("talker", [""])[0]
                    server_id = int(query.get("server_id", ["0"])[0] or "0")
                    local_id = int(query.get("local_id", ["0"])[0] or "0")
                    ts = int(query.get("timestamp", ["0"])[0] or "0")
                    acc = state.store.get_current_account() or ""
                    reader = state.get_reader()

                    if kind == "sticker" and md5:
                        # 1. 先查本地 business/emoticon/ 离线解密
                        fp = reader.media_index.find_emoticon_file(md5)
                        if fp:
                            if acc not in state._emoticon_key_cache:
                                state._emoticon_key_cache[acc] = derive_emoticon_key(reader.db_storage_dir, acc)
                            ekey = state._emoticon_key_cache[acc]
                            raw = fp.read_bytes()
                            if ekey:
                                out_bytes = aes128_cbc_decrypt(ekey, ekey, raw, pkcs7=True)
                                ext = detect_image_ext(out_bytes)
                            else:
                                out_bytes, ext = raw, detect_image_ext(raw)
                            if ext == "wxgf" or is_wxgf(out_bytes):
                                out_bytes, ext = convert_wxgf_bytes(out_bytes, cache_dir=state._media_cache_dir)
                            mime = {
                                "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
                                "webp": "image/webp", "mp4": "video/mp4",
                            }.get(ext, "application/octet-stream")
                            self._send_bytes(200, out_bytes, mime)
                            return
                        # 2. 再查已缓存的历史表情 CDN 文件
                        state._media_cache_dir.mkdir(parents=True, exist_ok=True)
                        for cext in ("gif", "png", "webp", "jpg"):
                            cp = state._media_cache_dir / f"cdn_emo_{md5}.{cext}"
                            if cp.is_file() and cp.stat().st_size > 100:
                                mime = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}[cext]
                                self._send_bytes(200, cp.read_bytes(), mime)
                                return
                        # 3. 仅当用户在设置中显式开启时，按需下载微信官方 CDN 表情图到本地缓存
                        cdn_url = (query.get("cdn", [""])[0] or "").strip() or (reader.media_index.find_emoticon_url(md5) or "")
                        if state._allow_sticker_cdn and cdn_url.startswith(("http://", "https://")) and ("qpic.cn" in cdn_url or "weixin.qq.com" in cdn_url or "wechat.com" in cdn_url):
                            try:
                                import urllib.request
                                with urllib.request.urlopen(cdn_url, timeout=6) as resp:
                                    raw_dl = resp.read(5 * 1024 * 1024)
                                ext = detect_image_ext(raw_dl)
                                if ext in ("gif", "png", "webp", "jpg"):
                                    cp = state._media_cache_dir / f"cdn_emo_{md5}.{ext}"
                                    cp.write_bytes(raw_dl)
                                    os.chmod(cp, 0o600)
                                    mime = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}[ext]
                                    self._send_bytes(200, raw_dl, mime)
                                    return
                            except Exception:
                                pass
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return

                    if kind == "image" and (md5 or phex):
                        cands = reader.media_index.find_image_paths(md5, talker=talker, packed_hex=phex)
                        if not cands:
                            self.send_error(HTTPStatus.NOT_FOUND)
                            return
                        v2_aes: bytes | None = None
                        xor_k: int | None = None
                        keys_resolved = False
                        for p in cands:
                            try:
                                raw = p.read_bytes()
                                if not raw:
                                    continue
                                raw_ext = detect_image_ext(raw)
                                if p.suffix.lower() == ".dat" or raw_ext == "bin":
                                    if not keys_resolved:
                                        v2_aes, xor_k = state._resolve_media_keys(acc, reader.db_storage_dir)
                                        keys_resolved = True
                                    decoded = decrypt_dat_bytes(raw, v2_aes_key=v2_aes, xor_key=xor_k)
                                    out_bytes, ext = decoded.data, decoded.ext
                                else:
                                    out_bytes, ext = raw, raw_ext
                                if ext == "wxgf" or is_wxgf(out_bytes):
                                    # 静态照片强制输出最高画质 JPG，防止多 slice 高清 HEVC 被误判为动图转 MP4
                                    out_bytes, ext = convert_wxgf_bytes(
                                        out_bytes,
                                        allow_animation=False,
                                        cache_dir=state._media_cache_dir,
                                    )
                                if ext == "bin" or len(out_bytes) < 32:
                                    continue
                                stem_l = p.stem.lower()
                                qual = "original" if stem_l.endswith(("_h", "_h_m")) else ("thumb" if (stem_l.endswith(("_t", "_t_m", "_thumb")) or "_t_" in stem_l) else "standard")
                                mime = {
                                    "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
                                    "webp": "image/webp", "bmp": "image/bmp",
                                }.get(ext, "image/jpeg")
                                self._send_bytes(
                                    200,
                                    out_bytes,
                                    mime,
                                    cache="private, max-age=86400",
                                    extra_headers={"X-Image-Quality": qual},
                                )
                                return
                            except Exception:
                                continue
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return

                    if kind == "video" and (md5 or phex):
                        vp, tp = reader.media_index.find_video_path(md5, packed_hex=phex)
                        if query.get("probe", ["0"])[0] == "1":
                            self._send_json(200, {"has_mp4": bool(vp), "has_thumb": bool(tp)})
                            return
                        if query.get("thumb", ["0"])[0] == "1":
                            target = tp
                        else:
                            target = vp
                        if not target or not target.is_file():
                            self.send_error(HTTPStatus.NOT_FOUND)
                            return
                        mime = "image/jpeg" if target.suffix.lower() == ".jpg" else "video/mp4"
                        if mime == "video/mp4":
                            self._send_range_bytes(target.read_bytes(), mime)
                        else:
                            self._send_bytes(200, target.read_bytes(), mime, cache="private, max-age=86400")
                        return

                    if kind == "voice" and talker:
                        cache_wav = state._media_cache_dir / f"voice_{server_id or local_id}_{ts}.wav"
                        if cache_wav.is_file() and cache_wav.stat().st_size > 44:
                            self._send_bytes(200, cache_wav.read_bytes(), "audio/wav")
                            return
                        from wechat_export.models import Message
                        dummy = Message(
                            server_id=server_id, local_id=local_id, sort_seq=0,
                            timestamp=ts, local_type=34, sender_username="",
                            is_sender=False, content="", talker=talker,
                        )
                        raw_silk = reader.read_voice_data(dummy)
                        if not raw_silk:
                            self.send_error(HTTPStatus.NOT_FOUND)
                            return
                        state._media_cache_dir.mkdir(parents=True, exist_ok=True)
                        silk_to_wav(raw_silk, cache_wav)
                        self._send_bytes(200, cache_wav.read_bytes(), "audio/wav")
                        return

                    if kind == "file" and (md5 or query.get("name")):
                        fp = reader.media_index.find_file_path(md5, filename_hint=query.get("name", [""])[0])
                        if not fp:
                            self.send_error(HTTPStatus.NOT_FOUND)
                            return
                        ctype, _ = mimetypes.guess_type(str(fp))
                        self._send_bytes(200, fp.read_bytes(), ctype or "application/octet-stream")
                        return
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return

                if path == "/api/fts/status":
                    acc = state.store.get_current_account()
                    if not acc:
                        self._send_json(200, {"exists": False, "building": False})
                        return
                    fst = MessageFTSIndex(acc).stats()
                    self._send_json(200, {
                        "exists": fst.exists,
                        "indexed_messages": fst.indexed_messages,
                        "indexed_sessions": fst.indexed_sessions,
                        "size_bytes": fst.size_bytes,
                        "updated_at": fst.updated_at,
                        **state.fts_build_state,
                    })
                    return

                if path == "/api/search":
                    q = query.get("q", [""])[0]
                    cat = query.get("category", [None])[0] or None
                    tfilter = query.get("type", [None])[0] or None
                    limit = min(200, max(10, int(query.get("limit", ["80"])[0])))
                    acc = state.store.get_current_account() or ""
                    t0 = time.monotonic()
                    fts = MessageFTSIndex(acc) if acc else None
                    if fts is not None and fts.stats().exists:
                        hits = fts.search(q, category=cat, type_filter=tfilter, limit=limit)
                        engine = "fts5"
                    else:
                        reader = state.get_reader()
                        hits = reader.search_messages(q, category=cat, type_filter=tfilter, limit=limit)
                        engine = "scan"
                    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                    self._send_json(200, {"results": hits, "engine": engine, "elapsed_ms": elapsed_ms})
                    return

                if path == "/api/stats":
                    talker = (query.get("talker", [""])[0] or "").strip()
                    year_raw = (query.get("year", [""])[0] or "").strip()
                    year = int(year_raw) if year_raw.isdigit() else None
                    reader = state.get_reader()
                    name_map = reader.get_name_map()
                    if talker:
                        sessions = reader.resolve_sessions(wxids=[talker])
                        if not sessions:
                            self._send_json(404, {"error": "未找到会话"})
                            return
                        s = sessions[0]
                        msgs = reader.query_messages(s.username)
                    else:
                        from wechat_export.models import Session as SModel
                        s = SModel(username="__all__", sort_timestamp=0, display_name="全部会话汇总")
                        msgs = []
                        for sess in reader.list_sessions(with_message_count=False)[:50]:
                            msgs.extend(reader.query_messages(sess.username))
                        msgs.sort(key=lambda m: m.timestamp)
                    st = compute_session_stats(s, msgs, name_map=name_map, year=year)
                    self._send_json(200, st.to_dict())
                    return

                if path == "/api/ai/config":
                    cfg, key = get_ai_config(state.store)
                    self._send_json(200, cfg.to_public_dict(bool(key)))
                    return

                if path.startswith("/api/share/ai/status/"):
                    jid = path[len("/api/share/ai/status/") :].strip()
                    with state._lock:
                        job = state.ai_jobs.get(jid)
                    if not job:
                        self._send_json(404, {"error": "AI 分析任务不存在"})
                        return
                    self._send_json(200, {
                        "job_id": jid,
                        "status": job["status"],
                        "percent": job["percent"],
                        "stage": job["stage"],
                        "error": job.get("error") or "",
                        "summary": job.get("summary"),
                    })
                    return

                if path == "/api/share/config":
                    ep, tok = get_share_config(state.store)
                    self._send_json(200, {"configured": bool(tok), "endpoint": ep})
                    return

                if path.startswith("/api/share/preview/"):
                    pid = path[len("/api/share/preview/") :].strip()
                    with state._lock:
                        item = state.share_previews.get(pid)
                    if not item:
                        self._send_json(404, {"error": "预览已过期，请点击刷新预览"})
                        return
                    self._send_json(200, item[1])
                    return

                if path == "/api/share/list":
                    ep, tok = get_share_config(state.store)
                    now_ts = int(time.time())
                    recs = state.share_registry.list_records()
                    items = [r.to_dict(now_ts) for r in recs]
                    active_cnt = sum(1 for r in items if r["effective_status"] == "active")
                    self._send_json(200, {
                        "records": items,
                        "active_count": active_cnt,
                        "total_count": len(items),
                        "configured": bool(tok),
                        "endpoint": ep,
                    })
                    return

                if path == "/api/share/qr":
                    sid = (query.get("id", [""])[0] or "").strip()
                    raw_url = (query.get("url", [""])[0] or "").strip()
                    target_url = raw_url
                    if sid:
                        rec = state.share_registry.get(sid)
                        if not rec:
                            self._send_json(404, {"error": "未找到分享记录"})
                            return
                        target_url = rec.url
                    if not target_url.startswith(("https://", "http://")):
                        self._send_json(400, {"error": "缺少有效分享链接"})
                        return
                    self._send_json(200, {"qr_svg": generate_qr_svg(target_url), "url": target_url})
                    return

                if path.startswith("/api/export/status/"):
                    jid = path[len("/api/export/status/") :]
                    job = state.jobs.get(jid)
                    if not job:
                        self._send_json(404, {"error": "任务不存在"})
                        return
                    self._send_json(200, job.to_dict())
                    return

                self._send_json(404, {"error": "未知接口"})
            except MediaError as exc:
                self._send_json(422, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if not self._check_auth(query):
                self._send_json(401, {"error": "未授权访问"})
                return
            try:
                body = self._read_json_body()

                if path == "/api/accounts/switch":
                    acc = str(body.get("account") or "").strip()
                    state.store.set_current_account(acc)
                    state.invalidate_reader()
                    state.log(f"切换账号: {acc}")
                    self._send_json(200, {"ok": True, "current_account": acc})
                    return

                if path == "/api/accounts/import-key":
                    db_dir_raw = str(body.get("db_dir") or "").strip()
                    key_raw = str(body.get("key") or "").strip()
                    wxid_raw = str(body.get("wxid") or "").strip() or None
                    db_dir = Path(db_dir_raw).expanduser() if db_dir_raw else None
                    if db_dir is None:
                        found = discover_db_storage_dirs()
                        if len(found) == 1:
                            db_dir = found[0]
                        else:
                            self._send_json(400, {"error": "请指定 db_storage 目录"})
                            return
                    key_hex = normalize_key_text(key_raw)
                    account = wxid_raw or account_id_from_db_dir(db_dir)
                    if not account:
                        self._send_json(400, {"error": "无法推导账号标识，请手动填写"})
                        return
                    results = check_key_against_storage(key_hex, db_dir)
                    if not all(r.passed for r in results):
                        self._send_json(400, {
                            "error": "口令与该账号数据库 HMAC 校验未通过",
                            "checks": [{"db": r.db_rel, "passed": r.passed, "reason": r.reason} for r in results],
                        })
                        return
                    state.store.set_passphrase(account, key_hex)
                    state.store.set_db_dir(account, str(db_dir.resolve()))
                    state.invalidate_reader()
                    state.log(f"已校验并保存口令到钥匙串（{len(results)} 个核心库 HMAC 通过）")
                    self._send_json(200, {"ok": True, "account": account})
                    return

                if path == "/api/accounts/auto-media-key":
                    acc = state.store.get_current_account()
                    db_dir_s = state.store.get_db_dir(acc) if acc else None
                    if not acc or not db_dir_s:
                        self._send_json(400, {"error": "尚未初始化账号"})
                        return
                    derived = auto_derive_media_key(Path(db_dir_s), acc)
                    if not derived:
                        self._send_json(400, {"error": "未能从本地 kvcomm 推导并通过 V2 样本验真"})
                        return
                    set_media_keys(acc, derived.aes_key_hex, derived.xor_key_hex)
                    state.log(f"自动推导并保存图片 V2 密钥（{derived.verified_ok}/{derived.verified_total} 样本通过）")
                    self._send_json(200, {"ok": True, "verified_ok": derived.verified_ok, "verified_total": derived.verified_total})
                    return

                if path == "/api/accounts/import-media-key":
                    acc = state.store.get_current_account()
                    if not acc:
                        self._send_json(400, {"error": "请先初始化账号"})
                        return
                    aes_hex = str(body.get("aes_key") or "").strip().lower().removeprefix("0x")
                    xor_hex = str(body.get("xor_key") or "").strip().lower().removeprefix("0x")
                    if len(aes_hex) != 32 or not all(c in "0123456789abcdef" for c in aes_hex):
                        self._send_json(400, {"error": "AES-128 密钥应为 32 位十六进制字符"})
                        return
                    if xor_hex and (len(xor_hex) > 2 or not all(c in "0123456789abcdef" for c in xor_hex)):
                        self._send_json(400, {"error": "XOR 密钥应为 1-2 位十六进制字节"})
                        return
                    set_media_keys(acc, aes_hex, xor_hex or "00")
                    state.log("已保存图片 V2 解密密钥到 macOS 钥匙串")
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/accounts/verify":
                    acc = state.store.get_current_account()
                    if not acc:
                        self._send_json(400, {"error": "尚未初始化账号"})
                        return
                    pw = state.store.get_passphrase(acc)
                    db_dir = state.store.get_db_dir(acc)
                    if not pw or not db_dir:
                        self._send_json(400, {"error": "口令或目录缺失"})
                        return
                    reports = verify_storage(Path(db_dir), pw)
                    state.log("已完成全库 HMAC 体检")
                    self._send_json(200, {"report_text": format_reports(reports)})
                    return

                if path == "/api/settings/sticker-cdn":
                    state._allow_sticker_cdn = bool(body.get("enabled", False))
                    state.log(f"历史表情 CDN 按需缓存已{'开启' if state._allow_sticker_cdn else '关闭'}")
                    self._send_json(200, {"ok": True, "enabled": state._allow_sticker_cdn})
                    return

                if path == "/api/accounts/auto-capture/cancel":
                    if state._capture_cancel is not None:
                        state._capture_cancel.set()
                    state.capture_state = {"running": False, "done": False, "error": "", "stage": "已取消自动捕获"}
                    state.log("已取消自动捕获口令任务")
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/accounts/auto-capture/start":
                    if state.capture_state["running"]:
                        self._send_json(200, {"ok": True, "already_running": True})
                        return
                    db_dir_raw = str(body.get("db_dir") or "").strip()
                    found = [Path(db_dir_raw).expanduser()] if db_dir_raw else discover_db_storage_dirs()
                    if not found:
                        self._send_json(400, {"error": "未找到微信 db_storage 目录，请先授予完全磁盘访问权限"})
                        return
                    db_dir = found[0]
                    acc = account_id_from_db_dir(db_dir) or "default"
                    verify_db = db_dir / "contact" / "contact.db"
                    mode_str = str(body.get("mode") or "auto")
                    mode = CaptureMode(mode_str) if mode_str in ("auto", "direct", "resign") else CaptureMode.AUTO
                    cancel_ev = threading.Event()
                    state._capture_cancel = cancel_ev
                    state.capture_state = {"running": True, "stage": "正在检查环境与权限...", "error": "", "done": False}

                    def _cap_worker() -> None:
                        try:
                            def _on_stage(msg: str) -> None:
                                state.capture_state["stage"] = msg
                                state.log(msg)
                            wf = KeyCaptureWorkflow(state.store, prompt_fn=_on_stage)
                            cap = wf.run(acc, verify_db, mode=mode, timeout=300, cancel_event=cancel_ev)
                            state.store.set_db_dir(acc, str(db_dir.resolve()))
                            state.invalidate_reader()
                            state.capture_state = {
                                "running": False, "done": True, "error": "",
                                "stage": f"捕获成功（模式: {cap.mode_used.value}），已通过 HMAC 验真并存入钥匙串",
                            }
                        except Exception as exc:
                            state.capture_state = {"running": False, "done": False, "error": str(exc), "stage": ""}
                            state.log(f"自动捕获失败: {exc}")
                        finally:
                            if state._capture_cancel is cancel_ev:
                                state._capture_cancel = None

                    threading.Thread(target=_cap_worker, daemon=True).start()
                    self._send_json(200, {"ok": True, "started": True})
                    return

                if path == "/api/fts/build":
                    if state.fts_build_state["running"]:
                        self._send_json(200, {"ok": True, "already_running": True})
                        return
                    acc = state.store.get_current_account()
                    pw = state.store.get_passphrase(acc) if acc else None
                    db_dir_s = state.store.get_db_dir(acc) if acc else None
                    if not acc or not pw or not db_dir_s:
                        self._send_json(400, {"error": "尚未初始化账号"})
                        return
                    state.fts_build_state = {"running": True, "done": 0, "total": 0, "error": ""}

                    def _build_worker() -> None:
                        try:
                            with WeChatDBReader(Path(db_dir_s), pw, self_wxid=acc, use_cache=True) as r:
                                def _prog(i: int, total: int, _name: str) -> None:
                                    state.fts_build_state["done"] = i
                                    state.fts_build_state["total"] = total
                                fst = MessageFTSIndex(acc).build(r, on_progress=_prog)
                                state.log(f"FTS5 索引构建完成: {fst.indexed_messages} 条消息 / {fst.size_bytes/1048576:.1f} MB")
                        except Exception as exc:
                            state.fts_build_state["error"] = str(exc)
                            state.log(f"FTS5 索引构建失败: {exc}")
                        finally:
                            state.fts_build_state["running"] = False

                    threading.Thread(target=_build_worker, daemon=True).start()
                    self._send_json(200, {"ok": True, "started": True})
                    return

                if path == "/api/fts/clear":
                    acc = state.store.get_current_account()
                    freed = MessageFTSIndex(acc).clear() if acc else 0
                    state.log(f"已清理 FTS5 索引，释放 {freed/1048576:.1f} MB")
                    self._send_json(200, {"ok": True, "freed_bytes": freed})
                    return

                if path == "/api/cache/clear":
                    acc = state.store.get_current_account()
                    freed = 0
                    if acc:
                        state.invalidate_reader()
                        freed = DecryptedDbCache(acc).clear()
                    if state._media_cache_dir.is_dir():
                        shutil.rmtree(state._media_cache_dir, ignore_errors=True)
                    state.log(f"已清理缓存，释放 {freed / (1024 * 1024):.1f} MB")
                    self._send_json(200, {"ok": True, "freed_bytes": freed})
                    return

                if path == "/api/export/start":
                    job = state.start_export_job(body)
                    self._send_json(200, job.to_dict())
                    return

                if path.startswith("/api/export/cancel/"):
                    jid = path[len("/api/export/cancel/") :]
                    job = state.jobs.get(jid)
                    if job:
                        job.cancelled = True
                    self._send_json(200, {"ok": True})
                    return

                if path in ("/api/report/export", "/api/report/chatlab"):
                    talker = str(body.get("talker") or "").strip()
                    year_raw = str(body.get("year") or "").strip()
                    year = int(year_raw) if year_raw.isdigit() else None
                    out_dir = Path(str(body.get("out_dir") or (Path.home() / "Desktop" / "WeChatExport"))).expanduser()
                    ensure_private_dir(out_dir)
                    reader = state.get_reader()
                    name_map = reader.get_name_map()
                    if talker:
                        sessions = reader.resolve_sessions(wxids=[talker])
                        if not sessions:
                            self._send_json(404, {"error": "未找到会话"})
                            return
                        s = sessions[0]
                        msgs = reader.query_messages(s.username)
                    else:
                        from wechat_export.models import Session as SModel
                        s = SModel(username="all_sessions", sort_timestamp=0, display_name="全部会话汇总")
                        msgs = []
                        for sess in reader.list_sessions(with_message_count=False)[:50]:
                            msgs.extend(reader.query_messages(sess.username))
                        msgs.sort(key=lambda m: m.timestamp)
                    if path == "/api/report/chatlab":
                        fname = f"chatlab_{_safe_folder_name(s.display_name, s.username)}.jsonl"
                        out_path = write_secure_text(out_dir / fname, render_chatlab_jsonl(s, msgs, name_map=name_map))
                        state.log(f"已导出 ChatLab JSONL: {out_path}")
                    else:
                        st = compute_session_stats(s, msgs, name_map=name_map, year=year)
                        suffix = f"_{year}" if year else "_all"
                        fname = f"report_{_safe_folder_name(s.display_name, s.username)}{suffix}.html"
                        out_path = write_secure_text(out_dir / fname, render_annual_report_html(st))
                        state.log(f"已生成离线统计报告: {out_path}")
                    self._send_json(200, {"ok": True, "path": str(out_path)})
                    return

                if path == "/api/media/open-file":
                    md5 = str(body.get("md5") or "").strip().lower()
                    fname = str(body.get("name") or "").strip()
                    reader = state.get_reader()
                    fp = reader.media_index.find_file_path(md5, filename_hint=fname)
                    if not fp or not fp.is_file():
                        self._send_json(404, {"error": "未找到本地缓存文件（请先在微信中下载该文件）"})
                        return
                    subprocess.Popen(["/usr/bin/open", str(fp)])
                    self._send_json(200, {"ok": True, "path": str(fp)})
                    return

                if path == "/api/ai/config":
                    cfg = AIConfig(
                        provider=str(body.get("provider") or "gemini").strip(),
                        base_url=str(body.get("base_url") or "https://generativelanguage.googleapis.com").strip(),
                        model=str(body.get("model") or "gemini-3.1-pro-preview").strip(),
                        map_model=str(body.get("map_model") or "gemini-3.5-flash").strip(),
                        thinking_level=str(body.get("thinking_level") or "HIGH").strip().upper(),
                    )
                    key_raw = str(body.get("api_key") or "").strip() or None
                    set_ai_config(cfg, key_raw, state.store)
                    saved_cfg, saved_key = get_ai_config(state.store)
                    state.log(f"已更新 AI 深度分析配置: {saved_cfg.provider} / {saved_cfg.model} ({saved_cfg.thinking_level})")
                    self._send_json(200, {"ok": True, **saved_cfg.to_public_dict(bool(saved_key))})
                    return

                if path == "/api/ai/test":
                    cfg, key = get_ai_config(state.store)
                    if not cfg.is_ready(bool(key)):
                        self._send_json(400, {"error": "尚未配置 AI 引擎（请确认本机已安装 agy 或填写 API Key）"})
                        return
                    res = test_ai_connection(cfg, key or "")
                    self._send_json(200, res)
                    return

                if path == "/api/share/ai/check-cache":
                    ctx = _resolve_share_ai_cache_ctx(state, body)
                    cfg = ctx["cfg"]
                    _, key = get_ai_config(state.store)
                    cached = _load_ai_insight_any(
                        cfg,
                        talker=ctx["talker"], scope_label=ctx["scope_label"],
                        total_messages=ctx["total_messages"], last_ts=ctx["last_ts"],
                        self_name=ctx["self_name"], peer_name=ctx["peer_name"],
                        orig_peer=ctx["orig_peer"], pin_dates=ctx["pins"], custom_guidance=ctx["guide"],
                    )
                    summary = _ai_insight_summary(cached, cfg.model, ctx["total_messages"]) if cached else None
                    self._send_json(200, {
                        "configured": cfg.is_ready(bool(key)),
                        "provider": cfg.provider,
                        "model": cfg.model,
                        "thinking_level": cfg.thinking_level,
                        "cached": bool(cached),
                        "summary": summary,
                    })
                    return

                if path == "/api/share/ai/get":
                    ctx = _resolve_share_ai_cache_ctx(state, body)
                    cfg = ctx["cfg"]
                    ins: dict[str, Any] | None = None
                    jid = str(body.get("ai_job_id") or "").strip()
                    if jid:
                        with state._lock:
                            job = state.ai_jobs.get(jid)
                            if job and job.get("status") == "done" and isinstance(job.get("result"), dict):
                                ins = job["result"]
                    if ins is None:
                        ins = _load_ai_insight_any(
                            cfg,
                            talker=ctx["talker"], scope_label=ctx["scope_label"],
                            total_messages=ctx["total_messages"], last_ts=ctx["last_ts"],
                            self_name=ctx["self_name"], peer_name=ctx["peer_name"],
                            orig_peer=ctx["orig_peer"], pin_dates=ctx["pins"], custom_guidance=ctx["guide"],
                        )
                    if ins is None:
                        self._send_json(404, {"error": "尚未生成当前范围的 AI 精读内容，请先点击「开始全量精读」"})
                        return
                    self._send_json(200, {
                        "ok": True,
                        "insight": ins,
                        "summary": _ai_insight_summary(ins, cfg.model, ctx["total_messages"]),
                    })
                    return

                if path == "/api/share/ai/update":
                    edited = body.get("insight")
                    if not isinstance(edited, dict):
                        self._send_json(400, {"error": "缺少有效的 insight 编辑对象"})
                        return
                    ctx = _resolve_share_ai_cache_ctx(state, body)
                    cfg = ctx["cfg"]
                    existing = _load_ai_insight_any(
                        cfg,
                        talker=ctx["talker"], scope_label=ctx["scope_label"],
                        total_messages=ctx["total_messages"], last_ts=ctx["last_ts"],
                        self_name=ctx["self_name"], peer_name=ctx["peer_name"],
                        orig_peer=ctx["orig_peer"], pin_dates=ctx["pins"], custom_guidance=ctx["guide"],
                    )
                    jid = str(body.get("ai_job_id") or "").strip()
                    if existing is None and jid:
                        with state._lock:
                            job = state.ai_jobs.get(jid)
                            if job and isinstance(job.get("result"), dict):
                                existing = job["result"]
                    updated = normalize_edited_ai_insight(edited, existing=existing)
                    updated.setdefault("meta", {})["self_name"] = ctx["self_name"]
                    updated["meta"]["peer_name"] = ctx["peer_name"]
                    save_cached_ai_insight(ctx["ck"], updated)
                    save_cached_ai_insight(ctx["ck_sess"], updated)
                    summ = _ai_insight_summary(updated, cfg.model, ctx["total_messages"])
                    if jid:
                        with state._lock:
                            if jid in state.ai_jobs:
                                state.ai_jobs[jid]["result"] = updated
                                state.ai_jobs[jid]["summary"] = summ
                    state.log("已保存桌面端审阅修改后的画册回忆与彩蛋信内容")
                    self._send_json(200, {"ok": True, "insight": updated, "summary": summ})
                    return

                if path == "/api/share/ai/start":
                    cfg, key = get_ai_config(state.store)
                    if not cfg.is_ready(bool(key)):
                        self._send_json(400, {"error": "尚未配置 AI 引擎，请先在「设置 → AI 深度分析引擎」选择本机 agy CLI 或填写 API Key"})
                        return
                    s, msgs, name_map, year, recent_1y = _load_share_session_and_msgs(state, body)
                    base_payload = build_recap_payload(
                        s,
                        msgs,
                        name_map=name_map,
                        year=year,
                        theme=str(body.get("theme") or "nebula"),
                        self_name=str(body.get("self_name") or "我"),
                        peer_name=str(body.get("peer_name") or "").strip() or None,
                        subtitle=str(body.get("subtitle") or ""),
                    )
                    if recent_1y:
                        base_payload["scope_label"] = "近一年时光"
                    pins = parse_pin_dates(body.get("pin_dates"))
                    guide = str(body.get("custom_guidance") or "").strip()
                    ck = compute_ai_cache_key(
                        s.username,
                        str(base_payload["scope_label"]),
                        int(base_payload["total_messages"]),
                        int(base_payload["last_ts"]),
                        str(base_payload["self_name"]),
                        str(base_payload["peer_name"]),
                        cfg.model,
                        pin_dates=pins,
                        custom_guidance=guide,
                    )
                    force = bool(body.get("force", False))
                    jid = uuid.uuid4().hex[:12]

                    def _make_summary(ins: dict[str, Any]) -> dict[str, Any]:
                        return _ai_insight_summary(ins, cfg.model, len(msgs))

                    if not force:
                        cached = _load_ai_insight_any(
                            cfg,
                            talker=s.username, scope_label=str(base_payload["scope_label"]),
                            total_messages=int(base_payload["total_messages"]), last_ts=int(base_payload["last_ts"]),
                            self_name=str(base_payload["self_name"]), peer_name=str(base_payload["peer_name"]),
                            orig_peer=s.display_name or "", pin_dates=pins, custom_guidance=guide,
                        )
                        if cached:
                            with state._lock:
                                state.ai_jobs[jid] = {
                                    "status": "done",
                                    "percent": 100,
                                    "stage": "已命中本地深度分析缓存（0 秒就绪）",
                                    "error": "",
                                    "result": cached,
                                    "summary": _make_summary(cached),
                                }
                            self._send_json(200, {"ok": True, "job_id": jid, "cached": True})
                            return

                    with state._lock:
                        state.ai_jobs[jid] = {
                            "status": "running",
                            "percent": 5,
                            "stage": f"正在启动 {cfg.model}（{cfg.thinking_level} 思考）全量精读...",
                            "error": "",
                            "result": None,
                            "summary": None,
                        }

                    def _ai_worker() -> None:
                        try:
                            def _on_p(pct: int, msg: str) -> None:
                                with state._lock:
                                    if jid in state.ai_jobs:
                                        state.ai_jobs[jid]["percent"] = pct
                                        state.ai_jobs[jid]["stage"] = msg

                            ins = run_deep_ai_analysis(
                                msgs,
                                base_payload,
                                cfg=cfg,
                                api_key=key or "",
                                name_map=name_map,
                                pin_dates=pins,
                                custom_guidance=guide,
                                on_progress=_on_p,
                            )
                            ins.setdefault("meta", {})["self_name"] = str(base_payload["self_name"])
                            ins["meta"]["peer_name"] = str(base_payload["peer_name"])
                            save_cached_ai_insight(ck, ins)
                            save_cached_ai_insight(
                                compute_ai_session_fallback_key(s.username, str(base_payload["scope_label"]), cfg.model),
                                ins,
                            )
                            summ = _make_summary(ins)
                            with state._lock:
                                state.ai_jobs[jid].update({
                                    "status": "done",
                                    "percent": 100,
                                    "stage": f"全量精读完成（共 {summ['analyzed_messages']:,} 条，思考 {summ['thought_tokens']:,} tokens）",
                                    "result": ins,
                                    "summary": summ,
                                })
                            state.log(f"AI 深度精读完成：{cfg.model}，覆盖 {summ['analyzed_messages']} 条消息")
                        except Exception as exc:
                            with state._lock:
                                state.ai_jobs[jid].update({
                                    "status": "error",
                                    "error": str(exc),
                                    "stage": "AI 深度精读失败",
                                })
                            state.log(f"AI 深度精读失败: {exc}")

                    threading.Thread(target=_ai_worker, name=f"ai-recap-{jid}", daemon=True).start()
                    self._send_json(200, {"ok": True, "job_id": jid, "cached": False})
                    return

                if path == "/api/share/config":
                    ep = str(body.get("endpoint") or "").strip()
                    tok = str(body.get("admin_token") or "").strip()
                    if not ep:
                        self._send_json(400, {"error": "请填写分享服务地址"})
                        return
                    set_share_config(ep, tok, state.store)
                    cur_ep, cur_tok = get_share_config(state.store)
                    state.log(f"已更新加密分享服务配置: {cur_ep}")
                    self._send_json(200, {"ok": True, "configured": bool(cur_tok), "endpoint": cur_ep})
                    return

                if path == "/api/share/preview":
                    payload = _build_share_payload_from_body(state, body)
                    pid = _store_share_preview(state, payload)
                    p_url = f"/recap_player.html?preview_url=/api/share/preview/{pid}%3Ftoken%3D{state.auth_token}"
                    self._send_json(200, {
                        "ok": True,
                        "preview_id": pid,
                        "preview_url": p_url,
                        "summary": {
                            "total_messages": payload["total_messages"],
                            "active_days": payload["active_days"],
                            "scope_label": payload["scope_label"],
                            "peer_name": payload["peer_name"],
                        },
                    })
                    return

                if path == "/api/share/create":
                    ep, tok = get_share_config(state.store)
                    if not tok:
                        self._send_json(400, {"error": "尚未配置分享服务管理 Token，请先在设置或部署向导中完成配置"})
                        return
                    payload = _build_share_payload_from_body(state, body)
                    passcode = str(body.get("passcode") or "").strip()
                    ttl_seconds = int(body.get("ttl_seconds") if body.get("ttl_seconds") is not None else 7 * 86400)
                    theme = "film" if str(body.get("theme") or "nebula") == "film" else "nebula"
                    envelope, url_key = encrypt_recap_payload(payload, passcode=passcode, theme=theme)
                    share_id, full_url, expires_at = publish_encrypted_share(
                        envelope,
                        url_key,
                        ttl_seconds=ttl_seconds,
                        endpoint=ep,
                        admin_token=tok,
                    )
                    rec = ShareRecord(
                        share_id=share_id,
                        url=full_url,
                        title=f"{payload['peer_name']} · {payload['scope_label']}",
                        scope_label=payload["scope_label"],
                        theme=theme,
                        locked=bool(passcode),
                        created_at=int(time.time()),
                        expires_at=expires_at,
                        status="active",
                        endpoint=ep,
                    )
                    state.share_registry.add(rec)
                    qr_svg = generate_qr_svg(full_url)
                    state.log(f"已创建端到端加密年度报告分享链接（短码: {share_id}，暗号锁: {'开' if passcode else '关'}）")
                    self._send_json(200, {"ok": True, "record": rec.to_dict(), "qr_svg": qr_svg})
                    return

                if path == "/api/share/revoke":
                    sid = str(body.get("share_id") or "").strip()
                    if not sid:
                        self._send_json(400, {"error": "缺少 share_id"})
                        return
                    rec = state.share_registry.get(sid)
                    ep, tok = get_share_config(state.store)
                    target_ep = (rec.endpoint if rec and rec.endpoint else ep)
                    if not tok:
                        self._send_json(400, {"error": "尚未配置分享服务管理 Token"})
                        return
                    revoke_remote_share(sid, endpoint=target_ep, admin_token=tok)
                    state.share_registry.mark_revoked(sid)
                    state.log(f"已远程销毁加密分享链接（短码: {sid}）")
                    self._send_json(200, {"ok": True, "share_id": sid})
                    return

                if path == "/api/share/delete-record":
                    sid = str(body.get("share_id") or "").strip()
                    removed = state.share_registry.remove(sid)
                    self._send_json(200, {"ok": True, "removed": removed})
                    return

                if path == "/api/share/purge-inactive":
                    removed = state.share_registry.purge_inactive()
                    state.log(f"已清理 {removed} 条失效分享记录")
                    self._send_json(200, {"ok": True, "removed": removed})
                    return

                if path == "/api/open-url":
                    target_url = str(body.get("url") or "").strip()
                    if not target_url.startswith(("https://", "http://")):
                        self._send_json(400, {"error": "仅支持打开 http/https 链接"})
                        return
                    subprocess.Popen(["/usr/bin/open", target_url])
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/reveal":
                    target = Path(str(body.get("path") or "")).expanduser()
                    if target.exists():
                        subprocess.Popen(["/usr/bin/open", "-R", str(target)] if target.is_file() else ["/usr/bin/open", str(target)])
                        self._send_json(200, {"ok": True})
                    else:
                        self._send_json(404, {"error": "路径不存在"})
                    return

                self._send_json(404, {"error": "未知接口"})
            except (KeyImportError, KeychainError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

    return Handler


def run_server(
    *,
    port: int = 0,
    open_browser: bool = False,
    token: str | None = None,
    ready_file: str | None = None,
    parent_pid: int | None = None,
) -> int:
    auth_token = token or secrets.token_urlsafe(24)
    state = AppState(auth_token)
    server = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(state))
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/?token={auth_token}"
    ready_path = Path(ready_file) if ready_file else None
    if ready_path is not None:
        write_secure_text(
            ready_path,
            json.dumps({"url": url, "port": actual_port, "token": auth_token}),
        )
    print(f"WECHAT_EXPORT_READY {url}", flush=True)
    if open_browser:
        subprocess.Popen(["/usr/bin/open", url])

    stop_watch = threading.Event()
    if parent_pid is not None and parent_pid > 1:
        def _watch_parent() -> None:
            while not stop_watch.wait(1.0):
                dead = os.getppid() != parent_pid
                if not dead:
                    try:
                        os.kill(parent_pid, 0)
                    except ProcessLookupError:
                        dead = True
                    except PermissionError:
                        dead = False
                if dead:
                    try:
                        server.shutdown()
                    except Exception:
                        pass
                    return

        threading.Thread(target=_watch_parent, name="parent-watchdog", daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_watch.set()
        state.close()
        server.server_close()
        if ready_path is not None:
            try:
                ready_path.unlink(missing_ok=True)
            except OSError:
                pass
    return 0
