"""全量聊天记录 AI 深度精读与洞察引擎（支持 Gemini 3.1 Pro HIGH 思考 + OpenAI 兼容接口）。

核心能力：
1. 100% 全量无损精读 + 高光日原文定点直供：
   - 中短会话（≤ 32 万字）一次性整本送入 1M 上下文旗舰模型深度推理；
   - 超长会话（如 7 万+ 条 / 68 万字）走「按时间自然分段并行精读（Map，每段提炼 6-8 条）
     + 关键高光日原文定点直供切片 → 旗舰 HIGH 思考全局综合（Reduce）」，
     确保最热络日、最暖五天、四季高光、深夜未眠夜与刷屏日 100% 精准回填零稀释；
2. 强隐私与安全边界：
   - 送审前自动脱敏 wxid、手机号、身份证、银行卡与口令片段，仅使用自定义显示昵称；
   - AI 生成的专属艺术插画 SVG 经过严格 XML/标签/属性白名单净化（零 XSS、零脚本、零外链）；
   - 结果按 0600 权限缓存在 `~/.wechat-export/cache/ai_insights/`，支持桌面端可视化审阅编辑持久化；
3. 全景「我们」共同视角输出：
   - 年度主题长信、特别的事情、特别的话、心动瞬间、关系演变、给明年的小小约定；
   - 数据页事件回填（`data_stories`）、3 道「只有我们懂」互动默契问答（`memory_quiz`）、
     可点击拆封的隐藏彩蛋信封（`secret_envelope`）；
   - 真正的 Generative UI 规范（6 大视觉流派 + 5 套粒子引擎 + 4 套动效 + 8 色专属色板 +
     多版式布局变体 `layout_variants` + 定制安全矢量场景插画 `scene_svg`）。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from wechat_export.exporters import ensure_private_dir, write_secure_text
from wechat_export.keychain import KeychainError, KeychainStore, MacOSKeychainStore, default_config_dir
from wechat_export.models import Message
from wechat_export.tz import bj_dt

DEFAULT_AI_PROVIDER = "gemini"
DEFAULT_AI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_AI_MODEL = "gemini-3.1-pro-preview"
DEFAULT_AI_MAP_MODEL = "gemini-3.5-flash"
DEFAULT_THINKING_LEVEL = "HIGH"
DEFAULT_AGY_MODEL = "gemini-4-neon-high"
DEFAULT_AGY_MAP_MODEL = "gemini-4-hydrogen-medium"

_KC_AI_CONFIG = "__wxe_ai_config_json__"
_KC_AI_KEY = "__wxe_ai_api_key__"

# 脱敏正则：送给 AI 前自动抹除高敏感 PII，绝不泄露真实 wxid/手机号/身份证/银行卡
_RE_WXID = re.compile(r"\bwxid_[a-zA-Z0-9_-]{4,}\b")
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_IDCARD = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")
_RE_BANK = re.compile(r"(?<!\d)(?:62|4|5)\d{14,18}(?!\d)")
_RE_SECRET_KV = re.compile(r"(密码|口令|验证码|支付密码|token|secret)\s*[:：是为]?\s*[A-Za-z0-9!@#$%^&*._-]{4,32}", re.I)

# 单次直读字符上限（Gemini 3.1 Pro 支持 1M tokens；agy_cli 走命令行参数需远低于 macOS ARG_MAX）
_DIRECT_CHAR_LIMIT = 320_000
_CHUNK_CHAR_LIMIT = 175_000
_AGY_DIRECT_CHAR_LIMIT = 72_000
_AGY_CHUNK_CHAR_LIMIT = 68_000

# 全年重要节点自动侦测信号（覆盖重逢/表白/见面/节日/旅行/生病照顾/情绪和解等）
_RE_TURNING_SIGNALS = re.compile(
    r"(喜欢你|我爱你|在一起|纪念日|表白|心动|梦到你|好想你|第一次见面|接机|高铁站|机场|"
    r"生日快乐|新年快乐|跨年|除夕|情人节|七夕|中秋|国庆|看雪|看海|樱花|旅游|旅行|"
    r"对不起|原谅|和好|委屈|别生气|生病|发烧|吃药|照顾你|医院|礼物|惊喜|约定|拉钩|永远)"
)


def resolve_agy_binary() -> str | None:
    """定位本机 Antigravity CLI (`agy`) 可执行文件路径。"""
    found = shutil.which("agy")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


@dataclass(slots=True)
class AIConfig:
    provider: str = DEFAULT_AI_PROVIDER  # agy_cli | gemini | openai
    base_url: str = DEFAULT_AI_BASE_URL
    model: str = DEFAULT_AI_MODEL
    map_model: str = DEFAULT_AI_MAP_MODEL
    thinking_level: str = DEFAULT_THINKING_LEVEL  # LOW | MEDIUM | HIGH | XHIGH

    def is_ready(self, has_key: bool) -> bool:
        if self.provider == "agy_cli":
            return resolve_agy_binary() is not None
        return bool(has_key)

    def to_public_dict(self, has_key: bool) -> dict[str, Any]:
        agy_bin = resolve_agy_binary()
        return {
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "map_model": self.map_model,
            "thinking_level": self.thinking_level,
            "configured": self.is_ready(has_key),
            "agy_available": agy_bin is not None,
        }


def get_ai_config(store: KeychainStore | None = None) -> tuple[AIConfig, str | None]:
    kc = store or MacOSKeychainStore()
    cfg = AIConfig()
    api_key: str | None = None
    try:
        raw = kc.get_passphrase(_KC_AI_CONFIG)
        if raw:
            d = json.loads(raw)
            if isinstance(d, dict):
                cfg = AIConfig(
                    provider=str(d.get("provider") or DEFAULT_AI_PROVIDER),
                    base_url=str(d.get("base_url") or DEFAULT_AI_BASE_URL).rstrip("/"),
                    model=str(d.get("model") or DEFAULT_AI_MODEL),
                    map_model=str(d.get("map_model") or DEFAULT_AI_MAP_MODEL),
                    thinking_level=str(d.get("thinking_level") or DEFAULT_THINKING_LEVEL).upper(),
                )
    except Exception:
        pass
    try:
        api_key = kc.get_passphrase(_KC_AI_KEY)
    except KeychainError:
        api_key = None
    return cfg, (api_key.strip() if api_key else None)


def set_ai_config(
    cfg: AIConfig,
    api_key: str | None = None,
    store: KeychainStore | None = None,
) -> None:
    kc = store or MacOSKeychainStore()
    prov = cfg.provider if cfg.provider in ("agy_cli", "gemini", "openai") else "gemini"
    clean_base = cfg.base_url.strip().rstrip("/") or DEFAULT_AI_BASE_URL
    if prov != "agy_cli" and not clean_base.startswith(("https://", "http://")):
        raise ValueError("AI 服务地址必须以 https:// 或 http:// 开头")
    lvl = cfg.thinking_level.upper()
    if lvl not in ("LOW", "MEDIUM", "HIGH", "XHIGH"):
        lvl = DEFAULT_THINKING_LEVEL
    default_m = DEFAULT_AGY_MODEL if prov == "agy_cli" else DEFAULT_AI_MODEL
    default_mm = DEFAULT_AGY_MAP_MODEL if prov == "agy_cli" else DEFAULT_AI_MAP_MODEL
    norm = AIConfig(
        provider=prov,
        base_url=clean_base,
        model=cfg.model.strip() or default_m,
        map_model=cfg.map_model.strip() or default_mm,
        thinking_level=lvl,
    )
    kc.set_passphrase(_KC_AI_CONFIG, json.dumps(asdict(norm), ensure_ascii=False))
    if api_key is not None and api_key.strip():
        kc.set_passphrase(_KC_AI_KEY, api_key.strip())


def sanitize_text_for_ai(text: str) -> str:
    """脱敏高敏感 PII（wxid/手机号/身份证/银行卡/密码字段），同时完整保留情感与日常语义。"""
    if not text:
        return ""
    s = _RE_WXID.sub("[账号]", text)
    s = _RE_IDCARD.sub("[证件号]", s)
    s = _RE_BANK.sub("[卡号]", s)
    s = _RE_PHONE.sub("[手机号]", s)
    s = _RE_SECRET_KV.sub(r"\1:[已脱敏]", s)
    return s


# --- 严格白名单安全 SVG 净化器（彻底杜绝 XSS / 脚本 / 外部资源注入）---

_SVG_ALLOWED_TAGS = frozenset({
    "svg", "g", "path", "circle", "ellipse", "rect", "line",
    "polyline", "polygon", "defs", "linearGradient", "radialGradient", "stop",
})
_SVG_ALLOWED_ATTRS = frozenset({
    "viewBox", "preserveAspectRatio", "d", "cx", "cy", "r", "rx", "ry",
    "x", "y", "width", "height", "x1", "y1", "x2", "y2", "points",
    "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
    "stroke-dasharray", "opacity", "fill-opacity", "stroke-opacity",
    "offset", "stop-color", "stop-opacity", "gradientUnits", "id", "transform",
})
_RE_SAFE_PAINT = re.compile(
    r"^(?:none|currentColor|#[0-9a-fA-F]{3,8}|"
    r"rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)|"
    r"var\(--(?:accent|accent2|accent3|accent4|text|muted|self-col|other-col)\)|"
    r"url\(#(?:[a-zA-Z][a-zA-Z0-9_-]{0,31})\))$"
)
_RE_SAFE_ID = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")
_RE_SAFE_NUM = re.compile(r"^-?\d+(?:\.\d+)?%?$")
_RE_SAFE_PATH_D = re.compile(r"^[MmLlHhVvCcSsQqTtAaZz0-9.,\s+-]{1,1800}$")
_RE_SAFE_POINTS = re.compile(r"^[0-9.,\s+-]{1,800}$")
_RE_SAFE_DASH = re.compile(r"^[0-9.,\s]{1,80}$")
_RE_SAFE_TRANSFORM = re.compile(
    r"^(?:\s*(?:translate|rotate|scale|skewX|skewY)\(\s*-?\d+(?:\.\d+)?(?:\s*[, ]\s*-?\d+(?:\.\d+)?){0,2}\s*\)\s*){1,4}$"
)
_RE_SAFE_VIEWBOX = re.compile(r"^0\s+0\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)$")


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def sanitize_scene_svg(raw_svg: Any) -> str:
    """对 AI 生成的矢量意象装饰 SVG 做严格白名单 XML 净化。

    安全红线：
    - 拒绝 <!DOCTYPE / <!ENTITY / <script / <style / <foreignObject / on* / javascript: / data: / http(s)://；
    - 仅保留纯几何矢量元素与安全局部渐变；
    - 限制节点数量 ≤ 40、输出长度 ≤ 3200 字符；异常或空图元时返回空字符串。
    """
    if not isinstance(raw_svg, str):
        return ""
    s = raw_svg.strip()
    if not s or len(s) > 12_000:
        return ""
    low = s.lower()
    if "<!doctype" in low or "<!entity" in low or "javascript:" in low or "vbscript:" in low:
        return ""
    m = re.search(r"<svg[\s\S]*?</svg>", s, re.I)
    if not m:
        return ""
    svg_src = m.group(0)
    try:
        root = ET.fromstring(svg_src)
    except ET.ParseError:
        return ""
    if _strip_ns(root.tag) != "svg":
        return ""

    # 校验并规范 viewBox
    vb = str(root.attrib.get("viewBox") or "0 0 360 120").strip()
    vm = _RE_SAFE_VIEWBOX.match(vb)
    if vm:
        vw, vh = float(vm.group(1)), float(vm.group(2))
        if not (60 <= vw <= 640 and 40 <= vh <= 320):
            vb = "0 0 360 120"
    else:
        vb = "0 0 360 120"

    # 为局部渐变 id 加上安全命名空间前缀，避免与页面其它 SVG id 冲突
    id_prefix = "aisvg_"
    node_count = 0
    graphic_count = 0

    def _clean_elem(src: ET.Element, is_root: bool = False) -> ET.Element | None:
        nonlocal node_count, graphic_count
        tag = _strip_ns(src.tag)
        if tag not in _SVG_ALLOWED_TAGS:
            return None
        node_count += 1
        if node_count > 42:
            return None

        dst = ET.Element(tag)
        if is_root:
            dst.set("viewBox", vb)
            dst.set("preserveAspectRatio", "xMidYMid meet")
            dst.set("class", "ai-scene-svg")
            dst.set("aria-hidden", "true")
        else:
            if tag in ("path", "circle", "ellipse", "rect", "line", "polyline", "polygon"):
                graphic_count += 1
            for k, v in src.attrib.items():
                ak = _strip_ns(k)
                if ak not in _SVG_ALLOWED_ATTRS or ak.lower().startswith("on"):
                    continue
                val = str(v).strip()
                if not val or "javascript:" in val.lower() or "http:" in val.lower() or "https:" in val.lower():
                    continue
                if ak in ("fill", "stroke", "stop-color"):
                    if not _RE_SAFE_PAINT.match(val):
                        continue
                    if val.startswith("url(#"):
                        ref_id = val[5:-1]
                        val = f"url(#{id_prefix}{ref_id})"
                elif ak == "id":
                    if not _RE_SAFE_ID.match(val):
                        continue
                    val = f"{id_prefix}{val}"
                elif ak == "d":
                    if not _RE_SAFE_PATH_D.match(val):
                        continue
                elif ak == "points":
                    if not _RE_SAFE_POINTS.match(val):
                        continue
                elif ak == "stroke-dasharray":
                    if not _RE_SAFE_DASH.match(val):
                        continue
                elif ak == "transform":
                    if not _RE_SAFE_TRANSFORM.match(val):
                        continue
                elif ak in ("stroke-linecap", "stroke-linejoin"):
                    if val not in ("round", "butt", "square", "miter", "bevel"):
                        continue
                elif ak == "gradientUnits":
                    if val not in ("userSpaceOnUse", "objectBoundingBox"):
                        continue
                elif ak in ("cx", "cy", "r", "rx", "ry", "x", "y", "width", "height", "x1", "y1", "x2", "y2",
                            "stroke-width", "opacity", "fill-opacity", "stroke-opacity", "offset", "stop-opacity"):
                    if not _RE_SAFE_NUM.match(val):
                        continue
                else:
                    continue
                dst.set(ak, val)

        for child in list(src):
            cleaned = _clean_elem(child, is_root=False)
            if cleaned is not None:
                dst.append(cleaned)
        return dst

    clean_root = _clean_elem(root, is_root=True)
    if clean_root is None or graphic_count < 1:
        return ""
    out = ET.tostring(clean_root, encoding="unicode")
    if len(out) > 3200:
        return ""
    return out


def serialize_messages_compact(
    messages: Sequence[Message],
    *,
    is_group: bool,
    self_name: str,
    peer_name: str,
    name_map: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """将全量聊天记录按时间序列化为紧凑 `(YYYY-MM, line)` 列表，保留精确北京时间日期与全部有意义内容。"""
    names = name_map or {}
    sender_alias: dict[str, str] = {}
    alias_idx = 0
    rows: list[tuple[str, str]] = []
    last_day = ""

    for m in messages:
        if m.timestamp <= 0:
            continue
        if m.type_name in ("系统消息", "系统提醒"):
            continue
        dt = bj_dt(m.timestamp)
        day_s = dt.strftime("%Y-%m-%d")
        ym = day_s[:7]
        hm = dt.strftime("%H:%M")

        if m.is_sender:
            who = self_name
        elif not is_group:
            who = peer_name
        else:
            raw_u = m.sender_username or ""
            if raw_u in sender_alias:
                who = sender_alias[raw_u]
            else:
                mapped = (names.get(raw_u) or "").strip()
                if not mapped or mapped.startswith("wxid_"):
                    alias_idx += 1
                    mapped = f"群友{alias_idx}"
                sender_alias[raw_u] = mapped
                who = mapped

        if m.type_name == "文本":
            body = (m.content or "").strip()
        elif m.type_name == "引用回复":
            rep = (m.extra.get("reply") or m.content or "").strip()
            ref = (m.extra.get("ref_content") or "").strip()[:50]
            body = f"{rep}（回复：{ref}）" if ref else rep
        elif m.type_name in ("图片", "语音", "视频", "音视频通话", "红包", "转账", "拍一拍", "位置", "撤回"):
            body = f"[{m.type_name}]"
        elif m.type_name == "链接":
            title = (m.extra.get("title") or "").strip()[:45]
            body = f"[分享链接:{title}]" if title else "[链接]"
        elif m.type_name == "文件":
            fn = (m.extra.get("filename") or "").strip()[:40]
            body = f"[文件:{fn}]" if fn else "[文件]"
        elif m.type_name == "表情":
            continue
        else:
            body = (m.content or "").strip()[:80]

        body = sanitize_text_for_ai(body).replace("\n", " ").strip()
        if not body:
            continue
        if len(body) > 360:
            body = body[:358] + "…"

        if day_s != last_day:
            rows.append((ym, f"=== {day_s} ==="))
            last_day = day_s
        rows.append((ym, f"{hm} {who}: {body}"))

    return rows


def detect_turning_point_days(
    messages: Sequence[Message],
    *,
    max_days: int = 12,
) -> list[tuple[str, str]]:
    """自动扫描全量消息，侦测全年真正有分量的重要转折日（不依赖人工手填）。

    覆盖三类关键日期：
    1. 起点日 / 久别重逢破冰日（沉默 ≥ 5 天后恢复聊天的首日）；
    2. 情感与人生事件高浓度日（按月分散挑选信号密度最高的转折日，如表白/见面/节日/旅行/和解）；
    3. 各个活跃月份的峰值日（确保全年 12 个月不遗漏任何季节节点）。
    """
    day_msgs: dict[str, list[Message]] = {}
    for m in messages:
        if m.timestamp <= 0 or m.type_name in ("系统消息", "系统提醒"):
            continue
        ds = bj_dt(m.timestamp).strftime("%Y-%m-%d")
        day_msgs.setdefault(ds, []).append(m)
    if not day_msgs:
        return []

    sorted_days = sorted(day_msgs.keys())
    found: dict[str, str] = {}

    # 1. 起点日与沉默 >= 5 天后的重新联系破冰日
    found[sorted_days[0]] = "本段时光起点日"
    import datetime as _dt
    prev_d = _dt.date.fromisoformat(sorted_days[0])
    for ds in sorted_days[1:]:
        cur_d = _dt.date.fromisoformat(ds)
        gap_days = (cur_d - prev_d).days
        if gap_days >= 5 and len(day_msgs[ds]) >= 8:
            found.setdefault(ds, f"间隔{gap_days}天后重新热聊破冰日")
        prev_d = cur_d

    # 2. 情感与重要事件高浓度日（含凌晨深夜情感加权）
    day_scores: list[tuple[float, str, int]] = []
    for ds, ms in day_msgs.items():
        if len(ms) < 5:
            continue
        sig_hits = 0
        late_sig = 0
        for m in ms:
            if m.type_name not in ("文本", "引用回复"):
                continue
            txt = (m.extra.get("reply") if m.type_name == "引用回复" else m.content) or ""
            hits = len(_RE_TURNING_SIGNALS.findall(txt))
            if hits:
                sig_hits += min(hits, 3)
                hr = bj_dt(m.timestamp).hour
                if 0 <= hr < 5:
                    late_sig += 1
        if sig_hits >= 3:
            # 综合考虑绝对信号数与相对密度，再给予深夜真诚长谈适当加权
            score = sig_hits * 1.4 + late_sig * 2.0 + min(len(ms), 400) * 0.015
            day_scores.append((score, ds, sig_hits))

    day_scores.sort(reverse=True)
    month_quota: dict[str, int] = {}
    for _sc, ds, hits in day_scores:
        ym = ds[:7]
        if month_quota.get(ym, 0) >= 2:
            continue
        if ds not in found:
            found[ds] = f"全年重要情感/事件高光日(命中{hits}处)"
            month_quota[ym] = month_quota.get(ym, 0) + 1
        if len(found) >= max_days:
            break

    # 3. 补足尚未覆盖月份的当月峰值日（避免某个月完全没被照顾到）
    by_month: dict[str, tuple[int, str]] = {}
    for ds, ms in day_msgs.items():
        ym = ds[:7]
        if ym not in by_month or len(ms) > by_month[ym][0]:
            by_month[ym] = (len(ms), ds)
    for ym in sorted(by_month.keys()):
        if len(found) >= max_days + 4:
            break
        cnt, ds = by_month[ym]
        if cnt >= 20 and not any(k.startswith(ym) for k in found):
            found[ds] = f"{ym}当月最热络日({cnt}条)"

    return sorted(found.items())


def extract_highlight_day_snippets(
    rows: Sequence[tuple[str, str]],
    stats_payload: dict[str, Any],
    *,
    pin_dates: Sequence[str] | None = None,
    turning_days: Sequence[tuple[str, str]] | None = None,
    max_lines_per_day: int = 34,
    max_total_chars: int = 26_000,
) -> str:
    """定点提取统计高光日 + 全年自动侦测转折日 + 主人指定必含日期的脱敏对话原文切片。"""
    day_reasons: dict[str, list[str]] = {}
    pinned_set: set[str] = set()

    def _mark(date_str: Any, reason: str, *, pinned: bool = False) -> None:
        ds = str(date_str or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", ds):
            day_reasons.setdefault(ds, [])
            if reason not in day_reasons[ds]:
                day_reasons[ds].append(reason)
            if pinned:
                pinned_set.add(ds)

    for pd in (pin_dates or []):
        _mark(pd, "主人指定必含重要日期", pinned=True)
    for td_date, td_reason in (turning_days or []):
        _mark(td_date, td_reason)

    _mark(stats_payload.get("busiest_day"), f"单日最热络({stats_payload.get('busiest_day_count', 0)}句)")
    for idx, td in enumerate((stats_payload.get("top_days") or [])[:5], 1):
        if isinstance(td, dict):
            _mark(td.get("date"), f"最暖五天#{idx}({td.get('count', 0)}句)")
    _mark(stats_payload.get("latest_night_date"), f"最晚未眠夜({stats_payload.get('latest_night_time', '')})")
    _mark(stats_payload.get("max_burst_date"), f"一口气连发{stats_payload.get('max_burst_count', 0)}条")
    _mark(stats_payload.get("longest_message_date"), f"最长长文({stats_payload.get('longest_message_chars', 0)}字)")
    for ms in (stats_payload.get("milestones") or [])[:6]:
        if isinstance(ms, dict):
            _mark(ms.get("date"), f"第{ms.get('count', '')}句里程碑")

    # 每个季节的 peak_month 中挑最活跃一天，保证四季卡片回填有扎实事实
    heatmap = stats_payload.get("daily_heatmap") or {}
    if isinstance(heatmap, dict) and heatmap:
        for s_item in (stats_payload.get("seasons") or []):
            if not isinstance(s_item, dict):
                continue
            sn = str(s_item.get("name") or "")
            pm = str(s_item.get("peak_month") or "")
            if not pm:
                continue
            cand = [(d, int(c)) for d, c in heatmap.items() if str(d).startswith(pm)]
            if cand:
                best_d = max(cand, key=lambda kv: kv[1])[0]
                _mark(best_d, f"{sn}季高光日({pm})")

    if not day_reasons:
        return ""

    # 按日期归拢 rows
    by_day: dict[str, list[str]] = {}
    cur_day = ""
    for _, line in rows:
        if line.startswith("=== ") and line.endswith(" ==="):
            cur_day = line[4:-4].strip()
            continue
        if cur_day in day_reasons:
            by_day.setdefault(cur_day, []).append(line)

    blocks: list[str] = []
    used = 0
    # 优先排布主人指定的必含日期，确保绝不被总字数预算截断
    ordered_days = sorted(day_reasons.keys(), key=lambda x: (0 if x in pinned_set else 1, x))
    for d in ordered_days:
        lines = by_day.get(d) or []
        if not lines:
            continue
        is_pinned = d in pinned_set
        limit = max(max_lines_per_day, 72) if is_pinned else max_lines_per_day
        if len(lines) <= limit:
            picked = lines
        else:
            if is_pinned:
                # 必含日期：完整保留开场前 28 行 + 凌晨/中段代表行 + 结尾收束，避免漏掉开场或凌晨关键表白
                head_n = 28
                tail_n = 16
                mid_budget = max(12, limit - head_n - tail_n)
                mid_pool = lines[head_n : len(lines) - tail_n]
                step = max(1, len(mid_pool) // mid_budget)
                mid_picked = mid_pool[::step][:mid_budget]
                picked = lines[:head_n] + ["..."] + mid_picked + ["..."] + lines[-tail_n:]
            else:
                head_n = limit // 3
                mid_n = limit // 3
                tail_n = limit - head_n - mid_n
                mid_s = max(head_n, (len(lines) - mid_n) // 2)
                picked = lines[:head_n] + ["..."] + lines[mid_s : mid_s + mid_n] + ["..."] + lines[-tail_n:]
        reason_str = " / ".join(day_reasons[d])
        blk = f"### {d}（{reason_str}，当日共 {len(lines)} 条文本记录）\n" + "\n".join(picked)
        if not is_pinned and used + len(blk) > max_total_chars:
            continue
        blocks.append(blk)
        used += len(blk) + 2
    return "\n\n".join(blocks)


def partition_serialized_chunks(
    rows: Sequence[tuple[str, str]],
    chunk_char_limit: int = _CHUNK_CHAR_LIMIT,
) -> list[tuple[str, str]]:
    """按自然月份尽量聚合分块，保证 100% 消息无损覆盖且每块不超过上限。"""
    if not rows:
        return []
    chunks: list[tuple[str, str]] = []
    buf: list[str] = []
    cur_len = 0
    start_ym = rows[0][0]
    end_ym = rows[0][0]

    for ym, line in rows:
        add_len = len(line) + 1
        if buf and cur_len + add_len > chunk_char_limit:
            label = start_ym if start_ym == end_ym else f"{start_ym} ~ {end_ym}"
            chunks.append((label, "\n".join(buf)))
            buf = [line]
            cur_len = add_len
            start_ym = ym
            end_ym = ym
        else:
            if not buf:
                start_ym = ym
            buf.append(line)
            cur_len += add_len
            end_ym = ym

    if buf:
        label = start_ym if start_ym == end_ym else f"{start_ym} ~ {end_ym}"
        chunks.append((label, "\n".join(buf)))
    return chunks


# --- 底层模型调用（Gemini 原生思考 + OpenAI 兼容）---


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt).strip()
    try:
        val = json.loads(txt)
        if isinstance(val, dict):
            return val
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", txt)
    if m:
        val = json.loads(m.group(0))
        if isinstance(val, dict):
            return val
    raise ValueError("AI 返回结果不是合法 JSON 对象")


def _resolve_agy_model_name(model: str, thinking_level: str | None) -> tuple[str, str | None]:
    """解析 agy CLI 的模型与思考等级（若模型名已自带 -low/-medium/-high/-xhigh 后缀，自动避免与 --effort 冲突）。"""
    m = (model or DEFAULT_AGY_MODEL).strip()
    lvl = (thinking_level or "").strip().lower()
    suffixes = ("-low", "-medium", "-high", "-xhigh")
    if any(m.endswith(s) for s in suffixes):
        # 如果用户指定了不同 thinking_level 且是同系列模型（如 test 时指定 LOW），平滑映射对应后缀
        if lvl in ("low", "medium", "high", "xhigh"):
            for s in suffixes:
                if m.endswith(s):
                    base = m[: -len(s)]
                    # 仅对已知带全档位后缀的模型做切换
                    if base in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-helium", "claude-opus-5-5", "claude-sonnet-5-5"):
                        if not (base == "gemini-4-carbon" and lvl == "xhigh"):
                            return f"{base}-{lvl}", None
        return m, None
    return m, (lvl if lvl in ("low", "medium", "high", "xhigh") else None)


def _call_agy_cli_json(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    thinking_level: str | None = None,
    timeout: int = 300,
) -> tuple[dict[str, Any], dict[str, int]]:
    agy_bin = resolve_agy_binary()
    if not agy_bin:
        raise RuntimeError("未检测到本机 agy CLI（请确认已安装 Antigravity CLI 并在 ~/.local/bin/agy）")
    eff_model, eff_arg = _resolve_agy_model_name(model, thinking_level)
    combined = (
        "【硬性执行指令】不要调用任何外部工具、终端命令或文件读写工具；"
        "请直接基于下方给出的系统要求与数据内容，输出一个严格合法的 JSON 对象（不要加额外解释文字）。\n\n"
        f"【系统要求】\n{system_prompt}\n\n"
        f"【任务内容】\n{user_prompt}"
    )
    cmd = [
        agy_bin,
        "--model", eff_model,
        "--output-format", "json",
        "--disable-slash-commands",
        "--print-timeout", f"{max(30, int(timeout))}s",
    ]
    if eff_arg:
        cmd.extend(["--effort", eff_arg])
    cmd.append(f"-p={combined}")

    with tempfile.TemporaryDirectory(prefix="wxe_agy_") as empty_cwd:
        try:
            proc = subprocess.run(
                cmd,
                cwd=empty_cwd,
                capture_output=True,
                text=True,
                timeout=timeout + 20,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"本机 agy CLI（{eff_model}）推理超时（>{timeout}s）") from exc

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        err_s = (proc.stderr or "").strip()[:300]
        raise RuntimeError(f"本机 agy CLI 未返回内容（exit={proc.returncode}）: {err_s}")

    # agy --output-format json 返回单行 JSON envelope：{status, response, usage, error}
    env_obj: dict[str, Any] | None = None
    for line in reversed(raw_out.splitlines()):
        line_s = line.strip()
        if line_s.startswith("{") and line_s.endswith("}"):
            try:
                cand = json.loads(line_s)
                if isinstance(cand, dict) and ("response" in cand or "status" in cand):
                    env_obj = cand
                    break
            except json.JSONDecodeError:
                continue
    if env_obj is None:
        raise RuntimeError(f"无法解析本机 agy CLI 输出: {raw_out[:240]}")
    if str(env_obj.get("status") or "").upper() != "SUCCESS":
        err_msg = str(env_obj.get("error") or proc.stderr or "未知错误")[:300]
        raise RuntimeError(f"本机 agy CLI 调用失败 ({eff_model}): {err_msg}")

    resp_text = str(env_obj.get("response") or "")
    u_raw = env_obj.get("usage") or {}
    usage = {
        "prompt_tokens": int(u_raw.get("input_tokens") or 0),
        "output_tokens": int(u_raw.get("output_tokens") or 0),
        "thought_tokens": int(u_raw.get("thinking_tokens") or 0),
    }
    return _extract_json_object(resp_text), usage


def _call_llm_json(
    cfg: AIConfig,
    api_key: str,
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    thinking_level: str | None = None,
    timeout: int = 240,
) -> tuple[dict[str, Any], dict[str, int]]:
    if cfg.provider == "agy_cli":
        return _call_agy_cli_json(
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            thinking_level=thinking_level or cfg.thinking_level,
            timeout=timeout,
        )

    if cfg.provider == "openai":
        url = f"{cfg.base_url.rstrip('/')}/chat/completions"
        if not url.endswith("/v1/chat/completions") and "/v1/" not in url:
            url = f"{cfg.base_url.rstrip('/')}/v1/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.55,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "WeChatExport/0.2.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        usage_raw = data.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
            "output_tokens": int(usage_raw.get("completion_tokens") or 0),
            "thought_tokens": int((usage_raw.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0),
        }
        return _extract_json_object(content), usage

    # Google Gemini 原生 API（支持 1M 上下文 + thinkingConfig HIGH/MEDIUM）
    url = f"{cfg.base_url.rstrip('/')}/v1beta/models/{model}:generateContent?key={api_key}"
    gen_cfg: dict[str, Any] = {
        "responseMimeType": "application/json",
        "temperature": 0.62,
    }
    lvl = (thinking_level or cfg.thinking_level or "HIGH").upper()
    if "2.5" in model or "3." in model or "thinking" in model.lower():
        if "3." in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": lvl}
        else:
            budget = 16384 if lvl == "HIGH" else (8192 if lvl == "MEDIUM" else 2048)
            gen_cfg["thinkingConfig"] = {"thinkingBudget": budget}

    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_cfg,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "WeChatExport/0.2.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")[:300]
        raise RuntimeError(f"AI 接口请求失败 (HTTP {exc.code}): {err_body}") from exc

    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"AI 未返回有效内容: {json.dumps(data, ensure_ascii=False)[:200]}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text_parts = [p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought") and p.get("text")]
    final_text = "".join(text_parts) or "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    usage_raw = data.get("usageMetadata") or {}
    usage = {
        "prompt_tokens": int(usage_raw.get("promptTokenCount") or 0),
        "output_tokens": int(usage_raw.get("candidatesTokenCount") or 0),
        "thought_tokens": int(usage_raw.get("thoughtsTokenCount") or 0),
    }
    return _extract_json_object(final_text), usage


def test_ai_connection(cfg: AIConfig, api_key: str) -> dict[str, Any]:
    """快速验证配置的最强思考模型连通性。"""
    t0 = time.monotonic()
    res, usage = _call_llm_json(
        cfg,
        api_key,
        model=cfg.model,
        system_prompt="你是连接测试助手，只返回简洁 JSON。",
        user_prompt='请返回 {"ok": true, "greeting": "ready"}',
        thinking_level="LOW",
        timeout=35,
    )
    return {
        "ok": bool(res.get("ok", True)),
        "model": cfg.model,
        "elapsed_ms": round((time.monotonic() - t0) * 1000),
        "thought_tokens": usage.get("thought_tokens", 0),
    }


# --- 提示词设计（「我们」共同第一人称视角 + 数据故事回填 + 互动默契彩蛋 + Generative UI）---


_MAP_SYSTEM_PROMPT = """你正在替一段真实微信对话里的两位主角（或群友们）整理「我们自己的年度记忆手账」。
请完整通读这段聊天记录切片，以当事人「我们」共同回忆的细腻视角，记录所有真实发生过的特别事情、动人或俏皮原话、心动/温暖/好笑瞬间、专属小梗（可用于默契小问答），以及这一阶段我们在相处中曾遇到过的小磕绊或小遗憾。

