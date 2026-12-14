"""
Isolated Python environments for optional heavy local TTS engines
(Qwen3-TTS and Chatterbox TTS), plus runtime repair for Kokoro-82M when
SetupTTS is launched from source without offline speech packages.

Why isolated environments?
--------------------------
SetupTTS ships a compact, pinned core (PySide6 + edge-tts + onnxruntime +
piper-tts + numpy 2.x).  Heavy generative TTS models such as Qwen3-TTS and
Chatterbox TTS pull in multi-gigabyte ML stacks (``mlx-audio`` on Apple
Silicon Macs, or ``torch`` + ``transformers`` on Windows/Linux PCs) whose
transitive pins (for example ``chatterbox-tts``'s ``numpy<1.26``) would
conflict with SetupTTS's own environment if installed in-process.

Each optional engine therefore gets its own directory under
``AppPaths().data_dir / "engines" / <engine_id>``:

    engines/<engine_id>/
        venv/            isolated Python virtual environment
        models/          HF_HOME cache (removed cleanly with the engine)
        .complete.json   written atomically only after import verification

Synthesis runs in a persistent helper subprocess launched from that venv
(mirroring ``system_tts.SystemSynthesizer``), so model weights never bloat
the GUI process and cancellation is immediate on both Windows and macOS.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.utils.file_ops import replace_with_retry
from app.utils.paths import AppPaths

logger = logging.getLogger(__name__)

COMPLETE_MARKER = ".complete.json"
FORMAT_VERSION = 1


class EngineInstallCancelled(RuntimeError):
    """Raised when the user cancels an engine installation from the GUI."""


class EngineInstallError(RuntimeError):
    """Plain-language installation error suitable for showing in the GUI."""


@dataclass(frozen=True)
class HostPython:
    """A usable Python interpreter or ``uv`` binary on this computer."""

    executable: str
    version: tuple[int, int]
    via_uv: bool = False


def is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64")


def platform_noun() -> str:
    """'Mac' on macOS, 'PC' on Windows and Linux — for natural dialog copy."""
    return "Mac" if sys.platform == "darwin" else "PC"


def engines_root() -> Path:
    d = AppPaths().data_dir / "engines"
    d.mkdir(parents=True, exist_ok=True)
    return d


def engine_dir(engine_id: str) -> Path:
    return engines_root() / engine_id


def venv_dir(engine_id: str) -> Path:
    return engine_dir(engine_id) / "venv"


def models_dir(engine_id: str) -> Path:
    d = engine_dir(engine_id) / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def venv_python(engine_id: str) -> Path:
    vdir = venv_dir(engine_id)
    if sys.platform == "win32":
        return vdir / "Scripts" / "python.exe"
    return vdir / "bin" / "python"


def marker_file(engine_id: str) -> Path:
    return engine_dir(engine_id) / COMPLETE_MARKER


def load_install_metadata(engine_id: str) -> dict | None:
    marker = marker_file(engine_id)
    if not marker.exists() or not venv_python(engine_id).exists():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != FORMAT_VERSION:
        return None
    return data


def engine_installed(engine_id: str) -> bool:
    return load_install_metadata(engine_id) is not None


def engine_disk_bytes(engine_id: str) -> int:
    root = engine_dir(engine_id)
    if not root.exists():
        return 0
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def remove_engine(engine_id: str) -> bool:
    """Remove an installed engine's venv and cached models.  Returns True if removed."""
    root = engine_dir(engine_id)
    if not root.exists():
        return False
    marker = marker_file(engine_id)
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        pass
    shutil.rmtree(root, ignore_errors=False)
    return not root.exists()


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def find_uv() -> str | None:
    """Locate ``uv`` if installed on this Mac or PC."""
    found = shutil.which("uv")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
        home / ".cargo" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
    ]
    if sys.platform == "darwin":
        candidates.extend([
            Path("/opt/homebrew/bin/uv"),
            Path("/usr/local/bin/uv"),
        ])
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            winget = Path(local_app) / "Microsoft" / "WinGet" / "Links" / "uv.exe"
            candidates.append(winget)
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _is_windows_store_stub(path: str) -> bool:
    norm = path.replace("/", "\\").lower()
    return "\\microsoft\\windowsapps\\" in norm


