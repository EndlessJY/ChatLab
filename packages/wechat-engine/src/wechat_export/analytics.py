"""离线统计分析与 7 维度年度报告引擎（纯本地计算、零外部 CDN）。

报告结构对标现代可视化体验（7 大 Tab：总览 / 关系 / 历程 / 类型 / 时间 / 话题 / 语言偏好）：
- 总览：渐变大主卡、5 大核心指标、带月份标签与色阶图例的年度圆角贡献热力图、8 项关键指标网格、类型与双方占比
- 关系：双方条数/字数对比、破冰发起、秒回率、平均回复时长、回复延迟分布、最长沉默期、成员发言排行
- 历程：首次对话与条数里程碑、月度双线趋势面积图（我 vs 对方）、Top 10 最热闹日期
- 类型：SVG 环形占比、全类型精细条形分布、语音/图片/视频/文件/红包/转账/通话汇总
- 时间：24 小时堆叠分布、星期分布、工作日 vs 周末、7×24 热力矩阵、早/午/晚/深夜四时段
- 话题：高频词云（梯度字号配色）、高频链接域名、文件扩展名分布
- 语言偏好：平均消息长度、标点偏好（？/！/～/…）、笑声指数、常用表情排行、双方口头禅 Top 10
- 同时支持导出 ChatLab 标准 JSONL 格式与 7 Tab 交互式离线 HTML 年度报告
"""

from __future__ import annotations

import datetime
import html
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Sequence
from urllib.parse import urlparse

from wechat_export.emoji_map import count_inline_emojis, render_inline_emojis
from wechat_export.models import Message, Session
from wechat_export.tz import bj_date, bj_dt
from wechat_export.wechat_emoji import get_wechat_emoji_bundle

_STOP_WORDS = frozenset({
    "的", "了", "是", "我", "你", "他", "她", "它", "我们", "你们", "他们", "咱们",
    "我的", "你的", "他的", "她的", "它的", "自己的", "大家", "别人", "人家",
    "在", "有", "和", "就", "不", "人", "都", "一", "一个", "上", "下", "也", "还",
    "很", "到", "说", "要", "去", "会", "着", "没有", "没", "看", "好", "自己",
    "这", "那", "吗", "呢", "吧", "啊", "哦", "嗯", "呀", "啦", "哈", "嘛", "哇",
    "嗯嗯", "嗯呐", "嗯呢", "好的", "好的呢", "好的啦", "好的呀", "好哒", "好滴", "好嘞", "好吧", "行吧",
    "哈哈", "哈哈哈", "哈哈哈哈", "哈哈哈哈哈", "嘿嘿", "嘿嘿嘿", "呵呵",
    "什么", "怎么", "怎样", "为什么", "为啥", "干嘛", "干啥", "哪里", "哪儿", "哪个", "哪些", "多少", "几个",
    "可以", "可能", "应该", "必须", "需要", "想要", "觉得", "感觉", "知道", "明白", "以为", "发现", "看看",
    "这个", "那个", "这些", "那些", "这里", "那里", "这边", "那边", "这样", "那样", "这么", "那么",
    "还是", "但是", "可是", "不过", "因为", "所以", "然后", "接着", "如果", "要是", "虽然", "即使",
    "就是", "只是", "只有", "只要", "而且", "并且", "或者", "以及", "其实", "确实", "本来", "原来",
    "一下", "一会儿", "一会", "一点", "有点", "有些", "一起", "一直", "一样", "一般", "一定", "一边",
    "已经", "正在", "刚刚", "刚才", "马上", "立刻", "突然", "总是", "经常", "平时", "偶尔", "有时候",
    "今天", "明天", "昨天", "前天", "后天", "今年", "明年", "去年", "现在", "以后", "以前", "之前", "之后",
    "早上", "上午", "中午", "下午", "晚上", "今晚", "明早", "昨晚", "白天", "时候", "时间", "每天", "天天",
    "真的", "真是", "不是", "是不是", "是不", "还有", "不会", "不能", "不要", "不用", "不行", "不好", "不错",
    "出来", "起来", "回来", "回去", "过去", "过来", "上去", "下去", "进来", "进去", "开始", "结束", "完成",
    "好好", "慢慢", "快点", "早点", "晚点", "太好了", "没什么", "没关系", "没事", "不用谢", "差不多",
    "东西", "事情", "问题", "地方", "方面", "意思", "情况", "样子", "办法", "机会",
    "the", "and", "for", "that", "this", "with", "you", "are", "not", "have",
    "from", "but", "was", "were", "can", "will", "just", "like", "what", "when", "http", "https",
})

_BAD_BOUNDARY_CHARS = frozenset("了的得地着过呢吗嘛吧啊呀哦噢啦哈哇哟呗咧咯喽哒捏")
_WORD_EN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,18}$")
_WORD_ZH_RE = re.compile(r"^[\u4e00-\u9fff]{2,6}$")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,20}|[\u4e00-\u9fff]{2,8}")
_EMOJI_STRIP_RE = re.compile(r"\[[A-Za-z0-9!\-\u4e00-\u9fff]{1,14}\]")
_URL_RE = re.compile(r"https?://\S+")
_LAUGH_RE = re.compile(r"哈哈+|嘿嘿+|呵呵+|笑死|2333+|hhh+", re.I)
_MODAL_PARTICLES = ("啊", "呢", "吧", "哦", "嗯", "嘛", "呀", "哈", "诶", "哎")
_CONVERSATION_GAP_SEC = 4 * 3600

_JIEBA_READY: bool | None = None


def _tokenize_for_wordcloud(text: str) -> list[str]:
    """基于 jieba 词典的精准中文分词（杜绝“饭了/是不/了哈”等错误滑窗残词）。"""
    global _JIEBA_READY
    if not text:
        return []
    cleaned = _URL_RE.sub(" ", _EMOJI_STRIP_RE.sub(" ", text))
    if not cleaned.strip():
        return []

    if _JIEBA_READY is None:
        try:
            import logging
            import jieba

            jieba.setLogLevel(logging.ERROR)
            # 补充高频亲密与日常完整词，防止被拆散
            for custom_w in ("早安", "晚安", "抱抱", "亲亲", "想你", "爱你", "加油", "辛苦啦", "好梦", "吃饭", "奶茶", "火锅", "咖啡", "散步", "电影", "周末", "加班", "下班", "上班", "开心", "可爱", "温柔", "宝宝", "老公", "老婆", "宝贝"):
                jieba.add_word(custom_w, freq=50000)
            _JIEBA_READY = True
        except Exception:
            _JIEBA_READY = False

    raw_tokens: list[str]
    if _JIEBA_READY:
        import jieba

        raw_tokens = list(jieba.cut(cleaned, cut_all=False))
    else:
        raw_tokens = _WORD_RE.findall(cleaned)

    out: list[str] = []
    for tok in raw_tokens:
        w = tok.strip()
        if len(w) < 2:
            continue
        wl = w.lower()
        if wl in _STOP_WORDS:
            continue
        if _WORD_ZH_RE.match(w):
            # 过滤首尾带虚词/语气词的残片（如“了哈”“饭了”“的不”），保留叠词如“抱抱”“宝宝”
            if w[0] != w[-1] and (w[0] in _BAD_BOUNDARY_CHARS or w[-1] in _BAD_BOUNDARY_CHARS):
                continue
            # 过滤纯叠字笑声或无意义重复字（非亲昵词）
            if len(set(w)) == 1 and w not in ("宝宝", "抱抱", "亲亲", "贴贴", "乖乖", "慢慢", "岁岁", "年年", "多多"):
                continue
            out.append(w)
        elif _WORD_EN_RE.match(w):
            out.append(wl)
    return out


