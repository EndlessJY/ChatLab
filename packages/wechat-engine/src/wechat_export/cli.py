"""命令行入口（对齐 ew 的全部子命令与参数规范）。"""

from __future__ import annotations

import argparse
import datetime
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Callable, Sequence

from wechat_export import __version__
from wechat_export.analytics import compute_session_stats, render_annual_report_html
from wechat_export.cache import DecryptedDbCache
from wechat_export.compare import (
    EXIT_DIFF,
    EXIT_ERROR,
    EXIT_SAME,
    CompareError,
    format_result,
    result_to_report,
    run_compare,
)
from wechat_export.crypto import CryptoError
from wechat_export.cursor import IncrementalCursorStore
from wechat_export.fts_index import MessageFTSIndex
from wechat_export.media_key import auto_derive_media_key
from wechat_export.exporters import (
    VALID_EXPORT_FORMATS,
    ensure_private_dir,
    export_session,
    write_secure_text,
)
from wechat_export.key_capture import CaptureMode, KeyCaptureWorkflow
from wechat_export.key_import import (
    DEFAULT_XWECHAT_ROOT,
    KeyImportError,
    account_id_from_db_dir,
    candidate_check_dbs,
    check_key_against_storage,
    discover_db_storage_dirs,
    normalize_key_text,
)
from wechat_export.keychain import (
    KEYCHAIN_SERVICE,
    KEYCHAIN_SERVICE_ENV,
    KeychainError,
    KeychainStore,
    MacOSKeychainStore,
    get_media_keys,
    set_media_keys,
)
from wechat_export.logging_utils import configure_logging
from wechat_export.media_bundle import bundle_session_media
from wechat_export.reader import WeChatDBReader
from wechat_export.v2t import (
    DEFAULT_V2T_BUDGET_SECONDS,
    DEFAULT_V2T_MODEL,
    VoiceTranscriptionRun,
    create_transcriber,
    detect_whisper_backend,
    find_missing_components,
)
from wechat_export.verify import format_reports, verify_storage

AUTO_CAPTURE_UNAVAILABLE = (
    "自动抓口令暂未提供，请用 --import-key 手动导入口令：\n"
    "  wechat-export --db-dir <账号目录>/db_storage init --import-key\n"
    "然后按提示粘贴 64 位十六进制口令（输入不显示）。"
)

VALID_FORMATS = VALID_EXPORT_FORMATS
VALID_CATEGORIES = ("friend", "group", "following")


