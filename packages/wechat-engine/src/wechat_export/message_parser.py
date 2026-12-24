"""微信 4.x 消息内容解码（含 zstd 压缩列、全格式富媒体 XML 解析、多级合并转发与引用回复递归展开）。

zstd 压缩检测与部分消息解析约定参考 pandorafuture/wx-cli (MIT License) 与
ycccccccy/echotrace (MIT License)。
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import zstandard as zstd

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
WCDB_CT_ZSTD = 4
MAX_RECURSION_DEPTH = 4

_XML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(slots=True)
class ParsedMessageContent:
    type_name: str
    content: str
    sub_type: int = 0
    extra: dict[str, str] = field(default_factory=dict)


def decode_raw_content(
    raw: object,
    wcdb_ct: int | None = None,
) -> str:
    """解码 `message_content` 或 `SessionTable.summary`，自动处理 zstd 压缩。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw)

    data = bytes(raw)
    if not data:
        return ""

    is_zstd = (wcdb_ct == WCDB_CT_ZSTD) or (len(data) >= 4 and data[:4] == ZSTD_MAGIC)
    if is_zstd:
        dctx = zstd.ZstdDecompressor()
        try:
            # 支持无 content-size frame header 的流式解压
            with dctx.stream_reader(data) as reader:
                decompressed = reader.read()
        except zstd.ZstdError:
            decompressed = dctx.decompress(data)
        return decompressed.decode("utf-8", errors="replace")

    return data.decode("utf-8", errors="replace")


def _try_parse_xml(text: str) -> ET.Element | None:
    stripped = text.strip()
    if not stripped:
        return None
    if not stripped.startswith("<"):
        # 部分引用消息/群消息带有 "wxid_xxx:\n<msg>..." 前缀，尝试定位首个 XML 根标签
        idx = stripped.find("<msg")
        if idx == -1:
            idx = stripped.find("<appmsg")
        if idx == -1:
            idx = stripped.find("<recordinfo")
        if idx == -1:
            return None
        stripped = stripped[idx:]
    try:
        return ET.fromstring(stripped)
    except ET.ParseError:
        return None


def _xml_text(root: ET.Element | None, path: str) -> str:
    if root is None:
        return ""
    node = root.find(path)
    if node is None or node.text is None:
        return ""
    return html.unescape(node.text.strip())


def _clean_xml_tags(text: str) -> str:
    cleaned = _XML_TAG_RE.sub("", text)
    return html.unescape(cleaned).strip()


def _parse_recordinfo(rec_root: ET.Element | None, depth: int = 1) -> list[str]:
    """递归解析合并转发 / 微信笔记的 recordinfo 节点（支持 1/2/3 级嵌套转发、链接、文件、视频号与小程序）。"""
    if rec_root is None or depth > MAX_RECURSION_DEPTH:
        return []
    indent = "  " * max(0, depth - 1)
    lines: list[str] = []

    # 只遍历当前层的 datalist/dataitem，避免重复抓嵌套层
    datalist = rec_root.find("datalist")
    items = datalist.findall("dataitem") if datalist is not None else rec_root.findall("dataitem")
    for item in items:
        dtype = item.attrib.get("datatype", "")
        sname = _xml_text(item, "sourcename")
        stime = _xml_text(item, "sourcetime")
        dtitle = _xml_text(item, "datatitle")
        ddesc = _xml_text(item, "datadesc")
        prefix = f"{indent}{sname}" + (f" ({stime})" if stime else "") if sname else indent

        # 嵌套合并转发（二级/三级转发）
        nested_rec = item.find("recordinfo")
        if nested_rec is None:
            rec_xml_str = _xml_text(item, "recordxml") or _xml_text(item, "dataitemsource/recordxml")
            if rec_xml_str:
                nested_rec = _try_parse_xml(rec_xml_str)
        if dtype == "17" or nested_rec is not None:
            sub_title = dtitle or "嵌套聊天记录"
            head = f"{prefix}: [第{depth + 1}级合并转发] {sub_title}" if prefix.strip() else f"{indent}[第{depth + 1}级合并转发] {sub_title}"
            lines.append(head)
            sub_lines = _parse_recordinfo(nested_rec, depth=depth + 1)
            if sub_lines:
                lines.extend(sub_lines)
            elif ddesc:
                lines.append(f"{indent}  {ddesc}")
            continue

        # 嵌套链接卡片
        link_url = _xml_text(item, "weburlitem/link") or _xml_text(item, "link")
        if dtype == "5" or link_url:
            parts = [f"[链接] {dtitle}" if dtitle else "[链接]"]
            if ddesc:
                parts.append(ddesc)
            if link_url:
                parts.append(link_url)
            body = " | ".join(parts)
            lines.append(f"{prefix}: {body}" if prefix.strip() else f"{indent}{body}")
            continue

        # 嵌套文件
        if dtype == "8":
            dsize = _xml_text(item, "datasize")
            dfmt = _xml_text(item, "datafmt")
            meta = f" ({dfmt}, {dsize}B)" if (dfmt and dsize) else (f" ({dsize}B)" if dsize else "")
            body = f"[文件] {dtitle or '未命名文件'}{meta}"
            lines.append(f"{prefix}: {body}" if prefix.strip() else f"{indent}{body}")
            continue

        # 嵌套图片
        if dtype == "2":
            md5 = _xml_text(item, "fullmd5")
            body = f"[图片]{f' (md5:{md5[:8]})' if md5 else ''}"
            lines.append(f"{prefix}: {body}" if prefix.strip() else f"{indent}{body}")
            continue

        # 嵌套视频号
        finder_nick = _xml_text(item, "finderFeed/nickname")
        finder_desc = _xml_text(item, "finderFeed/desc")
        if dtype in ("22", "24") or finder_nick or finder_desc:
            body = f"[视频号] {finder_nick}: {finder_desc or dtitle or ddesc}".strip(": ")
            lines.append(f"{prefix}: {body}" if prefix.strip() else f"{indent}{body}")
            continue

        # 嵌套小程序
        weapp_name = _xml_text(item, "appbranditem/sourcedisplayname") or _xml_text(item, "appbranditem/username")
        if dtype == "19" or weapp_name:
            body = f"[小程序:{weapp_name}] {dtitle or ddesc}".strip()
            lines.append(f"{prefix}: {body}" if prefix.strip() else f"{indent}{body}")
            continue

        # 普通文本 / 其他子项
        text_body = ddesc or dtitle
        if text_body:
            lines.append(f"{prefix}: {text_body}" if prefix.strip() else f"{indent}{text_body}")

    return lines


