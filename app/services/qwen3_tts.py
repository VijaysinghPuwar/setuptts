"""
Offline Voice-Design & Custom-Voice TTS (Qwen3-TTS).

Qwen3-TTS supports both natural-language **Voice Design** — crafting a custom
voice persona purely from a text description (such as a calm, intelligent
Cortana-like AI assistant voice) — and curated multilingual preset speakers
across 10 languages.

Execution model
---------------
Runs inside an isolated Python environment under
``AppPaths().data_dir / "engines" / "qwen3"`` managed by ``engine_env.py``:
  - **macOS Apple Silicon**: ``mlx-audio`` (4-bit quantized Metal acceleration)
  - **Windows / Linux / Intel Mac**: ``qwen-tts`` + PyTorch (CUDA, MPS or CPU)

A persistent helper subprocess loads the model once per job and communicates
over line-delimited JSON on stdin/stdout, writing 16-bit mono WAV files so no
ML dependencies are imported into SetupTTS's UI process.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.services import engine_env, system_tts
from app.services.audio_dsp import rate_to_speed, time_stretch_pcm
from app.utils.file_ops import replace_with_retry
from app.utils.paths import AppPaths

logger = logging.getLogger(__name__)

ENGINE_ID = "qwen3"
QWEN3_PREFIX = "qwen3:"
SAMPLE_RATE = 24_000
DEFAULT_VOICE = "cortana"

#: Estimated install footprint (isolated environment + quantized/starter weights).
ESTIMATED_INSTALL_BYTES = 1_600_000_000 if engine_env.is_apple_silicon() else 3_600_000_000

MLX_VOICE_DESIGN_MODEL = "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit"
MLX_CUSTOM_VOICE_MODEL = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-4bit"
TORCH_VOICE_DESIGN_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
TORCH_CUSTOM_VOICE_MODEL = "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice"

_SPEAK_TIMEOUT_S = 300
_LOAD_TIMEOUT_S = 600
_TEMP_PREFIX = "setuptts_qwen3_"


def sweep_stale_temp_dirs(max_age_s: float) -> int:
    import time

    cutoff = time.time() - max_age_s
    removed = 0
    for entry in Path(tempfile.gettempdir()).glob(_TEMP_PREFIX + "*"):
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += not entry.exists()
        except OSError:
            continue
    return removed

LANGUAGES: dict[str, tuple[str, str]] = {
    "en-US": ("English", "English (United States)"),
    "en-GB": ("English", "English (United Kingdom)"),
    "zh-CN": ("Chinese", "Chinese (Mainland)"),
    "ja-JP": ("Japanese", "Japanese"),
    "ko-KR": ("Korean", "Korean"),
    "de-DE": ("German", "German"),
    "fr-FR": ("French", "French (France)"),
    "es-ES": ("Spanish", "Spanish (Spain)"),
    "it-IT": ("Italian", "Italian (Italy)"),
    "pt-BR": ("Portuguese", "Portuguese (Brazil)"),
    "ru-RU": ("Russian", "Russian"),
}

#: Ready-to-use voice design templates for the Voice Designer dialog.
DESIGN_TEMPLATES: tuple[tuple[str, str, str, str], ...] = (
    (
        "Cortana-like AI Assistant",
        "Female",
        "en-US",
        "A calm, intelligent female AI assistant in her late twenties with a "
        "clear, warm mid-range voice, crisp articulate diction, subtle confidence, "
        "and smooth conversational pacing.",
    ),
    (
        "Classic Audiobook Narrator",
        "Male",
        "en-US",
        "A seasoned male audiobook narrator in his forties with a rich, warm "
        "baritone voice, measured pacing, clear diction, and engaging storytelling presence.",
    ),
    (
        "Warm Documentary Host",
        "Female",
        "en-GB",
        "An articulate British female documentary narrator in her thirties with "
        "a poised, resonant voice, natural authority, and gentle warmth.",
    ),
    (
        "Calm Sci-Fi Ship Computer",
        "Female",
        "en-US",
        "A serene, futuristic female onboard AI voice with crystal-clear pronunciation, "
        "composed even cadence, and reassuring warmth.",
    ),
)


@dataclass(frozen=True)
class Qwen3VoiceSpec:
    key: str
    name: str
    gender: str
    locale: str
    mode: str             # "design" | "speaker"
    instruct: str = ""
    speaker: str = ""
    custom: bool = False

    engine = ENGINE_ID

    @property
    def short_name(self) -> str:
        return QWEN3_PREFIX + self.key

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def language(self) -> str:
        return LANGUAGES.get(self.locale, ("English", "English (United States)"))[1]

    @property
    def language_name(self) -> str:
        return LANGUAGES.get(self.locale, ("English", "English (United States)"))[0]

    @property
    def quality(self) -> str:
        return "high"

    @property
    def size_bytes(self) -> int:
        return 0 if is_installed() else ESTIMATED_INSTALL_BYTES

    @property
    def files(self) -> dict:
        return {"engine": {"size_bytes": self.size_bytes}}

    @property
    def note(self) -> str:
        if self.mode == "design":
            return f"Voice Design prompt: {self.instruct}"
        return f"Qwen3-TTS preset speaker ({self.speaker})"


BUILTIN_VOICES: dict[str, Qwen3VoiceSpec] = {
    "cortana": Qwen3VoiceSpec(
        key="cortana",
        name="Cortana (Designed)",
        gender="Female",
        locale="en-US",
        mode="design",
        instruct=DESIGN_TEMPLATES[0][3],
    ),
    "studio_narrator": Qwen3VoiceSpec(
        key="studio_narrator",
        name="Studio Narrator (Designed)",
        gender="Male",
        locale="en-US",
        mode="design",
        instruct=DESIGN_TEMPLATES[1][3],
    ),
    "vivian": Qwen3VoiceSpec(
        key="vivian",
        name="Vivian",
        gender="Female",
        locale="en-US",
        mode="speaker",
        speaker="Vivian",
    ),
    "aiden": Qwen3VoiceSpec(
        key="aiden",
        name="Aiden",
        gender="Male",
        locale="en-US",
        mode="speaker",
        speaker="Aiden",
    ),
    "ryan": Qwen3VoiceSpec(
        key="ryan",
        name="Ryan",
        gender="Male",
        locale="en-US",
        mode="speaker",
        speaker="Ryan",
    ),
    "serena": Qwen3VoiceSpec(
        key="serena",
        name="Serena",
        gender="Female",
        locale="en-US",
        mode="speaker",
        speaker="Serena",
    ),
}


class Qwen3Error(RuntimeError):
    pass


class Qwen3Cancelled(Qwen3Error):
    pass


def is_qwen3_voice(short_name: str | None) -> bool:
    return bool(short_name) and short_name.startswith(QWEN3_PREFIX)


def is_installed() -> bool:
    return engine_env.engine_installed(ENGINE_ID)


def backend_kind() -> str:
    meta = engine_env.load_install_metadata(ENGINE_ID)
    if meta and meta.get("backend") in ("mlx", "torch"):
        return str(meta["backend"])
    return "mlx" if engine_env.is_apple_silicon() else "torch"


def _custom_voices_file() -> Path:
    d = AppPaths().data_dir / "qwen3"
    d.mkdir(parents=True, exist_ok=True)
    return d / "custom_voices.json"


def load_custom_voices() -> dict[str, Qwen3VoiceSpec]:
    path = _custom_voices_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Could not read custom Qwen3 voices", exc_info=True)
        return {}
    if not isinstance(raw, list):
        return {}
    out: dict[str, Qwen3VoiceSpec] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        name = str(item.get("name") or "").strip()
        instruct = str(item.get("instruct") or "").strip()
        if not key or not name or not instruct or key in BUILTIN_VOICES:
            continue
        locale = str(item.get("locale") or "en-US")
        if locale not in LANGUAGES:
            locale = "en-US"
        gender = str(item.get("gender") or "")
        if gender not in ("Female", "Male"):
            gender = ""
        out[key] = Qwen3VoiceSpec(
            key=key,
            name=name,
            gender=gender,
            locale=locale,
            mode="design",
            instruct=instruct,
            custom=True,
        )
    return out


def _save_custom_voices(voices: dict[str, Qwen3VoiceSpec]) -> None:
    path = _custom_voices_file()
    payload = [
        {
            "key": v.key,
            "name": v.name,
            "gender": v.gender,
            "locale": v.locale,
            "instruct": v.instruct,
        }
        for v in voices.values()
    ]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    replace_with_retry(tmp, path)


def add_custom_voice(name: str, instruct: str, *, locale: str = "en-US", gender: str = "Female") -> Qwen3VoiceSpec:
    """Save a new user-designed Qwen3-TTS voice persona and return its spec."""
    clean_name = name.strip()
    clean_prompt = instruct.strip()
    if not clean_name:
        raise ValueError("Please give your custom voice a name.")
    if len(clean_prompt) < 10:
        raise ValueError("Please describe how the voice should sound (at least a short phrase).")
    if locale not in LANGUAGES:
        locale = "en-US"
    if gender not in ("Female", "Male"):
        gender = ""

    slug = re.sub(r"[^a-z0-9]+", "_", clean_name.lower()).strip("_") or "voice"
    existing = all_voices()
    key = f"custom_{slug}"
    n = 2
    while key in existing:
        key = f"custom_{slug}_{n}"
        n += 1

    spec = Qwen3VoiceSpec(
        key=key,
        name=clean_name,
        gender=gender,
        locale=locale,
        mode="design",
        instruct=clean_prompt,
        custom=True,
    )
    custom = load_custom_voices()
    custom[key] = spec
    _save_custom_voices(custom)
    return spec


def remove_custom_voice(key: str) -> bool:
    custom = load_custom_voices()
    if key not in custom:
        return False
    del custom[key]
    _save_custom_voices(custom)
    return True


def all_voices() -> dict[str, Qwen3VoiceSpec]:
    merged = dict(BUILTIN_VOICES)
    merged.update(load_custom_voices())
    return merged


def catalog() -> list[Qwen3VoiceSpec]:
    voices = list(all_voices().values())
    # Custom designed voices and Cortana first, then preset speakers.
    voices.sort(key=lambda v: (0 if v.custom else (1 if v.mode == "design" else 2), v.name))
    return voices


def installed_keys() -> set[str]:
    if not is_installed():
        return set()
    return set(all_voices())


def display_name(key: str) -> str:
    spec = all_voices().get(key)
    if spec is not None:
        return spec.name
    return key.replace("_", " ").title() or key


def locale_for(key: str) -> str:
    spec = all_voices().get(key)
    return spec.locale if spec is not None else "en-US"


def list_qwen3_voices() -> list[dict]:
    """Installed Qwen3-TTS voices as edge-style dicts (``Source='qwen3'``)."""
    if not is_installed():
        return []
    out = []
    for spec in catalog():
        out.append({
            "ShortName": spec.short_name,
            "FriendlyName": f"{spec.name} (Qwen3-TTS) - {spec.locale}",
            "Locale": spec.locale,
            "Gender": spec.gender,
            "Source": ENGINE_ID,
        })
    return out


# ══════════════════════════════════════════════════════════════════════ #
#  Installation                                                          #
# ══════════════════════════════════════════════════════════════════════ #

def install_engine(
    *,
    progress: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    prefetch_models: bool = True,
) -> None:
    """
    Install Qwen3-TTS into its isolated venv and verify it imports cleanly.
    """
    def report(pct: int, text: str) -> None:
        if progress:
            progress(pct, text)

    engine_env.check_free_disk_space(engine_env.engines_root(), ESTIMATED_INSTALL_BYTES)
    use_mlx = engine_env.is_apple_silicon()
    backend = "mlx" if use_mlx else "torch"

    report(5, "Checking Python 3.11 / 3.12 runtime…")
    py, host = engine_env.create_isolated_venv(
        ENGINE_ID,
        prefer_311=False,
        cancelled=cancelled,
        on_line=lambda ln: report(12, f"Environment: {ln[:90]}"),
    )

    if use_mlx:
        report(20, "Installing Qwen3-TTS Apple Silicon runtime (mlx-audio)…")
        engine_env.pip_install_in_venv(
            ENGINE_ID,
            ["mlx-audio>=0.2.0", "huggingface_hub>=0.24", "numpy", "soundfile"],
            host=host,
            cancelled=cancelled,
            on_line=lambda ln: report(45, ln[:95]),
        )
        verify_code = "import mlx_audio, huggingface_hub, numpy; print('OK')"
        models_to_fetch = [MLX_VOICE_DESIGN_MODEL, MLX_CUSTOM_VOICE_MODEL]
    else:
        has_nvidia = False
        if sys.platform == "win32":
            try:
                from app.services import gpu_accel
                has_nvidia = bool(gpu_accel.detect_gpus())
            except Exception:  # noqa: BLE001
                has_nvidia = False
        if has_nvidia:
            report(20, "Installing PyTorch with NVIDIA CUDA support…")
            engine_env.pip_install_in_venv(
                ENGINE_ID,
                ["torch", "torchaudio"],
                extra_index_url="https://download.pytorch.org/whl/cu124",
                host=host,
                cancelled=cancelled,
                on_line=lambda ln: report(38, ln[:95]),
            )
        else:
            report(20, "Installing PyTorch runtime…")
            engine_env.pip_install_in_venv(
                ENGINE_ID,
                ["torch", "torchaudio"],
                host=host,
                cancelled=cancelled,
                on_line=lambda ln: report(38, ln[:95]),
            )
        report(45, "Installing Qwen3-TTS package…")
        engine_env.pip_install_in_venv(
            ENGINE_ID,
            ["qwen-tts", "huggingface_hub>=0.24", "soundfile"],
            host=host,
            cancelled=cancelled,
            on_line=lambda ln: report(60, ln[:95]),
        )
        verify_code = "import torch, qwen_tts, huggingface_hub; print('OK')"
        models_to_fetch = [TORCH_VOICE_DESIGN_MODEL, TORCH_CUSTOM_VOICE_MODEL]

    report(68, "Verifying Qwen3-TTS runtime…")
    engine_env.run_cancellable_command(
        [str(py), "-c", verify_code],
        env=engine_env.engine_subprocess_env(ENGINE_ID),
        cancelled=cancelled,
        timeout_s=120,
    )

    if prefetch_models:
        for idx, repo_id in enumerate(models_to_fetch):
            pct_base = 72 + idx * 13
            short_repo = repo_id.rsplit("/", 1)[-1]
            report(pct_base, f"Downloading {short_repo} weights…")
            dl_code = (
                "from huggingface_hub import snapshot_download; "
                f"snapshot_download({repo_id!r}); print('DOWNLOADED')"
            )
            engine_env.run_cancellable_command(
                [str(py), "-c", dl_code],
                env=engine_env.engine_subprocess_env(ENGINE_ID),
                cancelled=cancelled,
                on_line=lambda ln, b=pct_base, sr=short_repo: report(b + 5, f"{sr}: {ln[:80]}"),
                timeout_s=3600,
            )

    engine_env.write_complete_marker(ENGINE_ID, {
        "engine": ENGINE_ID,
        "backend": backend,
        "voice_design_model": MLX_VOICE_DESIGN_MODEL if use_mlx else TORCH_VOICE_DESIGN_MODEL,
        "custom_voice_model": MLX_CUSTOM_VOICE_MODEL if use_mlx else TORCH_CUSTOM_VOICE_MODEL,
    })
    report(100, "Qwen3-TTS is installed and ready.")


# ══════════════════════════════════════════════════════════════════════ #
#  Persistent Subprocess Synthesizer                                     #
# ══════════════════════════════════════════════════════════════════════ #

_QWEN_HELPER_SCRIPT = r"""
import json
import os
import sys
import wave
import numpy as np