硬性原则：
1. 100% 忠于聊天原文，保留精确北京时间日期（YYYY-MM-DD）与说话人，严禁虚构；
2. 严禁第三方旁观评判口吻（禁用“你们的关系”“折射出”“给予了安全感”等局外人评语），全部以“我们”一起回忆的温柔自然口吻书写；
3. 严禁泄露任何账号ID、手机号、证件号或密码；
4. 只输出合法 JSON，不输出多余说明。"""

_FINAL_SYSTEM_PROMPT = """你正在替一段真实微信对话里的当事人，安静、真诚地整理一本专属于「我们」的年度时光记忆画册，同时作为视觉设计师定制画册的色板、版式与极简矢量装饰画。

绝对铁律（严禁违背）：
1. **真诚、温柔、像真人在说话（彻底消灭 AI 味与夸张腔）**：
   - 每一句话都要自然、朴素、克制、有温度，就像夜深安静时亲手写在纸上给对方看的话；
   - ❌ **严格禁用所有浮夸或模板味 AI 套话**：严禁写「把这一年的 XX,XXX 条消息翻了一遍」「最打动我的并不是…而是…」「认真看见细微处」「给予了安全感」「折射出」「双向奔赴」「灵魂同频」「作为观察者」「数据告诉我们」等假大空套话；
   - ❌ **严禁替当事人脑补肉麻心理独白**（不要编造“眼眶瞬间红了”“心里一阵酸楚”“最深情的誓言”）；
   - ✅ **正确示范**：平实提起真实发生过的小事与细节，语气轻柔真诚，留有呼吸感。
