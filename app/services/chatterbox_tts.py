"""
Expressive Offline Narration (Chatterbox TTS).

Chatterbox TTS (Apache-2.0, Resemble AI) produces expressive, human-like
narration with controllable emotional intensity (``exaggeration``) and
optional zero-shot reference audio prompts.

Execution model
---------------
Runs inside an isolated Python environment under
``AppPaths().data_dir / "engines" / "chatterbox"`` managed by ``engine_env.py``:
  - **macOS Apple Silicon**: ``mlx-audio`` (4-bit Metal-accelerated model)
  - **Windows / Linux / Intel Mac**: ``chatterbox-tts`` + PyTorch (prefers
    Python 3.11 so legacy numpy pins never hit Python 3.12's removed distutils,
    and patches ``torch.load`` with ``map_location`` so CPU/MPS machines load
    CUDA-serialized checkpoints safely).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.services import engine_env, system_tts
from app.services.audio_dsp import rate_to_speed, time_stretch_pcm

logger = logging.getLogger(__name__)

ENGINE_ID = "chatterbox"
CHATTERBOX_PREFIX = "chatterbox:"
SAMPLE_RATE = 24_000
DEFAULT_VOICE = "narrator"

ESTIMATED_INSTALL_BYTES = 1_400_000_000 if engine_env.is_apple_silicon() else 3_400_000_000
MLX_MODEL = "mlx-community/Chatterbox-TTS-4bit"

_SPEAK_TIMEOUT_S = 300
_LOAD_TIMEOUT_S = 600
_TEMP_PREFIX = "setuptts_cbox_"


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


@dataclass(frozen=True)
class ChatterboxVoiceSpec:
    key: str
    name: str
    exaggeration: float
    description: str
    locale: str = "en-US"
    gender: str = ""

    engine = ENGINE_ID

    @property
    def short_name(self) -> str:
        return CHATTERBOX_PREFIX + self.key

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def language(self) -> str:
        return "English (United States)"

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
        return f"{self.description} (expressiveness {self.exaggeration:.2f})"


VOICES: dict[str, ChatterboxVoiceSpec] = {
    "narrator": ChatterboxVoiceSpec(
        key="narrator",
        name="Narrator",
        exaggeration=0.45,
        description="Balanced, natural audiobook narration",
    ),
    "expressive": ChatterboxVoiceSpec(
        key="expressive",
        name="Expressive Storyteller",
        exaggeration=0.75,
        description="Dramatic, emotive human-like storytelling",
    ),
    "calm": ChatterboxVoiceSpec(
        key="calm",
        name="Calm Reader",
        exaggeration=0.25,
        description="Steady, measured non-fiction reading",
    ),
}


class ChatterboxError(RuntimeError):
    pass


class ChatterboxCancelled(ChatterboxError):
    pass


def is_chatterbox_voice(short_name: str | None) -> bool:
    return bool(short_name) and short_name.startswith(CHATTERBOX_PREFIX)


def is_installed() -> bool:
    return engine_env.engine_installed(ENGINE_ID)


def backend_kind() -> str:
    meta = engine_env.load_install_metadata(ENGINE_ID)
    if meta and meta.get("backend") in ("mlx", "torch"):
        return str(meta["backend"])
    return "mlx" if engine_env.is_apple_silicon() else "torch"


def catalog() -> list[ChatterboxVoiceSpec]:
    return list(VOICES.values())


def installed_keys() -> set[str]:
    return set(VOICES) if is_installed() else set()


def display_name(key: str) -> str:
    spec = VOICES.get(key)
    return spec.name if spec is not None else (key.replace("_", " ").title() or key)


def locale_for(key: str) -> str:
    spec = VOICES.get(key)
    return spec.locale if spec is not None else "en-US"


def list_chatterbox_voices() -> list[dict]:
    """Installed Chatterbox TTS voices as edge-style dicts (``Source='chatterbox'``)."""
    if not is_installed():
        return []
    return [
        {
            "ShortName": spec.short_name,
            "FriendlyName": f"{spec.name} (Chatterbox TTS) - {spec.locale}",
            "Locale": spec.locale,
            "Gender": spec.gender,
            "Source": ENGINE_ID,
        }
        for spec in catalog()
    ]


# ══════════════════════════════════════════════════════════════════════ #
#  Installation                                                          #
# ══════════════════════════════════════════════════════════════════════ #

def install_engine(
    *,
    progress: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    prefetch_models: bool = True,
) -> None:
    """Install Chatterbox TTS into its isolated venv and verify imports."""
    def report(pct: int, text: str) -> None:
        if progress:
            progress(pct, text)

    engine_env.check_free_disk_space(engine_env.engines_root(), ESTIMATED_INSTALL_BYTES)
    use_mlx = engine_env.is_apple_silicon()
    backend = "mlx" if use_mlx else "torch"

    report(5, "Checking Python runtime…")
    # Prefer Python 3.11 on non-MLX platforms so chatterbox-tts's transitive
    # wheels resolve cleanly without Python 3.12 distutils errors.
    py, host = engine_env.create_isolated_venv(
        ENGINE_ID,
        prefer_311=not use_mlx,
        cancelled=cancelled,
        on_line=lambda ln: report(12, f"Environment: {ln[:90]}"),
    )

    if use_mlx:
        report(20, "Installing Chatterbox TTS Apple Silicon runtime (mlx-audio)…")
        engine_env.pip_install_in_venv(
            ENGINE_ID,
            ["mlx-audio>=0.2.0", "huggingface_hub>=0.24", "numpy", "soundfile"],
            host=host,
            cancelled=cancelled,
            on_line=lambda ln: report(48, ln[:95]),
        )
        verify_code = "import mlx_audio, huggingface_hub, numpy; print('OK')"
    else:
        report(16, "Preparing build tools…")
        engine_env.pip_install_in_venv(
            ENGINE_ID,
            ["setuptools", "wheel"],
            host=host,
            cancelled=cancelled,
            on_line=lambda ln: report(20, ln[:95]),
        )
        has_nvidia = False
        if sys.platform == "win32":
            try:
                from app.services import gpu_accel
                has_nvidia = bool(gpu_accel.detect_gpus())
            except Exception:  # noqa: BLE001
                has_nvidia = False
        if has_nvidia:
            report(24, "Installing PyTorch with NVIDIA CUDA support…")
            engine_env.pip_install_in_venv(
                ENGINE_ID,
                ["torch", "torchaudio"],
                extra_index_url="https://download.pytorch.org/whl/cu124",
                host=host,
                cancelled=cancelled,
                on_line=lambda ln: report(42, ln[:95]),
            )
        else:
            report(24, "Installing PyTorch runtime…")
            engine_env.pip_install_in_venv(
                ENGINE_ID,
                ["torch", "torchaudio"],
                host=host,
                cancelled=cancelled,
                on_line=lambda ln: report(42, ln[:95]),
            )
        report(48, "Installing Chatterbox TTS package…")
        engine_env.pip_install_in_venv(
            ENGINE_ID,
            ["chatterbox-tts", "huggingface_hub>=0.24"],
            host=host,
            cancelled=cancelled,
            on_line=lambda ln: report(65, ln[:95]),
        )
        verify_code = "import torch; from chatterbox.tts import ChatterboxTTS; print('OK')"

    report(72, "Verifying Chatterbox TTS runtime…")
    engine_env.run_cancellable_command(
        [str(py), "-c", verify_code],
        env=engine_env.engine_subprocess_env(ENGINE_ID),
        cancelled=cancelled,
        timeout_s=120,
    )

    if prefetch_models:
        report(78, "Downloading Chatterbox TTS model weights…")
        if use_mlx:
            dl_code = (
                "from huggingface_hub import snapshot_download; "
                f"snapshot_download({MLX_MODEL!r}); print('DOWNLOADED')"
            )
        else:
            dl_code = (
                "from huggingface_hub import snapshot_download; "
                "snapshot_download('ResembleAI/chatterbox'); print('DOWNLOADED')"
            )
        engine_env.run_cancellable_command(
            [str(py), "-c", dl_code],
            env=engine_env.engine_subprocess_env(ENGINE_ID),
            cancelled=cancelled,
            on_line=lambda ln: report(88, f"Chatterbox: {ln[:80]}"),
            timeout_s=3600,
        )

    engine_env.write_complete_marker(ENGINE_ID, {
        "engine": ENGINE_ID,
        "backend": backend,
        "model": MLX_MODEL if use_mlx else "ResembleAI/chatterbox",
    })
    report(100, "Chatterbox TTS is installed and ready.")


# ══════════════════════════════════════════════════════════════════════ #
#  Persistent Subprocess Synthesizer                                     #
# ══════════════════════════════════════════════════════════════════════ #

_CHATTERBOX_HELPER_SCRIPT = r"""
import json
import sys
import wave
import numpy as np