def parse_time_arg(raw: str, *, end_of_day: bool = False) -> int:
    """解析 `-st` / `-et` 时间参数：支持 Unix 秒级时间戳或 `YYYY-MM-DD`。"""
    text = raw.strip()
    if text.isdigit():
        return int(text)
    try:
        dt = datetime.datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"不支持的时间格式: {raw}（应为 Unix 时间戳或 YYYY-MM-DD）") from exc
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-export",
        description="wechat-export — macOS 微信 4.x 本地离线聊天记录导出工具（对齐 ew 用法）",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"wechat-export {__version__}",
    )
    parser.add_argument(
        "--db-dir",
        type=Path,
        default=None,
        help="覆盖微信 db_storage 目录（默认自动从当前账号定位；测试时可指定测试库目录）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # init [timeout=300] [--import-key]
    p_init = sub.add_parser(
        "init",
        help="初始化账号：用 --import-key 手动导入口令（自动抓口令暂未提供）",
    )
    p_init.add_argument(
        "timeout",
        nargs="?",
        type=int,
        default=300,
        help="保留与 ew 一致的参数位置（自动抓口令暂未提供，目前不生效）",
    )
    p_init.add_argument(
        "--import-key",
        action="store_true",
        help="从标准输入读取 64 位十六进制口令（终端里输入不显示），首页 HMAC 校验通过后存入 macOS 钥匙串",
    )
    p_init.add_argument(
        "--import-media-key",
        action="store_true",
        help="从标准输入导入微信 4.x 图片 .dat V2 的 32 位 AES 密钥（可选附带 :XX 异或字节）",
    )
    p_init.add_argument(
        "--auto-media-key",
        action="store_true",
        help="纯离线从本机微信 kvcomm 文件名推导并验真图片 .dat V2 密钥，写入 macOS 钥匙串",
    )
    p_init.add_argument(
        "--auto-capture",
        action="store_true",
        help="使用双路径自动捕获登录口令（需配合 --yes 确认将重启微信并扫码）",
    )
    p_init.add_argument("--yes", action="store_true", help="确认执行可能重启微信的自动捕获")
    p_init.add_argument(
        "--wxid",
        default=None,
        help="账号标识（默认取 --db-dir 上一级的账号目录名）",
    )
    p_init.add_argument(
        "--mode",
        choices=[m.value for m in CaptureMode],
        default=CaptureMode.AUTO.value,
        help="捕获路径: auto / direct / resign",
    )

    # verify
    p_verify = sub.add_parser(
        "verify",
        help="用钥匙串口令只读解开全部库，只输出库名、表名、行数和 HMAC 结果",
    )
    p_verify.add_argument("--wxid", default=None, help="要检查的账号（默认当前账号）")

    # list-friend / list-group / list-following
    sub.add_parser("list-friend", help="列出好友会话")
    sub.add_parser("list-group", help="列出群聊会话")
    sub.add_parser("list-following", help="列出公众号会话")

    # export [选择器] [选项]
    p_export = sub.add_parser("export", help="导出聊天记录")
    p_export.add_argument("-n", "--name", action="append", default=[], help="按备注/昵称选择，可重复")
    p_export.add_argument("-w", "--wxid", action="append", default=[], help="按 wxid 选择，可重复")
    p_export.add_argument("--all", action="store_true", help="选择全部会话")
    p_export.add_argument(
        "--category",
        choices=VALID_CATEGORIES,
        default=None,
        help="按会话类型筛选: friend / group / following",
    )
    p_export.add_argument("--dry-run", action="store_true", help="只显示匹配结果，不执行导出")
    p_export.add_argument(
        "-f",
        "--format",
        dest="fmt",
        choices=VALID_FORMATS,
        default="txt",
        help="导出格式: txt / md / json / csv / xlsx / html / pdf（默认 txt）",
    )
    p_export.add_argument(
        "--with-media",
        action="store_true",
        help="同步解密并打包图片、视频、文件、语音到输出目录 media/ 子目录",
    )
    p_export.add_argument(
        "--use-cache",
        action="store_true",
        help="启用本地增量解密缓存（0700/0600），加速重复查询与导出",
    )
    p_export.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("."),
        help="输出目录（默认当前目录）",
    )
    p_export.add_argument("-st", "--start-time", dest="start_time", default=None, help="起始时间（Unix时间戳 或 YYYY-MM-DD）")
    p_export.add_argument("-et", "--end-time", dest="end_time", default=None, help="结束时间（Unix时间戳 或 YYYY-MM-DD）")
    p_export.add_argument(
        "--v2t",
        action="store_true",
        help="语音在本机转成中文文字（需 uv sync --extra v2t；缺组件时语音保留 [语音] 占位并给出提示，不中断导出）",
    )
    p_export.add_argument(
        "--v2t-model",
        default=DEFAULT_V2T_MODEL,
        help=f"--v2t 使用的模型：Hugging Face 仓库名或本地目录（默认 {DEFAULT_V2T_MODEL}）",
    )
    p_export.add_argument(
        "--v2t-budget",
        type=int,
        default=DEFAULT_V2T_BUDGET_SECONDS,
        help=f"--v2t 转写时间预算（秒），超出后剩余语音保留占位；0 表示不限（默认 {DEFAULT_V2T_BUDGET_SECONDS}）",
    )
    p_export.add_argument(
        "--cursor-file",
        type=Path,
        default=None,
        help="增量导出游标文件路径（按 timestamp 和 server_id 去重并推进游标）",
    )

    # compare：和 ew 的 json 导出逐条对比（不需要口令，不读微信库）
    p_compare = sub.add_parser(
        "compare",
        help="按 server_id 对比本工具与 ew 导出的 json（默认不显示正文）",
    )
    p_compare.add_argument("new_json", type=Path, help="本工具导出的 json 文件或目录")
    p_compare.add_argument("ew_json", type=Path, help="ew 导出的 json 文件或目录（会递归找 *.json）")
    p_compare.add_argument("--limit", type=int, default=20, help="列出前 N 条差异样例（默认 20）")
    p_compare.add_argument(
        "--show-content",
        action="store_true",
        help="在终端显示差异字段的两边取值（含正文）；不会写进 --report 文件",
    )
    p_compare.add_argument(
        "--report",
        type=Path,
        default=None,
        help="另存一份 JSON 汇总（只含计数、server_id、时间和字段名，不含正文，权限 0600）",
    )

    # current-wxid / list-wxid / reset-wxid
    sub.add_parser("current-wxid", help="查看当前账号")
    sub.add_parser("list-wxid", help="列出所有已初始化的账号")
    # reset-wxid / search / stats / cache / serve
    p_reset = sub.add_parser("reset-wxid", help="切换当前账号，或配合 --clear-key 清除对应钥匙串条目")
    p_reset.add_argument("wxid", help="目标账号标识")
    p_reset.add_argument(
        "--clear-key",
        "--purge",
        dest="clear_key",
        action="store_true",
        help="清除该账号在 macOS 钥匙串中的口令条目",
    )

    p_search = sub.add_parser("search", help="跨会话全文检索聊天记录")
    p_search.add_argument("keyword", help="搜索关键词")
    p_search.add_argument("--category", choices=VALID_CATEGORIES, default=None)
    p_search.add_argument("-w", "--wxid", default=None)
    p_search.add_argument("--type", dest="type_filter", default=None)
    p_search.add_argument("--limit", type=int, default=50)

    p_stats = sub.add_parser("stats", help="生成会话统计分析与离线 HTML 年度报告")
    p_stats.add_argument("-w", "--wxid", default=None, help="指定会话 wxid（不填则汇总前 50 个会话）")
    p_stats.add_argument("--year", type=int, default=None, help="按年份过滤，如 2026")
    p_stats.add_argument("-o", "--output", type=Path, default=None, help="输出 HTML 报告文件路径")

    p_cache = sub.add_parser("cache", help="管理本地解密库增量缓存")
    p_cache.add_argument("action", choices=("status", "clear"))

    p_fts = sub.add_parser("fts", help="管理本地 SQLite FTS5 全文检索索引")
    p_fts.add_argument("action", choices=("build", "status", "clear"))

    p_serve = sub.add_parser("serve", help="启动本地 127.0.0.1 桌面工作台 Web 服务")
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--open", action="store_true", help="启动后在浏览器打开")
    p_serve.add_argument("--ready-file", default=None)
    p_serve.add_argument("--parent-pid", type=int, default=None, help="宿主进程 PID；父进程退出时自动优雅退出")

    return parser