@dataclass(slots=True)
class SessionStats:
    talker: str
    display_name: str
    category: str
    year: int | None
    total_messages: int
    total_chars: int
    span_days: int
    active_days: int
    active_rate: float
    daily_avg: float
    sent_count: int
    received_count: int
    sent_chars: int
    received_chars: int
    first_ts: int
    last_ts: int
    longest_streak_days: int
    streak_range: str
    longest_silence_hours: float
    busiest_day: str
    busiest_day_count: int
    busiest_hour: int
    busiest_weekday: int
    weekend_ratio: float
    late_night_count: int
    late_night_ratio: float
    morning_count: int
    afternoon_count: int
    evening_count: int
    initiator_self: int
    initiator_other: int
    avg_reply_seconds: float | None
    fast_reply_rate: float  # <= 60s 占比
    median_reply_seconds: float | None = None
    reply_p90_seconds: float | None = None
    sync_score: int = 0
    workday_count: int = 0
    weekend_count: int = 0
    daily_avg_active: float = 0.0
    avg_len_self: float = 0.0
    avg_len_other: float = 0.0
    longest_message_chars: int = 0
    longest_message_date: str = "-"
    laugh_self: int = 0
    laugh_other: int = 0
    punct_stats: dict[str, int] = field(default_factory=dict)
    modal_particles: dict[str, int] = field(default_factory=dict)
    hot_repeats: list[dict[str, object]] = field(default_factory=list)
    member_profiles: list[dict[str, object]] = field(default_factory=list)
    type_counts: dict[str, int] = field(default_factory=dict)
    media_summary: dict[str, int] = field(default_factory=dict)
    hourly_self: list[int] = field(default_factory=lambda: [0] * 24)
    hourly_other: list[int] = field(default_factory=lambda: [0] * 24)
    hourly_counts: list[int] = field(default_factory=lambda: [0] * 24)
    weekday_counts: list[int] = field(default_factory=lambda: [0] * 7)
    weekday_hour_matrix: list[list[int]] = field(default_factory=lambda: [[0] * 24 for _ in range(7)])
    reply_buckets: dict[str, int] = field(default_factory=dict)
    monthly_counts: dict[str, int] = field(default_factory=dict)
    monthly_self: dict[str, int] = field(default_factory=dict)
    monthly_other: dict[str, int] = field(default_factory=dict)
    top_days: list[dict[str, object]] = field(default_factory=list)
    milestones: list[dict[str, object]] = field(default_factory=list)
    top_senders: list[dict[str, object]] = field(default_factory=list)
    top_words: list[dict[str, object]] = field(default_factory=list)
    top_words_self: list[dict[str, object]] = field(default_factory=list)
    top_words_other: list[dict[str, object]] = field(default_factory=list)
    shared_words: list[dict[str, object]] = field(default_factory=list)
    top_domains: list[dict[str, object]] = field(default_factory=list)
    top_file_exts: list[dict[str, object]] = field(default_factory=list)
    top_emojis: list[dict[str, object]] = field(default_factory=list)
    daily_heatmap: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "talker": self.talker,
            "display_name": self.display_name,
            "category": self.category,
            "year": self.year,
            "total_messages": self.total_messages,
            "total_chars": self.total_chars,
            "span_days": self.span_days,
            "active_days": self.active_days,
            "active_rate": self.active_rate,
            "daily_avg": self.daily_avg,
            "sent_count": self.sent_count,
            "received_count": self.received_count,
            "sent_chars": self.sent_chars,
            "received_chars": self.received_chars,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "longest_streak_days": self.longest_streak_days,
            "streak_range": self.streak_range,
            "longest_silence_hours": self.longest_silence_hours,
            "busiest_day": self.busiest_day,
            "busiest_day_count": self.busiest_day_count,
            "busiest_hour": self.busiest_hour,
            "busiest_weekday": self.busiest_weekday,
            "weekend_ratio": self.weekend_ratio,
            "late_night_count": self.late_night_count,
            "late_night_ratio": self.late_night_ratio,
            "morning_count": self.morning_count,
            "afternoon_count": self.afternoon_count,
            "evening_count": self.evening_count,
            "initiator_self": self.initiator_self,
            "initiator_other": self.initiator_other,
            "avg_reply_seconds": self.avg_reply_seconds,
            "median_reply_seconds": self.median_reply_seconds,
            "reply_p90_seconds": self.reply_p90_seconds,
            "fast_reply_rate": self.fast_reply_rate,
            "sync_score": self.sync_score,
            "workday_count": self.workday_count,
            "weekend_count": self.weekend_count,
            "daily_avg_active": self.daily_avg_active,
            "avg_len_self": self.avg_len_self,
            "avg_len_other": self.avg_len_other,
            "longest_message_chars": self.longest_message_chars,
            "longest_message_date": self.longest_message_date,
            "laugh_self": self.laugh_self,
            "laugh_other": self.laugh_other,
            "punct_stats": self.punct_stats,
            "modal_particles": self.modal_particles,
            "hot_repeats": self.hot_repeats,
            "member_profiles": self.member_profiles,
            "type_counts": self.type_counts,
            "media_summary": self.media_summary,
            "hourly_self": self.hourly_self,
            "hourly_other": self.hourly_other,
            "hourly_counts": self.hourly_counts,
            "weekday_counts": self.weekday_counts,
            "weekday_hour_matrix": self.weekday_hour_matrix,
            "reply_buckets": self.reply_buckets,
            "monthly_counts": self.monthly_counts,
            "monthly_self": self.monthly_self,
            "monthly_other": self.monthly_other,
            "top_days": self.top_days,
            "milestones": self.milestones,
            "top_senders": self.top_senders,
            "top_words": self.top_words,
            "top_words_self": self.top_words_self,
            "top_words_other": self.top_words_other,
            "shared_words": self.shared_words,
            "top_domains": self.top_domains,
            "top_file_exts": self.top_file_exts,
            "top_emojis": self.top_emojis,
            "daily_heatmap": self.daily_heatmap,
        }


def _longest_streak_info(sorted_days: list[datetime.date]) -> tuple[int, str]:
    if not sorted_days:
        return 0, "-"
    best = cur = 1
    best_start = best_end = cur_start = sorted_days[0]
    for i in range(1, len(sorted_days)):
        if (sorted_days[i] - sorted_days[i - 1]).days == 1:
            cur += 1
            if cur > best:
                best = cur
                best_start, best_end = cur_start, sorted_days[i]
        else:
            cur = 1
            cur_start = sorted_days[i]
    return best, f"{best_start.strftime('%m/%d')} - {best_end.strftime('%m/%d')}"