BACKEND = sys.argv[1]
DESIGN_MODEL = sys.argv[2]
SPEAKER_MODEL = sys.argv[3]

_MODELS = {}

def _load_mlx(repo_id):
    if repo_id not in _MODELS:
        from mlx_audio.tts.utils import load_model
        _MODELS[repo_id] = load_model(repo_id)
    return _MODELS[repo_id]

def _load_torch(repo_id):
    if repo_id not in _MODELS:
        import torch
        from qwen_tts import Qwen3TTSModel
        if torch.cuda.is_available():
            device = "cuda:0"
            dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
            kwargs = {"device_map": device, "dtype": dtype}
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            kwargs = {"device_map": "mps", "dtype": torch.float16}
        else:
            kwargs = {"device_map": "cpu", "dtype": torch.float32, "attn_implementation": "sdpa"}
        _MODELS[repo_id] = Qwen3TTSModel.from_pretrained(repo_id, **kwargs)
    return _MODELS[repo_id]

def _write_wav(path, audio_f32, sr):
    arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        pcm = b""
    else:
        peak = float(np.max(np.abs(arr)))
        if peak > 1.0:
            arr = arr / peak * 0.98
        pcm = np.clip(np.rint(arr * 32767.0), -32768, 32767).astype("<i2").tobytes()
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm)