def _is_unconfigured_macos_clt_stub(path: str) -> bool:
    """
    ``/usr/bin/python3`` on a Mac without Xcode Command Line Tools pops up an
    Apple system installer dialog instead of running Python.  Never trigger it.
    """
    if sys.platform != "darwin" or os.path.realpath(path) != "/usr/bin/python3":
        return False
    try:
        proc = subprocess.run(
            ["xcode-select", "-p"],
            capture_output=True,
            timeout=3,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode != 0
    except OSError:
        return True


def _probe_python(cmd: list[str]) -> tuple[str, tuple[int, int]] | None:
    try:
        proc = subprocess.run(
            [*cmd, "-c",
             "import sys; print(sys.executable); "
             "print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
            capture_output=True,
            text=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
            creationflags=_no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    exe = lines[0]
    if _is_windows_store_stub(exe):
        return None
    try:
        major_s, minor_s = lines[1].split(".", 1)
        ver = (int(major_s), int(minor_s))
    except ValueError:
        return None
    return exe, ver


def find_host_python(*, prefer_311: bool = False) -> HostPython | None:
    """
    Find a working Python 3.10–3.12 interpreter (or ``uv``) on this computer.

    Safe inside a frozen PyInstaller bundle (where ``sys.executable`` is the
    packaged app itself rather than a Python interpreter).
    """
    uv = find_uv()
    if uv:
        target = (3, 11) if prefer_311 else (3, 12)
        return HostPython(executable=uv, version=target, via_uv=True)

    commands: list[list[str]] = []
    if not getattr(sys, "frozen", False):
        base = Path(sys.base_prefix)
        base_py = (base / "python.exe") if sys.platform == "win32" else (base / "bin" / "python3")
        if base_py.exists():
            commands.append([str(base_py)])
        commands.append([sys.executable])

    minors = ("11", "12", "10") if prefer_311 else ("12", "11", "10")
    if sys.platform == "win32":
        py_launcher = shutil.which("py")
        if py_launcher:
            for m in minors:
                commands.append([py_launcher, f"-3.{m}"])
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        for root in filter(None, [local_app and str(Path(local_app) / "Programs" / "Python"),
                                  str(Path(prog_files) / "Python")]):
            for m in minors:
                cand = Path(root) / f"Python3{m}" / "python.exe"
                if cand.is_file():
                    commands.append([str(cand)])
        for name in (*(f"python3.{m}" for m in minors), "python", "python3"):
            found = shutil.which(name)
            if found and not _is_windows_store_stub(found):
                commands.append([found])
    else:
        prefixes = ["/opt/homebrew/bin", "/usr/local/bin"]
        for m in minors:
            for prefix in prefixes:
                cand = Path(prefix) / f"python3.{m}"
                if cand.is_file():
                    commands.append([str(cand)])
            found = shutil.which(f"python3.{m}")
            if found:
                commands.append([found])
        found3 = shutil.which("python3")
        if found3 and not _is_unconfigured_macos_clt_stub(found3):
            commands.append([found3])

    best: HostPython | None = None
    seen: set[str] = set()
    for cmd in commands:
        key = " ".join(cmd)
        if key in seen:
            continue
        seen.add(key)
        probed = _probe_python(cmd)
        if probed is None:
            continue
        exe, ver = probed
        if not ((3, 10) <= ver <= (3, 12)):
            continue
        candidate = HostPython(executable=exe, version=ver, via_uv=False)
        if prefer_311 and ver == (3, 11):
            return candidate
        if not prefer_311 and ver == (3, 12):
            return candidate
        if best is None:
            best = candidate
    return best


def check_free_disk_space(target_dir: Path, required_bytes: int) -> None:
    """Raise EngineInstallError if *target_dir*'s volume lacks *required_bytes*."""
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return
    if free < required_bytes:
        raise EngineInstallError(
            f"Not enough free disk space on this {platform_noun()}: "
            f"about {required_bytes / 1e9:.1f} GB is needed, "
            f"but only {free / 1e9:.1f} GB is available."
        )


def run_cancellable_command(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_line: Callable[[str], None] | None = None,
    timeout_s: float = 1800.0,
) -> None:
    """
    Run *cmd* quietly (no console window on Windows), forwarding output lines
    to *on_line* and terminating promptly if *cancelled()* becomes True.
    """
    if cancelled and cancelled():
        raise EngineInstallCancelled("cancelled")

    run_env = os.environ.copy()
    run_env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    run_env.setdefault("PIP_NO_INPUT", "1")
    run_env.setdefault("PYTHONUTF8", "1")
    if env:
        run_env.update(env)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=run_env,
        creationflags=_no_window(),
    )

    tail: list[str] = []
    tail_lock = threading.Lock()

    def _reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            with tail_lock:
                tail.append(line)
                if len(tail) > 25:
                    tail.pop(0)
            if on_line:
                try:
                    on_line(line)
                except Exception:  # noqa: BLE001
                    pass

    reader = threading.Thread(target=_reader, name="engine-install-log", daemon=True)
    reader.start()

    started = time.monotonic()
    try:
        while proc.poll() is None:
            if cancelled and cancelled():
                _terminate_tree(proc)
                raise EngineInstallCancelled("cancelled")
            if time.monotonic() - started > timeout_s:
                _terminate_tree(proc)
                raise EngineInstallError(
                    "The installation took too long and was stopped. "
                    "Check your internet connection and try again."
                )
            time.sleep(0.15)
    finally:
        if proc.poll() is None:
            _terminate_tree(proc)
        reader.join(timeout=2.0)

    if cancelled and cancelled():
        raise EngineInstallCancelled("cancelled")

    if proc.returncode != 0:
        with tail_lock:
            excerpt = "\n".join(tail[-8:])
        raise EngineInstallError(
            f"Installation step failed (exit {proc.returncode})."
            + (f"\n\nDetails:\n{excerpt}" if excerpt else "")
        )


def _terminate_tree(proc: subprocess.Popen) -> None:
    pid = proc.pid
    if sys.platform == "win32" and pid:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                creationflags=_no_window(),
            )
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        pass


def create_isolated_venv(
    engine_id: str,
    *,
    prefer_311: bool = False,
    cancelled: Callable[[], bool] | None = None,
    on_line: Callable[[str], None] | None = None,
) -> tuple[Path, HostPython]:
    """Create (or recreate) the engine's isolated venv and return its python path."""
    host = find_host_python(prefer_311=prefer_311)
    if host is None:
        raise EngineInstallError(
            f"Python 3.11 or 3.12 was not found on this {platform_noun()}.\n\n"
            "Install Python 3.11 or 3.12 from python.org (or install uv), then "
            "click Install again. Kokoro-82M does not need Python installed "
            "separately and works immediately."
        )

    vdir = venv_dir(engine_id)
    marker_file(engine_id).unlink(missing_ok=True)
    if vdir.exists() and not venv_python(engine_id).exists():
        shutil.rmtree(vdir, ignore_errors=True)

    if not venv_python(engine_id).exists():
        vdir.parent.mkdir(parents=True, exist_ok=True)
        if host.via_uv:
            py_ver = "3.11" if prefer_311 else "3.12"
            cmd = [host.executable, "venv", "--seed", "--python", py_ver, str(vdir)]
        else:
            cmd = [host.executable, "-m", "venv", str(vdir)]
        run_cancellable_command(cmd, cancelled=cancelled, on_line=on_line, timeout_s=300)

    py = venv_python(engine_id)
    if not py.exists():
        raise EngineInstallError("The isolated Python environment could not be created.")
    return py, host


def pip_install_in_venv(
    engine_id: str,
    packages: list[str],
    *,
    extra_index_url: str | None = None,
    host: HostPython | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """Install *packages* into *engine_id*'s isolated venv."""
    py = venv_python(engine_id)
    uv = host.executable if (host and host.via_uv) else find_uv()
    if uv:
        cmd = [uv, "pip", "install", "--python", str(py), *packages]
    else:
        cmd = [str(py), "-m", "pip", "install", "--upgrade", *packages]
    if extra_index_url:
        cmd.extend(["--extra-index-url", extra_index_url])
    run_cancellable_command(
        cmd,
        env=engine_subprocess_env(engine_id),
        cancelled=cancelled,
        on_line=on_line,
        timeout_s=2400,
    )


def engine_subprocess_env(engine_id: str) -> dict[str, str]:
    """Environment variables confining Hugging Face / Torch caches to the engine dir."""
    mdir = str(models_dir(engine_id))
    env = {
        "HF_HOME": mdir,
        "HUGGINGFACE_HUB_CACHE": str(Path(mdir) / "hub"),
        "TORCH_HOME": str(Path(mdir) / "torch"),
        "HF_HUB_DISABLE_SYMLINKS_WARNING": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "TOKENIZERS_PARALLELISM": "false",
        "PYTHONUTF8": "1",
    }
    try:
        import certifi
        env.setdefault("SSL_CERT_FILE", certifi.where())
        env.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
    except Exception:  # noqa: BLE001
        pass
    return env


def write_complete_marker(engine_id: str, metadata: dict) -> None:
    marker = marker_file(engine_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(metadata, format=FORMAT_VERSION, installed_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    tmp = marker.with_name(marker.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    replace_with_retry(tmp, marker)


def install_kokoro_python_runtime(
    *,
    cancelled: Callable[[], bool] | None = None,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """
    When SetupTTS is run from source in a bare Python venv lacking
    ``piper-tts`` or ``onnxruntime``, install them directly from the GUI.
    """
    if getattr(sys, "frozen", False):
        raise EngineInstallError(
            "The offline speech runtime is missing from this application bundle. "
            "Please download a fresh copy of SetupTTS."
        )
    packages = [
        "piper-tts>=1.8,<2",
        "onnxruntime>=1.20,<2",
        "numpy>=2.0,<3",
        "lameenc>=1.8,<2",
    ]
    uv = find_uv()
    if uv:
        cmd = [uv, "pip", "install", "--python", sys.executable, *packages]
    else:
        cmd = [sys.executable, "-m", "pip", "install", *packages]
    run_cancellable_command(cmd, cancelled=cancelled, on_line=on_line, timeout_s=900)