def compute_session_stats(
    session: Session,
    messages: Sequence[Message],
    *,
    name_map: dict[str, str] | None = None,
    year: int | None = None,
) -> SessionStats:
    """计算单个会话（或全量合并消息）的 7 维度深度统计指标。"""
    names = name_map or {}
    filtered: list[Message] = []
    for m in messages:
        if m.timestamp <= 0:
            continue
        if year is not None and bj_dt(m.timestamp).year != year:
            continue
        filtered.append(m)

    if not filtered:
        return SessionStats(
            talker=session.username, display_name=session.display_name, category=session.category,
            year=year, total_messages=0, total_chars=0, span_days=0, active_days=0,
            active_rate=0.0, daily_avg=0.0, sent_count=0, received_count=0,
            sent_chars=0, received_chars=0, first_ts=0, last_ts=0,
            longest_streak_days=0, streak_range="-", longest_silence_hours=0.0,
            busiest_day="-", busiest_day_count=0, busiest_hour=0, busiest_weekday=0,
            weekend_ratio=0.0, late_night_count=0, late_night_ratio=0.0,
            morning_count=0, afternoon_count=0, evening_count=0,
            initiator_self=0, initiator_other=0, avg_reply_seconds=None,
            fast_reply_rate=0.0, avg_len_self=0.0, avg_len_other=0.0,
            longest_message_chars=0, longest_message_date="-",
            laugh_self=0, laugh_other=0,
        )

    sent = received = sent_chars = received_chars = 0
    sent_text_cnt = received_text_cnt = 0
    late_night = morning = afternoon = evening = weekend = 0
    init_self = init_other = 0
    laugh_self = laugh_other = 0
    max_silence_sec = 0

    type_counter: Counter[str] = Counter()
    hourly = [0] * 24
    hourly_self = [0] * 24
    hourly_other = [0] * 24
    weekday = [0] * 7
    matrix = [[0] * 24 for _ in range(7)]
    reply_buckets = {"<1分钟": 0, "1-5分钟": 0, "5-30分钟": 0, "30-180分钟": 0, ">3小时": 0}
    monthly: Counter[str] = Counter()
    monthly_self: Counter[str] = Counter()
    monthly_other: Counter[str] = Counter()
    daily: Counter[str] = Counter()
    sender_counter: Counter[str] = Counter()
    sender_chars: Counter[str] = Counter()
    sender_text_cnt: Counter[str] = Counter()
    sender_night: Counter[str] = Counter()
    sender_days: dict[str, set[datetime.date]] = {}
    repeat_counter: Counter[str] = Counter()
    modal_counter: Counter[str] = Counter()
    word_all: Counter[str] = Counter()
    word_self: Counter[str] = Counter()
    word_other: Counter[str] = Counter()
    domain_counter: Counter[str] = Counter()
    ext_counter: Counter[str] = Counter()
    emoji_counter: Counter[str] = Counter()
    punct = Counter()
    dates_set: set[datetime.date] = set()
    milestones: list[dict[str, object]] = []
    milestone_marks = {1, 100, 500, 1000, 5000, 10000, 20000, 50000, 100000}

    longest_chars = 0
    longest_date = "-"
    reply_deltas: list[int] = []
    prev_msg: Message | None = None

    for idx, m in enumerate(filtered, start=1):
        dt = bj_dt(m.timestamp)
        day_str = dt.strftime("%Y-%m-%d")
        month_str = dt.strftime("%Y-%m")
        dates_set.add(dt.date())
        daily[day_str] += 1
        monthly[month_str] += 1
        hourly[dt.hour] += 1
        weekday[dt.weekday()] += 1
        matrix[dt.weekday()][dt.hour] += 1
        if dt.weekday() >= 5:
            weekend += 1
        if 0 <= dt.hour < 6:
            late_night += 1
        elif 6 <= dt.hour < 12:
            morning += 1
        elif 12 <= dt.hour < 18:
            afternoon += 1
        else:
            evening += 1

        if m.is_sender:
            sent += 1
            hourly_self[dt.hour] += 1
            monthly_self[month_str] += 1
        else:
            received += 1
            hourly_other[dt.hour] += 1
            monthly_other[month_str] += 1

        if idx in milestone_marks:
            milestones.append({"count": idx, "date": day_str, "type": m.type_name})

        type_counter[m.type_name] += 1
        sender_key = m.sender_username or ("我" if m.is_sender else "对方")
        if m.type_name not in ("系统消息", "撤回", "拍一拍", "系统提醒"):
            sender_counter[sender_key] += 1
            sender_days.setdefault(sender_key, set()).add(dt.date())
            if 0 <= dt.hour < 6:
                sender_night[sender_key] += 1

        if prev_msg is None or (m.timestamp - prev_msg.timestamp) >= _CONVERSATION_GAP_SEC:
            if prev_msg is not None:
                gap = m.timestamp - prev_msg.timestamp
                if gap > max_silence_sec:
                    max_silence_sec = gap
            if m.is_sender:
                init_self += 1
            else:
                init_other += 1
        elif prev_msg.is_sender != m.is_sender:
            delta = m.timestamp - prev_msg.timestamp
            if 0 < delta <= 3600 * 12:
                reply_deltas.append(delta)
                if delta < 60:
                    reply_buckets["<1分钟"] += 1
                elif delta < 300:
                    reply_buckets["1-5分钟"] += 1
                elif delta < 1800:
                    reply_buckets["5-30分钟"] += 1
                elif delta < 10800:
                    reply_buckets["30-180分钟"] += 1
                else:
                    reply_buckets[">3小时"] += 1
        prev_msg = m

        # 链接域名与文件扩展名
        if m.type_name == "链接" and m.extra.get("url"):
            try:
                host = urlparse(m.extra["url"]).netloc.lower()
                if host:
                    domain_counter[host.removeprefix("www.")] += 1
            except Exception:
                pass
        if m.type_name == "文件":
            ext = (m.extra.get("fileext") or "").lower().lstrip(".")
            if not ext and m.extra.get("filename"):
                fn = m.extra["filename"]
                if "." in fn:
                    ext = fn.rsplit(".", 1)[-1].lower()[:8]
            if ext:
                ext_counter[ext] += 1

        if m.type_name == "文本" and m.content:
            clen = len(m.content)
            sender_chars[sender_key] += clen
            sender_text_cnt[sender_key] += 1
            norm_txt = m.content.strip()
            if 1 <= len(norm_txt) <= 24 and not norm_txt.startswith("["):
                repeat_counter[norm_txt] += 1
            for mp in _MODAL_PARTICLES:
                cnt_mp = m.content.count(mp)
                if cnt_mp:
                    modal_counter[mp] += cnt_mp
            if m.is_sender:
                sent_chars += clen
                sent_text_cnt += 1
                laugh_self += len(_LAUGH_RE.findall(m.content))
            else:
                received_chars += clen
                received_text_cnt += 1
                laugh_other += len(_LAUGH_RE.findall(m.content))
            if clen > longest_chars:
                longest_chars = clen
                longest_date = day_str
            punct["问号 ？"] += m.content.count("?") + m.content.count("？")
            punct["感叹号 ！"] += m.content.count("!") + m.content.count("！")
            punct["波浪号 ～"] += m.content.count("~") + m.content.count("～")
            punct["省略号 …"] += m.content.count("…") + m.content.count("...")
            for tok, cnt in count_inline_emojis(m.content).items():
                emoji_counter[tok] += cnt
            target_counter = word_self if m.is_sender else word_other
            for tok in _tokenize_for_wordcloud(m.content):
                word_all[tok] += 1
                target_counter[tok] += 1

    total = len(filtered)
    first_dt = bj_date(filtered[0].timestamp)
    last_dt = bj_date(filtered[-1].timestamp)
    span_days = max(1, (last_dt - first_dt).days + 1)
    active_days = len(dates_set)
    streak_days, streak_range = _longest_streak_info(sorted(dates_set))
    busiest_day, busiest_cnt = daily.most_common(1)[0]
    busiest_hour = max(range(24), key=lambda h: hourly[h])
    busiest_weekday = max(range(7), key=lambda w: weekday[w])
    avg_reply = round(sum(reply_deltas) / len(reply_deltas), 1) if reply_deltas else None
    median_reply = None
    p90_reply = None
    if reply_deltas:
        s_deltas = sorted(reply_deltas)
        mid = len(s_deltas) // 2
        median_reply = float(s_deltas[mid] if len(s_deltas) % 2 else (s_deltas[mid - 1] + s_deltas[mid]) / 2.0)
        p90_reply = float(s_deltas[min(len(s_deltas) - 1, int(len(s_deltas) * 0.9))])
    fast_rate = round(reply_buckets["<1分钟"] / len(reply_deltas) * 100, 1) if reply_deltas else 0.0

    # 默契度综合评分 (0-100): 秒回率 + 活跃时段重合度 + 双方高频词重合度
    hs_sum = sum(hourly_self) or 1
    ho_sum = sum(hourly_other) or 1
    hour_overlap = sum(min(hourly_self[h] / hs_sum, hourly_other[h] / ho_sum) for h in range(24))
    ws_set = {w for w, _ in word_self.most_common(40)}
    wo_set = {w for w, _ in word_other.most_common(40)}
    shared_common = sorted(
        (
            {
                "word": w,
                "self_count": word_self.get(w, 0),
                "other_count": word_other.get(w, 0),
                "count": word_self.get(w, 0) + word_other.get(w, 0),
            }
            for w in (ws_set & wo_set)
        ),
        key=lambda x: -x["count"],
    )[:20]
    word_jacc = (len(ws_set & wo_set) / len(ws_set | wo_set)) if (ws_set | wo_set) else 0.0
    reply_score = min(1.0, fast_rate / 70.0) if reply_deltas else 0.4
    sync_score = int(round((reply_score * 0.40 + hour_overlap * 0.35 + min(1.0, word_jacc * 2.5) * 0.25) * 100))
    sync_score = max(0, min(100, sync_score))

    emoji_bundle = get_wechat_emoji_bundle()
    top_emojis_out = [
        {
            "emoji": render_inline_emojis(e),
            "raw": e,
            "count": c,
            "file": emoji_bundle.resolve_filename(e) or "",
        }
        for e, c in emoji_counter.most_common(20)
    ]

    member_profiles = []
    for u, c in sender_counter.most_common(15):
        s_st, _ = _longest_streak_info(sorted(sender_days.get(u, ())))
        tcnt = sender_text_cnt.get(u, 0)
        ch = sender_chars.get(u, 0)
        member_profiles.append({
            "username": u,
            "name": names.get(u, u),
            "count": c,
            "ratio": round(c / max(1, total) * 100, 1),
            "chars": ch,
            "avg_len": round(ch / tcnt, 1) if tcnt else 0.0,
            "night_count": sender_night.get(u, 0),
            "streak_days": s_st,
        })

    hot_repeats = [{"text": t, "count": c} for t, c in repeat_counter.most_common(12) if c >= 3]

    media_summary = {
        "图片": type_counter.get("图片", 0),
        "语音": type_counter.get("语音", 0),
        "视频": type_counter.get("视频", 0),
        "表情": type_counter.get("表情", 0),
        "文件": type_counter.get("文件", 0),
        "链接": type_counter.get("链接", 0),
        "红包": type_counter.get("红包", 0),
        "转账": type_counter.get("转账", 0),
        "通话": type_counter.get("音视频通话", 0),
    }

    return SessionStats(
        talker=session.username,
        display_name=session.display_name,
        category=session.category,
        year=year,
        total_messages=total,
        total_chars=sent_chars + received_chars,
        span_days=span_days,
        active_days=active_days,
        active_rate=round(active_days / span_days * 100, 1),
        daily_avg=round(total / span_days, 1),
        sent_count=sent,
        received_count=received,
        sent_chars=sent_chars,
        received_chars=received_chars,
        first_ts=filtered[0].timestamp,
        last_ts=filtered[-1].timestamp,
        longest_streak_days=streak_days,
        streak_range=streak_range,
        longest_silence_hours=round(max_silence_sec / 3600, 1),
        busiest_day=busiest_day,
        busiest_day_count=busiest_cnt,
        busiest_hour=busiest_hour,
        busiest_weekday=busiest_weekday,
        weekend_ratio=round(weekend / total * 100, 1),
        late_night_count=late_night,
        late_night_ratio=round(late_night / total * 100, 1),
        morning_count=morning,
        afternoon_count=afternoon,
        evening_count=evening,
        initiator_self=init_self,
        initiator_other=init_other,
        avg_reply_seconds=avg_reply,
        median_reply_seconds=median_reply,
        reply_p90_seconds=p90_reply,
        fast_reply_rate=fast_rate,
        sync_score=sync_score,
        workday_count=total - weekend,
        weekend_count=weekend,
        daily_avg_active=round(total / max(1, active_days), 1),
        avg_len_self=round(sent_chars / sent_text_cnt, 1) if sent_text_cnt else 0.0,
        avg_len_other=round(received_chars / received_text_cnt, 1) if received_text_cnt else 0.0,
        longest_message_chars=longest_chars,
        longest_message_date=longest_date,
        laugh_self=laugh_self,
        laugh_other=laugh_other,
        punct_stats=dict(punct),
        modal_particles=dict(modal_counter.most_common(10)),
        hot_repeats=hot_repeats,
        member_profiles=member_profiles,
        type_counts=dict(type_counter.most_common()),
        media_summary=media_summary,
        hourly_self=hourly_self,
        hourly_other=hourly_other,
        hourly_counts=hourly,
        weekday_counts=weekday,
        weekday_hour_matrix=matrix,
        reply_buckets=reply_buckets,
        monthly_counts=dict(sorted(monthly.items())),
        monthly_self=dict(sorted(monthly_self.items())),
        monthly_other=dict(sorted(monthly_other.items())),
        top_days=[{"date": d, "count": c} for d, c in daily.most_common(10)],
        milestones=milestones,
        top_senders=[{"username": u, "name": names.get(u, u), "count": c} for u, c in sender_counter.most_common(20)],
        top_words=[{"word": w, "count": c} for w, c in word_all.most_common(40)],
        top_words_self=[{"word": w, "count": c} for w, c in word_self.most_common(12)],
        top_words_other=[{"word": w, "count": c} for w, c in word_other.most_common(12)],
        shared_words=shared_common,
        top_domains=[{"domain": d, "count": c} for d, c in domain_counter.most_common(10)],
        top_file_exts=[{"ext": e, "count": c} for e, c in ext_counter.most_common(10)],
        top_emojis=top_emojis_out,
        daily_heatmap=dict(sorted(daily.items())),
    )


