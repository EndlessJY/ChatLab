"""`compare`：把 wechat-export 导出的 json 与 ew 导出的 json 按 server_id 逐条对比。

隐私约定：
- 汇总和差异样例默认只出现 server_id、时间和差异字段的名字，不出现正文、发送者或会话标识。
- `--show-content` 才在终端里显示差异字段的两边取值（含正文）；`--report` 写出的文件永远不含正文。
"""

from __future__ import annotations

import datetime
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

COMPARED_FIELDS = ("timestamp", "is_sender", "type_name", "content", "media")
MEDIA_TYPES = frozenset({"图片", "语音", "视频", "表情", "文件"})

EXIT_SAME = 0
EXIT_DIFF = 1
EXIT_ERROR = 2


class CompareError(RuntimeError):
    """输入文件读不出来或格式不对。"""


@dataclass(slots=True)
class NormMessage:
    server_id: str | None
    timestamp: int
    is_sender: bool | None
    type_name: str
    content: str
    media_name: str | None
    raw: dict[str, Any]

    def fallback_key(self) -> tuple[Any, ...]:
        return (self.timestamp, self.is_sender, self.type_name, self.content)


@dataclass(slots=True)
class SideData:
    label: str
    path: Path
    files: list[Path]
    messages: list[NormMessage]
    by_id: dict[str, NormMessage] = field(default_factory=dict)
    duplicate_ids: list[str] = field(default_factory=list)
    no_id: list[NormMessage] = field(default_factory=list)


@dataclass(slots=True)
class DiffSample:
    server_id: str | None
    timestamp: int
    kind: str  # "fields" / "only_new" / "only_ew"
    fields: list[str]
    new: NormMessage | None = None
    ew: NormMessage | None = None


@dataclass(slots=True)
class CompareResult:
    new: SideData
    ew: SideData
    common: int = 0
    identical: int = 0
    field_diff_counts: Counter = field(default_factory=Counter)
    only_new: list[NormMessage] = field(default_factory=list)
    only_ew: list[NormMessage] = field(default_factory=list)
    samples: list[DiffSample] = field(default_factory=list)

    @property
    def union(self) -> int:
        return self.common + len(self.only_new) + len(self.only_ew)

    @property
    def diff_messages(self) -> int:
        return self.common - self.identical

    @property
    def is_identical(self) -> bool:
        return (
            self.diff_messages == 0
            and not self.only_new
            and not self.only_ew
            and not self.new.duplicate_ids
            and not self.ew.duplicate_ids
        )

    @property
    def match_rate(self) -> float:
        return 1.0 if self.union == 0 else self.identical / self.union


# --- 读取与标准化 ---


def normalize_content(value: Any) -> str:
    """去掉首尾空白，统一换行为 \\n。"""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def _norm_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    return None


def _norm_server_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "0":
        return None
    return text