2. **数据页与真实故事融合 (`data_stories`)**：结合【关键日期原文直供切片】，用 10~32 字平实温柔的一句还原最热络那天、最暖五天、四季高光、最晚未眠夜、连发日与里程碑发生了什么；语境不足宁可留空，绝不编造。
3. **「特别的话」只摘录原话，绝不附带任何副文案**：`special_quotes` 仅保留真实原话、说话人与精确日期，严禁加任何读后感或注释。
4. **「给来年的小小约定 (`deep_insights`)」必须真诚丰满、有细节、拒绝干瘪标题党**：
   - 结合统计数据与真实聊天里出现过的熬夜、疲惫、没好好吃饭、隔屏误解或憋着心事等真实相处瞬间，写 3~4 条真正打动人的小小约定；
   - 每条必须同时包含：**温柔自然的 `title`（不要像论文或鸡汤标题）** + **65~115 字真诚细腻的 `story` 正文**（自然回忆起过去一年真实的小细节，再温柔写下明年想一起慢慢调整的小约定，不要分点说教，也绝不允许 `story` 为空！）。
5. **「写给来年的我们 (`editorial_letter`)」**：像一封亲手写下的温柔手写信，自然提起这一年一起走过的季节与日常细节，对来年寄予平实温暖的期待——绝不要开头炫耀“翻遍了几万条消息”！
6. **「只有我们懂」互动彩蛋 (`memory_quiz` + `secret_envelope`)**：3 道轻松真实的默契选择题 + 1 封真诚克制的末尾彩蛋信。
7. **Generative UI (`ai_design`)**：挑选最契合的流派、粒子、动效、8 色色板、版式变体 `layout_variants`，并用纯几何 SVG（`viewBox="0 0 360 120"`，仅用 `<path>/<circle>/<ellipse>/<line>/<rect>/<polygon>/<defs>/<linearGradient>/<stop>`，10~20 个优雅图元）原创一幅呼应对话意象的极简矢量装饰图 `scene_svg`。
8. 只输出一个严格合法的 JSON 对象。"""

_FINAL_SCHEMA_DESC = """必须严格返回以下 JSON 结构（全部简体中文，真诚温柔、像真人写的话，严禁浮夸套话与第三方评判腔）：
{
  "theme_title": "4-8字温柔清澈的年度主题名（如：四季与晚风）",
  "theme_tagline": "一句话副标题（14-24字，平实温柔有画面感）",
  "editorial_letter": "150-230字写给来年我们的真诚手写信，自然串联真实发生过的细节与对来年的温柔期许，分2-3段用\\n分隔（严禁写“翻了一遍XX条消息”等夸张话术）",
  "data_stories": {
    "busiest_day_story": "20-58字平实温柔还原聊得最热络那天（busiest_day）我们在聊什么",
    "top_day_notes": {
      "YYYY-MM-DD": "10-24字简短还原最暖五天中这一天发生的小事（覆盖提供的 top_days 日期）"
    },
    "season_notes": {
      "春": "10-24字这个春天最难忘的小事",
      "夏": "10-24字这个夏天最难忘的小事",
      "秋": "10-24字这个秋天最难忘的小事",
      "冬": "10-24字这个冬天最难忘的小事"
    },
    "latest_night_note": "12-38字最晚未眠那晚我们在聊什么",
    "max_burst_note": "12-38字连续发很多条那天在分享什么",
    "milestone_notes": {
      "1": "10-22字第1句那天发生的事",
      "1000": "10-22字对应里程碑那天的回忆注脚"
    }
  },
  "special_events": [],
  "special_quotes": [
    {
      "date": "YYYY-MM-DD",
      "speaker": "说话人显示名",
      "quote": "12-75字真实聊天原话摘录（忠实保留原文，不加任何副文案）"
    }
  ],
  "special_moments": [
    {
      "date": "YYYY-MM-DD",
      "title": "6-12字朴素温柔的瞬间标题",
      "scene": "45-85字平实还原有画面感的互动片段，不肉麻、不脑补心理戏",
      "vibe": "2-4字标签"
    }
  ],
  "relationship_evolution": {
    "summary": "40-72字温柔平实概括这一年一路走来的心境变化",
    "phases": [
      {
        "period": "时期标签（如：2025年冬 · 渐渐靠近）",
        "desc": "30-54字描述那段时间我们的相处模样"
      }
    ]
  },
  "deep_insights": [
    {
      "title": "8-14字温柔自然的小约定标题（如：早点互道晚安，少熬到凌晨）",
      "story": "65-115字必填！真诚细腻的一段真心话：先温和提起过去一年真实出现过的小细节（结合聊天事实或作息），再自然写下明年想一起慢慢做到的小约定（不要分点说教，不要空泛口号）"
    }
  ],
  "memory_quiz": [
    {
      "date": "YYYY-MM-DD",
      "question": "14-34字只有我们懂的轻松默契小问题",
      "options": ["选项A（4-18字）", "选项B（4-18字）", "选项C（4-18字）"],
      "answer_index": 0,
      "reveal_note": "20-50字揭晓答案后的真实温暖回忆"
    }
  ],
  "secret_envelope": {
    "title": "8-14字信封小标题（如：留给翻到这里的你）",
    "body": "80-150字真诚克制的手写风彩蛋寄语，分1-2段用\\n分隔",
    "sign": "落款（如：永远站在你这边的我）"
  },
  "ai_design": {
    "archetype": "从 celestial | editorial | botanical | sunset_film | ocean_mist | polaroid_warm 中选最契合的一套",
    "particle_scene": "从 constellation | petals | fireflies | bokeh_rain | aurora_ribbons 中选最契合的一套",
    "motion_style": "从 cinematic | bloom | silk | editorial 中选一套",
    "is_light": false,
    "palette": {
      "bg_a": "#0d1022",
      "bg_b": "#1d1636",
      "bg_c": "#261529",
      "accent": "#fb7185",
      "accent2": "#c084fc",
      "accent3": "#38bdf8",
      "self_color": "#fb7185",
      "other_color": "#38bdf8"
    },
    "layout_variants": {
      "cover": "从 center_orb | editorial_poster | polaroid_hero 中选一套",
      "letter": "从 stationery | magazine_dropcap | envelope_fold 中选一套",
      "events": "从 timeline_rail | film_strip | stagger_cards 中选一套",
      "quotes": "从 polaroid_stack | chat_bubbles | literary_cards 中选一套"
    },
    "scene_svg": "<svg viewBox=\"0 0 360 120\" xmlns=\"http://www.w3.org/2000/svg\">...10到20个纯几何矢量元素组成的优雅意象装饰图...</svg>",
    "design_note": "16-30字简短说明",
    "chapter_whispers": {
      "time": "16-34字给“相伴日夜”页的一句平实温柔的话",
      "star": "16-34字给“日常星河”页的一句平实温柔的话",
      "clock": "16-34字给“陪伴节律”页的一句平实温柔的话",
      "finale": "16-34字印在终章明信片上的一句真诚温柔寄语"
    }
  }
}
数量要求：special_quotes 8-10 条（覆盖全年不同阶段并按时间顺序排列）；special_moments 6-8 条（覆盖全年不同月份的重要真实瞬间，纪实克制不肉麻）；relationship_evolution.phases 6-8 条（完整按时间轴串联整年所有关键转折与重要节点，绝不遗漏）；deep_insights 4 条（每条 story 必须 65-115 字，严禁留空）；memory_quiz 3 道（只挑轻松有趣的共同经历/日常小梗，严禁拿日期或纪念日考对方记不记得）。"""


def _compact_stats_brief(stats_payload: dict[str, Any]) -> str:
    ms = stats_payload.get("media_summary") or {}
    return json.dumps({
        "category": stats_payload.get("category"),
        "scope_label": stats_payload.get("scope_label"),
        "self_name": stats_payload.get("self_name"),
        "peer_name": stats_payload.get("peer_name"),
        "total_messages": stats_payload.get("total_messages"),
        "total_chars": stats_payload.get("total_chars"),
        "span_days": stats_payload.get("span_days"),
        "active_days": stats_payload.get("active_days"),
        "active_rate": stats_payload.get("active_rate"),
        "longest_streak_days": stats_payload.get("longest_streak_days"),
        "streak_range": stats_payload.get("streak_range"),
        "busiest_day": stats_payload.get("busiest_day"),
        "busiest_day_count": stats_payload.get("busiest_day_count"),
        "top_days": stats_payload.get("top_days"),
        "seasons": stats_payload.get("seasons"),
        "milestones": stats_payload.get("milestones"),
        "busiest_hour": stats_payload.get("busiest_hour"),
        "late_night_count": stats_payload.get("late_night_count"),
        "late_night_ratio": stats_payload.get("late_night_ratio"),
        "latest_night_date": stats_payload.get("latest_night_date"),
        "latest_night_time": stats_payload.get("latest_night_time"),
        "sent_count": stats_payload.get("sent_count"),
        "received_count": stats_payload.get("received_count"),
        "initiator_self": stats_payload.get("initiator_self"),
        "initiator_other": stats_payload.get("initiator_other"),
        "median_reply_seconds": stats_payload.get("median_reply_seconds"),
        "avg_reply_seconds": stats_payload.get("avg_reply_seconds"),
        "fast_reply_rate": stats_payload.get("fast_reply_rate"),
        "sync_score": stats_payload.get("sync_score"),
        "longest_silence_hours": stats_payload.get("longest_silence_hours"),
        "max_burst_count": stats_payload.get("max_burst_count"),
        "max_burst_who": stats_payload.get("max_burst_who"),
        "max_burst_date": stats_payload.get("max_burst_date"),
        "longest_message_chars": stats_payload.get("longest_message_chars"),
        "longest_message_date": stats_payload.get("longest_message_date"),
        "good_morning_count": stats_payload.get("good_morning_count"),
        "good_night_count": stats_payload.get("good_night_count"),
        "laugh_self": stats_payload.get("laugh_self"),
        "laugh_other": stats_payload.get("laugh_other"),
        "media_summary": ms,
        "monthly_counts": stats_payload.get("monthly_counts"),
        "top_words": [x.get("word") for x in (stats_payload.get("top_words") or [])[:12]],
        "shared_words": [x.get("word") for x in (stats_payload.get("shared_words") or [])[:8]],
    }, ensure_ascii=False)


_RE_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_VALID_ARCHETYPES = frozenset({"celestial", "editorial", "botanical", "sunset_film", "ocean_mist", "polaroid_warm"})
_VALID_PARTICLES = frozenset({"constellation", "petals", "fireflies", "bokeh_rain", "aurora_ribbons"})
_VALID_MOTIONS = frozenset({"cinematic", "bloom", "silk", "editorial"})
_VALID_LAYOUTS = {
    "cover": frozenset({"center_orb", "editorial_poster", "polaroid_hero"}),
    "letter": frozenset({"stationery", "magazine_dropcap", "envelope_fold"}),
    "events": frozenset({"timeline_rail", "film_strip", "stagger_cards"}),
    "quotes": frozenset({"polaroid_stack", "chat_bubbles", "literary_cards"}),
}


def _safe_hex(val: Any, fallback: str) -> str:
    s = str(val or "").strip()
    return s if _RE_HEX_COLOR.match(s) else fallback


def _normalize_ai_design(raw_design: Any) -> dict[str, Any]:
    d = raw_design if isinstance(raw_design, dict) else {}
    arch = str(d.get("archetype") or "celestial").strip().lower()
    if arch not in _VALID_ARCHETYPES:
        arch = "celestial"
    part = str(d.get("particle_scene") or "constellation").strip().lower()
    if part not in _VALID_PARTICLES:
        part = "constellation"
    mot = str(d.get("motion_style") or "cinematic").strip().lower()
    if mot not in _VALID_MOTIONS:
        mot = "cinematic"
    is_light = bool(d.get("is_light", arch in ("editorial", "botanical", "polaroid_warm")))
    pal_raw = d.get("palette") if isinstance(d.get("palette"), dict) else {}
    if is_light:
        defaults = ("#fdf7ee", "#f6ead9", "#eedfd2", "#c84f40", "#2a7e75", "#d9822b", "#c84f40", "#2a7e75")
    else:
        defaults = ("#0b0d20", "#1c1535", "#28152c", "#fb7185", "#c084fc", "#38bdf8", "#fb7185", "#38bdf8")
    palette = {
        "bg_a": _safe_hex(pal_raw.get("bg_a"), defaults[0]),
        "bg_b": _safe_hex(pal_raw.get("bg_b"), defaults[1]),
        "bg_c": _safe_hex(pal_raw.get("bg_c"), defaults[2]),
        "accent": _safe_hex(pal_raw.get("accent"), defaults[3]),
        "accent2": _safe_hex(pal_raw.get("accent2"), defaults[4]),
        "accent3": _safe_hex(pal_raw.get("accent3"), defaults[5]),
        "self_color": _safe_hex(pal_raw.get("self_color"), defaults[6]),
        "other_color": _safe_hex(pal_raw.get("other_color"), defaults[7]),
    }

    lv_raw = d.get("layout_variants") if isinstance(d.get("layout_variants"), dict) else {}
    lv_defaults = {"cover": "center_orb", "letter": "stationery", "events": "timeline_rail", "quotes": "polaroid_stack"}
    layout_variants: dict[str, str] = {}
    for k, allowed in _VALID_LAYOUTS.items():
        val = str(lv_raw.get(k) or lv_defaults[k]).strip().lower()
        layout_variants[k] = val if val in allowed else lv_defaults[k]

    wh_raw = d.get("chapter_whispers") if isinstance(d.get("chapter_whispers"), dict) else {}
    whispers = {
        k: sanitize_text_for_ai(str(wh_raw.get(k) or "").strip())
        for k in ("time", "star", "clock", "finale")
        if str(wh_raw.get(k) or "").strip()
    }
    return {
        "archetype": arch,
        "particle_scene": part,
        "motion_style": mot,
        "is_light": is_light,
        "palette": palette,
        "layout_variants": layout_variants,
        "scene_svg": sanitize_scene_svg(d.get("scene_svg")),
        "design_note": sanitize_text_for_ai(str(d.get("design_note") or "").strip()),
        "chapter_whispers": whispers,
    }


def _normalize_data_stories(raw_ds: Any) -> dict[str, Any]:
    ds = raw_ds if isinstance(raw_ds, dict) else {}
    top_day_notes: dict[str, str] = {}
    if isinstance(ds.get("top_day_notes"), dict):
        for k, v in ds["top_day_notes"].items():
            ks = str(k or "").strip()[:16]
            vs = sanitize_text_for_ai(str(v or "").strip())[:90]
            if ks and vs:
                top_day_notes[ks] = vs
    season_notes: dict[str, str] = {}
    if isinstance(ds.get("season_notes"), dict):
        for sn in ("春", "夏", "秋", "冬"):
            vs = sanitize_text_for_ai(str(ds["season_notes"].get(sn) or "").strip())[:80]
            if vs:
                season_notes[sn] = vs
    milestone_notes: dict[str, str] = {}
    if isinstance(ds.get("milestone_notes"), dict):
        for k, v in ds["milestone_notes"].items():
            ks = str(k or "").strip()[:16]
            vs = sanitize_text_for_ai(str(v or "").strip())[:70]
            if ks and vs:
                milestone_notes[ks] = vs
    return {
        "busiest_day_story": sanitize_text_for_ai(str(ds.get("busiest_day_story") or "").strip())[:160],
        "top_day_notes": top_day_notes,
        "season_notes": season_notes,
        "latest_night_note": sanitize_text_for_ai(str(ds.get("latest_night_note") or "").strip())[:120],
        "max_burst_note": sanitize_text_for_ai(str(ds.get("max_burst_note") or "").strip())[:120],
        "milestone_notes": milestone_notes,
    }


def _normalize_memory_quiz(raw_quiz: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw_quiz, list):
        return out
    for item in raw_quiz:
        if not isinstance(item, dict):
            continue
        q = sanitize_text_for_ai(str(item.get("question") or "").strip())[:120]
        opts_raw = item.get("options") if isinstance(item.get("options"), list) else []
        opts = [sanitize_text_for_ai(str(o or "").strip())[:60] for o in opts_raw if str(o or "").strip()][:4]
        if not q or len(opts) < 2:
            continue
        try:
            ans = int(item.get("answer_index", 0))
        except (TypeError, ValueError):
            ans = 0
        if ans < 0 or ans >= len(opts):
            ans = 0
        out.append({
            "date": sanitize_text_for_ai(str(item.get("date") or "").strip())[:16],
            "question": q,
            "options": opts,
            "answer_index": ans,
            "reveal_note": sanitize_text_for_ai(str(item.get("reveal_note") or "").strip())[:160],
        })
        if len(out) >= 4:
            break
    return out


def _normalize_secret_envelope(raw_env: Any) -> dict[str, str]:
    ev = raw_env if isinstance(raw_env, dict) else {}
    title = sanitize_text_for_ai(str(ev.get("title") or "").strip())[:48]
    body = sanitize_text_for_ai(str(ev.get("body") or "").strip())[:600]
    sign = sanitize_text_for_ai(str(ev.get("sign") or "").strip())[:48]
    if not body:
        return {"title": "", "body": "", "sign": ""}
    return {
        "title": title or "拆开这封藏在画册末尾的信",
        "body": body,
        "sign": sign,
    }


def _normalize_ai_result(
    raw: dict[str, Any],
    *,
    model: str,
    total_msgs: int,
    total_chars: int,
    chunks_count: int,
    thought_tokens: int,
) -> dict[str, Any]:
    def _clean_list(key: str, fields: tuple[str, ...], limit: int) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for item in (raw.get(key) or []):
            if not isinstance(item, dict):
                continue
            row = {f: sanitize_text_for_ai(str(item.get(f) or "").strip()) for f in fields}
            if any(row.values()):
                out.append(row)
            if len(out) >= limit:
                break
        return out

    evo_raw = raw.get("relationship_evolution") if isinstance(raw.get("relationship_evolution"), dict) else {}
    phases: list[dict[str, str]] = []
    for p in (evo_raw.get("phases") or []):
        if isinstance(p, dict):
            per = sanitize_text_for_ai(str(p.get("period") or "").strip())
            desc = sanitize_text_for_ai(str(p.get("desc") or "").strip())
            if per and desc:
                phases.append({"period": per, "desc": desc})
        if len(phases) >= 8:
            break

    def _clean_promises(items: Any) -> list[dict[str, str]]:
        """兼容 story/content/desc/detail/promise 与旧三段式字段，确保每条小小约定都有丰满真诚的正文。"""
        out: list[dict[str, str]] = []
        for item in (items or []):
            if not isinstance(item, dict):
                continue
            title = sanitize_text_for_ai(str(item.get("title") or item.get("heading") or "").strip())
            story = ""
            for k in ("story", "content", "body", "detail", "desc", "description", "promise", "note", "text"):
                val = sanitize_text_for_ai(str(item.get(k) or "").strip())
                if val:
                    story = val
                    break
            ev = sanitize_text_for_ai(str(item.get("evidence") or "").strip())
            rc = sanitize_text_for_ai(str(item.get("root_cause") or "").strip())
            ga = sanitize_text_for_ai(str(item.get("gentle_advice") or item.get("advice") or "").strip())
            if not story:
                parts = [p for p in (ev, rc, ga) if p]
                story = " ".join(parts)
            if not title and not story:
                continue
            row: dict[str, str] = {"title": title, "story": story}
            if ev:
                row["evidence"] = ev
            if rc:
                row["root_cause"] = rc
            if ga:
                row["gentle_advice"] = ga
            out.append(row)
            if len(out) >= 6:
                break
        return out

    return {
        "theme_title": sanitize_text_for_ai(str(raw.get("theme_title") or "四季与晚风").strip()),
        "theme_tagline": sanitize_text_for_ai(str(raw.get("theme_tagline") or "把这一年一起走过的日子，轻轻折进纸里。").strip()),
        "editorial_letter": sanitize_text_for_ai(str(raw.get("editorial_letter") or "").strip()),
        "data_stories": _normalize_data_stories(raw.get("data_stories")),
        "special_events": _clean_list("special_events", ("date", "title", "story", "emotion_tag"), 8),
        "special_quotes": _clean_list("special_quotes", ("date", "speaker", "quote"), 10),
        "special_moments": _clean_list("special_moments", ("date", "title", "scene", "vibe"), 8),
        "relationship_evolution": {
            "summary": sanitize_text_for_ai(str(evo_raw.get("summary") or "").strip()),
            "phases": phases,
        },
        "deep_insights": _clean_promises(raw.get("deep_insights")),
        "memory_quiz": _normalize_memory_quiz(raw.get("memory_quiz")),
        "secret_envelope": _normalize_secret_envelope(raw.get("secret_envelope")),
        "ai_design": _normalize_ai_design(raw.get("ai_design")),
        "meta": {
            "model": model,
            "analyzed_messages": total_msgs,
            "analyzed_chars": total_chars,
            "chunks": chunks_count,
            "thought_tokens": thought_tokens,
            "generated_at": int(time.time()),
            "edited_by_user": False,
        },
    }


def normalize_edited_ai_insight(
    edited: dict[str, Any],
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对用户在桌面端可视化编辑器中审阅修改后的 AI 内容做二次安全校验与脱敏，并保留元信息。"""
    base_meta = dict((existing or {}).get("meta") or {})
    merged = dict(existing or {})
    for k in (
        "theme_title", "theme_tagline", "editorial_letter", "data_stories",
        "special_events", "special_quotes", "special_moments",
        "relationship_evolution", "deep_insights", "memory_quiz",
        "secret_envelope", "ai_design",
    ):
        if k in edited:
            merged[k] = edited[k]

    norm = _normalize_ai_result(
        merged,
        model=str(base_meta.get("model") or DEFAULT_AI_MODEL),
        total_msgs=int(base_meta.get("analyzed_messages") or 0),
        total_chars=int(base_meta.get("analyzed_chars") or 0),
        chunks_count=int(base_meta.get("chunks") or 1),
        thought_tokens=int(base_meta.get("thought_tokens") or 0),
    )
    norm["meta"]["generated_at"] = int(base_meta.get("generated_at") or time.time())
    norm["meta"]["edited_by_user"] = True
    norm["meta"]["edited_at"] = int(time.time())
    return norm