def _parse_appmsg(raw_text: str, high_sub_type: int, depth: int = 0) -> ParsedMessageContent:
    root = _try_parse_xml(raw_text)
    appmsg = root.find("appmsg") if root is not None else None
    if appmsg is None and root is not None and root.tag == "appmsg":
        appmsg = root

    sub_str = _xml_text(appmsg, "type")
    sub_type = int(sub_str) if sub_str.isdigit() else high_sub_type

    title = _xml_text(appmsg, "title")
    des = _xml_text(appmsg, "des")
    url = _xml_text(appmsg, "url")

    # 链接 / 公众号文章 / 音乐音频链接
    if sub_type in (3, 4, 5, 76):
        parts = [f"[链接] {title}" if title else "[链接]"]
        if des:
            parts.append(des)
        if url:
            parts.append(url)
        return ParsedMessageContent(
            type_name="链接",
            content="\n".join(parts),
            sub_type=sub_type,
            extra={"title": title, "des": des, "url": url},
        )

    # 文件
    if sub_type == 6:
        totallen = _xml_text(appmsg, "appattach/totallen")
        fileext = _xml_text(appmsg, "appattach/fileext")
        md5 = _xml_text(appmsg, "md5") or _xml_text(appmsg, "appattach/md5")
        label = title or "未命名文件"
        size_note = f" ({totallen}B)" if totallen else ""
        extra = {"filename": label, "totallen": totallen, "fileext": fileext}
        if md5:
            extra["md5"] = md5
        return ParsedMessageContent(
            type_name="文件",
            content=f"[文件] {label}{size_note}",
            sub_type=sub_type,
            extra=extra,
        )

    # 合并转发（递归展开 1/2/3 级内容与内嵌链接）
    if sub_type == 19:
        record_raw = _xml_text(appmsg, "recorditem")
        rec_root = _try_parse_xml(record_raw)
        rec_items = _parse_recordinfo(rec_root, depth=1)
        header = f"[合并转发] {title or '聊天记录'}"
        body = "\n".join(rec_items) if rec_items else des
        content = f"{header}\n{body}".strip() if body else header
        return ParsedMessageContent(
            type_name="合并转发",
            content=content,
            sub_type=sub_type,
            extra={"title": title, "summary": body},
        )

    # 微信笔记（含图文记录）
    if sub_type == 24:
        record_raw = _xml_text(appmsg, "recorditem")
        rec_root = _try_parse_xml(record_raw)
        rec_items = _parse_recordinfo(rec_root, depth=1)
        header = f"[笔记] {title or '微信笔记'}"
        body = "\n".join(rec_items) if rec_items else des
        content = f"{header}\n{body}".strip() if body else header
        return ParsedMessageContent(type_name="笔记", content=content, sub_type=sub_type, extra={"title": title})

    # 小程序卡片
    if sub_type in (33, 36):
        app_name = _xml_text(appmsg, "sourcedisplayname") or _xml_text(appmsg, "weappinfo/username")
        pagepath = _xml_text(appmsg, "weappinfo/pagepath")
        parts = [f"[小程序] {app_name}" if app_name else "[小程序]"]
        if title:
            parts.append(title)
        if des and des != title:
            parts.append(des)
        if pagepath:
            parts.append(f"路径: {pagepath}")
        if url:
            parts.append(url)
        return ParsedMessageContent(
            type_name="小程序",
            content="\n".join(parts),
            sub_type=sub_type,
            extra={"app_name": app_name, "title": title, "pagepath": pagepath, "url": url},
        )

    # 视频号动态
    if sub_type == 51:
        feed = appmsg.find("finderFeed") if appmsg is not None else None
        nick = _xml_text(feed, "nickname") or _xml_text(appmsg, "sourcedisplayname")
        fdesc = _xml_text(feed, "desc")
        furl = _xml_text(feed, "mediaList/media/url") or url
        parts = [f"[视频号] {nick}" if nick else "[视频号]"]
        if fdesc:
            parts.append(fdesc)
        elif title and "当前版本不支持" not in title:
            parts.append(title)
        if furl:
            parts.append(furl)
        return ParsedMessageContent(
            type_name="视频号",
            content="\n".join(parts),
            sub_type=sub_type,
            extra={"nickname": nick, "desc": fdesc, "url": furl},
        )

    # 视频号直播
    if sub_type == 63:
        live = appmsg.find("finderLive") if appmsg is not None else None
        nick = _xml_text(live, "nickname") or _xml_text(appmsg, "sourcedisplayname")
        ldesc = _xml_text(live, "desc")
        parts = [f"[视频号直播] {nick}" if nick else "[视频号直播]"]
        if ldesc:
            parts.append(ldesc)
        return ParsedMessageContent(
            type_name="视频号直播",
            content="\n".join(parts),
            sub_type=sub_type,
            extra={"nickname": nick, "desc": ldesc},
        )

    # 引用回复（递归展开被引用消息中的链接、合并转发、视频号、图片与二次引用！）
    if sub_type == 57:
        ref_name = _xml_text(appmsg, "refermsg/displayname")
        ref_raw = _xml_text(appmsg, "refermsg/content")
        ref_type_str = _xml_text(appmsg, "refermsg/type")
        ref_type = int(ref_type_str) if ref_type_str.isdigit() else 1

        ref_display = ref_raw
        if ref_raw and depth < MAX_RECURSION_DEPTH and (ref_type != 1 or "<msg" in ref_raw or "<appmsg" in ref_raw):
            parsed_ref = parse_message_content(ref_type, ref_raw, _depth=depth + 1)
            ref_display = parsed_ref.content

        quote_head = f"「{ref_name}: {ref_display}」" if ref_name else f"「{ref_display}」"
        content = f"{title}\n{quote_head}" if ref_display else (title or "[引用回复]")
        return ParsedMessageContent(
            type_name="引用回复",
            content=content,
            sub_type=sub_type,
            extra={"reply": title, "ref_sender": ref_name, "ref_content": ref_display},
        )

    # 拍一拍（部分版本存于 49/62）
    if sub_type == 62:
        pat_text = _clean_xml_tags(title or des or raw_text) or "[拍一拍]"
        return ParsedMessageContent(type_name="拍一拍", content=pat_text, sub_type=sub_type)

    # 群公告（49/87）
    if sub_type == 87:
        ann = _xml_text(appmsg, "textannouncement") or _xml_text(appmsg, "announcement") or title or des
        ann = _clean_xml_tags(ann)
        from_user = _xml_text(appmsg, "fromusername")
        return ParsedMessageContent(
            type_name="群公告",
            content=f"[群公告] {ann}".strip() if ann else "[群公告]",
            sub_type=sub_type,
            extra={"announcement": ann, "from_username": from_user},
        )

    # 转账（49/2000）
    if sub_type == 2000:
        pay = appmsg.find("wcpayinfo") if appmsg is not None else None
        feedesc = _xml_text(pay, "feedesc")
        memo = _xml_text(pay, "pay_memo") or des
        psub = _xml_text(pay, "paysubtype")
        status_map = {
            "1": "发起转账",
            "3": "已收款",
            "4": "已退回",
            "5": "已收款",
            "7": "已退回",
            "8": "待收款",
        }
        status_label = status_map.get(psub, "转账")
        parts = [f"[转账] {feedesc}".strip() if feedesc else "[转账]"]
        if status_label != "转账":
            parts.append(f"({status_label})")
        if memo:
            parts.append(memo)
        return ParsedMessageContent(
            type_name="转账",
            content=" ".join(parts),
            sub_type=sub_type,
            extra={"amount": feedesc, "memo": memo, "paysubtype": psub, "status": status_label},
        )

    # 红包（49/2001）
    if sub_type == 2001:
        pay = appmsg.find("wcpayinfo") if appmsg is not None else None
        rtitle = _xml_text(pay, "receivertitle") or _xml_text(pay, "sendertitle") or title or "微信红包"
        scenetext = _xml_text(pay, "scenetext")
        rdes = _xml_text(pay, "receiverdes") or _xml_text(pay, "senderdes") or des
        parts = [f"[红包] {rtitle}"]
        if scenetext and scenetext != rtitle:
            parts.append(scenetext)
        if rdes and rdes not in parts:
            parts.append(rdes)
        return ParsedMessageContent(
            type_name="红包",
            content=" · ".join(parts),
            sub_type=sub_type,
            extra={"title": rtitle, "scenetext": scenetext},
        )

    # 应用文本/卡片/共享表情（49/1, 49/8）
    if sub_type in (1, 8):
        text_val = title or des or _clean_xml_tags(raw_text)[:200]
        label = "动画表情" if sub_type == 8 else "卡片消息"
        return ParsedMessageContent(
            type_name=label,
            content=text_val or f"[{label}]",
            sub_type=sub_type,
            extra={"title": title, "des": des, "url": url},
        )

    # 视频号 / 分享卡片兜底（49/50, 49/82）
    if sub_type in (50, 82):
        text_val = title or des or _xml_text(appmsg, "finderFeed/desc") or _clean_xml_tags(raw_text)[:160]
        label = "视频号" if sub_type == 50 else "分享卡片"
        return ParsedMessageContent(
            type_name=label,
            content=f"[{label}] {text_val}".strip() if text_val else f"[{label}]",
            sub_type=sub_type,
            extra={"title": title, "des": des, "url": url},
        )

    # 其他未细分的应用消息兜底
    fallback = title or des or _clean_xml_tags(raw_text)[:120]
    parts = [f"[应用消息({sub_type})] {fallback}".strip()]
    if url:
        parts.append(url)
    return ParsedMessageContent(
        type_name=f"应用消息({sub_type})",
        content="\n".join(parts),
        sub_type=sub_type,
        extra={"title": title, "url": url},
    )


