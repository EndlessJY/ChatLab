"""语音转文字（--v2t）模块：SILK 解码 + 本机 Whisper 转写，并提供可替换测试替身。

音频和转写结果只在本机处理；仅当本机没有模型缓存时，从 Hugging Face 下载公开模型。
"""

from __future__ import annotations

import importlib
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from wechat_export.media import SilkDecoder, silk_to_wav
from wechat_export.models import Message

DEFAULT_V2T_MODEL = "mlx-community/whisper-large-v3-turbo"
# 下游定时同步用 600 秒超时调用导出，默认给转写留 450 秒
DEFAULT_V2T_BUDGET_SECONDS = 450
VOICE_MAIN_TYPE = 34
# 引导 Whisper 输出带标点的简体中文
_ZH_PROMPT = "以下是普通话的句子，使用简体中文。"


class TranscribeError(RuntimeError):
    """语音转写失败或本机未安装 Whisper 后端。"""


class WhisperTranscriber(Protocol):
    """Whisper 转写后端协议，便于生产与单测替身自由切换。"""

    def transcribe(self, wav_path: Path, language: str = "zh") -> str: ...


@dataclass(slots=True)
class WhisperEnvironment:
    backend: str | None  # "whisper-cli" | "mlx-whisper" | "faster-whisper" | "openai-whisper" | None
    binary_path: str | None = None
    install_hint: str = (
        "未检测到本机 Whisper 后端。Apple Silicon 推荐安装：\n"
        "  1) 在项目目录执行 uv sync --extra v2t  （安装 mlx-whisper 和 pilk）\n"
        "  2) 或 brew install whisper-cpp  （提供 whisper-cli，需自备本地 ggml 模型）"
    )


def detect_whisper_backend() -> WhisperEnvironment:
    """探测本机已安装的离线 Whisper 后端（不联网、不执行模型下载），优先 mlx-whisper。"""
    if importlib.util.find_spec("mlx_whisper") is not None:
        return WhisperEnvironment(backend="mlx-whisper")

    for bin_name in ("whisper-cli", "whisper-cpp", "whisper"):
        found = shutil.which(bin_name)
        if found:
            backend = "whisper-cli" if "cpp" in bin_name or "cli" in bin_name else "openai-whisper"
            return WhisperEnvironment(backend=backend, binary_path=found)

    for pkg, name in (
        ("faster_whisper", "faster-whisper"),
        ("whisper", "openai-whisper"),
    ):
        if importlib.util.find_spec(pkg) is not None:
            return WhisperEnvironment(backend=name)

    return WhisperEnvironment(backend=None)


class WhisperCLITranscriber:
    """调用本机 `whisper-cli` (whisper.cpp) 执行离线语音转写。"""

    def __init__(
        self,
        binary: str = "whisper-cli",
        model_path: Path | None = None,
    ) -> None:
        self.binary = binary
        self.model_path = model_path

    def transcribe(self, wav_path: Path, language: str = "zh") -> str:
        bin_path = shutil.which(self.binary)
        if not bin_path:
            raise TranscribeError(detect_whisper_backend().install_hint)
        cmd = [bin_path, "-f", str(wav_path), "-l", language, "--no-timestamps"]
        if self.model_path is not None:
            cmd.extend(["-m", str(self.model_path)])
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise TranscribeError(f"whisper-cli 转写失败: {res.stderr.strip()}")
        return res.stdout.strip()


class FakeWhisperTranscriber:
    """单元测试与离线开发专用的可替换 Whisper 测试替身。"""

    def __init__(
        self,
        fn: Callable[[Path, str], str] | None = None,
    ) -> None:
        self._fn = fn or (lambda path, lang: f"[测试转写({lang}): {path.stem}]")
        self.calls: list[tuple[Path, str]] = []

    def transcribe(self, wav_path: Path, language: str = "zh") -> str:
        self.calls.append((wav_path, language))
        return self._fn(wav_path, language)


