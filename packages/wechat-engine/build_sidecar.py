#!/usr/bin/env python3
"""Build a self-contained macOS arm64 sidecar binary for ChatLab+.

Output directory:
  apps/desktop/native/wechat-engine/
    ├── chatlab-wechat-engine
    ├── _internal/
    └── .build-stamp

This enables ChatLab+.app to run WeChat 4.x direct sync out-of-the-box on a
fresh macOS machine with zero external Python / uv / repository setup.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = ENGINE_ROOT.parent.parent
DEFAULT_OUT_DIR = REPO_ROOT / "apps" / "desktop" / "native" / "wechat-engine"
BUILD_ROOT = ENGINE_ROOT / ".build"
VENV_DIR = BUILD_ROOT / "venv"


def compute_source_stamp() -> str:
    h = hashlib.sha256()
    files = sorted((ENGINE_ROOT / "src" / "wechat_export").glob("*.py"))
    files.extend([ENGINE_ROOT / "pyproject.toml", ENGINE_ROOT / "entry.py", Path(__file__).resolve()])
    for fp in files:
        if fp.is_file():
            h.update(str(fp.relative_to(ENGINE_ROOT)).encode("utf-8"))
            h.update(b"\0")
            h.update(fp.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def run_cmd(cmd: list[str], cwd: Path = ENGINE_ROOT, env: dict[str, str] | None = None) -> None:
    print(f"[wechat-engine] $ {' '.join(cmd)}", flush=True)
    res = subprocess.run(cmd, cwd=str(cwd), env=env, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}")


def ensure_build_venv() -> Path:
    VENV_DIR.parent.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    py_bin = VENV_DIR / "bin" / "python"

    if uv:
        if not py_bin.exists():
            run_cmd([uv, "venv", "--python", "3.12", str(VENV_DIR)])
        run_cmd(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(py_bin),
                "-e",
                f"{ENGINE_ROOT}[build]",
            ]
        )
    else:
        if not py_bin.exists():
            run_cmd([sys.executable, "-m", "venv", str(VENV_DIR)])
        run_cmd([str(py_bin), "-m", "pip", "install", "--upgrade", "pip"])
        run_cmd([str(py_bin), "-m", "pip", "install", "-e", f"{ENGINE_ROOT}[build]"])

    return py_bin


def smoke_test_binary(binary_path: Path) -> None:
    """Launch the frozen sidecar on an ephemeral port and verify GET /api/status."""
    with tempfile.TemporaryDirectory(prefix="chatlab-wxe-smoke-") as td:
        ready_file = Path(td) / "ready.json"
        cfg_dir = Path(td) / "cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["WECHAT_EXPORT_CONFIG_DIR"] = str(cfg_dir)
        env["PYTHONUNBUFFERED"] = "1"

        proc = subprocess.Popen(
            [
                str(binary_path),
                "serve",
                "--port",
                "0",
                "--ready-file",
                str(ready_file),
                "--parent-pid",
                str(os.getpid()),
            ],
            cwd=str(binary_path.parent),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 20.0
            info: dict[str, object] | None = None
            while time.time() < deadline:
                if proc.poll() is not None:
                    _, err = proc.communicate(timeout=2)
                    raise RuntimeError(f"Bundled sidecar exited early ({proc.returncode}): {err}")
                if ready_file.exists():
                    try:
                        parsed = json.loads(ready_file.read_text(encoding="utf-8"))
                        if parsed.get("port") and parsed.get("token"):
                            info = parsed
                            break
                    except Exception:
                        pass
                time.sleep(0.1)

            if not info:
                raise RuntimeError("Timed out waiting for bundled sidecar ready file")

            url = f"http://127.0.0.1:{info['port']}/api/status"
            req = urllib.request.Request(url, headers={"X-Auth-Token": str(info["token"])})
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Unexpected /api/status HTTP {resp.status}")
                payload = json.loads(resp.read().decode("utf-8"))
                print(
                    f"[wechat-engine] Smoke test OK: port={info['port']} keys={sorted(payload.keys())[:6]}",
                    flush=True,
                )
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build bundled ChatLab+ WeChat sidecar binary")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output directory")
    parser.add_argument("--force", action="store_true", help="Force rebuild even when stamp matches")
    parser.add_argument("--skip-smoke", action="store_true", help="Skip post-build HTTP smoke test")
    args = parser.parse_args()

    if sys.platform != "darwin":
        print("[wechat-engine] Skipping sidecar build on non-macOS platform", flush=True)
        return 0

    out_dir: Path = args.out.resolve()
    binary_path = out_dir / "chatlab-wechat-engine"
    stamp_file = out_dir / ".build-stamp"
    stamp = compute_source_stamp()

    if not args.force and binary_path.is_file() and stamp_file.is_file():
        if stamp_file.read_text(encoding="utf-8").strip() == stamp:
            print(f"[wechat-engine] Up to date: {binary_path}", flush=True)
            return 0

    py_bin = ensure_build_venv()
    dist_dir = BUILD_ROOT / "dist"
    work_dir = BUILD_ROOT / "work"
    spec_dir = BUILD_ROOT / "spec"
    for d in (dist_dir, work_dir, spec_dir):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    run_cmd(
        [
            str(py_bin),
            "-m",
            "PyInstaller",
            "--onedir",
            "--noconfirm",
            "--clean",
            "--name",
            "chatlab-wechat-engine",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(spec_dir),
            "--paths",
            str(ENGINE_ROOT / "src"),
            "--collect-data",
            "jieba",
            "--collect-submodules",
            "wechat_export",
            "--hidden-import",
            "pilk",
            "--hidden-import",
            "zstandard",
            "--hidden-import",
            "openpyxl",
            "--hidden-import",
            "segno",
            "--hidden-import",
            "cryptography",
            "--hidden-import",
            "cryptography.hazmat.primitives.ciphers.aead",
            str(ENGINE_ROOT / "entry.py"),
        ]
    )

    built_dir = dist_dir / "chatlab-wechat-engine"
    if not (built_dir / "chatlab-wechat-engine").is_file():
        raise RuntimeError(f"Expected PyInstaller output missing: {built_dir}")

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(built_dir, out_dir, symlinks=True)
    stamp_file.write_text(stamp + "\n", encoding="utf-8")

    if not args.skip_smoke:
        smoke_test_binary(binary_path)

    print(f"[wechat-engine] Built self-contained sidecar at {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