def render_chatlab_jsonl(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
    owner_id: str | None = None,
) -> str:
    """导出严格通过 `clb validate` 校验的 ChatLab JSONL v0.0.2 格式（对齐 ChatLab 0.38.0 原生枚举）。"""
    names = name_map or {}
    ordered = sorted(messages, key=lambda m: (m.timestamp, m.sort_seq, m.server_id, m.local_id))

    # 识别本人 platformId（确保 meta.ownerId 命中 member，解锁 3D 关系星系/双方对比/主动发起等能力）
    resolved_owner = owner_id
    if not resolved_owner:
        for m in ordered:
            if m.is_sender and m.sender_username:
                resolved_owner = m.sender_username
                break
    if not resolved_owner:
        resolved_owner = "self"

    # 收集唯一成员列表
    members: dict[str, str] = {resolved_owner: "我"}
    for m in ordered:
        pid = m.sender_username or (resolved_owner if m.is_sender else (session.username or "other"))
        if pid not in members:
            members[pid] = "我" if m.is_sender else names.get(pid, pid or session.display_name)

    meta: dict[str, object] = {
        "name": session.display_name,
        "platform": "weixin",
        "type": "group" if session.category == "group" else "private",
        "ownerId": resolved_owner,
    }
    if session.category == "group":
        meta["groupId"] = session.username

    lines = [
        json.dumps(
            {
                "_type": "header",
                "chatlab": {
                    "version": "0.0.2",
                    "exportedAt": int(datetime.datetime.now().timestamp()),
                    "generator": "WeChatExport",
                },
                "meta": meta,
            },
            ensure_ascii=False,
        )
    ]
    for pid, acc_name in members.items():
        lines.append(
            json.dumps(
                {
                    "_type": "member",
                    "platformId": pid,
                    "accountName": acc_name,
                },
                ensure_ascii=False,
            )
        )

    # 严格对齐 ChatLab 0.38.0 MessageType 枚举
    type_map = {
        "文本": 0,
        "图片": 1,
        "语音": 2,
        "视频": 3,
        "文件": 4,
        "表情": 5,
        "链接": 7,
        "位置": 8,
        "红包": 20,
        "转账": 21,
        "拍一拍": 22,
        "音视频通话": 23,
        "小程序": 24,
        "视频号": 24,
        "引用回复": 25,
        "合并转发": 26,
        "笔记": 26,
        "名片": 27,
        "系统消息": 80,
        "系统提醒": 80,
        "好友验证": 80,
        "群公告": 80,
        "撤回": 81,
    }
    for m in ordered:
        pid = m.sender_username or (resolved_owner if m.is_sender else (session.username or "other"))
        sname = members.get(pid, "我" if m.is_sender else session.display_name)
        lines.append(
            json.dumps(
                {
                    "_type": "message",
                    "sender": pid,
                    "accountName": sname,
                    "timestamp": int(m.timestamp),
                    "type": type_map.get(m.type_name, 99),
                    "content": m.content,
                },
                ensure_ascii=False,
            )
        )
    return "\n".join(lines) + "\n"