def silk_decoder_available() -> bool:
    return importlib.util.find_spec("pilk") is not None or shutil.which("silk_v3_decoder") is not None


def find_missing_components(env: WhisperEnvironment) -> list[str]:
    """返回 --v2t 缺少的组件说明；空列表表示可以转写。"""
    missing: list[str] = []
    if not silk_decoder_available():
        missing.append("SILK 解码器 pilk")
    if env.backend not in ("mlx-whisper", "whisper-cli"):
        missing.append("Whisper 后端 mlx-whisper")
    return missing


def _notify_stderr(text: str) -> None:
    print(text, file=sys.stderr)


def _has_model_files(model_dir: Path) -> bool:
    return (model_dir / "config.json").is_file() and any(
        (model_dir / name).is_file() for name in ("weights.safetensors", "weights.npz")
    )


def resolve_mlx_model(model: str, notify: Callable[[str], None] = _notify_stderr) -> str:
    """把模型名解析为本机目录：优先本地目录和已有缓存（不联网），没有才从 Hugging Face 下载。"""
    local_dir = Path(model).expanduser()
    if local_dir.is_dir():
        return str(local_dir)

    from huggingface_hub import snapshot_download  # type: ignore[import-not-found]

    try:
        cached = snapshot_download(repo_id=model, local_files_only=True)
    except Exception:  # 缓存里没有
        cached = None
    if cached and _has_model_files(Path(cached)):
        return cached
    notify(f"本机没有模型缓存，从 Hugging Face 下载公开模型 {model}（只下载模型，不上传任何内容）")
    return snapshot_download(repo_id=model)


