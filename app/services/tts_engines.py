"""
Unified registry of SetupTTS speech engines and their live availability on
macOS and Windows PCs.

Covers the full engine lineup:
  - Kokoro-82M            Offline: Yes   Fast, lightweight audio generation
  - Qwen3-TTS             Offline: Yes   Designing a custom Cortana-like voice
  - Chatterbox TTS        Offline: Yes   Expressive, human-like narration
  - Apple Premium Voices  Offline: Yes   Native macOS integration
  - Microsoft Edge TTS    Offline: No    Microsoft's natural neural voices
  - Piper                 Offline: Yes   Compact multilingual neural voices
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from app.services import chatterbox_tts, engine_env, kokoro_tts, piper_tts, qwen3_tts, system_tts


@dataclass(frozen=True)
class EngineOverview:
    id: str
    name: str
    offline: bool
    best_for: str
    supported_on_this_os: bool
    installed: bool
    runtime_ready: bool
    status_text: str
    size_text: str
    can_install_in_gui: bool
    can_remove_in_gui: bool


def _size_str(n_bytes: int) -> str:
    if n_bytes <= 0:
        return "Built in"
    if n_bytes >= 1_000_000_000:
        return f"~{n_bytes / 1e9:.1f} GB"
    return f"~{n_bytes / 1e6:.0f} MB"


def engine_overviews() -> list[EngineOverview]:
    """Live status of every TTS engine supported by SetupTTS."""
    noun = engine_env.platform_noun()

    # 1. Kokoro-82M
    kokoro_rt = kokoro_tts.kokoro_available()
    kokoro_voices = kokoro_tts.installed_keys() if kokoro_rt else set()
    kokoro_ready = kokoro_rt and bool(kokoro_voices)
    if kokoro_ready:
        n = len(kokoro_voices)
        kokoro_status = f"Installed ({n} voice{'s' if n != 1 else ''} ready)"
    elif not kokoro_rt:
        kokoro_status = f"Runtime & model not installed on this {noun}"
    else:
        kokoro_status = f"Not installed on this {noun} yet"

    # 2. Qwen3-TTS
    qwen_ready = qwen3_tts.is_installed()
    n_custom = len(qwen3_tts.load_custom_voices())
    if qwen_ready:
        used = engine_env.engine_disk_bytes(qwen3_tts.ENGINE_ID)
        extra = f" · {n_custom} custom" if n_custom else " · Cortana ready"
        qwen_status = f"Installed ({qwen3_tts.backend_kind().upper()}{extra})"
        qwen_size = _size_str(used) if used else _size_str(qwen3_tts.ESTIMATED_INSTALL_BYTES)
    else:
        qwen_status = f"Not installed on this {noun} yet"
        qwen_size = _size_str(qwen3_tts.ESTIMATED_INSTALL_BYTES)

    # 3. Chatterbox TTS
    cbox_ready = chatterbox_tts.is_installed()
    if cbox_ready:
        used = engine_env.engine_disk_bytes(chatterbox_tts.ENGINE_ID)
        cbox_status = f"Installed ({chatterbox_tts.backend_kind().upper()} · 3 styles)"
        cbox_size = _size_str(used) if used else _size_str(chatterbox_tts.ESTIMATED_INSTALL_BYTES)
    else:
        cbox_status = f"Not installed on this {noun} yet"
        cbox_size = _size_str(chatterbox_tts.ESTIMATED_INSTALL_BYTES)

    # 4. Apple Premium Voices
    is_mac = sys.platform == "darwin"
    if is_mac:
        premium = system_tts.apple_premium_voices()
        apple_ready = bool(premium)
        if apple_ready:
            apple_status = f"Installed ({len(premium)} Enhanced/Premium voice{'s' if len(premium) != 1 else ''})"
        else:
            apple_status = "Standard voices active — download Premium in System Settings"
        apple_size = "Managed by macOS"
    else:
        apple_ready = False
        apple_status = "macOS only (Windows built-in SAPI / OneCore voices are active)"
        apple_size = "macOS only"

    # 5. Microsoft Edge TTS
    edge_status = "Built in (300+ neural voices · requires internet)"

    return [
        EngineOverview(
            id="kokoro",
            name="Kokoro-82M",
            offline=True,
            best_for="Fast, lightweight audio generation",
            supported_on_this_os=True,
            installed=kokoro_ready,
            runtime_ready=kokoro_rt,
            status_text=kokoro_status,
            size_text=_size_str(kokoro_tts.MODEL_SIZE + kokoro_tts.VOICE_SIZE),
            can_install_in_gui=not kokoro_ready,
            can_remove_in_gui=False,  # per-voice removal in Get Voices
        ),
        EngineOverview(
            id="qwen3",
            name="Qwen3-TTS",
            offline=True,
            best_for="Designing a custom Cortana-like voice",
            supported_on_this_os=True,
            installed=qwen_ready,
            runtime_ready=qwen_ready,
            status_text=qwen_status,
            size_text=qwen_size,
            can_install_in_gui=not qwen_ready,
            can_remove_in_gui=qwen_ready,
        ),
        EngineOverview(
            id="chatterbox",
            name="Chatterbox TTS",
            offline=True,
            best_for="Expressive, human-like narration",
            supported_on_this_os=True,
            installed=cbox_ready,
            runtime_ready=cbox_ready,
            status_text=cbox_status,
            size_text=cbox_size,
            can_install_in_gui=not cbox_ready,
            can_remove_in_gui=cbox_ready,
        ),
        EngineOverview(
            id="apple_premium",
            name="Apple Premium Voices",
            offline=True,
            best_for="Native macOS integration",
            supported_on_this_os=is_mac,
            installed=apple_ready,
            runtime_ready=is_mac,
            status_text=apple_status,
            size_text=apple_size,
            can_install_in_gui=is_mac,
            can_remove_in_gui=False,
        ),
        EngineOverview(
            id="online",
            name="Microsoft Edge TTS",
            offline=False,
            best_for="Microsoft's natural neural voices",
            supported_on_this_os=True,
            installed=True,
            runtime_ready=True,
            status_text=edge_status,
            size_text="Online",
            can_install_in_gui=False,
            can_remove_in_gui=False,
        ),
    ]


def missing_engine_for_voice(short_name: str | None) -> str | None:
    """
    If *short_name* belongs to a local engine that is not yet installed on this
    Mac or PC (or whose voice file is missing), return its engine ID
    (``'kokoro'``, ``'qwen3'``, or ``'chatterbox'``); otherwise ``None``.
    """
    if not short_name:
        return None
    if kokoro_tts.is_kokoro_voice(short_name):
        if not kokoro_tts.voice_installed(short_name):
            return "kokoro"
        return None
    if qwen3_tts.is_qwen3_voice(short_name):
        return None if qwen3_tts.is_installed() else "qwen3"
    if chatterbox_tts.is_chatterbox_voice(short_name):
        return None if chatterbox_tts.is_installed() else "chatterbox"
    return None


def engine_for_search_query(query: str) -> str | None:
    """
    When a user searches the voice picker for an uninstalled engine by name
    ('kokoro', 'qwen', 'cortana', 'chatterbox', 'apple premium'), return the
    engine ID to offer one-click GUI installation.
    """
    q = (query or "").strip().lower()
    if not q:
        return None
    if any(tok in q for tok in ("kokoro", "af_heart", "offline hd")) and not kokoro_tts.is_installed():
        return "kokoro"
    if any(tok in q for tok in ("qwen", "cortana", "voice design")) and not qwen3_tts.is_installed():
        return "qwen3"
    if "chatterbox" in q and not chatterbox_tts.is_installed():
        return "chatterbox"
    if (
        sys.platform == "darwin"
        and any(tok in q for tok in ("premium", "apple premium", "enhanced"))
        and not system_tts.has_apple_premium_voices()
    ):
        return "apple_premium"
    return None


def piper_summary() -> str:
    n = len(piper_tts.installed_keys()) if piper_tts.piper_available() else 0
    return f"{n} voice{'s' if n != 1 else ''} installed"
