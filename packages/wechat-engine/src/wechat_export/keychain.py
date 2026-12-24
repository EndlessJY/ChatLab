"""macOS 钥匙串口令托管与多账号状态管理。

安全原则：
- 口令仅存入 macOS Keychain（按账号分条目），绝不写入普通文件、绝不打印到日志或终端。
- 通过 `security -i` 的 stdin 传递敏感口令，避免口令出现在进程命令行参数中。
- 本地配置文件仅保存非敏感的账号索引（如当前活跃账号标识），权限 0600。
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

KEYCHAIN_SERVICE = "com.chatlab.plus.wechat.passphrase"
MEDIA_KEYCHAIN_SERVICE = "com.chatlab.plus.wechat.media-key"
# 空跑和测试用：把钥匙串服务名指到别的条目，避免碰真实条目
KEYCHAIN_SERVICE_ENV = "WECHAT_EXPORT_KEYCHAIN_SERVICE"


def default_keychain_service() -> str:
    override = os.environ.get(KEYCHAIN_SERVICE_ENV, "").strip()
    return override or KEYCHAIN_SERVICE


class KeychainError(RuntimeError):
    """钥匙串读写或删除失败。"""


@dataclass(slots=True)
class CommandOutput:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(
        self,
        args: list[str],
        *,
        input_text: str | None = None,
    ) -> CommandOutput: ...


def default_command_runner(
    args: list[str],
    *,
    input_text: str | None = None,
) -> CommandOutput:
    proc = subprocess.run(
        args,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    return CommandOutput(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


class KeychainStore(Protocol):
    """口令存储抽象，便于生产使用 macOS Keychain、单测使用内存替身。"""

    def set_passphrase(self, account_id: str, passphrase: str) -> None: ...
    def get_passphrase(self, account_id: str) -> str | None: ...
    def delete_passphrase(self, account_id: str) -> bool: ...
    def list_accounts(self) -> list[str]: ...
    def get_current_account(self) -> str | None: ...
    def set_current_account(self, account_id: str | None) -> None: ...
    def get_db_dir(self, account_id: str) -> str | None: ...
    def set_db_dir(self, account_id: str, db_dir: str) -> None: ...


def set_media_keys(
    account_id: str,
    aes_key_hex: str,
    xor_key_hex: str,
    *,
    runner: CommandRunner = default_command_runner,
    service: str = MEDIA_KEYCHAIN_SERVICE,
) -> None:
    """将微信 4.x 图片 `.dat` V2 解密所需的 16 字节 AES 密钥与 XOR 字节存入钥匙串。"""
    payload = json.dumps({"aes_key": aes_key_hex.lower(), "xor_key": xor_key_hex.lower()})
    escaped_payload = payload.replace("\\", "\\\\").replace('"', '\\"')
    escaped_svc = service.replace("\\", "\\\\").replace('"', '\\"')
    escaped_acc = account_id.replace("\\", "\\\\").replace('"', '\\"')
    cmd = f'add-generic-password -U -s "{escaped_svc}" -a "{escaped_acc}" -w "{escaped_payload}"\n'
    res = runner(["/usr/bin/security", "-i"], input_text=cmd)
    if res.returncode != 0:
        raise KeychainError("写入媒体解密密钥到 macOS 钥匙串失败")


def get_media_keys(
    account_id: str,
    *,
    runner: CommandRunner = default_command_runner,
    service: str = MEDIA_KEYCHAIN_SERVICE,
) -> tuple[bytes | None, int | None]:
    """从钥匙串读取媒体 `.dat` V2 AES 密钥与 XOR 字节（不存在返回 (None, None)）。"""
    res = runner(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account_id, "-w"]
    )
    if res.returncode != 0 or not res.stdout.strip():
        return (None, None)
    try:
        data = json.loads(res.stdout.strip())
        aes_hex = str(data.get("aes_key") or "").strip()
        xor_hex = str(data.get("xor_key") or "").strip()
        aes_bytes = bytes.fromhex(aes_hex) if len(aes_hex) == 32 else None
        xor_byte = int(xor_hex, 16) & 0xFF if xor_hex else None
        return (aes_bytes, xor_byte)
    except Exception:
        return (None, None)


def default_config_dir() -> Path:
    """本地非敏感配置目录（可用环境变量 WECHAT_EXPORT_CONFIG_DIR 覆盖，便于测试）。"""
    override = os.environ.get("WECHAT_EXPORT_CONFIG_DIR")
    if override:
        return Path(override)
    return Path.home() / ".config" / "wechat-export"


class _AccountIndex:
    """仅保存非敏感账号列表与当前活跃账号（不含任何密钥或口令）。"""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file

    def _load(self) -> dict[str, object]:
        if not self.state_file.is_file():
            return {"current": None, "accounts": []}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"current": None, "accounts": []}
            return data
        except Exception:
            return {"current": None, "accounts": []}

    def _save(self, data: dict[str, object]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_file.parent, 0o700)
        fd = os.open(self.state_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)  # 已存在的旧文件也收紧为 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def add_account(self, account_id: str, make_current: bool = True) -> None:
        data = self._load()
        accounts = list(dict.fromkeys([*data.get("accounts", []), account_id]))
        data["accounts"] = accounts
        if make_current or not data.get("current"):
            data["current"] = account_id
        self._save(data)

    def remove_account(self, account_id: str) -> None:
        data = self._load()
        accounts = [a for a in data.get("accounts", []) if a != account_id]
        data["accounts"] = accounts
        db_dirs = dict(data.get("db_dirs") or {})
        db_dirs.pop(account_id, None)
        data["db_dirs"] = db_dirs
        if data.get("current") == account_id:
            data["current"] = accounts[0] if accounts else None
        self._save(data)

    def get_db_dir(self, account_id: str) -> str | None:
        val = (self._load().get("db_dirs") or {}).get(account_id)
        return str(val) if val else None

    def set_db_dir(self, account_id: str, db_dir: str) -> None:
        data = self._load()
        db_dirs = dict(data.get("db_dirs") or {})
        db_dirs[account_id] = db_dir
        data["db_dirs"] = db_dirs
        self._save(data)

    def list_accounts(self) -> list[str]:
        return list(self._load().get("accounts", []))

    def get_current(self) -> str | None:
        val = self._load().get("current")
        return str(val) if val else None

    def set_current(self, account_id: str | None) -> None:
        data = self._load()
        accounts = list(data.get("accounts", []))
        if account_id is not None and account_id not in accounts:
            raise KeychainError(f"账号尚未初始化: {account_id}")
        data["current"] = account_id
        self._save(data)


class MacOSKeychainStore:
    """基于 macOS `/usr/bin/security` 的钥匙串口令存储。"""

    def __init__(
        self,
        service: str | None = None,
        state_file: Path | None = None,
        runner: CommandRunner = default_command_runner,
    ) -> None:
        self.service = service or default_keychain_service()
        self._runner = runner
        default_state = default_config_dir() / "accounts.json"
        self._index = _AccountIndex(state_file or default_state)

    @staticmethod
    def _quote_security_arg(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    def set_passphrase(self, account_id: str, passphrase: str) -> None:
        if not account_id.strip():
            raise KeychainError("account_id 不能为空")
        if not passphrase.strip():
            raise KeychainError("passphrase 不能为空")

        # 使用 security -i 通过 stdin 传入命令，防止口令暴露在 argv/ps 中
        cmd_line = (
            "add-generic-password -U "
            f"-s {self._quote_security_arg(self.service)} "
            f"-a {self._quote_security_arg(account_id)} "
            f"-w {self._quote_security_arg(passphrase)}\n"
        )
        res = self._runner(["/usr/bin/security", "-i"], input_text=cmd_line)
        if res.returncode != 0:
            raise KeychainError("写入 macOS 钥匙串失败（已隐去敏感细节）")
        self._index.add_account(account_id, make_current=True)

    def get_passphrase(self, account_id: str) -> str | None:
        res = self._runner(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                self.service,
                "-a",
                account_id,
                "-w",
            ]
        )
        if res.returncode != 0:
            return None
        secret = res.stdout.strip()
        return secret or None

    def delete_passphrase(self, account_id: str) -> bool:
        res = self._runner(
            [
                "/usr/bin/security",
                "delete-generic-password",
                "-s",
                self.service,
                "-a",
                account_id,
            ]
        )
        self._index.remove_account(account_id)
        return res.returncode == 0

    def list_accounts(self) -> list[str]:
        return self._index.list_accounts()

    def get_current_account(self) -> str | None:
        return self._index.get_current()

    def set_current_account(self, account_id: str | None) -> None:
        self._index.set_current(account_id)

    def get_db_dir(self, account_id: str) -> str | None:
        return self._index.get_db_dir(account_id)

    def set_db_dir(self, account_id: str, db_dir: str) -> None:
        self._index.set_db_dir(account_id, db_dir)


class InMemoryKeychainStore:
    """单元测试专用的内存钥匙串替身。"""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}
        self._current: str | None = None
        self._db_dirs: dict[str, str] = {}

    def set_passphrase(self, account_id: str, passphrase: str) -> None:
        if not account_id.strip() or not passphrase.strip():
            raise KeychainError("account_id 与 passphrase 均不能为空")
        self._secrets[account_id] = passphrase
        self._current = account_id

    def get_passphrase(self, account_id: str) -> str | None:
        return self._secrets.get(account_id)

    def delete_passphrase(self, account_id: str) -> bool:
        existed = account_id in self._secrets
        self._secrets.pop(account_id, None)
        self._db_dirs.pop(account_id, None)
        if self._current == account_id:
            remaining = list(self._secrets.keys())
            self._current = remaining[0] if remaining else None
        return existed

    def list_accounts(self) -> list[str]:
        return list(self._secrets.keys())

    def get_current_account(self) -> str | None:
        return self._current

    def set_current_account(self, account_id: str | None) -> None:
        if account_id is not None and account_id not in self._secrets:
            raise KeychainError(f"账号尚未初始化: {account_id}")
        self._current = account_id

    def get_db_dir(self, account_id: str) -> str | None:
        return self._db_dirs.get(account_id)

    def set_db_dir(self, account_id: str, db_dir: str) -> None:
        self._db_dirs[account_id] = db_dir
