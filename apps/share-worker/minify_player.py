#!/usr/bin/env python3
"""Minify src/recap_player.src.html -> src/recap_player.html while preserving 0ms streaming markers."""

import re
from pathlib import Path

root = Path(__file__).resolve().parent
src_path = root / "src" / "recap_player.src.html"
dst_path = root / "src" / "recap_player.html"

src = src_path.read_text(encoding="utf-8")


def _minify_css(match: re.Match[str]) -> str:
    css = match.group(1)
    css = re.sub(r"/\*[\s\S]*?\*/", "", css)
    css = re.sub(r"\s+", " ", css)
    css = re.sub(r"\s*([{}:;,>])\s*", r"\1", css)
    return f"<style>{css.strip()}</style>"


out = re.sub(r"<style>([\s\S]*?)</style>", _minify_css, src, count=1)
out = re.sub(r"<!--(?!WXE_)[\s\S]*?-->", "", out)
lines = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.strip().startswith("//")]
out = "\n".join(lines)
assert "<!--WXE_STREAM_FLUSH-->" in out and "<!--WXE_ENV_SLOT-->" in out
dst_path.write_text(out, encoding="utf-8")
print(f"minified recap_player.html: {len(src)}B -> {len(out)}B")
