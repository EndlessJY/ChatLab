"""Standalone PyInstaller entrypoint for ChatLab+ WeChat 4.x sidecar engine."""

from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    multiprocessing.freeze_support()
    from wechat_export.cli import main as cli_main

    return int(cli_main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