def _cmd_list_sessions(
    reader: WeChatDBReader,
    category: str,
) -> int:
    sessions = reader.list_sessions(category=category, with_message_count=True)
    print(f"{'wxid':<30} {'备注/名称':<20} {'消息条数':>8}")
    for s in sessions:
        print(f"{s.username:<30} {s.display_name:<20} {s.message_count:>8}")
    return 0


def _prepare_voice_run(args: argparse.Namespace) -> VoiceTranscriptionRun | None:
    env = detect_whisper_backend()
    missing = find_missing_components(env)
    if missing:
        print(
            f"提示: --v2t 暂不生效，缺少组件: {'、'.join(missing)}；语音消息保留 [语音] 占位。"
            "安装方法: 在项目目录执行 uv sync --extra v2t",
            file=sys.stderr,
        )
        return None
    return VoiceTranscriptionRun(
        create_transcriber(args.v2t_model, env),
        budget_seconds=args.v2t_budget,
    )


def _cmd_export(
    args: argparse.Namespace,
    reader: WeChatDBReader,
) -> int:
    if not args.all and not args.name and not args.wxid:
        print("错误: 请至少指定 -n/--name、-w/--wxid 或 --all 选择会话", file=sys.stderr)
        return 2

    try:
        start_ts = parse_time_arg(args.start_time, end_of_day=False) if args.start_time else None
        end_ts = parse_time_arg(args.end_time, end_of_day=True) if args.end_time else None
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    if start_ts is not None and end_ts is not None and start_ts > end_ts:
        print("错误: 起始时间 -st 晚于结束时间 -et", file=sys.stderr)
        return 2

    sessions = reader.resolve_sessions(
        names=args.name,
        wxids=args.wxid,
        select_all=args.all,
        category=args.category,
    )

    if args.dry_run:
        for s in sessions:
            print(f"{s.username}\t{s.display_name}\t{s.category}")
        if not sessions:
            print("未匹配到任何会话", file=sys.stderr)
        return 0

    voice_run = _prepare_voice_run(args) if args.v2t else None

    out_dir: Path = args.output
    if not ensure_private_dir(out_dir):
        print(
            f"提示: 输出目录 {out_dir} 已存在且其他用户可访问，未修改其权限；导出文件本身仍为 0600",
            file=sys.stderr,
        )

    cursor_store = IncrementalCursorStore(args.cursor_file) if args.cursor_file else None
    name_map = {c.username: c.display_name for c in reader.list_contacts()}

    # 兼容 bot:屿影 sync_wechat.py：无匹配会话时 json 仍输出合法空数组 [] 且退出码为 0
    if not sessions:
        print("未匹配到任何会话", file=sys.stderr)
        if args.fmt == "json":
            write_secure_text(out_dir / "empty.json", "[]\n")
        return 0

    v2_aes, xor_key = (None, None)
    if args.with_media and reader.self_wxid:
        v2_aes, xor_key = get_media_keys(reader.self_wxid)
        if not v2_aes:
            derived = auto_derive_media_key(reader.db_storage_dir, reader.self_wxid)
            if derived:
                v2_aes, xor_key = derived.aes_key, derived.xor_key

    for s in sessions:
        msgs = reader.query_messages(s.username, start_time=start_ts, end_time=end_ts)
        if cursor_store is not None:
            msgs = cursor_store.filter_new(reader.self_wxid or "default", s.username, msgs)
        if voice_run is not None:
            voice_run.apply(msgs, reader.read_voice_data)
        if args.with_media:
            bstats = bundle_session_media(
                reader,
                msgs,
                out_dir,
                v2_aes_key=v2_aes,
                xor_key=xor_key,
                include_voices=True,
            )
            print(f"{s.username}\t{bstats.summary_text()}", file=sys.stderr)
        path = export_session(s, msgs, out_dir, args.fmt, name_map=name_map)
        print(f"{s.username}\t{len(msgs)} 条\t{path}")
        if cursor_store is not None and msgs:
            cursor_store.advance(reader.self_wxid or "default", s.username, msgs)
    if voice_run is not None and voice_run.stats.total:
        print(voice_run.summary(), file=sys.stderr)
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    try:
        res = run_compare(args.new_json, args.ew_json)
    except CompareError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(format_result(res, limit=args.limit, show_content=args.show_content))
    if args.report is not None:
        report = json.dumps(result_to_report(res, limit=args.limit), ensure_ascii=False, indent=2)
        try:
            ensure_private_dir(args.report.expanduser().parent)
            write_secure_text(args.report.expanduser(), report + "\n")
        except OSError as exc:
            print(f"错误: 写报告失败: {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(f"汇总已写入: {args.report}（不含正文）")
    return EXIT_SAME if res.is_identical else EXIT_DIFF


def _read_secret_from_stdin() -> str:
    """从 stdin 读取口令：终端里用 getpass（不回显），管道输入时读取第一行。"""
    if sys.stdin is not None and sys.stdin.isatty():
        return getpass.getpass("请粘贴 64 位十六进制口令（输入不显示），回车结束: ")
    if sys.stdin is None:
        return ""
    return sys.stdin.readline()


def _resolve_init_db_dir(args: argparse.Namespace, xwechat_root: Path) -> Path | None:
    if args.db_dir is not None:
        return Path(args.db_dir).expanduser()
    try:
        found = discover_db_storage_dirs(xwechat_root)
    except KeyImportError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return None
    if len(found) == 1:
        return found[0]
    if not found:
        print(
            f"错误: 在 {xwechat_root} 下没找到账号目录，请用 --db-dir 指定 <账号目录>/db_storage",
            file=sys.stderr,
        )
    else:
        print("错误: 找到多个账号目录，请用 --db-dir 指定其中一个：", file=sys.stderr)
        for d in found:
            print(f"  {d}", file=sys.stderr)
    return None


def _cmd_init_import_key(
    args: argparse.Namespace,
    store: KeychainStore,
    read_secret: Callable[[], str],
    xwechat_root: Path,
) -> int:
    db_dir = _resolve_init_db_dir(args, xwechat_root)
    if db_dir is None:
        return 2
    if not db_dir.is_dir():
        print(f"错误: 数据库目录不存在: {db_dir}", file=sys.stderr)
        return 2
    account = args.wxid or account_id_from_db_dir(db_dir)
    if not account:
        print("错误: 无法从 --db-dir 推出账号标识，请用 --wxid 指定", file=sys.stderr)
        return 2
    if not candidate_check_dbs(db_dir):
        print(
            f"错误: 在 {db_dir} 下没找到可用于校验的数据库"
            "（contact/contact.db、session/session.db 或 message/message_N.db）",
            file=sys.stderr,
        )
        return 2

    raw = read_secret()
    try:
        key_hex = normalize_key_text(raw)
    except KeyImportError as exc:
        print(f"错误: {exc}；未保存", file=sys.stderr)
        return 1
    finally:
        del raw

    try:
        results = check_key_against_storage(key_hex, db_dir)
    except KeyImportError as exc:
        print(f"错误: {exc}；未保存", file=sys.stderr)
        return 1

    for r in results:
        mark = "通过" if r.passed else f"未通过（{r.reason}）"
        print(f"  {r.db_rel}  HMAC {mark}")
    if not all(r.passed for r in results):
        print(
            "错误: 口令与该账号的数据库不匹配，已拒绝保存。请确认口令属于这个账号，"
            "并且 --db-dir 指向同一账号的 db_storage。",
            file=sys.stderr,
        )
        return 1

    try:
        store.set_passphrase(account, key_hex)
        store.set_db_dir(account, str(db_dir.resolve()))
    except KeychainError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        del key_hex
    service = getattr(store, "service", KEYCHAIN_SERVICE)
    print(f"已校验并保存到 macOS 钥匙串（服务名 {service}，账号 {account}），已设为当前账号。")
    print("下一步可运行: wechat-export verify")
    return 0


def _resolve_account_db_dir(
    args: argparse.Namespace,
    store: KeychainStore,
    account: str,
) -> Path | None:
    if args.db_dir is not None:
        db_dir = Path(args.db_dir).expanduser()
    else:
        saved = store.get_db_dir(account)
        if not saved:
            print(
                "错误: 不知道该账号的数据库目录，请加 --db-dir <账号目录>/db_storage，"
                "或重新运行 init --import-key",
                file=sys.stderr,
            )
            return None
        db_dir = Path(saved)
    if not db_dir.is_dir():
        print(f"错误: 数据库目录不存在: {db_dir}", file=sys.stderr)
        return None
    return db_dir


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    keychain: KeychainStore | None = None,
    read_secret: Callable[[], str] | None = None,
    xwechat_root: Path | None = None,
) -> int:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "compare":
        return _cmd_compare(args)

    if keychain is None and os.environ.get(KEYCHAIN_SERVICE_ENV, "").strip():
        print(
            f"提示: 环境变量 {KEYCHAIN_SERVICE_ENV} 已设置，本次使用钥匙串服务名 "
            f"{os.environ[KEYCHAIN_SERVICE_ENV].strip()}",
            file=sys.stderr,
        )
    store = keychain or MacOSKeychainStore()

    if args.command == "current-wxid":
        current = store.get_current_account()
        if not current:
            print("尚未初始化任何账号", file=sys.stderr)
            return 1
        print(current)
        return 0

    if args.command == "list-wxid":
        accounts = store.list_accounts()
        if not accounts:
            print("尚未初始化任何账号", file=sys.stderr)
            return 0
        current = store.get_current_account()
        for acc in accounts:
            marker = "*" if acc == current else " "
            print(f"{marker} {acc}")
        return 0

    if args.command == "reset-wxid":
        if args.clear_key:
            deleted = store.delete_passphrase(args.wxid)
            if not deleted:
                print(f"未在钥匙串中找到账号条目: {args.wxid}", file=sys.stderr)
                return 1
            print(f"已清除账号钥匙串条目: {args.wxid}")
            return 0
        try:
            store.set_current_account(args.wxid)
        except KeychainError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        print(f"已切换当前账号: {args.wxid}（口令保留在钥匙串中；要删除请加 --clear-key）")
        return 0

    if args.command == "serve":
        from wechat_export.server import run_server
        return run_server(
            port=args.port,
            open_browser=args.open,
            ready_file=args.ready_file,
            parent_pid=args.parent_pid,
        )

    if args.command == "cache":
        acc = store.get_current_account()
        if not acc:
            print("尚未初始化任何账号", file=sys.stderr)
            return 1
        c = DecryptedDbCache(acc)
        if args.action == "clear":
            freed = c.clear()
            print(f"已清理缓存，释放 {freed / (1024 * 1024):.1f} MB")
        else:
            st = c.stats()
            print(f"缓存目录: {st.cache_dir}  库数量: {st.db_count}  占用: {st.total_bytes / (1024 * 1024):.1f} MB")
        return 0

    if args.command == "fts" and args.action in ("status", "clear"):
        acc = store.get_current_account()
        if not acc:
            print("尚未初始化任何账号", file=sys.stderr)
            return 1
        fts = MessageFTSIndex(acc)
        if args.action == "clear":
            freed = fts.clear()
            print(f"已清理 FTS5 索引，释放 {freed / (1024 * 1024):.1f} MB")
        else:
            st = fts.stats()
            if not st.exists:
                print("尚未建立全文索引，运行: wechat-export fts build")
            else:
                print(f"FTS5 索引: {st.indexed_messages} 条消息 / {st.indexed_sessions} 个会话 / {st.size_bytes / (1024 * 1024):.1f} MB")
        return 0

    if args.command == "init":
        if args.auto_media_key:
            acc = args.wxid or store.get_current_account()
            if not acc:
                print("错误: 尚未初始化账号", file=sys.stderr)
                return 1
            db_dir = _resolve_account_db_dir(args, store, acc)
            if db_dir is None:
                return 2
            derived = auto_derive_media_key(db_dir, acc)
            if not derived:
                print("错误: 未能从 kvcomm 推导并通过 V2 .dat 样本验真", file=sys.stderr)
                return 1
            set_media_keys(acc, derived.aes_key_hex, derived.xor_key_hex)
            print(f"已离线推导并验真图片 V2 密钥（{derived.verified_ok}/{derived.verified_total} 样本通过），已存入 macOS 钥匙串。")
            return 0
        if args.import_media_key:
            acc = args.wxid or store.get_current_account()
            if not acc:
                print("错误: 尚未初始化账号", file=sys.stderr)
                return 1
            raw = (read_secret or _read_secret_from_stdin)().strip()
            parts = raw.split(":")
            aes_hex = parts[0].strip().lower().removeprefix("0x")
            xor_hex = parts[1].strip().lower().removeprefix("0x") if len(parts) > 1 else "00"
            if len(aes_hex) != 32:
                print("错误: 图片 V2 AES-128 密钥应为 32 位十六进制字符（可选 :XX 异或字节）", file=sys.stderr)
                return 1
            set_media_keys(acc, aes_hex, xor_hex)
            print(f"已保存账号 {acc} 的图片 V2 解密密钥到 macOS 钥匙串。")
            return 0
        if args.auto_capture:
            if not args.yes:
                print("提示: 自动捕获口令将重启微信并引导扫码登录。请加 --yes 确认执行，或在 WeChatExport.app 界面中操作。", file=sys.stderr)
                return 2
            db_dir = _resolve_init_db_dir(args, xwechat_root or DEFAULT_XWECHAT_ROOT)
            if db_dir is None:
                return 2
            acc = args.wxid or account_id_from_db_dir(db_dir) or "default"
            wf = KeyCaptureWorkflow(store, prompt_fn=lambda m: print(m, file=sys.stderr))
            cap = wf.run(acc, db_dir / "contact" / "contact.db", mode=CaptureMode(args.mode), timeout=args.timeout)
            store.set_db_dir(acc, str(db_dir.resolve()))
            print(f"自动捕获成功（模式 {cap.mode_used.value}），已存入钥匙串并设为当前账号。")
            return 0
        if not args.import_key:
            print(AUTO_CAPTURE_UNAVAILABLE, file=sys.stderr)
            return 2
        return _cmd_init_import_key(
            args,
            store,
            read_secret or _read_secret_from_stdin,
            xwechat_root or DEFAULT_XWECHAT_ROOT,
        )

    # verify / list-* / export 需要账号口令与 db_storage 目录
    account = getattr(args, "wxid", None) if args.command == "verify" else None
    account = account or store.get_current_account()
    if not account:
        print("错误: 尚未初始化账号，请先运行 wechat-export init --import-key", file=sys.stderr)
        return 1
    passphrase = store.get_passphrase(account)
    if not passphrase:
        print(f"错误: 钥匙串中没有账号 {account} 的口令，请重新运行 init --import-key", file=sys.stderr)
        return 1
    db_dir = _resolve_account_db_dir(args, store, account)
    if db_dir is None:
        return 2

    if args.command == "verify":
        print(f"账号: {account}")
        print(f"数据库目录: {db_dir}")
        print("")
        reports = verify_storage(db_dir, passphrase)
        if not reports:
            print("错误: 该目录下没有任何 .db 文件", file=sys.stderr)
            return 1
        print(format_reports(reports))
        encrypted = [r for r in reports if r.status != "plain"]
        return 0 if encrypted and all(r.passed for r in encrypted) else 1

    try:
        use_cache = bool(getattr(args, "use_cache", False)) or args.command in ("fts", "search")
        with WeChatDBReader(db_dir, passphrase, self_wxid=account, use_cache=use_cache) as reader:
            if args.command == "list-friend":
                return _cmd_list_sessions(reader, "friend")
            if args.command == "list-group":
                return _cmd_list_sessions(reader, "group")
            if args.command == "list-following":
                return _cmd_list_sessions(reader, "following")
            if args.command == "export":
                return _cmd_export(args, reader)
            if args.command == "fts":
                fts = MessageFTSIndex(account)
                st = fts.build(reader, on_progress=lambda i, n, name: print(f"\r建索引: {i}/{n}", end="", file=sys.stderr))
                print("", file=sys.stderr)
                print(f"FTS5 索引构建完成: {st.indexed_messages} 条消息 / {st.indexed_sessions} 个会话 / {st.size_bytes / (1024 * 1024):.1f} MB")
                return 0
            if args.command == "search":
                fts = MessageFTSIndex(account)
                if fts.stats().exists:
                    hits = fts.search(
                        args.keyword,
                        category=args.category,
                        talker=args.wxid,
                        type_filter=args.type_filter,
                        limit=args.limit,
                    )
                    src_label = "FTS5 索引"
                else:
                    hits = reader.search_messages(
                        args.keyword,
                        category=args.category,
                        talker=args.wxid,
                        type_filter=args.type_filter,
                        limit=args.limit,
                    )
                    src_label = "实时扫描（运行 fts build 可毫秒级提速）"
                from wechat_export.tz import bj_dt
                for h in hits:
                    ts_s = bj_dt(int(h["timestamp"])).strftime("%Y-%m-%d %H:%M")
                    print(f"[{ts_s}] {h['session_name']} | {h['sender_name']}: {h['content']}")
                print(f"\n共命中 {len(hits)} 条（{src_label}）", file=sys.stderr)
                return 0
            if args.command == "stats":
                name_map = {c.username: c.display_name for c in reader.list_contacts()}
                if args.wxid:
                    matched = reader.resolve_sessions(wxids=[args.wxid])
                    if not matched:
                        print(f"错误: 未找到会话 {args.wxid}", file=sys.stderr)
                        return 1
                    sess = matched[0]
                    msgs = reader.query_messages(sess.username)
                else:
                    from wechat_export.models import Session as SModel
                    sess = SModel(username="all_sessions", sort_timestamp=0, display_name="全部会话汇总")
                    msgs = []
                    for s_item in reader.list_sessions(with_message_count=False)[:50]:
                        msgs.extend(reader.query_messages(s_item.username))
                    msgs.sort(key=lambda m: m.timestamp)
                st = compute_session_stats(sess, msgs, name_map=name_map, year=args.year)
                if args.output:
                    out_p = write_secure_text(args.output.expanduser(), render_annual_report_html(st))
                    print(f"已生成离线统计报告: {out_p}")
                else:
                    print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
                return 0
    except CryptoError:
        print(
            "错误: 用钥匙串里的口令解不开数据库（HMAC 校验失败）。请运行 wechat-export verify 检查，"
            "或重新 init --import-key",
            file=sys.stderr,
        )
        return 1

    return 2


def main() -> int:
    return run_cli()
