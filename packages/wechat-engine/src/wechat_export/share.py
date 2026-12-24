"""端到端加密年度报告分享引擎（零知识 AES-256-GCM + Cloudflare Worker/KV + 本地链接管理 + 离线 SVG 二维码）。

隐私与安全边界：
1. 仅导出脱敏后的统计摘要（绝不打包任何原始聊天全文、wxid、账号目录或密钥）；
2. 所有加密均在用户本机执行，随机 256-bit 密钥留在 URL `#k=` 片段内（HTTP 规范绝不发送给服务器）；
3. 若启用访问暗号（密码锁），使用 `PBKDF2-HMAC-SHA256(url_key + ":" + passcode, salt, 200000)` 派生二次密钥，
   云端与第三方即便拿到密文或单独拿到暗号都无法解密；
4. 上传/销毁鉴权 Token 存放在 macOS 钥匙串，本地分享台账 `~/.wechat-export/shares.json` 强制 `0600` 权限。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import zlib
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from wechat_export.analytics import SessionStats, _tokenize_for_wordcloud, compute_session_stats
from wechat_export.exporters import ensure_private_dir, write_secure_text
from wechat_export.keychain import KeychainError, KeychainStore, MacOSKeychainStore
from wechat_export.models import Message, Session
from wechat_export.tz import bj_dt
from wechat_export.wechat_emoji import get_wechat_emoji_bundle

DEFAULT_SHARE_ENDPOINT = ""
_KEYCHAIN_SHARE_ENDPOINT = "__wxe_share_endpoint__"
_KEYCHAIN_SHARE_TOKEN = "__wxe_share_admin_token__"
_SHARES_FILE = Path.home() / ".wechat-export" / "shares.json"

_RE_EMOJI_TOKEN = re.compile(r"\[([A-Za-z0-9!！\-\u4e00-\u9fff ]{1,18})\]")
_RE_GOOD_MORNING = re.compile(r"(早安|早上好|早呀|早啊|早哦|醒啦|起床啦|起床了)")
_RE_GOOD_NIGHT = re.compile(r"(晚安|好梦|睡啦|睡觉啦|睡觉了|早点睡|快睡吧|先睡啦|先睡了)")
_ZH_MODALS = frozenset("吧呢吗嘛啊呀啦哦噢哈哇哟呗咧咯喽哒捏噻嘞喔耶滴")
_ZH_ADVERBS = frozenset({
    "很", "非常", "特别", "超级", "太", "真", "真的", "挺", "蛮", "最", "更", "比较",
    "稍微", "有点", "大概", "可能", "应该", "肯定", "一定", "必须", "居然", "竟然",
    "简直", "果然", "其实", "确实", "本来", "原来", "刚刚", "已经", "正在", "马上",
    "立刻", "赶紧", "一直", "总是", "经常", "还是", "就是", "只是", "只有", "不仅",
})
_ZH_ADJS = frozenset({
    "好", "坏", "大", "小", "多", "少", "高", "矮", "长", "短", "快", "慢", "早", "晚",
    "新", "旧", "冷", "热", "暖", "累", "困", "饿", "忙", "贵", "便宜", "美", "帅",
    "漂亮", "好看", "可爱", "开心", "高兴", "快乐", "难过", "伤心", "生气", "委屈",
    "舒服", "难受", "好吃", "有趣", "好玩", "无聊", "重要", "简单", "容易", "麻烦",
    "方便", "安全", "干净", "安静", "棒", "厉害", "优秀", "完美", "不错", "挺好",
    "幸福", "温暖", "温柔", "聪明", "满意", "激动", "感动", "轻松", "辛苦",
})
_ZH_VERBS = frozenset({
    "吃", "喝", "睡", "玩", "看", "听", "说", "讲", "聊", "问", "回", "发", "收", "买",
    "给", "拿", "带", "放", "找", "等", "来", "去", "走", "跑", "坐", "做", "写", "拍",
    "笑", "哭", "想", "觉得", "知道", "明白", "记得", "希望", "喜欢", "爱", "想要",
    "准备", "开始", "结束", "继续", "完成", "帮忙", "照顾", "支持", "相信", "谢谢",
    "加油", "学习", "工作", "上班", "下班", "加班", "开会", "休息", "回家", "吃饭",
    "睡觉", "起床", "洗澡", "散步", "运动", "开车", "旅游", "聚餐", "聊天", "视频",
    "语音", "做饭", "收拾", "整理", "检查", "测试", "安排", "计划", "决定", "陪",
})


_FRIENDLY_DOMAIN_MAP: tuple[tuple[str, str, str], ...] = (
    ("amap.com", "📍", "高德地图 · 一起去过的地方"),
    ("map.baidu.com", "📍", "百度地图 · 标记的去处"),
    ("map.qq.com", "📍", "腾讯地图 · 标记的去处"),
    ("mp.weixin.qq.com", "📖", "公众号好文"),
    ("music.163.com", "🎵", "网易云音乐 · 一起听的歌"),
    ("y.qq.com", "🎵", "QQ 音乐 · 一起听的歌"),
    ("bilibili.com", "📺", "B站视频"),
    ("b23.tv", "📺", "B站视频"),
    ("xiaohongshu.com", "📕", "小红书种草笔记"),
    ("xhslink.com", "📕", "小红书种草笔记"),
    ("dianping.com", "🍜", "大众点评 · 美食探店"),
    ("meituan.com", "🍜", "美团 · 美食与生活"),
    ("douyin.com", "🎬", "抖音日常"),
    ("taobao.com", "🛍", "淘宝好物"),
    ("tb.cn", "🛍", "淘宝好物"),
    ("tmall.com", "🛍", "天猫好物"),
    ("jd.com", "🛍", "京东好物"),
    ("pinduoduo.com", "🛍", "拼多多好物"),
    ("zhihu.com", "💡", "知乎长文"),
    ("weibo.com", "📰", "微博日常"),
    ("douban.com", "🎞", "豆瓣书影音"),
    ("github.com", "💻", "GitHub 项目"),
    ("xiaoyuzhoufm.com", "🎙", "小宇宙播客"),
    ("youtube.com", "▶️", "YouTube 视频"),
    ("youtu.be", "▶️", "YouTube 视频"),
)


def _friendly_share_places(top_domains: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """将冰冷的技术子域名（如 surl.amap.com / lulian.cn）聚合转换为温暖自然的生活化去处清单。"""
    grouped: dict[tuple[str, str], int] = {}
    for d in top_domains or []:
        dom = str(d.get("domain") or "").strip().lower()
        cnt = int(d.get("count") or 0)
        if not dom or cnt <= 0:
            continue
        matched: tuple[str, str] | None = None
        for suffix, ico, label in _FRIENDLY_DOMAIN_MAP:
            if dom == suffix or dom.endswith("." + suffix):
                matched = (ico, label)
                break
        if matched is None:
            # 过滤掉仅出现 1 次的冷门技术域名，不污染温柔画册
            continue
        grouped[matched] = grouped.get(matched, 0) + cnt
    items = sorted(grouped.items(), key=lambda kv: kv[1], reverse=True)
    return [{"icon": ico, "label": lbl, "count": cnt} for (ico, lbl), cnt in items[:4]]


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _compute_chatlab_extended_metrics(
    messages: Sequence[Message],
    stats: SessionStats,
    *,
    year: int | None,
    display_self: str,
    display_peer: str,
    pos_self: dict[str, int],
    pos_other: dict[str, int],
    pos_all: dict[str, int],
    cp_self_counter: Counter[str],
    cp_other_counter: Counter[str],
) -> dict[str, Any]:
    """一次遍历精确补齐 ChatLab 七大 Tab（关系 / 历程 / 类型 / 时间 / 话题 / 语言偏好）全部扩展指标。"""
    import datetime as _dt

    valid = [
        m for m in messages
        if m.timestamp > 0
        and (year is None or bj_dt(m.timestamp).year == year)
        and m.type_name not in ("系统消息", "系统提醒")
    ]
    if not valid:
        return {}

    # --- 1. 关系 Tab（30 分钟会话分割口径）+ 历程 Tab（最长畅聊 / 最长沉默 / 一年一页）---
    conv_gap = 1800  # 30 分钟
    total_convs = 0
    conv_init_self = conv_init_other = 0
    ender_self = ender_other = 0
    ice_self = ice_other = 0
    followup_self = followup_other = 0
    reply_self_list: list[int] = []
    reply_other_list: list[int] = []

    m_convs: Counter[str] = Counter()
    m_init_self: Counter[str] = Counter()
    m_reopens: Counter[str] = Counter()
    m_replies: dict[str, list[int]] = {}
    m_days: dict[str, set[str]] = {}
    y_counts: Counter[int] = Counter()
    y_days: dict[int, set[str]] = {}
    y_months: dict[int, set[str]] = {}
    y_month_counts: dict[int, Counter[str]] = {}

    longest_chat_sec = 0
    longest_chat_cnt = 0
    longest_chat_date = ""
    longest_sil_sec = 0
    sil_start_date = ""
    sil_end_date = ""
    sil_breaker = ""

    cur_conv_start_ts = valid[0].timestamp
    cur_conv_cnt = 1
    total_convs = 1
    dt0 = bj_dt(valid[0].timestamp)
    ym0 = dt0.strftime("%Y-%m")
    m_convs[ym0] += 1
    if valid[0].is_sender:
        conv_init_self += 1
        m_init_self[ym0] += 1
    else:
        conv_init_other += 1

    # 逐条记录首条年/月活跃
    def _track_ym(dt_obj: _dt.datetime) -> None:
        ym = dt_obj.strftime("%Y-%m")
        ds = dt_obj.strftime("%Y-%m-%d")
        yy = dt_obj.year
        m_days.setdefault(ym, set()).add(ds)
        y_counts[yy] += 1
        y_days.setdefault(yy, set()).add(ds)
        y_months.setdefault(yy, set()).add(ym)
        y_month_counts.setdefault(yy, Counter())[ym] += 1

    _track_ym(dt0)
    prev = valid[0]

    for m in valid[1:]:
        dt = bj_dt(m.timestamp)
        ym = dt.strftime("%Y-%m")
        _track_ym(dt)
        gap = m.timestamp - prev.timestamp

        if gap >= conv_gap:
            # 结算上一段会话：话题终结者 & 最长畅聊
            if prev.is_sender:
                ender_self += 1
            else:
                ender_other += 1
            dur = max(0, prev.timestamp - cur_conv_start_ts)
            if dur > longest_chat_sec or (dur == longest_chat_sec and cur_conv_cnt > longest_chat_cnt):
                longest_chat_sec = dur
                longest_chat_cnt = cur_conv_cnt
                longest_chat_date = bj_dt(cur_conv_start_ts).strftime("%Y-%m-%d")

            # 最长沉默 & 24h 破冰达人
            if gap > longest_sil_sec:
                longest_sil_sec = gap
                sil_start_date = bj_dt(prev.timestamp).strftime("%Y-%m-%d")
                sil_end_date = dt.strftime("%Y-%m-%d")
                sil_breaker = display_self if m.is_sender else display_peer
            if gap >= 86400:
                if m.is_sender:
                    ice_self += 1
                else:
                    ice_other += 1
                m_reopens[ym] += 1

            # 开启新对话
            total_convs += 1
            m_convs[ym] += 1
            if m.is_sender:
                conv_init_self += 1
                m_init_self[ym] += 1
            else:
                conv_init_other += 1
            cur_conv_start_ts = m.timestamp
            cur_conv_cnt = 1
        else:
            cur_conv_cnt += 1
            if m.is_sender != prev.is_sender:
                if 0 < gap <= 3600 * 6:
                    if m.is_sender:
                        reply_self_list.append(gap)
                    else:
                        reply_other_list.append(gap)
                    m_replies.setdefault(ym, []).append(gap)
            else:
                # 对方 5 分钟内还没回复就又发一条（锲而不舍）
                if 15 <= gap <= 300:
                    if m.is_sender:
                        followup_self += 1
                    else:
                        followup_other += 1
        prev = m

    # 结算最后一段会话
    if prev.is_sender:
        ender_self += 1
    else:
        ender_other += 1
    last_dur = max(0, prev.timestamp - cur_conv_start_ts)
    if last_dur > longest_chat_sec or (last_dur == longest_chat_sec and cur_conv_cnt > longest_chat_cnt):
        longest_chat_sec = last_dur
        longest_chat_cnt = cur_conv_cnt
        longest_chat_date = bj_dt(cur_conv_start_ts).strftime("%Y-%m-%d")

    all_yms = sorted(m_convs.keys())
    monthly_traj = []
    for ym in all_yms[-12:]:
        c_cnt = m_convs[ym]
        r_list = m_replies.get(ym) or []
        monthly_traj.append({
            "ym": ym,
            "convs": c_cnt,
            "self_init_pct": round((m_init_self[ym] / max(1, c_cnt)) * 100, 1),
            "reopens": m_reopens.get(ym, 0),
            "avg_reply_sec": round(sum(r_list) / len(r_list), 1) if r_list else None,
        })

    peak_conv_m = max(monthly_traj, key=lambda x: x["convs"]) if monthly_traj else None
    peak_reopen_m = max(monthly_traj, key=lambda x: x["reopens"]) if monthly_traj else None
    fast_reply_cands = [x for x in monthly_traj if x["avg_reply_sec"] is not None]
    fastest_reply_m = min(fast_reply_cands, key=lambda x: x["avg_reply_sec"]) if fast_reply_cands else None

    # 历程 Tab：跨度月数、最热闹月份、一年一页
    first_dt = bj_dt(valid[0].timestamp)
    last_dt = bj_dt(valid[-1].timestamp)
    span_months = max(1, (last_dt.year - first_dt.year) * 12 + (last_dt.month - first_dt.month) + 1)
    active_months = len(m_days)
    busiest_m = max(stats.monthly_counts.items(), key=lambda kv: kv[1]) if stats.monthly_counts else ("", 0)
    yearly_summary = []
    for yy in sorted(y_counts.keys()):
        pm_c = y_month_counts.get(yy) or Counter()
        pm = pm_c.most_common(1)[0] if pm_c else ("", 0)
        yearly_summary.append({
            "year": yy,
            "count": y_counts[yy],
            "active_days": len(y_days.get(yy) or ()),
            "active_months": len(y_months.get(yy) or ()),
            "peak_month": pm[0],
            "peak_count": pm[1],
        })

    # --- 2. 类型 Tab 文字深度分析 + 话题词汇丰富度 + 语言偏好双方标点/语气词/词汇深度 ---
    text_lens: list[int] = []
    len_hist_25 = [0] * 25
    len_buckets_map = {"1-5": 0, "6-10": 0, "11-15": 0, "16-20": 0, "21-30": 0, "31-50": 0, "51-100": 0, "100+": 0}
    short_cnt = essay_cnt = 0

    tok_all_cnt = 0
    tok_all_set: set[str] = set()
    tok_self_cnt = tok_other_cnt = 0
    tok_self_set: set[str] = set()
    tok_other_set: set[str] = set()

    modals_self: Counter[str] = Counter()
    modals_other: Counter[str] = Counter()
    punct_self: Counter[str] = Counter()
    punct_other: Counter[str] = Counter()
    text_self_total = text_other_total = 0

    for m in valid:
        if m.type_name not in ("文本", "引用回复"):
            continue
        raw = (m.extra.get("reply") if m.type_name == "引用回复" else m.content) or ""
        txt = raw.strip()
        if not txt:
            continue
        clen = len(txt)
        text_lens.append(clen)
        if 1 <= clen <= 25:
            len_hist_25[clen - 1] += 1
        if clen <= 5:
            short_cnt += 1
            len_buckets_map["1-5"] += 1
        elif clen <= 10:
            len_buckets_map["6-10"] += 1
        elif clen <= 15:
            len_buckets_map["11-15"] += 1
        elif clen <= 20:
            len_buckets_map["16-20"] += 1
        elif clen <= 30:
            len_buckets_map["21-30"] += 1
        elif clen <= 50:
            len_buckets_map["31-50"] += 1
        elif clen <= 100:
            len_buckets_map["51-100"] += 1
        else:
            len_buckets_map["100+"] += 1
        if clen >= 30:
            essay_cnt += 1

        # 双方标点统计
        p_bucket = punct_self if m.is_sender else punct_other
        if m.is_sender:
            text_self_total += 1
        else:
            text_other_total += 1
        has_p = False
        for sym, chars in (("？", ("?", "？")), ("！", ("!", "！")), ("～", ("~", "～")), ("…", ("…", "...")), ("。", ("。",)), ("，", (",", "，"))):
            c_hit = sum(txt.count(ch) for ch in chars)
            if c_hit:
                p_bucket[sym] += c_hit
                has_p = True
        if not has_p:
            p_bucket["无标点"] += 1

        # 双方语气词统计
        cleaned = _RE_EMOJI_TOKEN.sub(" ", txt)
        m_bucket = modals_self if m.is_sender else modals_other
        for ch in cleaned:
            if ch in _ZH_MODALS:
                m_bucket[ch] += 1

        # 词汇丰富度与双方词汇深度
        toks = _tokenize_for_wordcloud(txt)
        tok_all_cnt += len(toks)
        tok_all_set.update(toks)
        if m.is_sender:
            tok_self_cnt += len(toks)
            tok_self_set.update(toks)
        else:
            tok_other_cnt += len(toks)
            tok_other_set.update(toks)

    text_lens.sort()
    n_txt = len(text_lens)
    def _pctile(arr: list[int], q: float) -> int:
        if not arr:
            return 0
        idx = min(len(arr) - 1, max(0, int(round((len(arr) - 1) * q))))
        return arr[idx]

    avg_txt_len = round(sum(text_lens) / n_txt, 1) if n_txt else 0.0
    non_text_cnt = max(0, len(valid) - stats.type_counts.get("文本", 0))
    media_richness = round((non_text_cnt / max(1, len(valid))) * 100, 1)

    # 推导聊天气质 & 表达风格 & 标点性格
    def _derive_pos_style(p: dict[str, int]) -> tuple[str, str]:
        tot_p = max(1, sum(p.values()))
        ratios = {k: v / tot_p for k, v in p.items()}
        if ratios.get("verb", 0) >= 0.34:
            return "行动派", "动词占比高，爱聊做什么、去哪儿"
        if ratios.get("noun", 0) >= 0.44:
            return "叙事派", "名词丰富，爱分享生活里的大小事"
        if ratios.get("modal", 0) >= 0.34:
            return "亲和派", "语气词柔软，说话带着暖意"
        if ratios.get("adj", 0) >= 0.22:
            return "细腻派", "爱描绘感受与心情细节"
        return "均衡派", "叙事、情绪与互动自然均衡"

    def _derive_punct_label(pc: Counter[str], total_t: int) -> str:
        no_p = pc.get("无标点", 0)
        if total_t > 0 and (no_p / total_t) >= 0.58:
            return "意识流型"
        if pc.get("！", 0) > pc.get("？", 0) and pc.get("！", 0) >= max(3, total_t * 0.08):
            return "热忱直率型"
        if pc.get("～", 0) >= max(3, total_t * 0.04):
            return "温柔拖尾型"
        if pc.get("？", 0) >= max(3, total_t * 0.10):
            return "好奇倾听型"
        if pc.get("…", 0) >= max(3, total_t * 0.05):
            return "留白轻语型"
        return "规范克制型"

    def _pack_punct_dist(pc: Counter[str]) -> list[dict[str, Any]]:
        order = ("无标点", "？", "！", "～", "…", "。", "，")
        return [{"name": k, "count": pc[k]} for k in order if pc.get(k, 0) > 0]

    chat_style_all, chat_style_desc = _derive_pos_style(pos_all)
    style_self, _ = _derive_pos_style(pos_self)
    style_other, _ = _derive_pos_style(pos_other)
    expr_style = ("简洁口语", "用词简短，轻松随意") if avg_txt_len <= 14 else (("娓娓道来", "习惯把事情讲得清清楚楚") if avg_txt_len <= 28 else ("走心长谈", "常常一写就是一大段真心话"))

    # 共同口头禅计数
    shared_cp_set = {k for k, c in cp_self_counter.items() if c >= 2 and cp_other_counter.get(k, 0) >= 2}

    # 最活跃 Top 3 时段
    top_hours = [
        f"{h:02d}:00"
        for h, cnt in sorted(enumerate(stats.hourly_counts), key=lambda kv: kv[1], reverse=True)[:3]
        if cnt > 0
    ]

    return {
        "relation_ext": {
            "total_conversations": total_convs,
            "conv_init_self": conv_init_self,
            "conv_init_other": conv_init_other,
            "conv_init_self_pct": round((conv_init_self / max(1, total_convs)) * 100),
            "ender_self": ender_self,
            "ender_other": ender_other,
            "icebreaker_self": ice_self,
            "icebreaker_other": ice_other,
            "avg_reply_self": round(sum(reply_self_list) / len(reply_self_list), 1) if reply_self_list else None,
            "avg_reply_other": round(sum(reply_other_list) / len(reply_other_list), 1) if reply_other_list else None,
            "followup_self": followup_self,
            "followup_other": followup_other,
            "monthly_trajectory": monthly_traj,
            "peak_conv_month": peak_conv_m,
            "peak_reopen_month": peak_reopen_m,
            "fastest_reply_month": fastest_reply_m,
        },
        "journey_ext": {
            "span_months": span_months,
            "active_months": active_months,
            "busiest_month": busiest_m[0],
            "busiest_month_count": busiest_m[1],
            "busiest_month_days": len(m_days.get(busiest_m[0]) or ()),
            "longest_chat_minutes": max(1, round(longest_chat_sec / 60)) if longest_chat_cnt >= 2 else 0,
            "longest_chat_count": longest_chat_cnt,
            "longest_chat_date": longest_chat_date,
            "longest_silence_hours": round(longest_sil_sec / 3600, 1),
            "silence_start_date": sil_start_date,
            "silence_end_date": sil_end_date,
            "silence_breaker": sil_breaker,
            "yearly_summary": yearly_summary,
        },
        "text_depth": {
            "text_count": n_txt,
            "avg_len": avg_txt_len,
            "median_len": _pctile(text_lens, 0.50),
            "longest_len": text_lens[-1] if text_lens else 0,
            "p25": _pctile(text_lens, 0.25),
            "p50": _pctile(text_lens, 0.50),
            "p75": _pctile(text_lens, 0.75),
            "p90": _pctile(text_lens, 0.90),
            "short_count": short_cnt,
            "short_ratio": round((short_cnt / max(1, n_txt)) * 100),
            "essay_count": essay_cnt,
            "media_richness": round(media_richness),
            "len_hist_25": len_hist_25,
            "len_buckets": [[k, v] for k, v in len_buckets_map.items()],
        },
        "time_ext": {
            "top_hours": top_hours,
            "weekday_hour_matrix": [list(row) for row in stats.weekday_hour_matrix],
        },
        "topic_ext": {
            "analyzed_text_count": n_txt,
            "unique_words": len(tok_all_set),
            "total_word_tokens": tok_all_cnt,
            "vocab_richness_pct": round((len(tok_all_set) / max(1, tok_all_cnt)) * 100, 1),
            "chat_style": chat_style_all,
            "chat_style_desc": chat_style_desc,
            "expr_style": expr_style[0],
            "expr_style_desc": expr_style[1],
        },
        "lang_ext": {
            "vocab_depth_self": round((len(tok_self_set) / max(1, tok_self_cnt)) * 100, 2),
            "vocab_depth_other": round((len(tok_other_set) / max(1, tok_other_cnt)) * 100, 2),
            "style_self": style_self,
            "style_other": style_other,
            "punct_label_self": _derive_punct_label(punct_self, text_self_total),
            "punct_label_other": _derive_punct_label(punct_other, text_other_total),
            "punct_dist_self": _pack_punct_dist(punct_self),
            "punct_dist_other": _pack_punct_dist(punct_other),
            "modals_self": [{"word": w, "count": c} for w, c in modals_self.most_common(6)],
            "modals_other": [{"word": w, "count": c} for w, c in modals_other.most_common(6)],
            "modals_style_self": "多元风格" if len(modals_self) >= 7 else "沉稳内敛",
            "modals_style_other": "多元风格" if len(modals_other) >= 7 else "沉稳内敛",
            "shared_catchphrases_count": len(shared_cp_set),
        },
    }


def _compute_light_pos_and_catchphrases(
    messages: Sequence[Message],
    *,
    year: int | None = None,
) -> dict[str, Any]:
    """计算五维词性分布（含全体汇总）、高频语气词、双方与全体口头禅、早晚安守护与温柔标点气质。"""
    import datetime

    pos_self = {"noun": 0, "verb": 0, "adj": 0, "adverb": 0, "modal": 0}
    pos_other = {"noun": 0, "verb": 0, "adj": 0, "adverb": 0, "modal": 0}
    pos_all = {"noun": 0, "verb": 0, "adj": 0, "adverb": 0, "modal": 0}
    modals: Counter[str] = Counter()
    cp_self: Counter[str] = Counter()
    cp_other: Counter[str] = Counter()
    cp_all: Counter[str] = Counter()
    punct_q = punct_ex = punct_tilde = punct_ell = 0
    morning_greet = night_greet = 0
    total_text = 0

    for m in messages:
        if year is not None and m.timestamp > 0:
            if bj_dt(m.timestamp).year != year:
                continue
        if m.type_name not in ("文本", "引用回复"):
            continue
        raw = (m.extra.get("reply") if m.type_name == "引用回复" else m.content) or ""
        txt = raw.strip()
        if len(txt) < 2:
            continue
        total_text += 1
        if _RE_GOOD_MORNING.search(txt):
            morning_greet += 1
        if _RE_GOOD_NIGHT.search(txt):
            night_greet += 1
        if 2 <= len(txt) <= 24:
            (cp_self if m.is_sender else cp_other)[txt] += 1
            cp_all[txt] += 1

        punct_q += txt.count("?") + txt.count("？")
        punct_ex += txt.count("!") + txt.count("！")
        punct_tilde += txt.count("~") + txt.count("～")
        punct_ell += txt.count("…") + txt.count("...")

        cleaned = _RE_EMOJI_TOKEN.sub(" ", txt)
        bucket = pos_self if m.is_sender else pos_other
        for ch in cleaned:
            if ch in _ZH_MODALS:
                bucket["modal"] += 1
                pos_all["modal"] += 1
                modals[ch] += 1
        for tok in re.findall(r"[\u4e00-\u9fff]{2,4}", cleaned):
            if tok in _ZH_ADVERBS or tok[0] in "很太最更挺蛮超特非就也还都又才刚总常":
                kind = "adverb"
            elif tok in _ZH_ADJS or (tok[0] == tok[-1] and len(tok) == 2) or tok[-1] in "的心地然":
                kind = "adj"
            elif tok in _ZH_VERBS or tok[0] in "吃喝睡看听说写做买发收打去来走跑坐玩想找等给带拿放帮陪聊问回":
                kind = "verb"
            else:
                kind = "noun"
            bucket[kind] += 1
            pos_all[kind] += 1

    if punct_ex > punct_q and punct_ex > max(3, total_text * 0.06):
        punct_style = "热忱直率 · 藏不住欣喜"
    elif punct_tilde > max(3, total_text * 0.03):
        punct_style = "软软拖尾 · 满是温柔偏爱"
    elif punct_q > max(3, total_text * 0.08):
        punct_style = "认真倾听 · 爱问彼此小事"
    elif punct_ell > max(3, total_text * 0.05):
        punct_style = "留白轻语 · 沉默也觉安心"
    else:
        punct_style = "松弛自然 · 想到什么就说什么"

    return {
        "pos_self": pos_self,
        "pos_other": pos_other,
        "pos_all": pos_all,
        "top_modals": [{"word": w, "count": c} for w, c in modals.most_common(8)],
        "catchphrases_self": [{"text": t, "count": c, "shared": cp_other.get(t, 0) >= 2} for t, c in cp_self.most_common(8) if c >= 2],
        "catchphrases_other": [{"text": t, "count": c, "shared": cp_self.get(t, 0) >= 2} for t, c in cp_other.most_common(8) if c >= 2],
        "catchphrases_all": [{"text": t, "count": c} for t, c in cp_all.most_common(8) if c >= 2],
        "cp_self_counter": cp_self,
        "cp_other_counter": cp_other,
        "good_morning_count": morning_greet,
        "good_night_count": night_greet,
        "punct_style": punct_style,
    }


_EMOJI_URI_CACHE: dict[str, str] = {}


def _encode_emoji_sprite_uri(fname: str, png_bytes: bytes) -> str:
    """将微信表情 PNG 压缩为 56px 透明 WebP data URI（体积缩小约 80%），带进程级缓存。"""
    cached = _EMOJI_URI_CACHE.get(fname)
    if cached:
        return cached
    ff = shutil.which("ffmpeg")
    if ff:
        try:
            proc = subprocess.run(
                [
                    ff, "-hide_banner", "-loglevel", "error",
                    "-f", "png_pipe", "-i", "pipe:0",
                    "-vf", "scale=56:56:flags=lanczos",
                    "-c:v", "libwebp", "-quality", "76",
                    "-f", "webp", "pipe:1",
                ],
                input=png_bytes,
                capture_output=True,
                timeout=4,
            )
            if proc.returncode == 0 and 80 < len(proc.stdout) < len(png_bytes):
                uri = "data:image/webp;base64," + base64.b64encode(proc.stdout).decode("ascii")
                _EMOJI_URI_CACHE[fname] = uri
                return uri
        except Exception:
            pass
    uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    _EMOJI_URI_CACHE[fname] = uri
    return uri


def _collect_inline_emoji_sprites(
    texts: Sequence[str],
    top_emoji_names: Sequence[str],
    max_sprites: int = 12,
) -> dict[str, str]:
    """仅抽取本报告实际出现的微信表情并压缩编码为轻量 WebP/PNG data URI（去重单份存储）。"""
    eb = get_wechat_emoji_bundle()
    if not eb.available:
        return {}
    wanted: list[str] = []
    seen: set[str] = set()
    for name in top_emoji_names:
        k = name.strip().strip("[]")
        if k and k.lower() not in seen:
            seen.add(k.lower())
            wanted.append(k)
    for t in texts:
        for m in _RE_EMOJI_TOKEN.finditer(t or ""):
            k = m.group(1)
            if k.lower() not in seen:
                seen.add(k.lower())
                wanted.append(k)

    sprites: dict[str, str] = {}
    for name in wanted:
        if len(sprites) >= max_sprites:
            break
        fname = eb.resolve_filename(f"[{name}]")
        if not fname:
            continue
        png = eb.get_png(fname)
        if not png or len(png) > 32 * 1024:
            continue
        # 仅按小写规范 key 存 1 份，彻底避免双份 base64 冗余膨胀
        sprites[name.lower()] = _encode_emoji_sprite_uri(fname, png)
    return sprites


def encode_avatar_data_uri(raw_bytes: bytes | None) -> str:
    """将微信头像字节压缩为轻量 data URI（优先 144px WebP 或小体积原图，单张控制在 ~4-12KB）。"""
    if not raw_bytes or len(raw_bytes) < 64:
        return ""
    from wechat_export.media import detect_image_ext

    ext = detect_image_ext(raw_bytes)
    if ext not in ("jpg", "png", "webp", "gif"):
        return ""
    # 小于 16KB 的原图 JPEG/WebP/PNG 直接内联，清晰且零额外子进程开销
    if len(raw_bytes) <= 16 * 1024 and ext in ("jpg", "webp", "png"):
        mime = {"jpg": "image/jpeg", "webp": "image/webp", "png": "image/png"}[ext]
        return f"data:{mime};base64," + base64.b64encode(raw_bytes).decode("ascii")
    ff = shutil.which("ffmpeg")
    if ff:
        try:
            proc = subprocess.run(
                [
                    ff, "-hide_banner", "-loglevel", "error",
                    "-i", "pipe:0",
                    "-vf", "scale=144:144:force_original_aspect_ratio=increase,crop=144:144",
                    "-c:v", "libwebp", "-quality", "80",
                    "-f", "webp", "pipe:1",
                ],
                input=raw_bytes,
                capture_output=True,
                timeout=4,
            )
            if proc.returncode == 0 and 100 < len(proc.stdout) <= 32 * 1024:
                return "data:image/webp;base64," + base64.b64encode(proc.stdout).decode("ascii")
        except Exception:
            pass
    if len(raw_bytes) <= 48 * 1024:
        mime = {"jpg": "image/jpeg", "webp": "image/webp", "png": "image/png", "gif": "image/gif"}[ext]
        return f"data:{mime};base64," + base64.b64encode(raw_bytes).decode("ascii")
    return ""


def build_recap_payload(
    session: Session,
    messages: Sequence[Message],
    *,
    name_map: dict[str, str] | None = None,
    year: int | None = None,
    theme: str = "nebula",
    self_name: str = "我",
    peer_name: str | None = None,
    self_avatar: str = "",
    peer_avatar: str = "",
    subtitle: str = "",
    hide_catchphrases: bool = False,
    hide_words: bool = False,
) -> dict[str, Any]:
    """构造严格脱敏的年度回忆故事载荷（绝不包含原始聊天全文或 wxid）。"""
    stats: SessionStats = compute_session_stats(session, messages, name_map=name_map, year=year)
    lang = _compute_light_pos_and_catchphrases(messages, year=year)
    display_peer = (peer_name or "").strip() or session.display_name or "好友"
    display_self = (self_name or "").strip() or "我"

    # 优先从原始消息统计微信原版 [表情] token，确保第 8 幕展示微信原版 PNG 表情精灵
    eb = get_wechat_emoji_bundle()
    wx_emo_counter: Counter[str] = Counter()
    import datetime as _dt
    for m in messages:
        if year is not None and m.timestamp > 0 and bj_dt(m.timestamp).year != year:
            continue
        if m.type_name not in ("文本", "引用回复"):
            continue
        txt = (m.extra.get("reply") if m.type_name == "引用回复" else m.content) or ""
        for em_m in _RE_EMOJI_TOKEN.finditer(txt):
            k = em_m.group(1)
            if eb.available and eb.resolve_filename(f"[{k}]"):
                wx_emo_counter[k] += 1

    top_emojis_clean = []
    top_emoji_names: list[str] = []
    if wx_emo_counter:
        for bare, cnt in wx_emo_counter.most_common(8):
            top_emoji_names.append(bare)
            top_emojis_clean.append({"emoji": f"[{bare}]", "name": bare, "count": cnt})
    else:
        for item in stats.top_emojis[:8]:
            raw_tok = str(item.get("emoji") or "")
            bare = raw_tok.strip("[]")
            top_emoji_names.append(bare)
            top_emojis_clean.append({"emoji": raw_tok, "name": bare, "count": int(item.get("count") or 0)})

    cp_texts = []
    if not hide_catchphrases:
        cp_texts.extend(x["text"] for x in lang["catchphrases_self"])
        cp_texts.extend(x["text"] for x in lang["catchphrases_other"])
        cp_texts.extend(x["text"] for x in lang["catchphrases_all"])
    emoji_sprites = _collect_inline_emoji_sprites(cp_texts, top_emoji_names)

    # 过滤掉表情词（避免词云漏出微信表情名）
    def _clean_word_list(src: Sequence[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for w in src:
            word = str(w.get("word") or "")
            if not word or eb.resolve_filename(f"[{word}]"):
                continue
            item = {"word": word, "count": int(w.get("count") or 0)}
            if "self_count" in w:
                item["self_count"] = int(w.get("self_count") or 0)
                item["other_count"] = int(w.get("other_count") or 0)
            out.append(item)
            if len(out) >= limit:
                break
        return out

    clean_words = [] if hide_words else _clean_word_list(stats.top_words, 26)
    clean_words_self = [] if hide_words else _clean_word_list(stats.top_words_self, 8)
    clean_words_other = [] if hide_words else _clean_word_list(stats.top_words_other, 8)
    clean_shared = [] if hide_words else _clean_word_list(stats.shared_words, 16)

    ext = _compute_chatlab_extended_metrics(
        messages,
        stats,
        year=year,
        display_self=display_self,
        display_peer=display_peer,
        pos_self=lang["pos_self"],
        pos_other=lang["pos_other"],
        pos_all=lang["pos_all"],
        cp_self_counter=lang["cp_self_counter"],
        cp_other_counter=lang["cp_other_counter"],
    )

    # 额外计算：四季温度、连续倾诉（刷屏）记录、最晚深夜未眠时刻、最早清晨问候时刻
    season_totals = {"春": 0, "夏": 0, "秋": 0, "冬": 0}
    season_best_m: dict[str, tuple[str, int]] = {}
    for ym, cnt in stats.monthly_counts.items():
        try:
            mo = int(ym.split("-")[1])
        except Exception:
            continue
        sn = "春" if mo in (3, 4, 5) else ("夏" if mo in (6, 7, 8) else ("秋" if mo in (9, 10, 11) else "冬"))
        season_totals[sn] += int(cnt)
        prev = season_best_m.get(sn)
        if prev is None or int(cnt) > prev[1]:
            season_best_m[sn] = (ym, int(cnt))
    seasons = [
        {"name": sn, "count": season_totals[sn], "peak_month": season_best_m[sn][0] if sn in season_best_m else ""}
        for sn in ("春", "夏", "秋", "冬")
    ]

    max_burst_cnt = 0
    max_burst_self = True
    max_burst_date = ""
    max_burst_start = ""
    max_burst_end = ""
    max_burst_minutes = 0
    cur_burst_cnt = 0
    cur_burst_self: bool | None = None
    cur_burst_start_ts = 0
    cur_burst_last_ts = 0
    latest_night_score = -1
    latest_night_time = ""
    latest_night_date = ""
    earliest_morn_score = 9999
    earliest_morn_time = ""
    earliest_morn_date = ""
    for m in messages:
        if m.timestamp <= 0:
            continue
        dt = bj_dt(m.timestamp)
        if year is not None and dt.year != year:
            continue
        if m.type_name in ("系统消息", "撤回", "拍一拍", "系统提醒"):
            continue
        # 最晚熬夜（00:00-04:59 越接近 04:59 越晚）
        if 0 <= dt.hour < 5:
            sc = dt.hour * 60 + dt.minute
            if sc > latest_night_score:
                latest_night_score = sc
                latest_night_time = dt.strftime("%H:%M")
                latest_night_date = dt.strftime("%Y-%m-%d")
        # 最早清晨（05:00-08:59 越接近 05:00 越早）
        elif 5 <= dt.hour < 9:
            sc = dt.hour * 60 + dt.minute
            if sc < earliest_morn_score:
                earliest_morn_score = sc
                earliest_morn_time = dt.strftime("%H:%M")
                earliest_morn_date = dt.strftime("%Y-%m-%d")
        # 5 分钟内同一人连续发言（严格 0 <= 间隔 <= 300s，防乱序误算）
        gap = m.timestamp - cur_burst_last_ts
        if cur_burst_self == m.is_sender and 0 <= gap <= 300:
            cur_burst_cnt += 1
        else:
            cur_burst_self = m.is_sender
            cur_burst_cnt = 1
            cur_burst_start_ts = m.timestamp
        cur_burst_last_ts = m.timestamp
        if cur_burst_cnt > max_burst_cnt:
            max_burst_cnt = cur_burst_cnt
            max_burst_self = m.is_sender
            s_dt = bj_dt(cur_burst_start_ts)
            max_burst_date = s_dt.strftime("%Y-%m-%d")
            max_burst_start = s_dt.strftime("%H:%M")
            max_burst_end = dt.strftime("%H:%M")
            max_burst_minutes = max(1, round((m.timestamp - cur_burst_start_ts) / 60))

    # 保留近 365 天日历热力图，完整覆盖一整年星图
    sorted_days = sorted(stats.daily_heatmap.items())
    compact_heatmap = dict(sorted_days[-365:])

    # 私聊不暴露 top_senders/member_profiles；群聊严禁暴露 wxid 或原始用户名
    def _safe_member_name(raw_n: str, idx: int) -> str:
        clean = (raw_n or "").strip()
        if not clean or clean.startswith("wxid_") or clean == session.username:
            return f"群友 #{idx}"
        return clean

    top_senders: list[dict[str, Any]] = []
    member_profiles: list[dict[str, Any]] = []
    if stats.category == "group":
        for idx, s in enumerate(stats.top_senders[:8], 1):
            top_senders.append({"name": _safe_member_name(str(s.get("name") or ""), idx), "count": int(s.get("count") or 0)})
        for idx, mp in enumerate(stats.member_profiles[:10], 1):
            member_profiles.append({
                "name": _safe_member_name(str(mp.get("name") or ""), idx),
                "count": int(mp.get("count") or 0),
                "ratio": float(mp.get("ratio") or 0.0),
                "chars": int(mp.get("chars") or 0),
                "avg_len": float(mp.get("avg_len") or 0.0),
                "night_count": int(mp.get("night_count") or 0),
                "streak_days": int(mp.get("streak_days") or 0),
            })

    ms = dict(stats.media_summary)
    return {
        "v": 3,
        "theme": "film" if theme == "film" else "nebula",
        "category": stats.category,
        "year": year,
        "scope_label": f"{year} 年度" if year else "全量时光",
        "self_name": display_self,
        "peer_name": display_peer,
        "display_name": display_peer,
        "self_avatar": self_avatar or "",
        "peer_avatar": peer_avatar or "",
        "subtitle": subtitle.strip() or "把这一年细碎的温柔，折成一封发着光的信。",
        "hide_catchphrases": bool(hide_catchphrases),
        "hide_words": bool(hide_words),
        "total_messages": stats.total_messages,
        "total_chars": stats.total_chars,
        "span_days": stats.span_days,
        "active_days": stats.active_days,
        "active_rate": min(100.0, float(stats.active_rate)),
        "daily_avg": stats.daily_avg,
        "daily_avg_active": stats.daily_avg_active,
        "sent_count": stats.sent_count,
        "received_count": stats.received_count,
        "sent_chars": stats.sent_chars,
        "received_chars": stats.received_chars,
        "avg_len_self": stats.avg_len_self,
        "avg_len_other": stats.avg_len_other,
        "first_ts": stats.first_ts,
        "last_ts": stats.last_ts,
        "longest_streak_days": stats.longest_streak_days,
        "streak_range": stats.streak_range,
        "longest_silence_hours": stats.longest_silence_hours,
        "longest_message_chars": stats.longest_message_chars,
        "longest_message_date": stats.longest_message_date,
        "laugh_self": stats.laugh_self,
        "laugh_other": stats.laugh_other,
        "good_morning_count": lang["good_morning_count"],
        "good_night_count": lang["good_night_count"],
        "earliest_morn_time": earliest_morn_time,
        "earliest_morn_date": earliest_morn_date,
        "latest_night_time": latest_night_time,
        "latest_night_date": latest_night_date,
        "max_burst_count": max_burst_cnt,
        "max_burst_who": display_self if max_burst_self else display_peer,
        "max_burst_date": max_burst_date,
        "max_burst_start": max_burst_start,
        "max_burst_end": max_burst_end,
        "max_burst_minutes": max_burst_minutes,
        "busiest_day": stats.busiest_day,
        "busiest_day_count": stats.busiest_day_count,
        "busiest_hour": stats.busiest_hour,
        "busiest_weekday": stats.busiest_weekday,
        "workday_count": stats.workday_count,
        "weekend_count": stats.weekend_count,
        "weekend_ratio": stats.weekend_ratio,
        "morning_count": stats.morning_count,
        "afternoon_count": stats.afternoon_count,
        "evening_count": stats.evening_count,
        "late_night_count": stats.late_night_count,
        "late_night_ratio": stats.late_night_ratio,
        "initiator_self": stats.initiator_self,
        "initiator_other": stats.initiator_other,
        "avg_reply_seconds": stats.avg_reply_seconds,
        "median_reply_seconds": stats.median_reply_seconds,
        "reply_p90_seconds": stats.reply_p90_seconds,
        "fast_reply_rate": stats.fast_reply_rate,
        "sync_score": stats.sync_score,
        "reply_buckets": dict(stats.reply_buckets),
        "type_counts": dict(stats.type_counts),
        "media_summary": ms,
        "top_domains": list(stats.top_domains[:6]),
        "share_places": _friendly_share_places(stats.top_domains),
        "top_file_exts": list(stats.top_file_exts[:6]),
        "seasons": seasons,
        "hourly_counts": list(stats.hourly_counts),
        "hourly_self": list(stats.hourly_self),
        "hourly_other": list(stats.hourly_other),
        "weekday_counts": list(stats.weekday_counts),
        "monthly_counts": dict(stats.monthly_counts),
        "monthly_self": dict(stats.monthly_self),
        "monthly_other": dict(stats.monthly_other),
        "top_days": list(stats.top_days[:5]),
        "milestones": list(stats.milestones[:6]),
        "daily_heatmap": compact_heatmap,
        "top_senders": top_senders,
        "member_profiles": member_profiles,
        "hot_repeats": [] if hide_catchphrases else list(stats.hot_repeats[:6]),
        "top_words": clean_words,
        "top_words_self": clean_words_self,
        "top_words_other": clean_words_other,
        "shared_words": clean_shared,
        "top_emojis": top_emojis_clean,
        "emoji_sprites": emoji_sprites,
        "pos_self": lang["pos_self"],
        "pos_other": lang["pos_other"],
        "pos_all": lang["pos_all"],
        "top_modals": lang["top_modals"],
        "catchphrases_self": [] if hide_catchphrases else lang["catchphrases_self"],
        "catchphrases_other": [] if hide_catchphrases else lang["catchphrases_other"],
        "catchphrases_all": [] if hide_catchphrases else lang["catchphrases_all"],
        "persona": {"punct_style": lang["punct_style"]},
        "relation_ext": ext.get("relation_ext") or {},
        "journey_ext": ext.get("journey_ext") or {},
        "text_depth": ext.get("text_depth") or {},
        "time_ext": ext.get("time_ext") or {},
        "topic_ext": ext.get("topic_ext") or {},
        "lang_ext": ext.get("lang_ext") or {},
    }


def encrypt_recap_payload(
    payload: dict[str, Any],
    *,
    passcode: str = "",
    theme: str = "nebula",
) -> tuple[dict[str, Any], str]:
    """用 zlib 压缩 + AES-256-GCM 对脱敏年度报告执行端到端加密。

    返回 `(envelope_dict, url_key_b64u)`；`url_key_b64u` 仅放在 URL `#k=` 片段中，绝不发给云端。
    """
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(raw_json, level=9)
    url_key = secrets.token_bytes(32)
    iv = secrets.token_bytes(12)
    clean_code = passcode.strip()

    if clean_code:
        salt = secrets.token_bytes(16)
        iterations = 60_000
        aes_key = hashlib.pbkdf2_hmac(
            "sha256",
            url_key + (":" + clean_code).encode("utf-8"),
            salt,
            iterations,
            dklen=32,
        )
        locked = True
        salt_b64 = _b64u_encode(salt)
    else:
        aes_key = url_key
        locked = False
        salt_b64 = ""
        iterations = 0

    ct = AESGCM(aes_key).encrypt(iv, compressed, None)
    envelope = {
        "v": 2,
        "z": 1,
        "locked": locked,
        "salt": salt_b64,
        "iter": iterations,
        "iv": _b64u_encode(iv),
        "ct": _b64u_encode(ct),
        "theme": "film" if theme == "film" else "nebula",
    }
    return envelope, _b64u_encode(url_key)


def decrypt_recap_envelope(
    envelope: dict[str, Any],
    url_key_b64u: str,
    *,
    passcode: str = "",
) -> dict[str, Any]:
    """与前端 Web Crypto API 严格对称的本地解密校验（兼容压缩与未压缩旧版本）。"""
    url_key = _b64u_decode(url_key_b64u)
    if envelope.get("locked"):
        salt = _b64u_decode(str(envelope["salt"]))
        iterations = int(envelope.get("iter") or 60_000)
        aes_key = hashlib.pbkdf2_hmac(
            "sha256",
            url_key + (":" + passcode.strip()).encode("utf-8"),
            salt,
            iterations,
            dklen=32,
        )
    else:
        aes_key = url_key
    iv = _b64u_decode(str(envelope["iv"]))
    ct = _b64u_decode(str(envelope["ct"]))
    plain = AESGCM(aes_key).decrypt(iv, ct, None)
    if envelope.get("z") == 1:
        plain = zlib.decompress(plain)
    return json.loads(plain.decode("utf-8"))


def generate_qr_svg(url: str) -> str:
    """纯离线生成清晰 SVG 二维码（供桌面端手机扫码直开）。"""
    import segno

    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=5, border=2, xmldecl=False, dark="#111827", light="#ffffff")
    return buf.getvalue().decode("utf-8")


# --- Keychain 托管分享云端配置 ---


def get_share_config(store: KeychainStore | None = None) -> tuple[str, str | None]:
    kc = store or MacOSKeychainStore()
    endpoint = DEFAULT_SHARE_ENDPOINT
    token: str | None = None
    try:
        saved_ep = kc.get_passphrase(_KEYCHAIN_SHARE_ENDPOINT)
        if saved_ep and saved_ep.startswith(("https://", "http://")):
            endpoint = saved_ep.rstrip("/")
    except KeychainError:
        pass
    try:
        token = kc.get_passphrase(_KEYCHAIN_SHARE_TOKEN)
    except KeychainError:
        token = None
    return endpoint, token


def set_share_config(endpoint: str, admin_token: str, store: KeychainStore | None = None) -> None:
    kc = store or MacOSKeychainStore()
    clean_ep = endpoint.strip().rstrip("/")
    if not clean_ep.startswith(("https://", "http://")):
        raise ValueError("分享服务地址必须以 https:// 或 http:// 开头")
    kc.set_passphrase(_KEYCHAIN_SHARE_ENDPOINT, clean_ep)
    if admin_token.strip():
        kc.set_passphrase(_KEYCHAIN_SHARE_TOKEN, admin_token.strip())


# --- 本地已分享链接台账（0600 权限）---


@dataclass(slots=True)
class ShareRecord:
    share_id: str
    url: str
    title: str
    scope_label: str
    theme: str
    locked: bool
    created_at: int
    expires_at: int  # 0 表示手动撤销前一直有效
    status: str = "active"  # active | revoked | expired
    endpoint: str = DEFAULT_SHARE_ENDPOINT

    def effective_status(self, now: int | None = None) -> str:
        if self.status == "revoked":
            return "revoked"
        ts = int(now if now is not None else time.time())
        if self.expires_at > 0 and ts >= self.expires_at:
            return "expired"
        return "active"

    def to_dict(self, now: int | None = None) -> dict[str, Any]:
        d = asdict(self)
        d["effective_status"] = self.effective_status(now)
        return d


class ShareRegistry:
    """持久化管理本机创建的所有加密分享链接（`~/.wechat-export/shares.json`, 0600）。"""

    def __init__(self, path: Path = _SHARES_FILE) -> None:
        self.path = Path(path)

    def _load(self) -> list[ShareRecord]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
            out: list[ShareRecord] = []
            for item in raw:
                if not isinstance(item, dict) or not item.get("share_id"):
                    continue
                out.append(ShareRecord(
                    share_id=str(item["share_id"]),
                    url=str(item.get("url") or ""),
                    title=str(item.get("title") or "年度报告"),
                    scope_label=str(item.get("scope_label") or "全量时光"),
                    theme=str(item.get("theme") or "nebula"),
                    locked=bool(item.get("locked", False)),
                    created_at=int(item.get("created_at") or 0),
                    expires_at=int(item.get("expires_at") or 0),
                    status=str(item.get("status") or "active"),
                    endpoint=str(item.get("endpoint") or DEFAULT_SHARE_ENDPOINT),
                ))
            return out
        except Exception:
            return []

    def _save(self, records: Sequence[ShareRecord]) -> None:
        ensure_private_dir(self.path.parent)
        write_secure_text(
            self.path,
            json.dumps([asdict(r) for r in records], ensure_ascii=False, indent=2),
        )

    def list_records(self) -> list[ShareRecord]:
        recs = self._load()
        recs.sort(key=lambda r: r.created_at, reverse=True)
        return recs

    def add(self, rec: ShareRecord) -> None:
        recs = [r for r in self._load() if r.share_id != rec.share_id]
        recs.insert(0, rec)
        self._save(recs)

    def get(self, share_id: str) -> ShareRecord | None:
        for r in self._load():
            if r.share_id == share_id:
                return r
        return None

    def mark_revoked(self, share_id: str) -> bool:
        recs = self._load()
        changed = False
        for r in recs:
            if r.share_id == share_id:
                r.status = "revoked"
                changed = True
        if changed:
            self._save(recs)
        return changed

    def remove(self, share_id: str) -> bool:
        recs = self._load()
        new_recs = [r for r in recs if r.share_id != share_id]
        if len(new_recs) == len(recs):
            return False
        self._save(new_recs)
        return True

    def purge_inactive(self) -> int:
        now = int(time.time())
        recs = self._load()
        kept = [r for r in recs if r.effective_status(now) == "active"]
        removed = len(recs) - len(kept)
        if removed:
            self._save(kept)
        return removed


# --- Cloudflare Worker 云端交互 ---


def publish_encrypted_share(
    envelope: dict[str, Any],
    url_key_b64u: str,
    *,
    ttl_seconds: int = 7 * 86400,
    endpoint: str,
    admin_token: str,
) -> tuple[str, str, int]:
    """将已本地加密的密文包上传至 Cloudflare Worker KV，返回 `(share_id, full_url, expires_at)`。"""
    if not admin_token:
        raise RuntimeError("尚未配置分享服务管理 Token（请检查设置或重新部署分享服务）")
    body = json.dumps({
        "envelope": envelope,
        "ttl_seconds": int(ttl_seconds),
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{endpoint.rstrip('/')}/api/share",
        data=body,
        headers={
            "Authorization": f"Bearer {admin_token}",
            "Content-Type": "application/json",
            "User-Agent": "WeChatExport/0.2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"上传分享密文失败 (HTTP {exc.code}): {detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"连接分享服务失败: {exc}") from exc

    share_id = str(res.get("id") or "")
    if not share_id:
        raise RuntimeError("分享服务未返回有效短码")
    expires_at = int(res.get("expires_at") or 0)
    full_url = f"{endpoint.rstrip('/')}/s/{share_id}#k={url_key_b64u}"
    return share_id, full_url, expires_at


def revoke_remote_share(share_id: str, *, endpoint: str, admin_token: str) -> None:
    """立即从 Cloudflare KV 物理删除指定分享密文。"""
    if not admin_token:
        raise RuntimeError("尚未配置分享服务管理 Token")
    req = urllib.request.Request(
        f"{endpoint.rstrip('/')}/api/share/{share_id}",
        headers={
            "Authorization": f"Bearer {admin_token}",
            "User-Agent": "WeChatExport/0.2.0",
        },
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status not in (200, 204, 404):
                raise RuntimeError(f"远程销毁失败 (HTTP {resp.status})")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return
        detail = exc.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"远程销毁失败 (HTTP {exc.code}): {detail}") from exc