def _norm_ts(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def normalize_message(item: dict[str, Any]) -> NormMessage:
    media = item.get("media")
    media_name = Path(str(media)).name if media else None
    return NormMessage(
        server_id=_norm_server_id(item.get("server_id")),
        timestamp=_norm_ts(item.get("timestamp")),
        is_sender=_norm_bool(item.get("is_sender")),
        type_name=normalize_content(item.get("type_name")),
        content=normalize_content(item.get("content")),
        media_name=media_name,
        raw=item,
    )


def _json_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if path.is_dir():
        return sorted(p for p in path.rglob("*.json") if p.is_file())
    raise CompareError(f"路径不存在: {path}")


def load_side(label: str, path: Path) -> SideData:
    path = path.expanduser()
    files = _json_files(path)
    if not files:
        raise CompareError(f"{label}: {path} 下没有 .json 文件")
    messages: list[NormMessage] = []
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except UnicodeDecodeError as exc:
            raise CompareError(f"{label}: {f} 不是 UTF-8 编码") from exc
        except json.JSONDecodeError as exc:
            raise CompareError(f"{label}: {f} 不是合法 JSON（第 {exc.lineno} 行）") from exc
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            data = data["messages"]
        if not isinstance(data, list):
            raise CompareError(f"{label}: {f} 顶层不是消息数组")
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                raise CompareError(f"{label}: {f} 第 {idx + 1} 条不是对象")
            messages.append(normalize_message(item))

    if messages and not any("server_id" in m.raw for m in messages):
        # 字段名对不上时直接报错，免得把全部消息当成“没有 server_id”去配对，给出误导性的结果
        keys = sorted({k for m in messages for k in m.raw})
        raise CompareError(
            f"{label}: {path} 里的消息都没有 server_id 字段，无法按 server_id 对齐；"
            f"实际字段名: {', '.join(keys[:30])}"
        )

    side = SideData(label=label, path=path, files=files, messages=messages)
    for m in messages:
        if m.server_id is None:
            side.no_id.append(m)
        elif m.server_id in side.by_id:
            side.duplicate_ids.append(m.server_id)
        else:
            side.by_id[m.server_id] = m
    return side


# --- 对比 ---


def diff_fields(a: NormMessage, b: NormMessage) -> list[str]:
    out: list[str] = []
    if a.timestamp != b.timestamp:
        out.append("timestamp")
    if a.is_sender != b.is_sender:
        out.append("is_sender")
    if a.type_name != b.type_name:
        out.append("type_name")
    if a.content != b.content:
        out.append("content")
    is_media = a.type_name in MEDIA_TYPES or b.type_name in MEDIA_TYPES
    if is_media and a.media_name and b.media_name and a.media_name != b.media_name:
        out.append("media")
    return out


def compare_sides(new: SideData, ew: SideData) -> CompareResult:
    res = CompareResult(new=new, ew=ew)
    for sid, a in new.by_id.items():
        b = ew.by_id.get(sid)
        if b is None:
            res.only_new.append(a)
            continue
        res.common += 1
        fields = diff_fields(a, b)
        if fields:
            res.field_diff_counts.update(fields)
            res.samples.append(DiffSample(sid, a.timestamp, "fields", fields, a, b))
        else:
            res.identical += 1
    for sid, b in ew.by_id.items():
        if sid not in new.by_id:
            res.only_ew.append(b)

    # 没有 server_id 的消息按 (时间, 是否本人, 类型, 正文) 做多重集配对，配不上的算各自独有
    pool: dict[tuple[Any, ...], list[NormMessage]] = {}
    for b in ew.no_id:
        pool.setdefault(b.fallback_key(), []).append(b)
    for a in new.no_id:
        bucket = pool.get(a.fallback_key())
        if bucket:
            bucket.pop()
            res.common += 1
            res.identical += 1
        else:
            res.only_new.append(a)
    for bucket in pool.values():
        res.only_ew.extend(bucket)

    for m in res.only_new:
        res.samples.append(DiffSample(m.server_id, m.timestamp, "only_new", [], new=m))
    for m in res.only_ew:
        res.samples.append(DiffSample(m.server_id, m.timestamp, "only_ew", [], ew=m))
    res.samples.sort(key=lambda s: (s.timestamp, s.server_id or ""))
    return res


# --- 输出 ---


def _fmt_ts(ts: int) -> str:
    if ts <= 0:
        return "-"
    from wechat_export.tz import bj_dt
    return bj_dt(ts).strftime("%Y-%m-%d %H:%M:%S")


def _field_value(m: NormMessage, name: str) -> str:
    if name == "timestamp":
        return f"{m.timestamp} ({_fmt_ts(m.timestamp)})"
    if name == "is_sender":
        return str(m.is_sender)
    if name == "type_name":
        return m.type_name
    if name == "content":
        return json.dumps(m.content, ensure_ascii=False)
    if name == "media":
        return str(m.media_name)
    return ""


def _sample_line(s: DiffSample) -> str:
    sid = s.server_id or "(无 server_id)"
    if s.kind == "only_new":
        what = "只在新工具"
    elif s.kind == "only_ew":
        what = "只在 ew"
    else:
        what = "字段不同: " + ", ".join(s.fields)
    return f"  server_id={sid}  {_fmt_ts(s.timestamp)}  {what}"


def format_result(res: CompareResult, *, limit: int = 20, show_content: bool = False) -> str:
    lines = [
        f"新工具: {res.new.path}  文件 {len(res.new.files)} 个，消息 {len(res.new.messages)} 条",
        f"ew:     {res.ew.path}  文件 {len(res.ew.files)} 个，消息 {len(res.ew.messages)} 条",
        "",
        f"按 server_id 对齐: 两边都有 {res.common} 条，只在新工具 {len(res.only_new)} 条，只在 ew {len(res.only_ew)} 条",
        f"完全一致: {res.identical} / {res.union} 条，一致率 {res.match_rate * 100:.2f}%",
    ]
    if res.new.no_id or res.ew.no_id:
        lines.append(
            f"没有 server_id 的消息（按时间+类型+正文配对）: 新工具 {len(res.new.no_id)} 条，ew {len(res.ew.no_id)} 条"
        )
    lines.append("")
    lines.append("差异计数:")
    for name in COMPARED_FIELDS:
        lines.append(f"  {name:<12} {res.field_diff_counts.get(name, 0)}")
    lines.append(f"  {'只在新工具':<8} {len(res.only_new)}")
    lines.append(f"  {'只在 ew':<9} {len(res.only_ew)}")
    lines.append(f"  {'重复 server_id':<8} 新工具 {len(res.new.duplicate_ids)}，ew {len(res.ew.duplicate_ids)}")

    if res.samples:
        shown = res.samples[: max(0, limit)]
        lines.append("")
        hint = "" if show_content else "（不含正文；加 --show-content 在终端显示）"
        lines.append(f"差异样例: 前 {len(shown)} 条，共 {len(res.samples)} 条{hint}")
        for s in shown:
            lines.append(_sample_line(s))
            if show_content:
                if s.kind == "fields" and s.new and s.ew:
                    for name in s.fields:
                        lines.append(f"      {name}  新工具: {_field_value(s.new, name)}")
                        lines.append(f"      {' ' * len(name)}  ew:     {_field_value(s.ew, name)}")
                else:
                    m = s.new or s.ew
                    if m is not None:
                        lines.append(
                            f"      type_name: {m.type_name}  is_sender: {m.is_sender}  "
                            f"content: {_field_value(m, 'content')}"
                        )

    lines.append("")
    lines.append("结论: 完全一致" if res.is_identical else "结论: 有差异")
    return "\n".join(lines)


def result_to_report(res: CompareResult, *, limit: int = 20) -> dict[str, Any]:
    """写文件用的报告：只含计数、server_id、时间和字段名，永远不含正文。"""
    return {
        "new": {"path": str(res.new.path), "files": len(res.new.files), "messages": len(res.new.messages)},
        "ew": {"path": str(res.ew.path), "files": len(res.ew.files), "messages": len(res.ew.messages)},
        "common": res.common,
        "identical": res.identical,
        "union": res.union,
        "match_rate": round(res.match_rate, 6),
        "only_new": len(res.only_new),
        "only_ew": len(res.only_ew),
        "duplicate_server_ids": {"new": len(res.new.duplicate_ids), "ew": len(res.ew.duplicate_ids)},
        "field_diffs": {name: res.field_diff_counts.get(name, 0) for name in COMPARED_FIELDS},
        "identical_all": res.is_identical,
        "samples": [
            {"server_id": s.server_id, "timestamp": s.timestamp, "kind": s.kind, "fields": s.fields}
            for s in res.samples[: max(0, limit)]
        ],
    }


def run_compare(new_path: Path, ew_path: Path) -> CompareResult:
    return compare_sides(load_side("新工具", new_path), load_side("ew", ew_path))