def render_annual_report_html(stats: SessionStats) -> str:
    """渲染零外部 CDN 的 7 Tab 精致柔和渐变年度报告 HTML。"""
    title = html.escape(stats.display_name)
    period = f"{stats.year} 年度聊天报告" if stats.year else "全量聊天统计报告"
    data_json = json.dumps(stats.to_dict(), ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — {period}</title>
<style>
  :root {{
    --bg:#f7f8fa; --card:#fff; --text:#18181b; --muted:#71717a; --border:#eceef2;
    --rose:#e11d48; --rose-soft:#fdf2f8; --blue:#2563eb; --amber:#d97706; --green:#059669; --purple:#7c3aed;
    --h0:#f1f2f5; --h1:#fce7f3; --h2:#f9a8d4; --h3:#f472b6; --h4:#e11d48;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","SF Pro Display",sans-serif; background:var(--bg); color:var(--text); }}
  .tabs-bar {{ position:sticky; top:0; z-index:20; background:rgba(255,255,255,.92); backdrop-filter:blur(12px); border-bottom:1px solid var(--border); padding:0 24px; }}
  .tabs-inner {{ max-width:1080px; margin:0 auto; display:flex; gap:4px; align-items:center; justify-content:space-between; }}
  .tab-list {{ display:flex; gap:6px; overflow-x:auto; }}
  .rtab {{ border:none; background:transparent; padding:14px 14px; font-size:14px; color:var(--muted); cursor:pointer; border-bottom:2px solid transparent; white-space:nowrap; font-weight:500; }}
  .rtab.active {{ color:var(--rose); border-bottom-color:var(--rose); font-weight:600; }}
  .print-btn {{ border:1px solid var(--border); background:#fff; border-radius:9px; padding:6px 12px; cursor:pointer; font-size:12px; color:var(--text); }}
  .wrap {{ max-width:1080px; margin:20px auto 60px; padding:0 20px; }}
  .panel {{ display:none; }} .panel.active {{ display:block; }}
  .hero-card {{ background:linear-gradient(135deg,#f8fafc 0%,#fff 46%,#fdf2f8 100%); border:1px solid var(--border); border-radius:22px; padding:30px 32px; box-shadow:0 8px 30px rgba(15,23,42,.05); margin-bottom:18px; }}
  .hero-top {{ display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:20px; }}
  .hero-title {{ font-size:30px; font-weight:800; letter-spacing:-.02em; margin:0 0 10px; }}
  .hero-meta {{ color:var(--muted); font-size:13px; display:flex; flex-direction:column; gap:5px; }}
  .hero-kpis {{ display:flex; gap:28px; flex-wrap:wrap; }}
  .hkpi {{ text-align:center; }} .hkpi .v {{ font-size:28px; font-weight:800; font-variant-numeric:tabular-nums; letter-spacing:-.02em; }} .hkpi .l {{ font-size:12px; color:var(--muted); margin-top:2px; }}
  .sec-label {{ font-size:11px; letter-spacing:.09em; color:#94a3b8; font-weight:700; margin:24px 0 10px; text-transform:uppercase; }}
  .cal-outer {{ display:flex; gap:8px; align-items:flex-start; overflow-x:auto; }}
  .cal-wks {{ display:flex; flex-direction:column; gap:4px; font-size:11px; color:var(--muted); padding-top:20px; flex-shrink:0; }}
  .cal-wks div {{ height:13px; line-height:13px; }}
  .cal-months {{ display:flex; font-size:11px; color:var(--muted); margin-bottom:6px; height:14px; position:relative; }}
  .cal-cols {{ display:flex; gap:4px; }}
  .cal-col {{ display:flex; flex-direction:column; gap:4px; }}
  .cal-sq {{ width:13px; height:13px; border-radius:4px; background:var(--h0); }}
  .cal-legend {{ display:flex; align-items:center; justify-content:center; gap:8px; margin-top:10px; font-size:11px; color:var(--muted); }}
  .legend-bar {{ width:110px; height:8px; border-radius:99px; background:linear-gradient(90deg,var(--h1),var(--h2),var(--h3),var(--h4)); }}
  .km-grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:18px 16px; margin-top:8px; }}
  @media (max-width:760px) {{ .km-grid {{ grid-template-columns:repeat(2,1fr); }} }}
  .km .kv {{ font-size:19px; font-weight:700; font-variant-numeric:tabular-nums; }}
  .km .kl {{ font-size:12px; color:#52525b; margin-top:3px; }}
  .km .ks {{ font-size:11px; color:#a1a1aa; margin-top:1px; }}
  .grid2 {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; margin-bottom:16px; }}
  @media (max-width:760px) {{ .grid2 {{ grid-template-columns:1fr; }} }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:18px; padding:22px; box-shadow:0 4px 20px rgba(15,23,42,.04); margin-bottom:16px; }}
  .card h3 {{ margin:0 0 14px; font-size:15px; font-weight:700; }}
  .bar-row {{ display:flex; align-items:center; gap:10px; margin:9px 0; font-size:13px; }}
  .bar-row .n {{ width:92px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
  .bar-row .tr {{ flex:1; height:10px; background:#f1f2f5; border-radius:99px; overflow:hidden; }}
  .bar-row .fl {{ height:100%; border-radius:99px; }}
  .bar-row .num {{ width:64px; text-align:right; color:var(--muted); font-variant-numeric:tabular-nums; }}
  .split {{ display:flex; height:18px; border-radius:99px; overflow:hidden; margin:12px 0 8px; background:#f1f2f5; }}
  .heat7x24 {{ display:grid; grid-template-columns:38px repeat(24,1fr); gap:3px; font-size:10px; align-items:center; }}
  .hcell {{ height:16px; border-radius:4px; background:var(--h0); }}
  .chips {{ display:flex; flex-wrap:wrap; gap:8px; }}
  .chip {{ background:#f8fafc; border:1px solid var(--border); border-radius:99px; padding:5px 12px; font-size:13px; }}
  .chip small {{ color:var(--muted); margin-left:4px; }}
  .tl-item {{ display:flex; gap:14px; padding:10px 0; border-bottom:1px dashed var(--border); }}
  .tl-item:last-child {{ border-bottom:none; }}
  .tl-badge {{ background:var(--rose-soft); color:var(--rose); font-weight:700; border-radius:10px; padding:4px 10px; font-size:12px; min-width:86px; text-align:center; }}
  @media print {{ .tabs-bar {{ display:none; }} .panel {{ display:block !important; page-break-after:always; }} }}
</style>
</head>
<body>
<div class="tabs-bar"><div class="tabs-inner">
  <div class="tab-list" id="rtabs">
    <button class="rtab active" data-t="overview">总览</button>
    <button class="rtab" data-t="rel">关系</button>
    <button class="rtab" data-t="journey">历程</button>
    <button class="rtab" data-t="types">类型</button>
    <button class="rtab" data-t="time">时间</button>
    <button class="rtab" data-t="topics">话题</button>
    <button class="rtab" data-t="lang">语言偏好</button>
  </div>
  <button class="print-btn" onclick="window.print()">打印 / 保存 PDF</button>
</div></div>
<div class="wrap" id="report-root"></div>
<script>
const D = {data_json};
const WK = ['周一','周二','周三','周四','周五','周六','周日'];
const fmtWan = n => n >= 10000 ? (n/10000).toFixed(1) + '万' : n.toLocaleString();
const fmtDate = ts => ts ? new Date(ts*1000 + 8*3600000).toISOString().slice(0,10).replace(/-/g,'/') : '-';
const esc = s => String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
const hcol = (v, m) => {{ if (!v) return '#f1f2f5'; const r = v/Math.max(1,m); return r<.25?'#fce7f3':r<.5?'#f9a8d4':r<.75?'#f472b6':'#e11d48'; }};
const barRows = (pairs, col) => {{
  const mx = Math.max(1, ...pairs.map(p=>p[1]));
  return pairs.map(([k,v])=>`<div class="bar-row"><div class="n" title="${{esc(k)}}">${{esc(k)}}</div><div class="tr"><div class="fl" style="width:${{Math.round(v/mx*100)}}%;background:${{col}}"></div></div><div class="num">${{v.toLocaleString()}}</div></div>`).join('') || '<div style="color:var(--muted)">暂无数据</div>';
}};
function buildCalendar() {{
  const map = D.daily_heatmap || {{}}; const ks = Object.keys(map).sort();
  if (!ks.length) return '<div style="color:var(--muted)">暂无活跃数据</div>';
  const max = Math.max(...Object.values(map));
  const end = new Date(ks[ks.length-1]+'T00:00:00');
  const start = new Date(end); start.setDate(start.getDate()-364);
  while (start.getDay() !== 1) start.setDate(start.getDate()-1);
  let cols='', months='', lastM=-1, colIdx=0;
  for (let d = new Date(start); d <= end; colIdx++) {{
    const cm = d.getMonth();
    if (cm !== lastM) {{ months += `<span style="position:absolute;left:${{colIdx*17}}px">${{cm+1}}月</span>`; lastM = cm; }}
    cols += '<div class="cal-col">';
    for (let r=0; r<7; r++) {{
      const k = d.toISOString().slice(0,10); const v = map[k]||0;
      cols += `<div class="cal-sq" title="${{k}}: ${{v}} 条" style="background:${{hcol(v,max)}}"></div>`;
      d.setDate(d.getDate()+1);
    }}
    cols += '</div>';
  }}
  return `<div class="cal-outer"><div class="cal-wks">${{WK.map(w=>`<div>${{w}}</div>`).join('')}}</div><div><div class="cal-months" style="width:${{colIdx*17}}px">${{months}}</div><div class="cal-cols">${{cols}}</div></div></div>
    <div class="cal-legend"><span>1</span><div class="legend-bar"></div><span>${{max}}</span></div>`;
}}
const avgR = D.avg_reply_seconds!=null ? (D.avg_reply_seconds>=90?(D.avg_reply_seconds/60).toFixed(1)+'分钟':Math.round(D.avg_reply_seconds)+'秒') : '-';
const medR = D.median_reply_seconds!=null ? (D.median_reply_seconds>=90?(D.median_reply_seconds/60).toFixed(1)+'分钟':Math.round(D.median_reply_seconds)+'秒') : '-';
const p90R = D.reply_p90_seconds!=null ? (D.reply_p90_seconds>=90?(D.reply_p90_seconds/60).toFixed(1)+'分钟':Math.round(D.reply_p90_seconds)+'秒') : '-';
const selfPct = Math.round(D.sent_count / Math.max(1, D.total_messages) * 100);
const initPct = Math.round(D.initiator_self / Math.max(1, D.initiator_self + D.initiator_other) * 100);
const h24Html = () => {{
  const hs = D.hourly_self||[], ho = D.hourly_other||[];
  const mx = Math.max(1, ...Array.from({{length:24}},(_,i)=>(hs[i]||0)+(ho[i]||0)));
  return '<div style="display:flex;align-items:flex-end;gap:4px;height:140px;padding-top:12px">' +
    Array.from({{length:24}},(_,h)=>{{
      const s=hs[h]||0, o=ho[h]||0, sh=Math.round(s/mx*112), oh=Math.round(o/mx*112);
      return `<div title="${{h}}:00 · 我 ${{s}} / 对方 ${{o}}" style="flex:1;display:flex;flex-direction:column;align-items:center;height:100%;justify-content:flex-end"><div style="width:100%;background:#e11d48;height:${{sh}}px;border-radius:3px 3px 0 0"></div><div style="width:100%;background:#2563eb;height:${{oh}}px;${{sh?'':'border-radius:3px 3px 0 0'}}"></div><div style="font-size:10px;color:var(--muted);margin-top:4px">${{h%2===0?h:''}}</div></div>`;
    }}).join('') + '</div><div style="font-size:12px;color:var(--muted);margin-top:6px">红：我 · 蓝：对方（24 小时堆叠活跃度）</div>';
}};
const COLORS = ['#e11d48','#2563eb','#d97706','#059669','#7c3aed','#0d9488','#64748b'];
const donutSvg = () => {{
  const es = Object.entries(D.type_counts||{{}}).slice(0,7); const sum = es.reduce((a,b)=>a+b[1],0)||1; let acc=0, R=54, C=2*Math.PI*R;
  const arcs = es.map(([k,v],i)=>{{ const len=(v/sum)*C, off=-acc; acc+=len; return `<circle r="${{R}}" cx="70" cy="70" fill="none" stroke="${{COLORS[i%COLORS.length]}}" stroke-width="22" stroke-dasharray="${{len}} ${{C}}" stroke-dashoffset="${{off}}"/>`; }}).join('');
  const leg = es.map(([k,v],i)=>`<div style="font-size:13px;margin:4px 0"><span style="display:inline-block;width:9px;height:9px;border-radius:3px;background:${{COLORS[i%COLORS.length]}};margin-right:8px"></span>${{esc(k)}} · ${{v.toLocaleString()}} (${{Math.round(v/sum*100)}}%)</div>`).join('');
  return `<div style="display:flex;align-items:center;gap:24px;flex-wrap:wrap"><svg width="140" height="140" viewBox="0 0 140 140" style="transform:rotate(-90deg)">${{arcs}}</svg><div>${{leg}}</div></div>`;
}};
const monthSvg = () => {{
  const ks = Object.keys(D.monthly_counts||{{}}); if (!ks.length) return '暂无数据';
  const v1 = ks.map(k=>D.monthly_self[k]||0), v2 = ks.map(k=>D.monthly_other[k]||0), vt = ks.map(k=>D.monthly_counts[k]||0);
  const mx = Math.max(1, ...vt); const W=760, H=200, P=28;
  const path = arr => arr.map((v,i)=>`${{P+(arr.length===1?0:i*(W-P*2)/(arr.length-1))}},${{H-P-(v/mx)*(H-P*2)}}`).join(' ');
  return `<svg viewBox="0 0 ${{W}} ${{H}}" width="100%"><polyline points="${{path(vt)}}" fill="none" stroke="#e11d48" stroke-width="2.5"/><polyline points="${{path(v1)}}" fill="none" stroke="#2563eb" stroke-width="1.8" stroke-dasharray="4 3"/><polyline points="${{path(v2)}}" fill="none" stroke="#059669" stroke-width="1.8" stroke-dasharray="4 3"/></svg><div style="font-size:12px;color:var(--muted)">实线：总计 · 蓝虚线：我 · 绿虚线：对方</div>`;
}};
const mat7x24 = () => {{
  const m = D.weekday_hour_matrix||[]; const mx = Math.max(1,...m.flat());
  let h = '<div></div>'+Array.from({{length:24}},(_,i)=>`<div style="text-align:center;color:var(--muted)">${{i%2===0?i:''}}</div>`).join('');
  for (let r=0;r<7;r++) {{ h+=`<div style="color:var(--muted)">${{WK[r]}}</div>`; for(let c=0;c<24;c++){{ const v=(m[r]&&m[r][c])||0; h+=`<div class="hcell" title="${{WK[r]}} ${{c}}:00 · ${{v}}条" style="background:${{hcol(v,mx)}}"></div>`; }} }}
  return `<div class="heat7x24">${{h}}</div>`;
}};
document.getElementById('report-root').innerHTML = `
<div class="panel active" id="p-overview">
  <div class="hero-card">
    <div class="hero-top">
      <div><h1 class="hero-title">${{esc(D.display_name)}}</h1>
        <div class="hero-meta"><span>👤 WEIXIN · ${{D.category==='group'?'群聊':'私聊'}}</span><span>📅 ${{fmtDate(D.first_ts)}} - ${{fmtDate(D.last_ts)}}</span></div>
      </div>
      <div class="hero-kpis">
        <div class="hkpi"><div class="v">${{D.total_messages.toLocaleString()}}</div><div class="l">消息总数</div></div>
        <div class="hkpi"><div class="v">${{fmtWan(D.total_chars)}}</div><div class="l">总字数</div></div>
        <div class="hkpi"><div class="v">${{D.span_days}}</div><div class="l">跨度天数</div></div>
        <div class="hkpi"><div class="v">${{D.active_days}}</div><div class="l">活跃天数</div></div>
        <div class="hkpi"><div class="v">${{Math.round(D.daily_avg)}}</div><div class="l">日均消息</div></div>
      </div>
    </div>
    <div class="sec-label">ACTIVITY HEATMAP</div>${{buildCalendar()}}
    <div class="sec-label">KEY METRICS</div>
    <div class="km-grid">
      <div class="km"><div class="kv" style="color:var(--blue)">${{Math.round(D.daily_avg)}} 条</div><div class="kl">日均消息</div><div class="ks">共 ${{D.span_days}} 天</div></div>
      <div class="km"><div class="kv" style="color:var(--rose)">${{(D.media_summary['图片']||0).toLocaleString()}} 张</div><div class="kl">图片消息</div><div class="ks">最活跃时段: ${{D.busiest_hour}}:00</div></div>
      <div class="km"><div class="kv" style="color:var(--amber)">${{WK[D.busiest_weekday]}}</div><div class="kl">最活跃星期</div><div class="ks">${{D.weekday_counts[D.busiest_weekday]||0}} 条消息</div></div>
      <div class="km"><div class="kv" style="color:var(--green)">${{Math.round(D.weekend_ratio)}}%</div><div class="kl">周末活跃度</div><div class="ks">周末消息占比</div></div>
      <div class="km"><div class="kv" style="color:var(--rose)">${{D.busiest_day.slice(5).replace('-','/')}}</div><div class="kl">最活跃日期</div><div class="ks">${{D.busiest_day_count}} 条消息</div></div>
      <div class="km"><div class="kv" style="color:var(--purple)">${{D.late_night_count.toLocaleString()}} 条</div><div class="kl">深夜聊天</div><div class="ks">占总消息 ${{Math.round(D.late_night_ratio)}}%</div></div>
      <div class="km"><div class="kv" style="color:var(--amber)">${{D.longest_streak_days}} 天</div><div class="kl">连续打卡</div><div class="ks">${{D.streak_range}}</div></div>
      <div class="km"><div class="kv">${{Math.round(D.active_rate)}}%</div><div class="kl">活跃率</div><div class="ks">有消息的天数占比</div></div>
    </div>
  </div>
  <div class="grid2">
    <div class="card"><h3>消息类型分布</h3>${{donutSvg()}}</div>
    <div class="card"><h3>双方消息占比</h3>
      <div class="split"><div style="width:${{selfPct}}%;background:var(--rose)"></div><div style="flex:1;background:var(--blue)"></div></div>
      <div style="display:flex;justify-content:space-between;font-size:13px"><span>我：${{D.sent_count.toLocaleString()}} 条 (${{selfPct}}%)</span><span>对方：${{D.received_count.toLocaleString()}} 条 (${{100-selfPct}}%)</span></div>
      <h3 style="margin-top:20px">双方字数占比</h3>
      <div class="split"><div style="width:${{Math.round(D.sent_chars/Math.max(1,D.total_chars)*100)}}%;background:var(--rose)"></div><div style="flex:1;background:var(--blue)"></div></div>
      <div style="display:flex;justify-content:space-between;font-size:13px"><span>我：${{fmtWan(D.sent_chars)}} 字</span><span>对方：${{fmtWan(D.received_chars)}} 字</span></div>
    </div>
  </div>
</div>
<div class="panel" id="p-rel">
  <div class="grid2">
    <div class="card"><h3>主动发起对话 & 默契度评分</h3>
      <div style="display:flex;align-items:center;gap:14px;margin-bottom:14px"><div style="font-size:36px;font-weight:800;color:var(--rose)">${{D.sync_score||0}}</div><div><div style="font-weight:700">互动默契度 / 100</div><div style="font-size:12px;color:var(--muted)">综合秒回率 · 时段重合 · 共同词汇</div></div></div>
      <div class="split"><div style="width:${{initPct}}%;background:var(--rose)"></div><div style="flex:1;background:var(--blue)"></div></div>
      <div style="display:flex;justify-content:space-between;font-size:13px"><span>我发起：${{D.initiator_self}} 次 (${{initPct}}%)</span><span>对方发起：${{D.initiator_other}} 次 (${{100-initPct}}%)</span></div>
      <div style="margin-top:14px;font-size:13px;color:var(--muted);line-height:1.8">平均回复：<strong style="color:var(--text)">${{avgR}}</strong> · 中位：<strong style="color:var(--text)">${{medR}}</strong> · P90：<strong style="color:var(--text)">${{p90R}}</strong><br>1 分钟秒回率：<strong style="color:var(--rose)">${{D.fast_reply_rate}}%</strong> · 最长沉默：<strong style="color:var(--text)">${{D.longest_silence_hours}} 小时</strong></div>
    </div>
    <div class="card"><h3>回复延迟分布</h3>${{barRows(Object.entries(D.reply_buckets||{{}}), '#2563eb')}}</div>
  </div>
  <div class="card"><h3>成员多维画像排行 Top 15</h3>
    <div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:13px"><thead><tr style="text-align:left;color:var(--muted);border-bottom:1px solid var(--border)"><th style="padding:8px">成员</th><th style="padding:8px">条数</th><th style="padding:8px">占比</th><th style="padding:8px">字数</th><th style="padding:8px">均长</th><th style="padding:8px">深夜</th><th style="padding:8px">连聊</th></tr></thead><tbody>${{(D.member_profiles||[]).map(p=>`<tr style="border-bottom:1px dashed var(--border)"><td style="padding:8px;font-weight:600">${{esc(p.name||p.username)}}</td><td style="padding:8px">${{p.count.toLocaleString()}}</td><td style="padding:8px">${{p.ratio}}%</td><td style="padding:8px">${{fmtWan(p.chars)}}</td><td style="padding:8px">${{p.avg_len}}</td><td style="padding:8px">${{p.night_count}}</td><td style="padding:8px">${{p.streak_days}} 天</td></tr>`).join('')||'<tr><td colspan="7" style="padding:12px;color:var(--muted)">暂无数据</td></tr>'}}</tbody></table></div>
  </div>
</div>
<div class="panel" id="p-journey">
  <div class="card"><h3>月度趋势对比</h3>${{monthSvg()}}</div>
  <div class="grid2">
    <div class="card"><h3>对话里程碑</h3>${{(D.milestones||[]).map(m=>`<div class="tl-item"><span class="tl-badge">第 ${{m.count.toLocaleString()}} 条</span><span>${{m.date}} · ${{esc(m.type)}}</span></div>`).join('')||'暂无'}}</div>
    <div class="card"><h3>Top 10 最热闹日期</h3>${{barRows((D.top_days||[]).map(x=>[x.date,x.count]), '#e11d48')}}</div>
  </div>
</div>
<div class="panel" id="p-types">
  <div class="grid2">
    <div class="card"><h3>类型占比环形图</h3>${{donutSvg()}}</div>
    <div class="card"><h3>多媒体与互动汇总</h3>${{barRows(Object.entries(D.media_summary||{{}}), '#d97706')}}</div>
  </div>
  <div class="card"><h3>全类型明细</h3>${{barRows(Object.entries(D.type_counts||{{}}), '#059669')}}</div>
</div>
<div class="panel" id="p-time">
  <div class="card"><h3>24 小时堆叠活跃分布（我 vs 对方）</h3>${{h24Html()}}</div>
  <div class="card"><h3>星期 × 小时 活跃热力矩阵 (7×24)</h3>${{mat7x24()}}</div>
  <div class="grid2">
    <div class="card"><h3>早/午/晚/深夜 四时段分布</h3>${{barRows([['深夜 0-6点',D.late_night_count],['上午 6-12点',D.morning_count],['下午 12-18点',D.afternoon_count],['晚间 18-24点',D.evening_count]], '#7c3aed')}}</div>
    <div class="card"><h3>星期 & 工作日/周末分布</h3>${{barRows(WK.map((w,i)=>[w,D.weekday_counts[i]||0]), '#2563eb')}}<div style="margin-top:10px;font-size:12px;color:var(--muted)">工作日：${{(D.workday_count||0).toLocaleString()}} 条 · 周末：${{(D.weekend_count||0).toLocaleString()}} 条 · 活跃日均：${{D.daily_avg_active||0}} 条</div></div>
  </div>
</div>
<div class="panel" id="p-topics">
  <div class="card"><h3>高频词云</h3><div class="chips">${{(D.top_words||[]).map((w,i)=>`<span class="chip" style="font-size:${{Math.max(12,20-Math.floor(i/5))}}px;color:${{COLORS[i%COLORS.length]}}">${{esc(w.word)}}<small>${{w.count}}</small></span>`).join('')||'暂无'}}</div></div>
  <div class="card"><h3>高频复读 / 口头禅短句（完全相同 ≥ 3 次）</h3><div class="chips">${{(D.hot_repeats||[]).map(x=>`<span class="chip">${{esc(x.text)}}<small>×${{x.count}}</small></span>`).join('')||'暂无'}}</div></div>
  <div class="grid2">
    <div class="card"><h3>常分享链接域名 Top 10</h3>${{barRows((D.top_domains||[]).map(x=>[x.domain,x.count]), '#2563eb')}}</div>
    <div class="card"><h3>文件类型分布</h3>${{barRows((D.top_file_exts||[]).map(x=>['.'+x.ext,x.count]), '#059669')}}</div>
  </div>
</div>
<div class="panel" id="p-lang">
  <div class="grid2">
    <div class="card"><h3>表达风格对比</h3>
      <div class="km-grid" style="grid-template-columns:1fr 1fr">
        <div class="km"><div class="kv" style="color:var(--rose)">${{D.avg_len_self}} 字</div><div class="kl">我平均每条长度</div></div>
        <div class="km"><div class="kv" style="color:var(--blue)">${{D.avg_len_other}} 字</div><div class="kl">对方平均每条长度</div></div>
        <div class="km"><div class="kv" style="color:var(--amber)">${{D.laugh_self}} / ${{D.laugh_other}}</div><div class="kl">笑声指数（我/对方）</div></div>
        <div class="km"><div class="kv">${{D.longest_message_chars}} 字</div><div class="kl">最长消息（${{D.longest_message_date}}）</div></div>
      </div>
    </div>
    <div class="card"><h3>标点符号偏好</h3>${{barRows(Object.entries(D.punct_stats||{{}}), '#7c3aed')}}</div>
  </div>
  <div class="card"><h3>语气词偏好 Top 10</h3>${{barRows(Object.entries(D.modal_particles||{{}}), '#d97706')}}</div>
  <div class="grid2">
    <div class="card"><h3>我的常用词 Top 12</h3><div class="chips">${{(D.top_words_self||[]).map(w=>`<span class="chip">${{esc(w.word)}}<small>${{w.count}}</small></span>`).join('')||'暂无'}}</div></div>
    <div class="card"><h3>对方常用词 Top 12</h3><div class="chips">${{(D.top_words_other||[]).map(w=>`<span class="chip">${{esc(w.word)}}<small>${{w.count}}</small></span>`).join('')||'暂无'}}</div></div>
  </div>
  <div class="card"><h3>常用表情排行 Top 20</h3><div class="chips">${{(D.top_emojis||[]).map(w=>`<span class="chip" style="font-size:15px">${{esc(w.emoji)}} <small>${{w.count}}</small></span>`).join('')||'暂无'}}</div></div>
</div>`;
document.querySelectorAll('.rtab').forEach(b=>b.addEventListener('click',()=>{{
  document.querySelectorAll('.rtab').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('active', p.id==='p-'+b.dataset.t));
}}));
</script>
</body>
</html>
"""