def _synthesize(req):
    text = open(req["text"], "r", encoding="utf-8").read().strip()
    if not text:
        _write_wav(req["wav"], np.zeros(0, dtype=np.float32), 24000)
        return
    mode = req.get("mode", "design")
    language = req.get("language", "English")
    instruct = req.get("instruct", "")
    speaker = req.get("speaker", "Vivian")

    if BACKEND == "mlx":
        repo = DESIGN_MODEL if mode == "design" else SPEAKER_MODEL
        model = _load_mlx(repo)
        if mode == "design" and hasattr(model, "generate_voice_design"):
            gen = model.generate_voice_design(text=text, language=language, instruct=instruct)
        elif mode != "design" and hasattr(model, "generate_custom_voice"):
            gen = model.generate_custom_voice(text=text, language=language, speaker=speaker, instruct=instruct)
        else:
            kw = {"text": text}
            if mode == "design":
                kw["instruct"] = instruct
            else:
                kw["voice"] = speaker
            gen = model.generate(**kw)
        parts = []
        sr = 24000
        for item in gen:
            chunk = getattr(item, "audio", item)
            sr = int(getattr(item, "sample_rate", sr) or sr)
            parts.append(np.asarray(chunk, dtype=np.float32).reshape(-1))
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        _write_wav(req["wav"], audio, sr)
    else:
        repo = DESIGN_MODEL if mode == "design" else SPEAKER_MODEL
        model = _load_torch(repo)
        if mode == "design":
            wavs, sr = model.generate_voice_design(text=text, language=language, instruct=instruct)
        else:
            kw = {"text": text, "language": language, "speaker": speaker}
            if instruct:
                kw["instruct"] = instruct
            wavs, sr = model.generate_custom_voice(**kw)
        first = wavs[0]
        if hasattr(first, "detach"):
            first = first.detach().cpu().numpy()
        _write_wav(req["wav"], np.asarray(first, dtype=np.float32), sr)

