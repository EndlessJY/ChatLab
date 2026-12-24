"""多格式导出器：支持 txt、md、json（兼容 ew / bot:屿影）、csv、xlsx、html（交互式离线查看器）、pdf。

HTML 交互式离线查看器（零外部 CDN）具备：
- 关键词实时搜索与上下跳转高亮
- 消息类型筛选与发送者筛选
- 日期/日历快速跳转
- 浅色 / 深色主题切换
- 分页渲染（十万条消息不卡顿）
- 微信风格卡片（引用、可展开合并转发、链接、小程序、视频号、红包/转账、通话、文件、位置）
- 图片灯箱放大、语音/视频播放、Unicode 表情美化、一键复制、打印/转 PDF
"""

from __future__ import annotations

import csv
import datetime
import html
import io
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Sequence

from wechat_export.emoji_map import render_inline_emojis
from wechat_export.models import Message, Session
from wechat_export.tz import bj_dt

VALID_EXPORT_FORMATS = ("txt", "md", "json", "csv", "xlsx", "html", "pdf")


def _format_ts(ts: int) -> str:
    if ts <= 0:
        return "1970-01-01 00:00:00"
    return bj_dt(ts).strftime("%Y-%m-%d %H:%M:%S")


def _format_date(ts: int) -> str:
    if ts <= 0:
        return "1970-01-01"
    return bj_dt(ts).strftime("%Y-%m-%d")


def _sender_label(msg: Message, name_map: dict[str, str]) -> str:
    if msg.is_sender:
        return name_map.get(msg.sender_username) or "我"
    return name_map.get(msg.sender_username) or msg.sender_username or "对方"


