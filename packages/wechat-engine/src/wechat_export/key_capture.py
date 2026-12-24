"""口令获取模块（`init`）：双路径（正版微信 LLDB 流式管道捕获 + 临时副本重签备选路径）。

修复要点（解决此前自动捕获无法使用的全部根因）：
1. 新增 `DevToolsSecurity -status` 检测；未开启且为 DIRECT 模式时给出明确提示或走临时副本重签。
2. 先优雅退出旧微信并等待其退出完成，再拉起新微信并轮询等待新 PID（最多 30s），绝不立刻 pgrep 扑空。
3. 使用实时流式管道 `capture_passphrase_via_lldb_pipe()`（而非失效的 `lldb --batch` stdin 管道），
   放宽 `memory read` 正则兼容 macOS 新版 ASCII 尾列输出，并支持实时阶段回调与超时自动 detach。
"""

from __future__ import annotations

import logging
import os
import platform
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from wechat_export.crypto import SQLCIPHER4_PARAMS, verify_passphrase
from wechat_export.keychain import CommandRunner, KeychainStore, default_command_runner

logger = logging.getLogger("wechat_export.key_capture")

DEFAULT_WECHAT_APP = Path("/Applications/WeChat.app")
DEFAULT_CAPTURE_TIMEOUT = 300


class CaptureError(RuntimeError):
    """口令捕获流程失败。"""


class SIPStatus(str, Enum):
    DISABLED = "disabled"
    ENABLED = "enabled"
    UNKNOWN = "unknown"


class CaptureMode(str, Enum):
    AUTO = "auto"
    DIRECT = "direct"
    RESIGN_COPY = "resign"


@dataclass(slots=True)
class CaptureResult:
    account_id: str
    mode_used: CaptureMode
    verified_db: Path
    cleaned_temp_copy: bool = False


def detect_sip_status(runner: CommandRunner = default_command_runner) -> SIPStatus:
    res = runner(["/usr/bin/csrutil", "status"])
    text = f"{res.stdout}\n{res.stderr}".lower()
    if "disabled" in text:
        return SIPStatus.DISABLED
    if "enabled" in text:
        return SIPStatus.ENABLED
    return SIPStatus.UNKNOWN


def detect_devtools_enabled(runner: CommandRunner = default_command_runner) -> bool:
    """检查 macOS `DevToolsSecurity -status` 是否已启用开发者调试模式。"""
    if not shutil.which("DevToolsSecurity"):
        return False
    res = runner(["DevToolsSecurity", "-status"])
    return "enabled" in f"{res.stdout}\n{res.stderr}".lower()


def select_capture_mode(
    requested: CaptureMode,
    sip_status: SIPStatus,
) -> CaptureMode:
    if requested != CaptureMode.AUTO:
        return requested
    if sip_status == SIPStatus.DISABLED:
        return CaptureMode.DIRECT
    return CaptureMode.RESIGN_COPY


def build_lldb_script(pid: int, arch: str | None = None) -> str:
    machine = (arch or platform.machine()).lower()
    is_arm = machine in ("arm64", "aarch64")
    pw_reg, len_reg = ("x1", "x2") if is_arm else ("rsi", "rdx")
    return (
        "settings set target.preload-symbols false\n"
        f"process attach -p {pid}\n"
        f"breakpoint set -n CCKeyDerivationPBKDF -c '${len_reg} == 32'\n"
        "breakpoint command add 1\n"
        f"memory read --size 1 --count 32 --format x ${pw_reg}\n"
        "detach\n"
        "quit\n"
        "DONE\n"
        "process continue\n"
    )


def parse_lldb_passphrase(lldb_output: str) -> str | None:
    """从 LLDB `memory read` 输出中提取 32 字节（64 位 hex）口令，兼容尾列 ASCII。"""
    hex_bytes: list[str] = []
    for line in lldb_output.splitlines():
        match = re.match(r"^\s*0x[0-9a-fA-F]+:\s+((?:0x[0-9a-fA-F]{2}\s*)+)", line)
        if match:
            hex_bytes.extend(re.findall(r"0x([0-9a-fA-F]{2})", match.group(1)))
    if len(hex_bytes) >= 32:
        return "".join(hex_bytes[:32]).lower()
    return None


