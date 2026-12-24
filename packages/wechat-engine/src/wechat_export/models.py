"""核心领域模型与兼容 ew / bot:屿影 的消息序列化结构。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 微信 4.x local_type 低 32 位主类型到兼容名称的映射
MESSAGE_TYPE_NAMES: dict[int, str] = {
    1: "文本",
    3: "图片",
    34: "语音",
    37: "好友验证",
    42: "名片",
    43: "视频",
    47: "表情",
    48: "位置",
    49: "应用消息",
    50: "音视频通话",
    10000: "系统消息",
    10002: "撤回消息",
}


def split_local_type(local_type: int) -> tuple[int, int]:
    """拆分微信 4.x 64 位 local_type 为 (主类型, 子类型)。"""
    unsigned = local_type & 0xFFFFFFFFFFFFFFFF
    return (unsigned & 0xFFFFFFFF), (unsigned >> 32)


def message_type_name(local_type: int) -> str:
    """将 local_type 映射为可读的 type_name。"""
    main_type, _ = split_local_type(local_type)
    return MESSAGE_TYPE_NAMES.get(main_type, f"未知({main_type})")


def classify_username(username: str) -> str:
    """根据微信 username 规则分类：friend / group / following。"""
    if username.endswith("@chatroom"):
        return "group"
    if username.startswith("gh_"):
        return "following"
    return "friend"


@dataclass(slots=True)
class Contact:
    username: str
    nick_name: str = ""
    remark: str = ""
    alias: str = ""
    description: str = ""
    avatar_url: str | None = None
    labels: list[str] = field(default_factory=list)

    @property
    def category(self) -> str:
        return classify_username(self.username)

    @property
    def display_name(self) -> str:
        return self.remark or self.nick_name or self.alias or self.username


@dataclass(slots=True)
class Session:
    username: str
    sort_timestamp: int
    summary: str = ""
    last_msg_type: int | None = None
    last_msg_sender: str | None = None
    last_sender_display_name: str | None = None
    display_name: str = ""
    message_count: int = 0

    @property
    def category(self) -> str:
        return classify_username(self.username)


@dataclass(slots=True)
class Message:
    server_id: int
    local_id: int
    sort_seq: int
    timestamp: int
    local_type: int
    sender_username: str
    is_sender: bool
    content: str
    talker: str
    status: int = 0
    parsed_type_name: str = ""
    media_relpath: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def main_type(self) -> int:
        return split_local_type(self.local_type)[0]

    @property
    def type_name(self) -> str:
        return self.parsed_type_name or message_type_name(self.local_type)

    def to_ew_json(self) -> dict[str, Any]:
        """转换为与 ew / bot:屿影 sync_wechat.py 完全兼容的消息字典。"""
        item: dict[str, Any] = {
            "server_id": self.server_id,
            "timestamp": self.timestamp,
            "is_sender": self.is_sender,
            "content": self.content,
            "type_name": self.type_name,
            "sender": self.sender_username,
            "talker": self.talker,
            "local_type": self.main_type,
        }
        if self.media_relpath:
            item["media"] = self.media_relpath
        return item