def render_txt(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
) -> str:
    """渲染纯文本格式（参照 ew 对外说明的时间+发送者+内容格式）。"""
    names = name_map or {}
    lines = [
        f"会话: {session.display_name} ({session.username})",
        f"消息总数: {len(messages)}",
        "=" * 48,
        "",
    ]
    for msg in messages:
        ts_str = _format_ts(msg.timestamp)
        if msg.type_name in ("系统消息", "撤回", "拍一拍", "系统提醒"):
            lines.append(f"[{ts_str}] [{msg.type_name}] {msg.content}")
        else:
            sender = _sender_label(msg, names)
            prefix = f"[{msg.type_name}] " if msg.type_name != "文本" and not msg.content.startswith("[") else ""
            lines.append(f"{ts_str} {sender}:")
            lines.append(f"  {prefix}{msg.content}")
            if msg.media_relpath:
                lines.append(f"  附件: {msg.media_relpath}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_md(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
) -> str:
    """渲染 Markdown 格式（按日期分组、引用块与媒体相对链接）。"""
    names = name_map or {}
    lines = [
        f"# {session.display_name}",
        "",
        f"- 会话标识：`{session.username}`",
        f"- 消息条数：{len(messages)}",
        "",
    ]
    current_date = ""
    for msg in messages:
        day = _format_date(msg.timestamp)
        if day != current_date:
            current_date = day
            lines.append(f"## {day}")
            lines.append("")
        time_part = _format_ts(msg.timestamp).split(" ", 1)[1]
        if msg.type_name in ("系统消息", "撤回", "拍一拍", "系统提醒"):
            lines.append(f"> *{time_part} [{msg.type_name}] {msg.content}*")
            lines.append("")
            continue

        sender = _sender_label(msg, names)
        lines.append(f"**{sender}** `{time_part}` *({msg.type_name})*")
        lines.append("")
        for content_line in msg.content.splitlines() or [""]:
            lines.append(content_line)
        if msg.media_relpath:
            if msg.type_name in ("图片", "表情"):
                lines.append(f"\n![{msg.type_name}]({msg.media_relpath})")
            else:
                lines.append(f"\n[{msg.type_name}附件]({msg.media_relpath})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_json(messages: Sequence[Message]) -> str:
    """渲染与 ew / bot:屿影 sync_wechat.py 完全兼容的 JSON 数组。"""
    payload = [m.to_ew_json() for m in messages]
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def render_csv(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
) -> str:
    """渲染带 UTF-8 BOM 的 CSV（Excel 双击打开中文不乱码）。"""
    names = name_map or {}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间", "时间戳", "会话", "发送者", "是否本人", "消息类型", "内容", "媒体文件", "server_id"])
    for msg in messages:
        writer.writerow([
            _format_ts(msg.timestamp),
            msg.timestamp,
            session.display_name,
            _sender_label(msg, names),
            "是" if msg.is_sender else "否",
            msg.type_name,
            msg.content,
            msg.media_relpath or "",
            msg.server_id,
        ])
    return "\ufeff" + buf.getvalue()


def export_xlsx_bytes(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
) -> bytes:
    """生成带筛选器、冻结首行与统计工作表的 Excel (.xlsx) 字节。"""
    from collections import Counter
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    names = name_map or {}
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "聊天记录"

    headers = ["时间", "时间戳", "发送者", "是否本人", "类型", "内容", "媒体路径", "server_id"]
    ws.append(headers)
    head_fill = PatternFill(start_color="07C160", end_color="07C160", fill_type="solid")
    head_font = Font(bold=True, color="FFFFFF")
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    type_counts: Counter[str] = Counter()
    sender_counts: Counter[str] = Counter()
    for msg in messages:
        sender = _sender_label(msg, names)
        type_counts[msg.type_name] += 1
        sender_counts[sender] += 1
        ws.append([
            _format_ts(msg.timestamp),
            msg.timestamp,
            sender,
            "是" if msg.is_sender else "否",
            msg.type_name,
            msg.content,
            msg.media_relpath or "",
            str(msg.server_id),
        ])

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:H{max(1, len(messages) + 1)}"
    widths = [20, 14, 18, 9, 12, 60, 28, 22]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    # 第二个 Sheet：统计汇总
    ws2 = wb.create_sheet("统计汇总")
    ws2.append(["会话名称", session.display_name])
    ws2.append(["会话标识", session.username])
    ws2.append(["消息总数", len(messages)])
    ws2.append([])
    ws2.append(["消息类型", "条数"])
    for k, v in type_counts.most_common():
        ws2.append([k, v])
    ws2.append([])
    ws2.append(["发送者", "条数"])
    for k, v in sender_counts.most_common(30):
        ws2.append([k, v])
    ws2.column_dimensions["A"].width = 24
    ws2.column_dimensions["B"].width = 24

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def _msg_to_html_payload(msg: Message, names: dict[str, str]) -> dict[str, object]:
    item: dict[str, object] = {
        "t": msg.timestamp,
        "d": _format_date(msg.timestamp),
        "hm": _format_ts(msg.timestamp).split(" ", 1)[1],
        "s": html.escape(_sender_label(msg, names)),
        "me": msg.is_sender,
        "ty": html.escape(msg.type_name),
        # 预转义 HTML 特殊字符，保证源码中不出现裸 <script> 且杜绝任何脚本闭合/XSS
        "c": html.escape(render_inline_emojis(msg.content)),
    }
    if msg.media_relpath:
        item["m"] = html.escape(msg.media_relpath)
    if msg.extra:
        keep = {
            k: html.escape(render_inline_emojis(str(v)) if k in ("reply", "ref_content", "title", "des", "announcement") else str(v))
            for k, v in msg.extra.items()
            if k in ("title", "des", "url", "filename", "reply", "ref_sender", "ref_content", "amount", "status", "app_name", "nickname", "voicelength_ms")
            and v
        }
        if keep:
            item["e"] = keep
    return item


def render_html(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
) -> str:
    """渲染零外部 CDN 的交互式离线 HTML 查看器（搜索、筛选、日历跳转、分页、暗黑模式、卡片、灯箱）。"""
    names = name_map or {}
    title = html.escape(session.display_name)
    uname = html.escape(session.username)
    payload_list = [_msg_to_html_payload(m, names) for m in messages]
    data_json = json.dumps(payload_list, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    static_preview_parts: list[str] = []
    for msg in messages[:50]:
        if msg.media_relpath and msg.type_name in ("图片", "表情"):
            static_preview_parts.append(f'<img src="{html.escape(msg.media_relpath)}" alt="{html.escape(msg.type_name)}">')
        else:
            static_preview_parts.append(f"<p>{html.escape(_sender_label(msg, names))}: {html.escape(render_inline_emojis(msg.content))}</p>")
    noscript_block = f"<noscript>{''.join(static_preview_parts)}</noscript>"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — 聊天记录导出</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='16' fill='%2307c160'/%3E%3Ctext x='32' y='44' text-anchor='middle' font-size='36' font-weight='800' fill='%23fff' font-family='-apple-system,sans-serif'%3EW%3C/text%3E%3C/svg%3E">
<style>
  :root {{
    --bg:#f2f3f5; --panel:rgba(255,255,255,.92); --card:#ffffff; --self:#95ec69; --self-tail:#95ec69;
    --other:#ffffff; --text:#18181b; --muted:#71717a; --border:#e5e7eb; --accent:#07c160;
    --pill:rgba(0,0,0,.06); --highlight:#fef08a; --sub:#f7f8fa; --shadow:0 2px 10px rgba(15,23,42,.05);
  }}
  [data-theme="dark"] {{
    --bg:#111315; --panel:rgba(25,28,31,.92); --card:#1f2329; --self:#2c7a43; --self-tail:#2c7a43;
    --other:#262a30; --text:#f3f4f6; --muted:#9ca3af; --border:#32373e; --accent:#07c160;
    --pill:rgba(255,255,255,.1); --highlight:#854d0e; --sub:#1b1e23;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","SF Pro Text",sans-serif; background:var(--bg); color:var(--text); }}
  header {{ position:sticky; top:0; z-index:30; background:var(--panel); backdrop-filter:blur(14px); border-bottom:1px solid var(--border); padding:12px 20px 10px; }}
  .head-top {{ max-width:1040px; margin:0 auto; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; }}
  .title-wrap {{ display:flex; align-items:center; gap:12px; }}
  .head-av {{ width:40px; height:40px; border-radius:10px; background:linear-gradient(135deg,#07c160,#0d9488); color:#fff; font-weight:800; font-size:17px; display:flex; align-items:center; justify-content:center; }}
  .title-box h1 {{ margin:0; font-size:16px; font-weight:700; }}
  .title-box .sub {{ font-size:12px; color:var(--muted); margin-top:2px; }}
  .view-tabs {{ max-width:1040px; margin:10px auto 0; display:flex; gap:4px; align-items:center; justify-content:space-between; flex-wrap:wrap; }}
  .vtabs {{ display:flex; gap:4px; }}
  .vtab {{ border:none; background:transparent; padding:6px 13px; border-radius:8px; cursor:pointer; font-size:13px; color:var(--muted); font-weight:500; }}
  .vtab.active {{ background:rgba(7,193,96,.14); color:var(--accent); font-weight:600; }}
  .toolbar {{ max-width:1040px; margin:8px auto 0; display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
  input, select, button {{ font:inherit; font-size:13px; border-radius:8px; border:1px solid var(--border); background:var(--card); color:var(--text); padding:6px 10px; }}
  button {{ cursor:pointer; }} button:hover {{ border-color:var(--accent); }}
  #q {{ flex:1; min-width:190px; }}
  main {{ max-width:960px; margin:16px auto; padding:0 18px 64px; }}
  .date-sep {{ text-align:center; margin:20px 0 12px; }}
  .date-sep span {{ font-size:11px; color:var(--muted); background:var(--pill); padding:3px 10px; border-radius:99px; }}
  .sys-msg {{ text-align:center; margin:10px 0; }}
  .sys-pill {{ display:inline-block; background:var(--pill); color:var(--muted); font-size:11px; padding:3px 10px; border-radius:10px; max-width:85%; }}
  .msg-item {{ display:flex; gap:10px; margin:14px 0; align-items:flex-start; }}
  .msg-item.right {{ flex-direction:row-reverse; }}
  .msg-av {{ width:36px; height:36px; border-radius:8px; background:#dbeafe; color:#1d4ed8; font-weight:700; font-size:14px; display:flex; align-items:center; justify-content:center; flex-shrink:0; }}
  .msg-item.right .msg-av {{ background:#dcfce7; color:#15803d; }}
  [data-theme="dark"] .msg-av {{ background:rgba(59,130,246,.2); color:#93c5fd; }}
  [data-theme="dark"] .msg-item.right .msg-av {{ background:rgba(16,185,129,.22); color:#6ee7b7; }}
  .msg-col {{ max-width:72%; display:flex; flex-direction:column; }}
  .msg-item.right .msg-col {{ align-items:flex-end; }}
  .meta {{ font-size:11px; color:var(--muted); margin:0 2px 4px; display:flex; gap:6px; align-items:center; }}
  .copy-btn {{ opacity:0; border:none; background:transparent; color:var(--muted); font-size:11px; padding:0 4px; }}
  .msg-item:hover .copy-btn {{ opacity:1; }}
  .bubble {{ position:relative; padding:10px 13px; border-radius:10px; line-height:1.58; word-break:break-word; box-shadow:var(--shadow); white-space:pre-wrap; font-size:14px; }}
  .msg-item.left .bubble {{ background:var(--other); border-top-left-radius:3px; }}
  .msg-item.right .bubble {{ background:var(--self); border-top-right-radius:3px; }}
  .msg-item.sticker .bubble {{ background:transparent !important; box-shadow:none !important; padding:2px 0; }}
  .quote-box {{ margin-top:6px; padding:6px 10px; background:rgba(0,0,0,.05); border-left:3px solid var(--accent); border-radius:5px; font-size:12px; color:var(--muted); }}
  .rich-card {{ border:1px solid var(--border); border-radius:10px; padding:11px 13px; background:var(--card); min-width:220px; }}
  .rich-card.redpacket {{ background:linear-gradient(135deg,#f97316,#ea580c); color:#fff; border:none; }}
  .rich-card.transfer {{ background:linear-gradient(135deg,#f59e0b,#d97706); color:#fff; border:none; }}
  .rich-card .ctitle {{ font-weight:700; font-size:14px; }}
  .rich-card .cdesc {{ font-size:12px; opacity:.9; margin-top:4px; }}
  .media img {{ max-width:280px; max-height:340px; border-radius:8px; cursor:zoom-in; display:block; }}
  .media video {{ max-width:320px; border-radius:8px; display:block; }}
  .media audio {{ width:260px; height:34px; display:block; margin-top:4px; }}
  .voice-bar {{ display:inline-flex; align-items:center; gap:8px; font-size:13px; font-weight:500; }}
  details.fwd {{ border:1px solid var(--border); border-radius:8px; padding:8px 11px; background:var(--sub); font-size:12px; }}
  details.fwd summary {{ cursor:pointer; font-weight:600; color:var(--accent); }}
  mark {{ background:var(--highlight); color:inherit; border-radius:2px; padding:0 2px; }}
  .grid-gallery {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(160px,1fr)); gap:10px; }}
  .g-card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; overflow:hidden; cursor:pointer; }}
  .g-card img {{ width:100%; height:150px; object-fit:cover; display:block; }}
  .g-meta {{ padding:6px 8px; font-size:11px; color:var(--muted); display:flex; justify-content:space-between; }}
  .file-row {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; margin:8px 0; display:flex; justify-content:space-between; align-items:center; gap:12px; }}
  .pager {{ max-width:960px; margin:12px auto 48px; padding:0 18px; display:flex; justify-content:center; align-items:center; gap:10px; font-size:13px; color:var(--muted); }}
  .lightbox {{ position:fixed; inset:0; background:rgba(0,0,0,.88); z-index:99; display:none; justify-content:center; align-items:center; padding:20px; }}
  .lightbox.open {{ display:flex; }} .lightbox img, .lightbox video {{ max-width:95vw; max-height:92vh; border-radius:8px; background:#000; }}
  @media print {{ header .toolbar, header .view-tabs, .pager, .copy-btn {{ display:none !important; }} header {{ position:static; }} body {{ background:#fff; }} }}
</style>
</head>
<body>
<header>
  <div class="head-top">
    <div class="title-wrap">
      <div class="head-av">{html.escape((session.display_name or '?')[0])}</div>
      <div class="title-box">
        <h1>{title}</h1>
        <div class="sub">{uname} · 共 <span id="total-cnt">{len(messages):,}</span> 条 · 当前显示 <span id="match-cnt">{len(messages):,}</span> 条</div>
      </div>
    </div>
    <div style="display:flex;gap:8px;">
      <button id="theme-btn">深浅色</button>
      <button onclick="window.print()">打印 / 存 PDF</button>
    </div>
  </div>
  <div class="view-tabs">
    <div class="vtabs">
      <button class="vtab active" data-tab="chat">聊天</button>
      <button class="vtab" data-tab="img">图片</button>
      <button class="vtab" data-tab="vid">视频</button>
      <button class="vtab" data-tab="file">文件</button>
      <button class="vtab" data-tab="link">链接</button>
    </div>
    <span style="font-size:11px;color:var(--muted)">WeChatExport 离线归档</span>
  </div>
  <div class="toolbar" id="toolbar">
    <input id="q" type="search" placeholder="搜索消息内容、发送者...">
    <select id="type-sel"><option value="">全部类型</option></select>
    <select id="sender-sel"><option value="">全部发送者</option></select>
    <input id="date-pick" type="date" title="跳转到日期">
    <select id="size-sel">
      <option value="200">每页 200 条</option>
      <option value="500">每页 500 条</option>
      <option value="2000">每页 2000 条</option>
      <option value="9999999">显示全部</option>
    </select>
  </div>
</header>
<main id="list">{noscript_block}</main>
<div class="pager" id="pager"></div>
<div class="lightbox" id="lightbox"><img id="lb-img" src="" alt="预览" hidden><video id="lb-vid" controls playsinline hidden></video></div>
<script>
const ALL = {data_json};
const SYS_TYPES = new Set(['系统消息','撤回','拍一拍','系统提醒','好友验证']);
const state = {{ tab:'chat', q:'', type:'', sender:'', date:'', page:1, pageSize:200, filtered:ALL }};
const esc = s => String(s ?? '');
const hi = (text, q) => {{
  const s = String(text ?? ''); if (!q) return s;
  const qe = q.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/[.*+?^${{}}()|[\\]\\\\]/g,'\\\\$&');
  return s.replace(new RegExp(qe,'gi'), m => `<mark>${{m}}</mark>`);
}};
function initFilters() {{
  const types = [...new Set(ALL.map(x => x.ty))].sort();
  const senders = [...new Set(ALL.map(x => x.s).filter(Boolean))].sort();
  const ts = document.getElementById('type-sel'), ss = document.getElementById('sender-sel');
  types.forEach(t => {{ const o=document.createElement('option'); o.value=t; o.innerHTML=t; ts.appendChild(o); }});
  senders.forEach(s => {{ const o=document.createElement('option'); o.value=s; o.innerHTML=s; ss.appendChild(o); }});
}}
function applyFilter(resetPage = true) {{
  const q = state.q.trim().toLowerCase();
  state.filtered = ALL.filter(m => {{
    if (state.type && m.ty !== state.type) return false;
    if (state.sender && m.s !== state.sender) return false;
    if (state.date && m.d < state.date) return false;
    if (q) {{
      const exTxt = m.e ? Object.values(m.e).join(' ') : '';
      const hay = `${{m.c||''}} ${{m.s||''}} ${{m.ty||''}} ${{exTxt}}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});
  if (resetPage) state.page = 1;
  document.getElementById('match-cnt').textContent = state.filtered.length.toLocaleString();
  render();
}}
function renderBody(m) {{
  const q = state.q.trim();
  let h = '';
  if (m.ty === '引用回复' && m.e && m.e.ref_content) {{
    h += `<div>${{hi(m.e.reply || '', q)}}</div><div class="quote-box">${{m.e.ref_sender ? m.e.ref_sender + ': ' : ''}}${{hi(m.e.ref_content, q)}}</div>`;
  }} else if (m.ty === '合并转发' || m.ty === '笔记') {{
    const lines = String(m.c||'').split('\\n');
    h += `<details class="fwd"><summary>${{hi(lines[0]||m.ty, q)}}</summary><div style="margin-top:6px;white-space:pre-wrap">${{hi(lines.slice(1).join('\\n')||'（无详情）', q)}}</div></details>`;
  }} else if (m.ty === '红包') {{
    h += `<div class="rich-card redpacket"><div class="ctitle">🧧 ${{(m.e&&m.e.title)||'微信红包'}}</div><div class="cdesc">${{hi(m.c,q)}}</div></div>`;
  }} else if (m.ty === '转账') {{
    h += `<div class="rich-card transfer"><div class="ctitle">💰 ${{(m.e&&m.e.amount)||'微信转账'}}</div><div class="cdesc">${{(m.e&&m.e.status)||hi(m.c,q)}}</div></div>`;
  }} else if (m.ty === '语音') {{
    const sec = m.e && m.e.voicelength_ms ? Math.max(1, Math.round(Number(m.e.voicelength_ms)/1000)) + '″' : '';
    h += `<div class="voice-bar">🎤 ${{sec ? sec + ' · ' : ''}}${{hi(m.c,q)}}</div>`;
  }} else if (m.ty === '链接' || m.ty === '小程序' || m.ty === '视频号') {{
    const u = m.e && m.e.url ? `<div class="cdesc"><a href="${{m.e.url}}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">打开链接 ↗</a></div>` : '';
    h += `<div class="rich-card"><div class="ctitle">${{hi((m.e&&m.e.title)||m.ty,q)}}</div><div class="cdesc">${{hi(m.c,q)}}</div>${{u}}</div>`;
  }} else {{
    h += hi(m.c, q);
  }}
  if (m.m) {{
    if (m.ty === '图片' || m.ty === '表情') h += `<div class="media"><img src="${{m.m}}" loading="lazy" alt="${{m.ty}}" onclick="openLb('${{m.m}}')"></div>`;
    else if (m.ty === '语音') h += `<div class="media"><audio controls preload="none" src="${{m.m}}"></audio></div>`;
    else if (m.ty === '视频') h += `<div class="media"><button type="button" onclick="openVidLb('${{m.m}}')">▶ 浮窗播放视频</button></div>`;
    else h += `<div class="media"><a href="${{m.m}}" target="_blank" style="color:var(--accent)">下载/打开附件 (${{m.m}})</a></div>`;
  }}
  return h;
}}
function render() {{
  const root = document.getElementById('list');
  const pager = document.getElementById('pager');
  if (state.tab === 'img') {{
    const imgs = ALL.filter(m => m.ty === '图片' && m.m);
    pager.innerHTML = '';
    root.innerHTML = imgs.length ? `<div class="grid-gallery">${{imgs.map(m=>`<div class="g-card" onclick="openLb('${{m.m}}')"><img src="${{m.m}}" loading="lazy"><div class="g-meta"><span>${{m.s}}</span><span>${{m.d}}</span></div></div>`).join('')}}</div>` : '<div class="date-sep"><span>暂无打包到本地的图片（导出时勾选「打包多媒体附件」即可收录）</span></div>';
    return;
  }}
  if (state.tab === 'vid') {{
    const vids = ALL.filter(m => m.ty === '视频' && m.m);
    pager.innerHTML = '';
    root.innerHTML = vids.length ? vids.map(m=>`<div class="file-row"><div><strong>${{m.s}}</strong> · ${{m.d}} ${{m.hm}}</div>${{m.m.endsWith('.mp4')?`<video controls preload="none" src="${{m.m}}" style="max-width:260px;border-radius:8px"></video>`:`<img src="${{m.m}}" style="max-width:140px;border-radius:6px" onclick="openLb('${{m.m}}')">`}}</div>`).join('') : '<div class="date-sep"><span>暂无打包到本地的视频</span></div>';
    return;
  }}
  if (state.tab === 'file') {{
    const fs = ALL.filter(m => m.ty === '文件');
    pager.innerHTML = '';
    root.innerHTML = fs.length ? fs.map(m=>`<div class="file-row"><div><strong>📎 ${{(m.e&&m.e.filename)||m.c}}</strong><div style="font-size:11px;color:var(--muted)">${{m.s}} · ${{m.d}} ${{m.hm}}</div></div>${{m.m?`<a href="${{m.m}}" target="_blank" style="color:var(--accent)">打开</a>`:'<span style="font-size:11px;color:var(--muted)">仅记录</span>'}}</div>`).join('') : '<div class="date-sep"><span>暂无文件消息</span></div>';
    return;
  }}
  if (state.tab === 'link') {{
    const ls = ALL.filter(m => m.ty === '链接' || m.ty === '小程序' || m.ty === '视频号');
    pager.innerHTML = '';
    root.innerHTML = ls.length ? ls.map(m=>`<div class="file-row"><div><strong>${{(m.e&&m.e.title)||m.ty}}</strong><div style="font-size:11px;color:var(--muted)">${{m.s}} · ${{m.d}} · ${{m.ty}}</div></div>${{m.e&&m.e.url?`<a href="${{m.e.url}}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">打开 ↗</a>`:''}}</div>`).join('') : '<div class="date-sep"><span>暂无链接或卡片消息</span></div>';
    return;
  }}
  const total = state.filtered.length;
  const pages = Math.max(1, Math.ceil(total / state.pageSize));
  if (state.page > pages) state.page = pages;
  const start = (state.page - 1) * state.pageSize;
  const slice = state.filtered.slice(start, start + state.pageSize);
  const out = []; let lastD = '';
  slice.forEach((m, idx) => {{
    if (m.d !== lastD) {{ lastD = m.d; out.push(`<div class="date-sep"><span>${{m.d}}</span></div>`); }}
    if (SYS_TYPES.has(m.ty)) {{
      out.push(`<div class="sys-msg"><span class="sys-pill">[${{m.ty}}] ${{hi(m.c, state.q.trim())}} · ${{m.hm}}</span></div>`);
      return;
    }}
    const side = m.me ? 'right' : 'left';
    const ini = (new DOMParser().parseFromString(m.s||'?', 'text/html').documentElement.textContent||'?')[0];
    out.push(`<div class="msg-item ${{side}}${{m.ty==='表情'?' sticker':''}}">
      <div class="msg-av">${{ini}}</div>
      <div class="msg-col">
        <div class="meta"><span>${{m.s}}</span><span>${{m.hm}}</span><button class="copy-btn" onclick="copyMsg(${{start+idx}})">复制</button></div>
        <div class="bubble">${{renderBody(m)}}</div>
      </div>
    </div>`);
  }});
  root.innerHTML = out.join('') || '<div class="date-sep"><span>没有匹配的消息</span></div>';
  pager.innerHTML = pages <= 1 ? '' : `<button ${{state.page<=1?'disabled':''}} onclick="goPage(1)">首页</button>
    <button ${{state.page<=1?'disabled':''}} onclick="goPage(${{state.page-1}})">上一页</button>
    <span>第 ${{state.page}} / ${{pages}} 页（共 ${{total.toLocaleString()}} 条）</span>
    <button ${{state.page>=pages?'disabled':''}} onclick="goPage(${{state.page+1}})">下一页</button>
    <button ${{state.page>=pages?'disabled':''}} onclick="goPage(${{pages}})">末页</button>`;
}}
function goPage(p) {{ state.page = p; render(); window.scrollTo(0, 0); }}
function copyMsg(i) {{
  const txt = new DOMParser().parseFromString(state.filtered[i]?.c || '', 'text/html').documentElement.textContent || '';
  navigator.clipboard?.writeText(txt);
}}
function closeLb() {{
  const lb = document.getElementById('lightbox'), im = document.getElementById('lb-img'), v = document.getElementById('lb-vid');
  lb.classList.remove('open'); im.hidden = true; im.removeAttribute('src'); v.pause(); v.hidden = true; v.removeAttribute('src');
}}
function openLb(src) {{
  const im = document.getElementById('lb-img'), v = document.getElementById('lb-vid');
  v.pause(); v.hidden = true; v.removeAttribute('src');
  im.hidden = false; im.src = src; document.getElementById('lightbox').classList.add('open');
}}
function openVidLb(src) {{
  const im = document.getElementById('lb-img'), v = document.getElementById('lb-vid');
  im.hidden = true; im.removeAttribute('src');
  v.hidden = false; v.src = src; document.getElementById('lightbox').classList.add('open');
  v.play().catch(() => {{}});
}}
document.getElementById('lightbox').addEventListener('click', e => {{ if (e.target.id === 'lightbox') closeLb(); }});
document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeLb(); }});
document.querySelectorAll('.vtab').forEach(b => b.addEventListener('click', () => {{
  document.querySelectorAll('.vtab').forEach(x => x.classList.remove('active'));
  b.classList.add('active'); state.tab = b.dataset.tab;
  document.getElementById('toolbar').style.display = state.tab === 'chat' ? 'flex' : 'none';
  render();
}}));
document.getElementById('q').addEventListener('input', e => {{ state.q = e.target.value; applyFilter(); }});
document.getElementById('type-sel').addEventListener('change', e => {{ state.type = e.target.value; applyFilter(); }});
document.getElementById('sender-sel').addEventListener('change', e => {{ state.sender = e.target.value; applyFilter(); }});
document.getElementById('date-pick').addEventListener('change', e => {{ state.date = e.target.value; applyFilter(); }});
document.getElementById('size-sel').addEventListener('change', e => {{ state.pageSize = Number(e.target.value); applyFilter(); }});
document.getElementById('theme-btn').addEventListener('click', () => {{
  document.documentElement.dataset.theme = document.documentElement.dataset.theme === 'dark' ? '' : 'dark';
}});
if (window.matchMedia('(prefers-color-scheme: dark)').matches) document.documentElement.dataset.theme = 'dark';
initFilters();
render();
</script>
</body>
</html>
"""


def _render_static_print_html(
    session: Session,
    messages: Sequence[Message],
    name_map: dict[str, str] | None = None,
) -> str:
    """生成适合无头浏览器 / WKWebView 直接打印导出 PDF 的静态全量 HTML。"""
    names = name_map or {}
    title = html.escape(session.display_name)
    parts: list[str] = []
    cur_date = ""
    for msg in messages:
        day = _format_date(msg.timestamp)
        if day != cur_date:
            cur_date = day
            parts.append(f'<div class="date">{html.escape(day)}</div>')
        hm = html.escape(_format_ts(msg.timestamp).split(" ", 1)[1])
        body = html.escape(render_inline_emojis(msg.content)).replace("\n", "<br>")
        if msg.type_name in ("系统消息", "撤回", "拍一拍", "系统提醒"):
            parts.append(f'<div class="sys">[{html.escape(msg.type_name)}] {body} · {hm}</div>')
        else:
            side = "me" if msg.is_sender else "other"
            sender = html.escape(_sender_label(msg, names))
            parts.append(
                f'<div class="row {side}"><div class="meta">{sender} · {hm} · {html.escape(msg.type_name)}</div>'
                f'<div class="bbl">{body}</div></div>'
            )
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title>
<style>
body{{font-family:-apple-system,"PingFang SC",sans-serif;font-size:11px;color:#111;margin:18px;}}
h1{{font-size:18px;margin:0 0 4px;}}.sub{{color:#666;margin-bottom:14px;border-bottom:1px solid #ddd;padding-bottom:8px;}}
.date{{text-align:center;color:#666;margin:12px 0 6px;font-size:10px;}}
.sys{{text-align:center;color:#555;background:#f3f4f6;display:table;margin:6px auto;padding:2px 8px;border-radius:8px;font-size:10px;}}
.row{{margin:6px 0;page-break-inside:avoid;}}.meta{{color:#666;font-size:9px;margin-bottom:2px;}}
.row.me{{text-align:right;}}.bbl{{display:inline-block;text-align:left;max-width:75%;padding:6px 10px;border-radius:8px;background:#f3f4f6;word-break:break-word;}}
.row.me .bbl{{background:#d1fae5;}}
</style></head><body><h1>{title}</h1><div class="sub">{html.escape(session.username)} · 共 {len(messages)} 条消息</div>{''.join(parts)}</body></html>"""


def _find_chromium_binary() -> str | None:
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("chromium") or "",
        shutil.which("google-chrome") or "",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def _find_wxe_pdf_binary() -> str | None:
    """查找原生 WKWebView 矢量 PDF 生成器 wxe-pdf。"""
    candidates = [
        Path(__file__).resolve().parents[2] / "dist" / "WeChatExport.app" / "Contents" / "MacOS" / "wxe-pdf",
        Path("/Applications/WeChatExport.app/Contents/MacOS/wxe-pdf"),
    ]
    found = shutil.which("wxe-pdf")
    if found:
        candidates.insert(0, Path(found))
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


def export_pdf_file(
    session: Session,
    messages: Sequence[Message],
    out_path: Path,
    name_map: dict[str, str] | None = None,
) -> Path:
    """将聊天记录渲染为矢量 PDF（优先原生 WKWebView wxe-pdf，其次无头 Chrome/Edge）。"""
    ensure_private_dir(out_path.parent)
    static_html = _render_static_print_html(session, messages, name_map=name_map)
    wxe_pdf = _find_wxe_pdf_binary()
    if wxe_pdf:
        with tempfile.TemporaryDirectory(prefix="wx_pdf_") as td:
            html_file = Path(td) / "print.html"
            html_file.write_text(static_html, encoding="utf-8")
            tmp_pdf = Path(td) / "out.pdf"
            res = subprocess.run([wxe_pdf, str(html_file), str(tmp_pdf)], capture_output=True, timeout=120, check=False)
            if res.returncode == 0 and tmp_pdf.is_file() and tmp_pdf.stat().st_size > 100:
                write_secure_bytes(out_path, tmp_pdf.read_bytes())
                return out_path
    chrome = _find_chromium_binary()
    if chrome:
        with tempfile.TemporaryDirectory(prefix="wx_pdf_") as td:
            html_file = Path(td) / "print.html"
            html_file.write_text(static_html, encoding="utf-8")
            tmp_pdf = Path(td) / "out.pdf"
            res = subprocess.run(
                [
                    chrome,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    f"--print-to-pdf={tmp_pdf}",
                    "--no-pdf-header-footer",
                    f"file://{html_file}",
                ],
                capture_output=True,
                timeout=120,
                check=False,
            )
            if res.returncode == 0 and tmp_pdf.is_file() and tmp_pdf.stat().st_size > 100:
                write_secure_bytes(out_path, tmp_pdf.read_bytes())
                return out_path
    # 兜底：提示缺渲染器或使用 Swift WKWebView 原生 PDF 助手（若已构建）
    raise RuntimeError(
        "导出 PDF 需要本机 Google Chrome / Microsoft Edge / Chromium（或在 WeChatExport.app 桌面端内使用原生 WKWebView PDF 导出）"
    )


def ensure_private_dir(path: Path) -> bool:
    """确保目录存在：新建的目录（含中间层）权限为 0700。

    已存在的目录不改动其权限（避免误改用户当前目录等），返回值表示该目录是否
    只有本人可访问（无组/其他用户权限）。
    """
    path = Path(path)
    if not path.exists():
        missing: list[Path] = []
        cur = path
        while not cur.exists():
            missing.append(cur)
            cur = cur.parent
        path.mkdir(parents=True, exist_ok=True)
        for p in missing:
            os.chmod(p, 0o700)
        return True
    return (path.stat().st_mode & 0o077) == 0


def write_secure_bytes(path: Path, data: bytes) -> Path:
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def write_secure_text(path: Path, text: str) -> Path:
    """以 0600 文件权限写出导出文件（父目录不存在时按 0700 新建）。"""
    return write_secure_bytes(path, text.encode("utf-8"))


def export_session(
    session: Session,
    messages: Sequence[Message],
    out_dir: Path,
    fmt: str,
    name_map: dict[str, str] | None = None,
) -> Path:
    """将单个会话按指定格式（txt/md/json/csv/xlsx/html/pdf）写出到输出目录。"""
    safe_name = session.username.replace("/", "_")
    out_path = Path(out_dir) / f"{safe_name}.{fmt}"
    if fmt == "txt":
        return write_secure_text(out_path, render_txt(session, messages, name_map=name_map))
    if fmt == "md":
        return write_secure_text(out_path, render_md(session, messages, name_map=name_map))
    if fmt == "json":
        return write_secure_text(out_path, render_json(messages))
    if fmt == "csv":
        return write_secure_text(out_path, render_csv(session, messages, name_map=name_map))
    if fmt == "xlsx":
        return write_secure_bytes(out_path, export_xlsx_bytes(session, messages, name_map=name_map))
    if fmt == "html":
        return write_secure_text(out_path, render_html(session, messages, name_map=name_map))
    if fmt == "pdf":
        return export_pdf_file(session, messages, out_path, name_map=name_map)
    raise ValueError(f"不支持的导出格式: {fmt}")