BACKEND = sys.argv[1]
MODEL_ID = sys.argv[2]
_MODEL = None

def _get_mlx():
    global _MODEL
    if _MODEL is None:
        from mlx_audio.tts.utils import load_model
        _MODEL = load_model(MODEL_ID)
    return _MODEL

def _get_torch():
    global _MODEL
    if _MODEL is None:
        import torch
        from chatterbox.tts import ChatterboxTTS
        if torch.cuda.is_available():
            device = "cuda"
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            device = "mps"
        else:
            device = "cpu"
        if device != "cuda":
            orig_load = torch.load
            target = torch.device(device)
            def _safe_load(*args, **kwargs):
                kwargs.setdefault("map_location", target)
                return orig_load(*args, **kwargs)
            torch.load = _safe_load
        _MODEL = ChatterboxTTS.from_pretrained(device=device)
    return _MODEL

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
    exaggeration = float(req.get("exaggeration", 0.45))

    if BACKEND == "mlx":
        model = _get_mlx()
        parts = []
        sr = 24000
        for item in model.generate(text=text, exaggeration=exaggeration):
            chunk = getattr(item, "audio", item)
            sr = int(getattr(item, "sample_rate", sr) or sr)
            parts.append(np.asarray(chunk, dtype=np.float32).reshape(-1))
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        _write_wav(req["wav"], audio, sr)
    else:
        model = _get_torch()
        wav = model.generate(text, exaggeration=exaggeration)
        if hasattr(wav, "detach"):
            wav = wav.squeeze().detach().cpu().numpy()
        sr = int(getattr(model, "sr", 24000) or 24000)
        _write_wav(req["wav"], np.asarray(wav, dtype=np.float32), sr)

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
        raise ChatterboxError(f"Unexpected sample width {width} from Chatterbox TTS")
    if channels == 2:
        import array
        a = array.array("h", frames)
        frames = array.array("h", ((a[i] + a[i + 1]) // 2 for i in range(0, len(a), 2))).tobytes()
    elif channels != 1:
        raise ChatterboxError(f"Unexpected channel count {channels} from Chatterbox TTS")
    if rate != SAMPLE_RATE:
        frames = system_tts._resample(frames, rate, SAMPLE_RATE)
    return frames


class ChatterboxSynthesizer:
    """Same interface as PiperSynthesizer / KokoroSynthesizer."""

    sample_rate = SAMPLE_RATE

    def __init__(self, short_name: str) -> None:
        if not is_chatterbox_voice(short_name):
            raise ValueError(f"Not a Chatterbox TTS voice: {short_name}")
        key = short_name[len(CHATTERBOX_PREFIX):]
        self.key = key
        spec = VOICES.get(key)
        if spec is None:
            raise ChatterboxError(
                f"The Chatterbox voice “{display_name(key)}” was not found."
            )
        if not is_installed():
            raise ChatterboxError(
                f"Chatterbox TTS is not installed on this {engine_env.platform_noun()} yet. "
                "Install it from Get Voices ▸ TTS Engines."
            )
        self._spec = spec
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._cancelled = False
        self._killed: list[subprocess.Popen] = []
        self._tmpdir = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX))
        self._helper_path = self._tmpdir / "helper.py"
        self._helper_path.write_text(_CHATTERBOX_HELPER_SCRIPT, encoding="utf-8")
        self._count = 0

    def _ensure_helper(self) -> subprocess.Popen:
        with self._lock:
            if self._cancelled:
                raise ChatterboxCancelled("cancelled")
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            meta = engine_env.load_install_metadata(ENGINE_ID) or {}
            backend = str(meta.get("backend") or backend_kind())
            model_id = str(meta.get("model") or (MLX_MODEL if backend == "mlx" else "ResembleAI/chatterbox"))
            env = os.environ.copy()
            env.update(engine_env.engine_subprocess_env(ENGINE_ID))
            proc = subprocess.Popen(
                [str(engine_env.venv_python(ENGINE_ID)), "-u", str(self._helper_path),
                 backend, model_id],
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
            raise ChatterboxError(f"Chatterbox TTS helper failed to start: {line!r}")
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
                raise ChatterboxCancelled("cancelled")
            raise ChatterboxError("Chatterbox TTS timed out while generating audio")
        if self._cancelled:
            raise ChatterboxCancelled("cancelled")
        if not result or not result[0]:
            raise ChatterboxError("Chatterbox TTS helper exited unexpectedly")
        return result[0].decode("utf-8", "replace").strip()

    def synthesize(self, text: str, rate: str) -> bytes:
        if self._cancelled:
            raise ChatterboxCancelled("cancelled")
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
                "exaggeration": self._spec.exaggeration,
            }) + "\n"
            assert proc.stdin is not None
            proc.stdin.write(req.encode("utf-8"))
            proc.stdin.flush()
            reply = self._readline(proc, _SPEAK_TIMEOUT_S)
            if reply != "OK":
                detail = reply[4:] if reply.startswith("ERR ") else reply
                raise ChatterboxError(f"Chatterbox TTS could not synthesize this text: {detail}")
            if self._cancelled:
                raise ChatterboxCancelled("cancelled")
            if not wav_path.exists():
                raise ChatterboxError("Chatterbox TTS produced no audio output")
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

    def __enter__(self) -> "ChatterboxSynthesizer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
