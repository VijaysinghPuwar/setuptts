"""
Comprehensive tests for the multi-engine TTS architecture and GUI installers:
  - Unified engine registry (Kokoro-82M, Qwen3-TTS, Chatterbox TTS,
    Apple Premium Voices, Microsoft Edge TTS) across macOS and Windows PCs
  - Pitch-preserving WSOLA audio time-stretching (audio_dsp)
  - Isolated engine environment management, cancellation, and disk checks
  - Qwen3-TTS Voice Design (Cortana preset + custom voice designer + subprocess)
  - Chatterbox TTS expressive narration profiles + subprocess synthesizer
  - Apple Premium Voices AVSpeechSynthesisVoice metadata enrichment
  - Kokoro-82M GUI install popup (startup, search, preview/generate, missing
    Python runtime, checksum errors, cancellation) on both PC and Mac
  - Visual layout & clipping audit of all new dialogs under 1.0x–1.6x fonts
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from app.config.settings import AppSettings  # noqa: E402
from app.models.voice import Voice, persona_name  # noqa: E402
from app.services import (  # noqa: E402
    audio_dsp,
    chatterbox_tts,
    engine_env,
    kokoro_tts,
    local_tts,
    qwen3_tts,
    system_tts,
    tts_engines,
    tts_quality,
)
from app.utils.mp3_duration import mp3_duration_seconds  # noqa: E402
from app.utils.paths import AppPaths  # noqa: E402

pytest.importorskip("pytestqt")


# ------------------------------------------------------------------ #
# Helpers                                                             #
# ------------------------------------------------------------------ #

class _BytesResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        self.close()


def _serve_kokoro(monkeypatch, *, model_bytes: bytes = b"M" * 4096, key: str = "af_heart"):
    voice_bytes = np.random.default_rng(11).standard_normal(
        kokoro_tts._STYLE_ROWS * 256
    ).astype(np.float32).tobytes()
    files = {
        f"onnx/{kokoro_tts.MODEL_FILE}": model_bytes,
        f"voices/{key}.bin": voice_bytes,
    }

    def fake_open(url, timeout=30):
        rel = url.split(kokoro_tts.REVISION + "/", 1)[1].split("?", 1)[0]
        return _BytesResp(files[rel])

    monkeypatch.setattr(kokoro_tts.piper_tts, "_open", fake_open)
    monkeypatch.setattr(kokoro_tts, "MODEL_SIZE", len(model_bytes))
    monkeypatch.setattr(kokoro_tts, "MODEL_SHA256", hashlib.sha256(model_bytes).hexdigest())
    voices = dict(kokoro_tts.VOICES)
    voices[key] = (hashlib.sha256(voice_bytes).hexdigest(), voices[key][1])
    monkeypatch.setattr(kokoro_tts, "VOICES", voices)
    return model_bytes, voice_bytes


def _mark_engine_ready(engine_id: str, backend: str = "torch") -> None:
    """Populate a stand-in isolated venv using the current test Python executable."""
    vpy = engine_env.venv_python(engine_id)
    vpy.parent.mkdir(parents=True, exist_ok=True)
    if not vpy.exists():
        if sys.platform == "win32":
            import shutil
            shutil.copy2(sys.executable, vpy)
        else:
            vpy.symlink_to(sys.executable)
    engine_env.write_complete_marker(engine_id, {"engine": engine_id, "backend": backend})


# ------------------------------------------------------------------ #
# 1. Unified 5-engine registry (PC and Mac)                           #
# ------------------------------------------------------------------ #

def test_five_engines_match_specification_and_platform_copy(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(system_tts, "apple_premium_voices", lambda: [])
    overviews = tts_engines.engine_overviews()
    table = [(e.name, e.offline, e.best_for) for e in overviews]
    assert table == [
        ("Kokoro-82M", True, "Fast, lightweight audio generation"),
        ("Qwen3-TTS", True, "Designing a custom Cortana-like voice"),
        ("Chatterbox TTS", True, "Expressive, human-like narration"),
        ("Apple Premium Voices", True, "Native macOS integration"),
        ("Microsoft Edge TTS", False, "Microsoft's natural neural voices"),
    ]
    assert "this Mac" in overviews[0].status_text
    assert overviews[3].supported_on_this_os is True

    monkeypatch.setattr(sys, "platform", "win32")
    win_overviews = tts_engines.engine_overviews()
    assert "this PC" in win_overviews[0].status_text
    assert win_overviews[3].supported_on_this_os is False
    assert "macOS only" in win_overviews[3].status_text


def test_missing_engine_and_search_query_detection(monkeypatch):
    assert tts_engines.missing_engine_for_voice("kokoro:af_heart") == "kokoro"
    assert tts_engines.missing_engine_for_voice("qwen3:cortana") == "qwen3"
    assert tts_engines.missing_engine_for_voice("chatterbox:narrator") == "chatterbox"
    assert tts_engines.missing_engine_for_voice("en-US-AvaNeural") is None
    assert tts_engines.missing_engine_for_voice("system:Samantha") is None

    assert tts_engines.engine_for_search_query("kokoro") == "kokoro"
    assert tts_engines.engine_for_search_query("Cortana") == "qwen3"
    assert tts_engines.engine_for_search_query("qwen3") == "qwen3"
    assert tts_engines.engine_for_search_query("chatterbox") == "chatterbox"

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(system_tts, "has_apple_premium_voices", lambda: False)
    assert tts_engines.engine_for_search_query("apple premium") == "apple_premium"

    _mark_engine_ready("qwen3")
    assert tts_engines.missing_engine_for_voice("qwen3:cortana") is None
    assert tts_engines.engine_for_search_query("cortana") is None


# ------------------------------------------------------------------ #
# 2. Pitch-preserving WSOLA time-stretching                           #
# ------------------------------------------------------------------ #

@pytest.mark.parametrize("rate, expected_ratio", [
    ("+0%", 1.0),
    ("+50%", 1 / 1.5),
    ("+100%", 0.5),
    ("-25%", 1 / 0.75),
    ("-50%", 2.0),
])
def test_wsola_time_stretch_changes_duration_without_shifting_pitch(rate, expected_ratio):
    sr = 24_000
    t = np.arange(sr * 2) / sr
    # Harmonic speech-like voiced signal at 165 Hz fundamental.
    sig = (9000 * np.sin(2 * np.pi * 165 * t) + 4500 * np.sin(2 * np.pi * 330 * t)).astype("<i2")
    raw = sig.tobytes()

    speed = audio_dsp.rate_to_speed(rate)
    out = audio_dsp.time_stretch_pcm(raw, sr, speed)
    if rate == "+0%":
        assert out == raw
        return

    ratio = len(out) / len(raw)
    assert ratio == pytest.approx(expected_ratio, rel=0.08)

    y = np.frombuffer(out, dtype="<i2").astype(np.float64)
    freqs = np.fft.rfftfreq(y.size, 1 / sr)
    spectrum = np.abs(np.fft.rfft(y * np.hanning(y.size)))
    band = (freqs >= 80) & (freqs <= 260)
    f0 = freqs[band][int(np.argmax(spectrum[band]))]
    assert f0 == pytest.approx(165.0, abs=3.0)


def test_wsola_handles_tiny_odd_and_empty_inputs():
    assert audio_dsp.time_stretch_pcm(b"", 24_000, 1.4) == b""
    tiny = b"\x01\x02" * 20 + b"\x03"
    assert len(audio_dsp.time_stretch_pcm(tiny, 24_000, 1.4)) % 2 == 0
    assert audio_dsp.rate_to_speed("not-a-rate") == 1.0


# ------------------------------------------------------------------ #
# 3. Isolated engine environment manager                              #
# ------------------------------------------------------------------ #

def test_windows_store_stub_and_disk_space_guards(monkeypatch, tmp_path):
    assert engine_env._is_windows_store_stub(
        r"C:\Users\Alice\AppData\Local\Microsoft\WindowsApps\python.exe"
    )
    assert not engine_env._is_windows_store_stub(r"C:\Python312\python.exe")

    class LowDisk:
        total = 10_000_000_000
        used = 9_900_000_000
        free = 100_000_000

    monkeypatch.setattr(engine_env.shutil, "disk_usage", lambda _p: LowDisk())
    with pytest.raises(engine_env.EngineInstallError, match="Not enough free disk space"):
        engine_env.check_free_disk_space(tmp_path, 2_000_000_000)


def test_cancellable_command_stops_immediately():
    flag = {"stop": False}
    lines: list[str] = []
    threading.Timer(0.2, lambda: flag.update(stop=True)).start()
    t0 = time.monotonic()
    with pytest.raises(engine_env.EngineInstallCancelled):
        engine_env.run_cancellable_command(
            [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"],
            cancelled=lambda: flag["stop"],
            on_line=lines.append,
        )
    assert time.monotonic() - t0 < 3.0


def test_engine_marker_and_removal_lifecycle():
    assert not engine_env.engine_installed("qwen3")
    _mark_engine_ready("qwen3", backend="mlx")
    assert engine_env.engine_installed("qwen3")
    assert engine_env.engine_disk_bytes("qwen3") > 0
    assert engine_env.remove_engine("qwen3")
    assert not engine_env.engine_installed("qwen3")
    assert not engine_env.remove_engine("qwen3")


# ------------------------------------------------------------------ #
# 4. Qwen3-TTS & Chatterbox TTS routing + subprocess synthesizers     #
# ------------------------------------------------------------------ #

def test_qwen3_cortana_and_custom_voice_design_persistence():
    assert "cortana" in qwen3_tts.BUILTIN_VOICES
    cortana = qwen3_tts.BUILTIN_VOICES["cortana"]
    assert cortana.mode == "design" and "AI assistant" in cortana.instruct

    custom1 = qwen3_tts.add_custom_voice(
        "Cortana Halo",
        "Calm, futuristic AI companion with crisp mid-range female diction.",
        locale="en-US",
        gender="Female",
    )
    custom2 = qwen3_tts.add_custom_voice(
        "Cortana Halo",
        "Slightly deeper variant of the futuristic AI voice.",
        locale="en-GB",
        gender="Female",
    )
    assert custom1.key != custom2.key
    assert custom1.key in qwen3_tts.load_custom_voices()
    assert persona_name(custom1.short_name) == "Cortana Halo"
    assert tts_quality._voice_locale(custom2.short_name) == "en-GB"
    assert tts_quality._is_local_name(custom1.short_name)

    with pytest.raises(ValueError):
        qwen3_tts.add_custom_voice("", "Valid prompt description here")
    with pytest.raises(ValueError):
        qwen3_tts.add_custom_voice("Too Short", "tiny")

    assert qwen3_tts.remove_custom_voice(custom1.key)
    assert not qwen3_tts.remove_custom_voice(custom1.key)


_STANDIN_HELPER = r"""
import json, math, struct, sys, wave