def parse_message_content(local_type: int, raw_text: str, *, _depth: int = 0) -> ParsedMessageContent:
    """将 4.x 原始消息类型与正文（含 XML）解析为统一语义结构，未知类型绝不丢弃。"""
    unsigned = local_type & 0xFFFFFFFFFFFFFFFF
    main_type = unsigned & 0xFFFFFFFF
    high_sub = unsigned >> 32

    if main_type == 1:
        return ParsedMessageContent(type_name="文本", content=raw_text)

    if main_type == 3:
        root = _try_parse_xml(raw_text)
        img = root.find("img") if root is not None else None
        md5 = img.attrib.get("md5", "") if img is not None else ""
        return ParsedMessageContent(
            type_name="图片",
            content="[图片]",
            extra={"md5": md5} if md5 else {},
        )

    if main_type == 34:
        root = _try_parse_xml(raw_text)
        v = root.find("voicemsg") if root is not None else None
        length_ms = v.attrib.get("voicelength", "") if v is not None else ""
        sec_str = f" {max(1, round(int(length_ms) / 1000))}秒" if length_ms.isdigit() else ""
        display = f"[语音{sec_str}]" if root is not None or not raw_text.strip() else raw_text
        return ParsedMessageContent(
            type_name="语音",
            content=display,
            extra={"voicelength_ms": length_ms} if length_ms else {},
        )

    if main_type == 35:
        root = _try_parse_xml(raw_text)
        pm = root.find("pushmail/content") if root is not None else None
        subject = _xml_text(pm, "subject")
        sender = _xml_text(pm, "sender")
        digest = _xml_text(pm, "digest")
        parts = [f"[邮件] {subject}" if subject else "[邮件]"]
        if sender:
            parts.append(f"发件人: {sender}")
        if digest:
            parts.append(digest[:160])
        return ParsedMessageContent(
            type_name="邮件",
            content="\n".join(parts),
            extra={"subject": subject, "sender": sender, "digest": digest},
        )

    if main_type == 37:
        root = _try_parse_xml(raw_text)
        from_nick = root.attrib.get("fromnickname", "") if root is not None else ""
        content_attr = root.attrib.get("content", "") if root is not None else ""
        desc = f"{from_nick}: {content_attr}".strip(": ")
        return ParsedMessageContent(
            type_name="好友验证",
            content=f"[好友验证] {desc}" if desc else "[好友验证]",
            extra={"from_nick": from_nick, "message": content_attr},
        )

    if main_type == 42:
        root = _try_parse_xml(raw_text)
        nick = root.attrib.get("nickname", "") if root is not None else ""
        sign = root.attrib.get("sign", "") if root is not None else ""
        label = f"[名片] {nick}" + (f" ({sign})" if sign else "") if nick else "[名片]"
        return ParsedMessageContent(type_name="名片", content=label, extra={"nickname": nick})

    if main_type == 43:
        root = _try_parse_xml(raw_text)
        vid = root.find("videomsg") if root is not None else None
        md5 = vid.attrib.get("md5", "") if vid is not None else ""
        play_len = vid.attrib.get("playlength", "") if vid is not None else ""
        suffix = f" {play_len}秒" if play_len.isdigit() else ""
        return ParsedMessageContent(
            type_name="视频",
            content=f"[视频{suffix}]",
            extra={"md5": md5} if md5 else {},
        )

    if main_type == 47:
        root = _try_parse_xml(raw_text)
        emo = root.find("emoji") if root is not None else None
        md5 = emo.attrib.get("md5", "") if emo is not None else ""
        cdn_url = (emo.attrib.get("cdnurl", "") if emo is not None else "") or ""
        thumb_url = (emo.attrib.get("thumburl", "") if emo is not None else "") or ""
        extra = {}
        if md5:
            extra["md5"] = md5
        if cdn_url:
            extra["cdn_url"] = html.unescape(cdn_url)
        if thumb_url:
            extra["thumb_url"] = html.unescape(thumb_url)
        return ParsedMessageContent(
            type_name="表情",
            content="[表情]",
            extra=extra,
        )

    if main_type == 48:
        root = _try_parse_xml(raw_text)
        loc = root.find("location") if root is not None else None
        poiname = loc.attrib.get("poiname", "") if loc is not None else ""
        label = loc.attrib.get("label", "") if loc is not None else ""
        desc = " · ".join(x for x in (poiname, label) if x)
        return ParsedMessageContent(type_name="位置", content=f"[位置] {desc}" if desc else "[位置]")

    if main_type == 49:
        return _parse_appmsg(raw_text, high_sub, depth=_depth)

    if main_type == 50:
        root = _try_parse_xml(raw_text)
        bubble_msg = _xml_text(root, "VoIPBubbleMsg/msg") or _xml_text(root, ".//msg")
        room_type = _xml_text(root, ".//room_type")
        duration = _xml_text(root, ".//duration")
        call_kind = "语音通话" if room_type == "1" else "视频通话" if room_type == "0" else "音视频通话"
        label = bubble_msg or (f"{call_kind} ({duration}秒)" if duration.isdigit() and int(duration) > 0 else call_kind)
        return ParsedMessageContent(
            type_name="音视频通话",
            content=f"[{call_kind}] {label}" if not label.startswith("[") else label,
            extra={"room_type": room_type, "duration": duration},
        )

    if main_type == 10000:
        cleaned = _clean_xml_tags(raw_text)
        if "拍了拍" in cleaned or "<pat>" in raw_text or "<patMsg>" in raw_text:
            return ParsedMessageContent(type_name="拍一拍", content=cleaned or "[拍一拍]")
        return ParsedMessageContent(type_name="系统消息", content=cleaned or "[系统消息]")

    if main_type == 10002:
        root = _try_parse_xml(raw_text)
        replace_msg = _xml_text(root, ".//replacemsg")
        if not replace_msg:
            replace_msg = _clean_xml_tags(raw_text) or "撤回了一条消息"
        return ParsedMessageContent(type_name="撤回", content=replace_msg)

    if main_type == 11000:
        cleaned = _clean_xml_tags(raw_text)
        return ParsedMessageContent(type_name="系统提醒", content=cleaned or "[系统提醒]")

    snippet = _clean_xml_tags(raw_text)[:120]
    fallback_content = (
        f"[未知消息(type={main_type})] {snippet}"
        if snippet
        else f"[未知消息(type={main_type})]"
    )
    return ParsedMessageContent(type_name=f"未知({main_type})", content=fallback_content)