# --- 0600 权限本地缓存 ---


def _ai_cache_path(cache_key: str) -> Path:
    d = default_config_dir() / "cache" / "ai_insights"
    ensure_private_dir(d)
    h = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:24]
    return d / f"insight_{h}.json"


def parse_pin_dates(raw: Any) -> list[str]:
    """解析用户输入的特别日期（支持列表或逗号/空格分隔字符串，规范化为 YYYY-MM-DD 去重列表）。"""
    if isinstance(raw, str):
        parts = re.split(r"[,，;\s]+", raw.strip())
    elif isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw]
    else:
        return []
    out: list[str] = []
    for p in parts:
        clean = p.replace("/", "-").replace(".", "-")
        if re.match(r"^\d{4}-\d{2}-\d{2}$", clean) and clean not in out:
            out.append(clean)
        if len(out) >= 8:
            break
    return out


def compute_ai_cache_key(
    talker: str,
    scope_label: str,
    total_messages: int,
    last_ts: int,
    self_name: str,
    peer_name: str,
    model: str,
    *,
    pin_dates: Sequence[str] | None = None,
    custom_guidance: str = "",
) -> str:
    base = f"v4_sincere|{talker}|{scope_label}|{total_messages}|{last_ts}|{self_name}|{peer_name}|{model}"
    pins = parse_pin_dates(pin_dates)
    guide = (custom_guidance or "").strip()
    if pins or guide:
        extra_h = hashlib.sha256(f"{','.join(pins)}|{guide}".encode("utf-8")).hexdigest()[:10]
        return f"{base}|pin:{extra_h}"
    return base