def _build_lldb_python_callback(module_name: str = "wxe_pbkdf_cb") -> str:
    """生成 LLDB Python 回调脚本，直接读寄存器避免无 DWARF 调试信息时 `-c '$x2 == 32'` 失效。"""
    return f"""import lldb

def on_pbkdf(frame, bp_loc, internal_dict):
    try:
        proc = frame.GetThread().GetProcess()
        triple = (proc.GetTarget().GetTriple() or "").lower()
        is_arm = ("arm64" in triple) or ("aarch64" in triple)
        pw_reg = "x1" if is_arm else "rsi"
        len_reg = "x2" if is_arm else "rdx"
        len_val = frame.FindRegister(len_reg)
        pw_val = frame.FindRegister(pw_reg)
        if not len_val.IsValid() or not pw_val.IsValid():
            return False
        pw_len = len_val.GetValueAsUnsigned()
        # arm64 第 7 个参数 rounds 在 x6；过滤 rounds < 1000 跳过 2 轮 mac_key 派生等干扰调用
        if is_arm:
            rounds_val = frame.FindRegister("x6")
            if rounds_val.IsValid():
                rounds = rounds_val.GetValueAsUnsigned()
                if rounds < 1000:
                    return False
        if pw_len not in (32, 64):
            return False
        pw_addr = pw_val.GetValueAsUnsigned()
        if pw_addr == 0:
            return False
        err = lldb.SBError()
        data = proc.ReadMemory(pw_addr, pw_len, err)
        if err.Success() and data and len(data) == pw_len:
            if pw_len == 32:
                print("WXE_KEY_CANDIDATE:" + data.hex(), flush=True)
            else:
                try:
                    txt = data.decode("ascii").strip().lower()
                    if len(txt) == 64 and all(c in "0123456789abcdef" for c in txt):
                        print("WXE_KEY_CANDIDATE:" + txt, flush=True)
                except Exception:
                    pass
    except Exception:
        pass
    # 始终返回 False 自动继续执行，绝不冻结微信登录界面
    return False

def __lldb_init_module(debugger, internal_dict):
    target = debugger.GetSelectedTarget()
    bp = target.BreakpointCreateByName("CCKeyDerivationPBKDF")
    if bp.IsValid():
        bp.SetScriptCallbackFunction("{module_name}.on_pbkdf")
        print("WXE_BP_READY:" + str(bp.GetNumLocations()), flush=True)
    else:
        print("WXE_BP_FAILED", flush=True)
"""