sys.stdout.write("READY\n")
sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
        _synthesize(req)
        sys.stdout.write("OK\n")
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}".replace("\r", " ").replace("\n", " ")
        sys.stdout.write(f"ERR {msg}\n")
    sys.stdout.flush()
"""


def _read_wav_24k(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wf:
        channels, width, rate = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise Qwen3Error(f"Unexpected sample width {width} from Qwen3-TTS")
    if channels == 2:
        import array
        a = array.array("h", frames)
        frames = array.array("h", ((a[i] + a[i + 1]) // 2 for i in range(0, len(a), 2))).tobytes()
    elif channels != 1:
        raise Qwen3Error(f"Unexpected channel count {channels} from Qwen3-TTS")
    if rate != SAMPLE_RATE:
        frames = system_tts._resample(frames, rate, SAMPLE_RATE)
    return frames


import wave  # noqa: E402


class Qwen3Synthesizer:
    """Same interface as PiperSynthesizer / KokoroSynthesizer."""

    sample_rate = SAMPLE_RATE

    def __init__(self, short_name: str) -> None:
        if not is_qwen3_voice(short_name):
            raise ValueError(f"Not a Qwen3-TTS voice: {short_name}")
        key = short_name[len(QWEN3_PREFIX):]
        self.key = key
        spec = all_voices().get(key)
        if spec is None:
            raise Qwen3Error(
                f"The Qwen3-TTS voice “{display_name(key)}” was not found. "
                "Pick another voice or design a new one in Get Voices."
            )
        if not is_installed():
            raise Qwen3Error(
                f"Qwen3-TTS is not installed on this {engine_env.platform_noun()} yet. "
                "Install it from Get Voices ▸ TTS Engines."
            )
        self._spec = spec
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._cancelled = False
        self._killed: list[subprocess.Popen] = []
        self._tmpdir = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX))
        self._helper_path = self._tmpdir / "helper.py"
        self._helper_path.write_text(_QWEN_HELPER_SCRIPT, encoding="utf-8")
        self._count = 0

    def _ensure_helper(self) -> subprocess.Popen:
        with self._lock:
            if self._cancelled:
                raise Qwen3Cancelled("cancelled")
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            meta = engine_env.load_install_metadata(ENGINE_ID) or {}
            backend = str(meta.get("backend") or backend_kind())
            design_m = str(meta.get("voice_design_model") or (
                MLX_VOICE_DESIGN_MODEL if backend == "mlx" else TORCH_VOICE_DESIGN_MODEL))
            speaker_m = str(meta.get("custom_voice_model") or (
                MLX_CUSTOM_VOICE_MODEL if backend == "mlx" else TORCH_CUSTOM_VOICE_MODEL))
            env = os.environ.copy()
            env.update(engine_env.engine_subprocess_env(ENGINE_ID))
            proc = subprocess.Popen(
                [str(engine_env.venv_python(ENGINE_ID)), "-u", str(self._helper_path),
                 backend, design_m, speaker_m],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                creationflags=engine_env._no_window(),
            )
            self._proc = proc

        line = self._readline(proc, _LOAD_TIMEOUT_S)
        if line != "READY":
            self._kill()
            raise Qwen3Error(f"Qwen3-TTS helper failed to start: {line!r}")
        return proc

    def _readline(self, proc: subprocess.Popen, timeout: float) -> str:
        result: list[bytes] = []
        reader = threading.Thread(
            target=lambda: result.append(proc.stdout.readline()),
            daemon=True,
        )
        reader.start()
        reader.join(timeout)
        if reader.is_alive():
            self._kill()
            reader.join(2)
            if self._cancelled:
                raise Qwen3Cancelled("cancelled")
            raise Qwen3Error("Qwen3-TTS timed out while generating audio")
        if self._cancelled:
            raise Qwen3Cancelled("cancelled")
        if not result or not result[0]:
            raise Qwen3Error("Qwen3-TTS helper exited unexpectedly")
        return result[0].decode("utf-8", "replace").strip()

    def synthesize(self, text: str, rate: str) -> bytes:
        if self._cancelled:
            raise Qwen3Cancelled("cancelled")
        if not text or not text.strip():
            return b""
        self._count += 1
        text_path = self._tmpdir / f"in_{self._count}.txt"
        wav_path = self._tmpdir / f"out_{self._count}.wav"
        text_path.write_text(text, encoding="utf-8", errors="replace")
        try:
            proc = self._ensure_helper()
            req = json.dumps({
                "text": str(text_path),
                "wav": str(wav_path),
                "mode": self._spec.mode,
                "language": self._spec.language_name,
                "instruct": self._spec.instruct,
                "speaker": self._spec.speaker,
            }) + "\n"
            assert proc.stdin is not None
            proc.stdin.write(req.encode("utf-8"))
            proc.stdin.flush()
            reply = self._readline(proc, _SPEAK_TIMEOUT_S)
            if reply != "OK":
                detail = reply[4:] if reply.startswith("ERR ") else reply
                raise Qwen3Error(f"Qwen3-TTS could not synthesize this text: {detail}")
            if self._cancelled:
                raise Qwen3Cancelled("cancelled")
            if not wav_path.exists():
                raise Qwen3Error("Qwen3-TTS produced no audio output")
            pcm = _read_wav_24k(wav_path)
            return time_stretch_pcm(pcm, SAMPLE_RATE, rate_to_speed(rate))
        finally:
            for p in (text_path, wav_path):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    def cancel(self) -> None:
        self._cancelled = True
        self._kill(wait=False)

    def close(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        self._kill(wait=True)
        with self._lock:
            killed, self._killed = self._killed, []
        for k in killed:
            try:
                k.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _kill(self, wait: bool = True) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            if not wait:
                with self._lock:
                    self._killed.append(proc)
                return
            try:
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> "Qwen3Synthesizer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


import os  # noqa: E402