def compute_ai_session_fallback_key(talker: str, scope_label: str, model: str) -> str:
    """稳定会话级回退键：用户微调显示昵称（如 我→老公、备注→宝宝）时仍能 0 秒命中已完成的整年精读缓存。"""
    return f"v4_session|{talker}|{scope_label}|{model}"


def relabel_ai_insight_speakers(
    insight: dict[str, Any],
    *,
    self_name: str,
    peer_name: str,
    orig_self: str = "我",
    orig_peer: str = "",
) -> dict[str, Any]:
    """当用户微调显示昵称命中稳定会话缓存时，优雅同步原话署名，不破坏缓存原文件。"""
    if not isinstance(insight, dict):
        return insight
    meta = insight.get("meta") or {}
    base_self = str(meta.get("self_name") or orig_self or "我").strip()
    base_peer = str(meta.get("peer_name") or orig_peer or "").strip()
    if self_name == base_self and (not base_peer or peer_name == base_peer):
        return insight
    out = json.loads(json.dumps(insight, ensure_ascii=False))
    for q in (out.get("special_quotes") or []):
        if not isinstance(q, dict):
            continue
        sp = str(q.get("speaker") or "").strip()
        if sp in (base_self, "我"):
            q["speaker"] = self_name
        elif base_peer and sp == base_peer:
            q["speaker"] = peer_name
    return out