def _read_wav_samples(wav_path: Path) -> Any:
    """读取 16kHz 单声道 16-bit WAV 为 float32 数组（直接喂给模型，不需要 ffmpeg）。"""
    import numpy as np  # type: ignore[import-not-found]

    with wave.open(str(wav_path), "rb") as wf:
        if (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) != (16000, 1, 2):
            raise TranscribeError("WAV 不是 16kHz 单声道 16-bit 格式")
        frames = wf.readframes(wf.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


class MlxWhisperTranscriber:
    """用 `mlx-whisper` 在本机（Apple Silicon）转写，模型只加载一次。"""

    def __init__(self, model: str = DEFAULT_V2T_MODEL) -> None:
        self.model = model
        self._model_path: str | None = None

    def load(self) -> None:
        if self._model_path is not None:
            return
        path = resolve_mlx_model(self.model)
        import mlx.core as mx  # type: ignore[import-not-found]

        # mlx_whisper.transcribe 按路径缓存在 ModelHolder 里，预加载后后续调用直接复用
        importlib.import_module("mlx_whisper.transcribe").ModelHolder.get_model(path, mx.float16)
        self._model_path = path

    def transcribe(self, wav_path: Path, language: str = "zh") -> str:
        self.load()
        import mlx_whisper  # type: ignore[import-not-found]

        result = mlx_whisper.transcribe(
            _read_wav_samples(wav_path),
            path_or_hf_repo=self._model_path,
            language=language,
            initial_prompt=_ZH_PROMPT if language == "zh" else None,
            condition_on_previous_text=False,
            verbose=None,
        )
        text = str(result.get("text") or "").strip()
        # 静音或噪声时模型可能只复述引导语
        return "" if text.rstrip("。") == _ZH_PROMPT.rstrip("。") else text


def create_transcriber(
    model: str = DEFAULT_V2T_MODEL,
    env: WhisperEnvironment | None = None,
) -> WhisperTranscriber:
    """按本机后端创建转写器（此时不加载模型）。"""
    env = env or detect_whisper_backend()
    if env.backend == "mlx-whisper":
        return MlxWhisperTranscriber(model)
    if env.backend == "whisper-cli":
        local = Path(model).expanduser()
        return WhisperCLITranscriber(
            binary=env.binary_path or "whisper-cli",
            model_path=local if local.is_file() else None,
        )
    raise TranscribeError(env.install_hint)


def transcribe_silk_voice(
    raw_silk: bytes,
    wav_path: Path,
    *,
    decoder: SilkDecoder | None = None,
    transcriber: WhisperTranscriber | None = None,
    language: str = "zh",
) -> str:
    """端到端语音转写管线：SILK v3 -> 16kHz WAV -> Whisper 文本。"""
    wav_file = silk_to_wav(raw_silk, wav_path, decoder=decoder)
    if transcriber is None:
        transcriber = create_transcriber()
    return transcriber.transcribe(wav_file, language=language)


@dataclass(slots=True)
class V2TStats:
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0  # 超出时间预算没有处理
    reasons: Counter[str] = field(default_factory=Counter)


def _describe_error(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    return f"{type(exc).__name__}: {lines[0][:300] if lines else ''}".rstrip(": ")


class VoiceTranscriptionRun:
    """一次导出内的语音转写：原地把语音消息的 `content` 换成转写文字。

    单条失败保留原占位并计数，不向外抛异常；模型整次只加载一次，加载失败后不再重试。
    `budget_seconds` > 0 时，从创建起超过该秒数后剩余语音保留占位，保证导出能在调用方超时前写完。
    """

    def __init__(
        self,
        transcriber: WhisperTranscriber,
        *,
        decoder: SilkDecoder | None = None,
        budget_seconds: float = DEFAULT_V2T_BUDGET_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        notify: Callable[[str], None] = _notify_stderr,
    ) -> None:
        self.transcriber = transcriber
        self.decoder = decoder
        self.budget_seconds = budget_seconds
        self.stats = V2TStats()
        self._clock = clock
        self._notify = notify
        self._started = clock()
        self._loaded = False
        self._load_error: str | None = None

    def apply(
        self,
        messages: Sequence[Message],
        load_voice: Callable[[Message], bytes | None],
    ) -> None:
        for msg in messages:
            if msg.main_type != VOICE_MAIN_TYPE:
                continue
            self.stats.total += 1
            if self.budget_seconds > 0 and self._clock() - self._started >= self.budget_seconds:
                self.stats.skipped += 1
                continue
            try:
                text = self._transcribe_one(msg, load_voice)
            except Exception as exc:  # 单条失败不中断导出
                self.stats.failed += 1
                self.stats.reasons[self._load_error or _describe_error(exc)] += 1
                continue
            msg.content = text
            self.stats.succeeded += 1

    def _transcribe_one(
        self,
        msg: Message,
        load_voice: Callable[[Message], bytes | None],
    ) -> str:
        if self._load_error is not None:
            raise TranscribeError(self._load_error)
        raw = load_voice(msg)
        if not raw:
            raise TranscribeError("本机语音库里没有这条语音的数据")
        self._load_model()
        with tempfile.TemporaryDirectory(prefix="wx_v2t_") as td:
            text = transcribe_silk_voice(
                raw,
                Path(td) / "voice.wav",
                decoder=self.decoder,
                transcriber=self.transcriber,
            ).strip()
        if not text:
            raise TranscribeError("转写结果为空")
        return text

    def _load_model(self) -> None:
        if self._loaded:
            return
        load = getattr(self.transcriber, "load", None)
        if load is not None:
            try:
                load()
            except Exception as exc:
                self._load_error = f"模型加载失败: {_describe_error(exc)}"
                self._notify(f"错误: 语音转写模型加载失败: {type(exc).__name__}: {exc}")
                raise
        self._loaded = True

    def summary(self) -> str:
        s = self.stats
        lines = [f"语音转写: 共 {s.total} 条，成功 {s.succeeded} 条，失败 {s.failed} 条（失败的保留 [语音] 占位）"]
        if s.skipped:
            lines.append(
                f"超出时间预算 {self.budget_seconds:g} 秒，另有 {s.skipped} 条未转写、保留占位"
                "（--v2t-budget 0 取消限制）"
            )
        lines.extend(f"  失败原因 ×{n}: {reason}" for reason, n in s.reasons.most_common(3))
        return "\n".join(lines)