sys.stdout.write("READY\n")
sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    text = open(req["text"], "r", encoding="utf-8").read().strip()
    if "FAIL_ME" in text:
        sys.stdout.write("ERR simulated synthesis failure\n")
        sys.stdout.flush()
        continue
    sr = 24000
    n = max(sr // 2, len(text) * 400)
    pcm = struct.pack(f"<{n}h", *(int(7000 * math.sin(2 * math.pi * 200 * i / sr)) for i in range(n)))
    with wave.open(req["wav"], "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    sys.stdout.write("OK\n")
    sys.stdout.flush()
"""


def test_qwen3_synthesizer_and_local_worker_end_to_end(qtbot, monkeypatch, tmp_path):
    from app.workers.local_tts_worker import LocalTTSWorker

    _mark_engine_ready("qwen3")
    monkeypatch.setattr(qwen3_tts, "_QWEN_HELPER_SCRIPT", _STANDIN_HELPER)

    voices = local_tts.list_local_voices()
    names = {v["ShortName"] for v in voices}
    assert "qwen3:cortana" in names
    assert local_tts.source_of("qwen3:cortana") == local_tts.SOURCE_QWEN3
    assert Voice.from_edge_dict({"ShortName": "qwen3:cortana", "Source": "qwen3"}).source_label == "Qwen3-TTS"

    with qwen3_tts.Qwen3Synthesizer("qwen3:cortana") as synth:
        normal = synth.synthesize("Hello Chief, systems are online.", "+0%")
        faster = synth.synthesize("Hello Chief, systems are online.", "+50%")
        assert len(normal) > 20_000
        assert len(faster) < len(normal) * 0.8
        with pytest.raises(qwen3_tts.Qwen3Error, match="simulated synthesis failure"):
            synth.synthesize("FAIL_ME", "+0%")

    out = tmp_path / "cortana.mp3"
    worker = LocalTTSWorker(
        "Status report complete. All orbitals nominal. " * 25,
        "qwen3:cortana",
        "+10%",
        "+0%",
        str(out),
    )
    done = []
    worker.completed.connect(lambda p, _s: done.append(p))
    with qtbot.waitSignal(worker.completed, timeout=30_000):
        worker.start()
    worker.wait()
    assert done and out.exists() and (mp3_duration_seconds(out) or 0) > 5.0


def test_chatterbox_synthesizer_and_cancel(monkeypatch):
    _mark_engine_ready("chatterbox")
    monkeypatch.setattr(chatterbox_tts, "_CHATTERBOX_HELPER_SCRIPT", _STANDIN_HELPER)

    assert local_tts.source_of("chatterbox:expressive") == local_tts.SOURCE_CHATTERBOX
    with chatterbox_tts.ChatterboxSynthesizer("chatterbox:expressive") as synth:
        pcm = synth.synthesize("A dramatic pause filled the room.", "-20%")
        assert len(pcm) > 20_000
        synth.cancel()
        with pytest.raises(chatterbox_tts.ChatterboxCancelled):
            synth.synthesize("Should not speak after cancel.", "+0%")


# ------------------------------------------------------------------ #
# 5. Apple Premium Voices macOS enrichment                            #
# ------------------------------------------------------------------ #

def test_macos_voices_detect_apple_premium_and_gender(monkeypatch):
    import subprocess as sp

    listing = (
        "Zoe (Premium)       en_US    # Hello! My name is Zoe.\n"
        "Evan (Enhanced)     en_US    # Hello! My name is Evan.\n"
        "Albert              en_US    # Hello! My name is Albert.\n"
    ).encode()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        system_tts.subprocess,
        "run",
        lambda *a, **k: sp.CompletedProcess(a, 0, listing, b""),
    )
    monkeypatch.setattr(
        system_tts,
        "_macos_av_voice_meta",
        lambda: {
            ("Zoe", "en-US"): (system_tts.MACOS_QUALITY_PREMIUM, "Female", 0),
            ("Evan", "en-US"): (system_tts.MACOS_QUALITY_ENHANCED, "Male", 0),
            ("Albert", "en-US"): (system_tts.MACOS_QUALITY_DEFAULT, "", 1),
        },
    )
    voices = system_tts._list_macos()
    by_id = {v["ShortName"]: v for v in voices}
    assert by_id["system:Zoe (Premium)"]["Quality"] == "premium"
    assert by_id["system:Zoe (Premium)"]["Gender"] == "Female"
    assert "Apple Premium" in by_id["system:Zoe (Premium)"]["FriendlyName"]
    assert by_id["system:Evan (Enhanced)"]["Quality"] == "enhanced"
    assert by_id["system:Evan (Enhanced)"]["Gender"] == "Male"
    assert by_id["system:Albert"]["Quality"] == "standard"

    premium = system_tts.apple_premium_voices()
    assert len(premium) == 2
    assert system_tts.has_apple_premium_voices() is True


# ------------------------------------------------------------------ #
# 6. Kokoro-82M GUI install popup & OutputPanel / MainWindow flows    #
# ------------------------------------------------------------------ #

@pytest.fixture
def main_win(qapp, tmp_path, monkeypatch, qtbot):
    from app.ui.main_window import MainWindow
    from app.ui.style import stylesheet_text
    from app.workers import voice_loader

    qapp.setStyleSheet(stylesheet_text())
    monkeypatch.setenv("SETUPTTS_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.setattr(voice_loader.VoiceLoaderWorker, "start", lambda self: None)
    paths = AppPaths()
    settings = AppSettings(paths)
    settings.language_filter = ""
    settings.output_dir = str(tmp_path / "out")
    (tmp_path / "out").mkdir()
    win = MainWindow(settings=settings, paths=paths)
    qtbot.addWidget(win)
    win._output_panel._on_voices_loaded([
        Voice("en-US-AvaNeural", "Ava", "en-US", "Female"),
        Voice("system:Samantha", "Samantha", "en-US", "Female", source="system"),
    ])
    win.show()
    qapp.processEvents()
    yield win
    win.ensure_workers_stopped()
    qapp.setStyleSheet("")


@pytest.mark.parametrize("plat, expected_word", [("darwin", "Mac"), ("win32", "PC")])
def test_kokoro_gui_install_dialog_installs_and_verifies_on_mac_and_pc(
    qapp, qtbot, monkeypatch, plat, expected_word
):
    from app.ui.dialogs.engine_install_dialog import EngineInstallDialog

    monkeypatch.setattr(sys, "platform", plat)
    _serve_kokoro(monkeypatch, key="af_heart")

    dlg = EngineInstallDialog("kokoro", startup_prompt=True)
    qtbot.addWidget(dlg)
    dlg.show()
    assert expected_word in dlg.findChild(QWidget).window().layout().itemAt(0).widget().text()
    assert dlg._dont_ask_cb is not None

    dlg._install_btn.click()
    qtbot.waitUntil(lambda: dlg.installed, timeout=10_000)
    assert dlg.installed_voice == "kokoro:af_heart"
    assert kokoro_tts.is_installed()


def test_kokoro_gui_install_dialog_repairs_missing_python_runtime(qapp, qtbot, monkeypatch):
    from app.ui.dialogs.engine_install_dialog import EngineInstallDialog

    state = {"runtime": False}
    monkeypatch.setattr(kokoro_tts, "kokoro_available", lambda: state["runtime"])

    def fake_install_rt(*, cancelled=None, on_line=None):
        if on_line:
            on_line("Installing onnxruntime and piper-tts…")
        state["runtime"] = True

    monkeypatch.setattr(engine_env, "install_kokoro_python_runtime", fake_install_rt)
    _serve_kokoro(monkeypatch, key="af_heart")

    dlg = EngineInstallDialog("kokoro")
    qtbot.addWidget(dlg)
    assert "ONNX speech runtime" in dlg._desc_lbl.text()
    dlg._install_btn.click()
    qtbot.waitUntil(lambda: dlg.installed, timeout=10_000)
    assert state["runtime"] is True
    assert kokoro_tts.is_installed()


def test_kokoro_gui_install_dialog_handles_failure_and_cancellation(qapp, qtbot, monkeypatch):
    from app.ui.dialogs.engine_install_dialog import EngineInstallDialog

    # 1. Corrupt download -> shows error, leaves nothing installed, re-enables button.
    _serve_kokoro(monkeypatch, key="af_heart")
    monkeypatch.setattr(kokoro_tts, "MODEL_SHA256", "0" * 64)
    dlg = EngineInstallDialog("kokoro")
    qtbot.addWidget(dlg)
    dlg._install_btn.click()
    qtbot.waitUntil(lambda: "failed" in dlg._status_lbl.text().lower(), timeout=10_000)
    assert not dlg.installed and not kokoro_tts.is_installed()
    assert dlg._install_btn.isEnabled()

    # 2. Mid-download cancel -> stops cleanly.
    gate = threading.Event()

    def slow_dl(voice, progress=None, cancelled=None):
        while not gate.is_set():
            if cancelled and cancelled():
                raise kokoro_tts.DownloadCancelled()
            time.sleep(0.02)

    monkeypatch.setattr(kokoro_tts, "download_voice", slow_dl)
    dlg2 = EngineInstallDialog("kokoro")
    qtbot.addWidget(dlg2)
    dlg2._install_btn.click()
    qtbot.waitUntil(lambda: dlg2._worker is not None and dlg2._worker.isRunning(), timeout=3_000)
    dlg2._cancel_btn.click()
    qtbot.waitUntil(lambda: "cancelled" in dlg2._status_lbl.text().lower(), timeout=5_000)
    gate.set()
    assert not dlg2.installed


def test_startup_prompt_dismissal_persists_and_install_selects_kokoro(
    main_win, qtbot, monkeypatch
):
    from app.ui.dialogs import engine_install_dialog as eid

    # User checks "Don't ask again at startup" and clicks Not Now.
    def dismiss_exec(self):
        self._dont_ask_cb.setChecked(True)
        self.dont_ask_again = True
        return 0

    monkeypatch.setattr(eid.EngineInstallDialog, "exec", dismiss_exec)
    assert main_win.prompt_kokoro_if_missing() is False
    assert main_win._settings.kokoro_prompt_dismissed is True
    # Subsequent startup will not prompt at all.
    called = []
    monkeypatch.setattr(
        eid.EngineInstallDialog, "exec", lambda self: called.append(1) or 0
    )
    assert main_win.prompt_kokoro_if_missing() is False
    assert called == []

    # Re-enable startup prompt and simulate clicking Install.
    main_win._settings.kokoro_prompt_dismissed = False
    _serve_kokoro(monkeypatch, key="af_heart")

    def auto_install_exec(self):
        kokoro_tts.download_voice(kokoro_tts.KokoroCatalogVoice("af_heart"))
        self.installed = True
        self.installed_voice = "kokoro:af_heart"
        return 1

    monkeypatch.setattr(eid.EngineInstallDialog, "exec", auto_install_exec)
    assert main_win.prompt_kokoro_if_missing() is True
    assert main_win._output_panel.get_selected_voice() == "kokoro:af_heart"


def test_searching_uninstalled_engine_offers_gui_install_and_generate_triggers_it(
    main_win, qtbot, monkeypatch
):
    from app.ui.dialogs import engine_install_dialog as eid

    panel = main_win._output_panel
    main_win.set_input_text("A short test sentence for Kokoro.")
    panel._search_edit.setText("kokoro")
    panel._apply_filters()

    assert not panel._install_engine_btn.isHidden()
    assert "Install Kokoro-82M" in panel._install_engine_btn.text()
    assert "not installed" in panel._voice_combo.itemText(0).lower()

    _serve_kokoro(monkeypatch, key="af_heart")
    submitted = {}
    monkeypatch.setattr(panel._queue, "submit", lambda **kw: submitted.update(kw) or "job-1")

    def install_on_prompt(self):
        kokoro_tts.download_voice(kokoro_tts.KokoroCatalogVoice("af_heart"))
        self.installed = True
        self.installed_voice = "kokoro:af_heart"
        return 1

    monkeypatch.setattr(eid.EngineInstallDialog, "exec", install_on_prompt)
    # Clicking Generate while Kokoro is searched & uninstalled pops up the GUI
    # installer, installs Heart, selects it, and submits the job seamlessly!
    panel._on_generate()
    assert submitted.get("voice") == "kokoro:af_heart"
    assert panel.get_selected_voice() == "kokoro:af_heart"


def test_qwen_voice_designer_creates_cortana_voice_and_prompts_install(qapp, qtbot, monkeypatch):
    from app.ui.dialogs import engine_install_dialog as eid

    prompted = []

    def fake_install_exec(self):
        prompted.append((self._engine_id, self._requested_voice))
        _mark_engine_ready("qwen3")
        self.installed = True
        self.installed_voice = self._requested_voice
        return 1

    monkeypatch.setattr(eid.EngineInstallDialog, "exec", fake_install_exec)
    dlg = eid.QwenVoiceDesignDialog()
    qtbot.addWidget(dlg)
    assert dlg._name_edit.text() == "Cortana"
    assert "AI assistant" in dlg._prompt_edit.toPlainText()
    dlg._name_edit.setText("Cortana Mk II")
    dlg._on_save()
    assert dlg.changed and dlg.created_voice == "qwen3:custom_cortana_mk_ii"
    assert prompted == [("qwen3", "qwen3:custom_cortana_mk_ii")]


def test_engine_hub_and_get_voices_integration(qapp, qtbot, monkeypatch):
    from app.ui.dialogs import engine_install_dialog as eid
    from app.ui.dialogs import voice_manager_dialog as vmd

    hub = eid.EngineHubDialog()
    qtbot.addWidget(hub)
    assert hub._table.rowCount() == 5
    names = [hub._table.item(r, 0).text() for r in range(5)]
    assert names == [
        "Kokoro-82M",
        "Qwen3-TTS",
        "Chatterbox TTS",
        "Apple Premium Voices",
        "Microsoft Edge TTS",
    ]

    monkeypatch.setattr(vmd._CatalogLoader, "start", lambda self: None)
    vm = vmd.VoiceManagerDialog(initial_engine="qwen3")
    qtbot.addWidget(vm)
    vm._on_catalog([])
    assert vm._table.rowCount() == len(qwen3_tts.BUILTIN_VOICES)
    assert any(
        "Cortana" in vm._table.item(r, vmd._COL_VOICE).text()
        for r in range(vm._table.rowCount())
    )
    assert vm._table.cellWidget(0, vmd._COL_ACTION).text() == "Install…"


# ------------------------------------------------------------------ #
# 7. Layout, dark-theme, and wider-font clipping audit                #
# ------------------------------------------------------------------ #

@pytest.mark.parametrize("scale", [1.0, 1.3, 1.6, 2.0, 2.5])
def test_new_dialogs_never_clip_or_use_light_theme_colours(qapp, qtbot, monkeypatch, scale):
    from app.ui.dialogs import engine_install_dialog as eid
    from app.ui.dialogs import voice_manager_dialog as vmd
    from tests.test_ui_layout import _clipping_problems, _scaled_stylesheet

    monkeypatch.setattr(vmd._CatalogLoader, "start", lambda self: None)
    qapp.setStyleSheet(_scaled_stylesheet(scale))
    banned = ("#1d1d1f", "#3c3c43", "#e5e5ea")
    try:
        factories = [
            lambda: eid.EngineInstallDialog("kokoro", startup_prompt=True),
            lambda: eid.EngineInstallDialog("qwen3"),
            lambda: eid.EngineInstallDialog("chatterbox"),
            lambda: eid.EngineInstallDialog("apple_premium"),
            lambda: eid.QwenVoiceDesignDialog(),
            lambda: eid.EngineHubDialog(),
            lambda: vmd.VoiceManagerDialog(),
        ]
        for make in factories:
            dlg = make()
            qtbot.addWidget(dlg)
            dlg.show()
            QApplication.processEvents()
            assert _clipping_problems(dlg) == [], f"{type(dlg).__name__} clipped at {scale}x"
            for child in dlg.findChildren(QWidget):
                sheet = child.styleSheet().lower()
                for col in banned:
                    assert col not in sheet
            dlg.close()
    finally:
        qapp.setStyleSheet("")
