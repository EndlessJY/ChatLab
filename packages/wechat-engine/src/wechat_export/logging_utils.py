"""日志脱敏工具：严禁在日志中输出口令、密钥、盐值、wxid 等敏感信息。"""

from __future__ import annotations

import logging
import re

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # 明确标记的键值敏感项（passphrase / enc_key / mac_key / salt / raw_key / password）
    (
        re.compile(
            r"(?i)\b(passphrase|enc_key|mac_key|raw_key|password|secret|salt)\s*([=:])\s*['\"]?[0-9a-zA-Z+/=_-]{6,}['\"]?"
        ),
        r"\1\2[REDACTED]",
    ),
    # 微信 raw key 格式 x'<96hex>' 或任意 64~96 位连续十六进制串（密钥/口令）
    (re.compile(r"x'[0-9a-fA-F]{64,96}'"), "x'[REDACTED_KEY]'"),
    (re.compile(r"\b[0-9a-fA-F]{64}\b"), "[REDACTED_HEX64]"),
    # 32 位连续十六进制（16 字节盐值）
    (re.compile(r"\b[0-9a-fA-F]{32}\b"), "[REDACTED_HEX32]"),
    # 微信账号 ID（wxid_...、群聊 ...@chatroom、公众号 gh_...）
    (re.compile(r"\bwxid_[A-Za-z0-9_-]{3,}\b"), "wxid_[REDACTED]"),
    (re.compile(r"\b[0-9]{6,}@chatroom\b"), "[REDACTED]@chatroom"),
    (re.compile(r"\bgh_[A-Za-z0-9_-]{3,}\b"), "gh_[REDACTED]"),
]


def redact_sensitive(text: str) -> str:
    """将文本中的敏感凭据与账号标识替换为脱敏占位符。"""
    result = text
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


class RedactingFilter(logging.Filter):
    """自动对日志消息和参数进行脱敏的 logging.Filter。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_sensitive(rendered)
        record.args = ()
        return True


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """配置带脱敏过滤器的应用日志记录器。"""
    logger = logging.getLogger("wechat_export")
    logger.setLevel(level)
    if not any(isinstance(f, RedactingFilter) for f in logger.filters):
        logger.addFilter(RedactingFilter())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        handler.addFilter(RedactingFilter())
        logger.addHandler(handler)
    return logger