def _detach_and_quit_lldb(proc: subprocess.Popen[str]) -> None:
    """安全 detach 目标微信并退出 LLDB，绝不误杀微信进程。"""
    if proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)
        time.sleep(0.25)
        if proc.poll() is None and proc.stdin is not None:
            proc.stdin.write("\nprocess detach\nquit\n")
            proc.stdin.flush()
    except Exception:
        pass
    try:
        proc.wait(timeout=4)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def capture_passphrase_via_lldb_pipe(
    pid: int,
    *,
    timeout: int = DEFAULT_CAPTURE_TIMEOUT,
    on_breakpoint_ready: Callable[[], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    validator: Callable[[str], bool] | None = None,
    cancel_event: threading.Event | None = None,
    arch: str | None = None,
) -> str:
    """通过 LLDB Python SBFrame 回调流式捕获 `CCKeyDerivationPBKDF` 口令，支持实时 HMAC 验真与安全脱离。"""
    del arch  # Python 回调运行时自动读取 Target Triple 识别 arm64 / x86_64
    lldb_bin = shutil.which("lldb") or "/usr/bin/lldb"
    env = dict(os.environ)
    env["TERM"] = "dumb"

    temp_cb_dir = Path(tempfile.mkdtemp(prefix="wxe_lldb_cb_"))
    os.chmod(temp_cb_dir, 0o700)
    mod_name = "wxe_pbkdf_cb"
    cb_path = temp_cb_dir / f"{mod_name}.py"
    cb_path.write_text(_build_lldb_python_callback(mod_name), encoding="utf-8")
    os.chmod(cb_path, 0o600)

    proc = subprocess.Popen(
        [lldb_bin, "--no-lldbinit"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None

    ready_notified = False
    bp_ready = False
    attach_error: str | None = None
    captured: str | None = None
    seen_candidates: set[str] = set()
    tried_count = 0

    try:
        init_cmds = (
            "settings set target.preload-symbols false\n"
            f"process attach -p {pid}\n"
            f"command script import {cb_path}\n"
            "process continue\n"
        )
        proc.stdin.write(init_cmds)
        proc.stdin.flush()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise CaptureError("已取消自动捕获任务")

            remaining = max(0.1, min(0.5, deadline - time.monotonic()))
            rlist, _, _ = select.select([proc.stdout], [], [], remaining)
            if not rlist:
                if proc.poll() is not None:
                    break
                continue

            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue

            stripped = line.strip()
            lower = stripped.lower()

            if "attach failed" in lower or "unable to attach" in lower:
                attach_error = stripped
                break
            if stripped.startswith("WXE_BP_READY:"):
                bp_ready = True
            if bp_ready and not ready_notified and ("resuming" in lower or "process continue" in lower):
                ready_notified = True
                if on_breakpoint_ready:
                    on_breakpoint_ready()

            if stripped.startswith("WXE_KEY_CANDIDATE:"):
                cand = stripped.split(":", 1)[1].strip().lower()
                if len(cand) == 64 and all(c in "0123456789abcdef" for c in cand):
                    if cand in seen_candidates:
                        continue
                    seen_candidates.add(cand)
                    tried_count += 1
                    if on_stage:
                        on_stage(f"已捕获第 {tried_count} 组候选密钥，正在执行数据库 HMAC 验真...")
                    if validator is None or validator(cand):
                        captured = cand
                        break
            if "exited with status" in lower:
                break

        if attach_error:
            raise CaptureError(
                f"LLDB 附加进程失败（{attach_error}）。"
                "请在终端执行一次 `sudo DevToolsSecurity -enable` 开启开发者调试权限后重试，"
                "或直接使用「手动导入 64 位口令」。"
            )
        if captured is None:
            if tried_count > 0:
                raise CaptureError(
                    f"已拦截到 {tried_count} 组密钥候选，但均未通过目标账号数据库 HMAC 校验（请确认扫码登录的是对应账号）。"
                )
            raise CaptureError(
                f"在 {timeout} 秒内未拦截到数据库密钥派生调用。"
                "请确认：1) 旧微信已完全退出并重新弹出扫码界面；2) 在提示「LLDB 断点已就绪」之后再完成手机确认登录。"
            )
        return captured
    finally:
        seen_candidates.clear()
        _detach_and_quit_lldb(proc)
        shutil.rmtree(temp_cb_dir, ignore_errors=True)


class KeyCaptureWorkflow:
    """编排 `init` 完整口令获取流程：检测 → 重启微信并等新 PID → LLDB 流式捕获 → HMAC 验真 → 存钥匙串。"""

    def __init__(
        self,
        keychain: KeychainStore,
        runner: CommandRunner = default_command_runner,
        wechat_app: Path = DEFAULT_WECHAT_APP,
        prompt_fn: Callable[[str], None] | None = None,
        copy_app_fn: Callable[[Path, Path], None] | None = None,
        lldb_capture_fn: Callable[..., str] | None = None,
    ) -> None:
        self.keychain = keychain
        self.runner = runner
        self.wechat_app = Path(wechat_app)
        self.prompt_fn = prompt_fn or (lambda msg: logger.info("%s", msg))
        self.copy_app_fn = copy_app_fn or (lambda src, dst: shutil.copytree(src, dst, symlinks=True))
        self.lldb_capture_fn = lldb_capture_fn

    def _find_wechat_pid(self) -> int:
        res = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
        pids = [int(tok) for tok in res.stdout.split() if tok.strip().isdigit()]
        if not pids:
            raise CaptureError("未检测到正在运行的微信进程，请先启动微信")
        return pids[0]

    def _wait_for_new_pid(self, old_pids: set[int], timeout: float = 30.0) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            res = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
            pids = [int(tok) for tok in res.stdout.split() if tok.strip().isdigit()]
            new_pids = [p for p in pids if p not in old_pids]
            if new_pids:
                return new_pids[0]
            if pids and not old_pids:
                return pids[0]
            time.sleep(0.5)
        raise CaptureError("等待微信新进程启动超时")

    def _prepare_resigned_copy(self, temp_root: Path) -> Path:
        if not self.wechat_app.exists():
            raise CaptureError(f"未找到微信安装包: {self.wechat_app}")
        copy_app = temp_root / "WeChatTemp.app"
        self.copy_app_fn(self.wechat_app, copy_app)
        res = self.runner(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(copy_app)])
        if res.returncode != 0:
            raise CaptureError(f"临时副本 ad-hoc 重签名失败: {res.stderr.strip()}")
        return copy_app

    def _run_lldb_capture(
        self,
        pid: int,
        timeout: int,
        *,
        validator: Callable[[str], bool] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        # 优先使用注入的替身（单元测试路径）
        if self.lldb_capture_fn is not None:
            return self.lldb_capture_fn(pid, timeout=timeout)
        if self.runner is not default_command_runner:
            script = build_lldb_script(pid)
            res = self.runner(["/usr/bin/lldb", "--batch"], input_text=script)
            passphrase = parse_lldb_passphrase(res.stdout)
            if not passphrase:
                raise CaptureError(f"在 {timeout} 秒内未捕获到口令，请确认在提示后完成了扫码登录")
            return passphrase
        return capture_passphrase_via_lldb_pipe(
            pid,
            timeout=timeout,
            on_breakpoint_ready=lambda: self.prompt_fn("LLDB 断点已就绪，请在微信窗口中扫码登录..."),
            on_stage=self.prompt_fn,
            validator=validator,
            cancel_event=cancel_event,
        )

    def _terminate_existing_wechat(self) -> set[int]:
        """彻底优雅退出旧微信进程（先 AppleScript，再 SIGTERM 兜底），避免新旧进程抢占导致断点挂错 PID。"""
        cur_res = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
        old_pids = {int(tok) for tok in cur_res.stdout.split() if tok.strip().isdigit()}
        if not old_pids:
            return set()

        self.prompt_fn("正在退出当前微信进程...")
        self.runner(["/usr/bin/osascript", "-e", 'tell application "WeChat" to quit'])
        for _ in range(8):
            chk = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
            if not chk.stdout.strip():
                return set()
            time.sleep(0.4)

        # 微信 4.x 在部分状态下会忽略 AppleScript quit；发送 SIGTERM 优雅退出
        chk = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
        still = [int(tok) for tok in chk.stdout.split() if tok.strip().isdigit()]
        if still:
            self.prompt_fn("正在等待旧微信进程彻底退出...")
            for p in still:
                try:
                    os.kill(p, signal.SIGTERM)
                except OSError:
                    pass
            for _ in range(15):
                chk2 = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
                if not chk2.stdout.strip():
                    return set()
                time.sleep(0.4)

        chk3 = self.runner(["/usr/bin/pgrep", "-x", "WeChat"])
        remain = {int(tok) for tok in chk3.stdout.split() if tok.strip().isdigit()}
        if remain:
            raise CaptureError("旧微信进程未能退出，请先手动完全退出微信（⌘Q）后再点击「自动捕获口令」。")
        return remain

    def run(
        self,
        account_id: str,
        verify_db_path: Path,
        mode: CaptureMode = CaptureMode.AUTO,
        timeout: int = DEFAULT_CAPTURE_TIMEOUT,
        cancel_event: threading.Event | None = None,
    ) -> CaptureResult:
        verify_db_path = Path(verify_db_path)
        if not verify_db_path.is_file():
            raise CaptureError(f"用于校验的数据库文件不存在: {verify_db_path}")

        with verify_db_path.open("rb") as f:
            page0 = f.read(SQLCIPHER4_PARAMS.page_size)

        sip_status = detect_sip_status(self.runner)
        chosen_mode = select_capture_mode(mode, sip_status)
        if self.runner is default_command_runner and not detect_devtools_enabled(self.runner):
            raise CaptureError(
                "检测到 macOS 开发者调试模式（DevToolsSecurity）未开启，桌面端无法直接附加 LLDB。"
                "请在终端执行一次 `sudo DevToolsSecurity -enable` 开启后重试，"
                "或直接使用「手动导入 64 位口令」。"
            )

        temp_root: Path | None = None
        try:
            if chosen_mode == CaptureMode.RESIGN_COPY:
                temp_root = Path(tempfile.mkdtemp(prefix="wechat_export_resign_"))
                os.chmod(temp_root, 0o700)
                self.prompt_fn("正在创建临时重签名微信副本（不修改原版 WeChat.app）...")
                app_to_launch = self._prepare_resigned_copy(temp_root)
            else:
                if not self.wechat_app.exists():
                    raise CaptureError(f"未找到微信安装包: {self.wechat_app}")
                app_to_launch = self.wechat_app

            old_pids: set[int] = set()
            if self.runner is default_command_runner:
                old_pids = self._terminate_existing_wechat()

            self.prompt_fn("正在拉起微信，请在新打开的窗口中准备扫码登录...")
            self.runner(["/usr/bin/open", "-n", str(app_to_launch)])

            if self.runner is default_command_runner:
                pid = self._wait_for_new_pid(old_pids, timeout=30.0)
                # 等待微信主进程加载 libcommonCrypto / wechat.dylib
                time.sleep(0.8)
            else:
                pid = self._find_wechat_pid()

            passphrase = self._run_lldb_capture(
                pid,
                timeout=timeout,
                validator=lambda cand: verify_passphrase(cand, page0),
                cancel_event=cancel_event,
            )

            if not verify_passphrase(passphrase, page0):
                raise CaptureError("捕获到的口令未通过数据库首页 HMAC 校验，已放弃保存")

            self.keychain.set_passphrase(account_id, passphrase)
            self.prompt_fn("口令校验通过并已安全存入 macOS 钥匙串！")
            return CaptureResult(
                account_id=account_id,
                mode_used=chosen_mode,
                verified_db=verify_db_path,
                cleaned_temp_copy=chosen_mode == CaptureMode.RESIGN_COPY,
            )
        finally:
            if temp_root is not None:
                shutil.rmtree(temp_root, ignore_errors=True)
                logger.info("已清理临时重签名副本目录")