def load_cached_ai_insight(cache_key: str) -> dict[str, Any] | None:
    p = _ai_cache_path(cache_key)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("editorial_letter"):
            return data
    except Exception:
        pass
    return None


def save_cached_ai_insight(cache_key: str, insight: dict[str, Any]) -> None:
    p = _ai_cache_path(cache_key)
    write_secure_text(p, json.dumps(insight, ensure_ascii=False, indent=2))


# --- 核心全量深度精读入口 ---


def run_deep_ai_analysis(
    messages: Sequence[Message],
    stats_payload: dict[str, Any],
    *,
    cfg: AIConfig,
    api_key: str,
    name_map: dict[str, str] | None = None,
    pin_dates: Sequence[str] | None = None,
    custom_guidance: str = "",
    on_progress: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """执行 100% 全量聊天记录深度 AI 精读（直读或并行 Map-Reduce + 高光日与必含日期原文直供 + HIGH 思考终审）。"""
    def _prog(pct: int, msg: str) -> None:
        if on_progress:
            on_progress(pct, msg)

    is_group = stats_payload.get("category") == "group"
    self_name = str(stats_payload.get("self_name") or "我")
    peer_name = str(stats_payload.get("peer_name") or "对方")
    clean_pins = parse_pin_dates(pin_dates)
    clean_guide = sanitize_text_for_ai((custom_guidance or "").strip())[:600]

    _prog(8, "正在脱敏并整理全部聊天记录与关键日期切片...")
    rows = serialize_messages_compact(
        messages,
        is_group=is_group,
        self_name=self_name,
        peer_name=peer_name,
        name_map=name_map,
    )
    if not rows:
        raise ValueError("当前时间范围内没有可供 AI 精读的有效文本对话")

    total_chars = sum(len(ln) + 1 for _, ln in rows)
    total_msgs = len(messages)
    stats_brief = _compact_stats_brief(stats_payload)
    turning_days = detect_turning_point_days(messages, max_days=12)
    highlight_snippets = extract_highlight_day_snippets(
        rows,
        stats_payload,
        pin_dates=clean_pins,
        turning_days=turning_days,
        max_total_chars=24_000 if cfg.provider == "agy_cli" else 36_000,
    )
    pin_instruction = ""
    if clean_pins or clean_guide:
        pin_lines = ["【主人特别交代与必含时间节点（必须严格遵守，最高优先级）】"]
        if clean_pins:
            pin_lines.append(
                f"- 以下日期必须从下方原文切片中精准检索并自然融入画册（「写给来年的我们」「特别的话」「难忘的瞬间」「一路走来」中恰当呈现）：{', '.join(clean_pins)}。"
            )
        if clean_guide:
            pin_lines.append(f"- 语气与分寸交代：{clean_guide}")
        pin_instruction = "\n".join(pin_lines) + "\n\n"

    direct_limit = _AGY_DIRECT_CHAR_LIMIT if cfg.provider == "agy_cli" else _DIRECT_CHAR_LIMIT
    chunk_limit = _AGY_CHUNK_CHAR_LIMIT if cfg.provider == "agy_cli" else _CHUNK_CHAR_LIMIT
    thought_total = 0

    if total_chars <= direct_limit:
        # 全量直读模式：整段完整聊天一次性送入最强思考旗舰模型
        full_transcript = "\n".join(ln for _, ln in rows)
        _prog(28, f"正在交由 {cfg.model}（{cfg.thinking_level} 深度思考）一次性通读全部 {total_msgs:,} 条对话并定制画册...")
        user_prompt = (
            f"对话类型：{'群聊' if is_group else '一对一私聊'}（{self_name} 与 {peer_name}）\n"
            f"时间范围：{stats_payload.get('scope_label')}\n\n"
            f"{pin_instruction}"
            f"【量化统计摘要（请将高光日期事件回填至 data_stories）】\n{stats_brief}\n\n"
            f"【关键高光日与必含日期原文标注】\n{highlight_snippets or '（见下方完整记录）'}\n\n"
            f"【完整脱敏聊天记录（共 {len(rows)} 行，未截断）】\n{full_transcript}\n\n"
            f"【输出格式要求】\n{_FINAL_SCHEMA_DESC}"
        )
        raw, usage = _call_llm_json(
            cfg,
            api_key,
            model=cfg.model,
            system_prompt=_FINAL_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            thinking_level=cfg.thinking_level,
            timeout=300,
        )
        thought_total += usage.get("thought_tokens", 0)
        _prog(95, "深度思考完成，正在净化定制插画并装配画册...")
        return _normalize_ai_result(
            raw,
            model=cfg.model,
            total_msgs=total_msgs,
            total_chars=total_chars,
            chunks_count=1,
            thought_tokens=thought_total,
        )

    # 超长全量 Map-Reduce 无损精读模式（100% 覆盖 + 高光日原文定点直供，绝不稀释细节）
    chunks = partition_serialized_chunks(rows, chunk_limit)
    n_chunks = len(chunks)
    _prog(15, f"聊天共 {total_chars:,} 字，已拆分为 {n_chunks} 个时间段并行 100% 全量精读（零遗漏）...")

    map_schema = """请返回 JSON（完整梳理本时间段内所有有分量的人生/情感/日常重要节点，不要遗漏重逢、表白、见面、节日、旅行、纪念日、生病照顾、矛盾和解或共同完成的小事）：
{
  "period_label": "时期标签",
  "mood_summary": "一句话平实概括该时期的相处状态与变化",
  "events": [{"date": "YYYY-MM-DD", "title": "重要节点标题", "detail": "客观真实经过与对话上下文（保留关键时间点如凌晨/深夜）"}],
  "quotes": [{"date": "YYYY-MM-DD", "speaker": "说话人", "quote": "动人或特别的原话摘录"}],
  "moments": [{"date": "YYYY-MM-DD", "title": "难忘瞬间标题", "scene": "有画面感的真实互动细节（不脑补肉麻内心戏）"}],
  "inside_jokes": [{"date": "YYYY-MM-DD", "topic": "轻松有趣的专属小梗/共同经历", "detail": "适合做轻松默契小问答的有趣细节（不要出考日期的题）"}],
  "issues": [{"pattern": "发现的作息/沟通/情绪真实小磕绊", "evidence": "具体日期或互动现象"}]
}
请尽可能全面细致：events 提炼 8-12 条（务必覆盖所有关键转折）；quotes 6-8 条；moments 5-6 条；inside_jokes 2-3 条；issues 2-3 条。"""

    def _run_chunk(idx_and_chunk: tuple[int, tuple[str, str]]) -> tuple[int, dict[str, Any], int]:
        idx, (label, text_block) = idx_and_chunk
        up = (
            f"对话类型：{'群聊' if is_group else '一对一私聊'}（{self_name} 与 {peer_name}）\n"
            f"当前时间切片：第 {idx + 1}/{n_chunks} 段（{label}）\n\n"
            f"【本段完整聊天记录】\n{text_block}\n\n{map_schema}"
        )
        res, u = _call_llm_json(
            cfg,
            api_key,
            model=cfg.map_model or cfg.model,
            system_prompt=_MAP_SYSTEM_PROMPT,
            user_prompt=up,
            thinking_level="MEDIUM",
            timeout=240,
        )
        return idx, res, u.get("thought_tokens", 0)

    chunk_results: list[dict[str, Any] | None] = [None] * n_chunks
    done_cnt = 0
    max_workers = min(3 if cfg.provider == "agy_cli" else 4, n_chunks)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_run_chunk, (i, ch)) for i, ch in enumerate(chunks)]
        for fut in concurrent.futures.as_completed(futs):
            idx, res, th_tok = fut.result()
            chunk_results[idx] = res
            thought_total += th_tok
            done_cnt += 1
            pct = 18 + int((done_cnt / n_chunks) * 48)
            _prog(pct, f"全量分段精读进度：{done_cnt} / {n_chunks} 段已完成...")

    _prog(70, f"全部 {n_chunks} 段精读完毕，正交由 {cfg.model}（{cfg.thinking_level} 深度思考）全局综合、回填高光日并定制插画...")
    digests = json.dumps(chunk_results, ensure_ascii=False)
    reduce_prompt = (
        f"对话类型：{'群聊' if is_group else '一对一私聊'}（{self_name} 与 {peer_name}）\n"
        f"时间范围：{stats_payload.get('scope_label')}（完整覆盖全部 {total_msgs:,} 条 / {total_chars:,} 字对话）\n\n"
        f"{pin_instruction}"
        f"【全量统计数据摘要】\n{stats_brief}\n\n"
        f"【关键高光日与必含日期原文直供切片（请直接据此精准还原事实与填写 data_stories，零臆断）】\n{highlight_snippets}\n\n"
        f"【全时间轴 {n_chunks} 个时期的逐段精读纪要】\n{digests}\n\n"
        f"请结合统计数据、高光日与必含日期原文切片和全部时间段纪要，打通前后脉络，输出最终真诚温柔的画册 JSON：\n{_FINAL_SCHEMA_DESC}"
    )
    final_raw, final_usage = _call_llm_json(
        cfg,
        api_key,
        model=cfg.model,
        system_prompt=_FINAL_SYSTEM_PROMPT,
        user_prompt=reduce_prompt,
        thinking_level=cfg.thinking_level,
        timeout=300,
    )
    thought_total += final_usage.get("thought_tokens", 0)
    _prog(96, "深度思考完成，正在净化定制插画并装配画册...")
    norm = _normalize_ai_result(
        final_raw,
        model=cfg.model,
        total_msgs=total_msgs,
        total_chars=total_chars,
        chunks_count=n_chunks,
        thought_tokens=thought_total,
    )
    # 完整性兜底补全：若超长 JSON 终审漏掉时光脉络 / 难忘瞬间 / 隐藏彩蛋信，单次轻量补齐
    need_evo = not (norm.get("relationship_evolution") or {}).get("phases")
    need_mom = not norm.get("special_moments")
    need_env = not (norm.get("secret_envelope") or {}).get("body")
    if need_evo or need_mom or need_env:
        _prog(97, "正在补齐全年时光脉络、难忘瞬间与末尾彩蛋信...")
        patch_prompt = (
            f"对话类型：{'群聊' if is_group else '一对一私聊'}（{self_name} 与 {peer_name}）\n"
            f"时间范围：{stats_payload.get('scope_label')}\n"
            f"{pin_instruction}"
            f"【已确定的主题与长信参考】主题：{norm.get('theme_title')}\n\n"
            f"【全年关键转折日与必含日期原文切片】\n{highlight_snippets}\n\n"
            f"请补充输出以下缺失字段的严格合法 JSON（全部简体中文、真诚克制、纪实温柔、严禁AI套话与肉麻脑补）：\n"
            '{"relationship_evolution":{"summary":"40-70字概括全年走来的脉络","phases":[{"period":"日期或月份 · 简短标题","desc":"35-65字平实还原这一站发生的重要事"}]},'
            '"special_moments":[{"date":"YYYY-MM-DD","title":"6-12字朴素标题","scene":"45-85字有画面感的真实瞬间","vibe":"2-4字标签"}],'
            '"secret_envelope":{"title":"留给翻到这里的你","body":"90-150字真诚克制的手写风末尾寄语，分2段用\\n分隔","sign":"落款"}}\n'
            "要求：phases 7-8 条（完整按时间顺序覆盖整年从起点到年底的关键节点）；special_moments 6-7 条（覆盖全年不同季节）。"
        )
        try:
            patch_raw, p_usage = _call_llm_json(
                cfg,
                api_key,
                model=cfg.model,
                system_prompt=_FINAL_SYSTEM_PROMPT,
                user_prompt=patch_prompt,
                thinking_level="MEDIUM",
                timeout=240,
            )
            thought_total += p_usage.get("thought_tokens", 0)
            patched = _normalize_ai_result(
                patch_raw,
                model=cfg.model,
                total_msgs=total_msgs,
                total_chars=total_chars,
                chunks_count=n_chunks,
                thought_tokens=thought_total,
            )
            if need_evo and (patched.get("relationship_evolution") or {}).get("phases"):
                norm["relationship_evolution"] = patched["relationship_evolution"]
            if need_mom and patched.get("special_moments"):
                norm["special_moments"] = patched["special_moments"]
            if need_env and (patched.get("secret_envelope") or {}).get("body"):
                norm["secret_envelope"] = patched["secret_envelope"]
            norm["meta"]["thought_tokens"] = thought_total
        except Exception:
            pass
    return norm
