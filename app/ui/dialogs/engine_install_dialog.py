"""
GUI installers and management dialogs for local TTS engines:
  - EngineInstallDialog : one-click GUI popup when Kokoro-82M, Qwen3-TTS,
                          Chatterbox TTS, or Apple Premium Voices is not yet
                          available on this Mac or PC.
  - QwenVoiceDesignDialog: create custom Qwen3-TTS voices from natural-language
                          descriptions (including a Cortana-like preset).
  - EngineHubDialog     : overview of all five speech engines, their offline
                          capability, and one-click install / remove actions.
"""

from __future__ import annotations

import logging
import sys

from PySide6.QtCore import QThread, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.services import (
    chatterbox_tts,
    engine_env,
    kokoro_tts,
    qwen3_tts,
    system_tts,
    tts_engines,
)
from app.workers.thread_shutdown import stop_threads

logger = logging.getLogger(__name__)

# Orphaned installer threads if the user closes a dialog while a thread winds down.
_INSTALL_ORPHANS: list[QThread] = []


def _adopt_installer(thread: QThread | None) -> None:
    if thread is not None and thread.isRunning() and thread not in _INSTALL_ORPHANS:
        thread.setParent(None)
        _INSTALL_ORPHANS.append(thread)
        thread.finished.connect(
            lambda t=thread: _INSTALL_ORPHANS.remove(t) if t in _INSTALL_ORPHANS else None
        )


def stop_engine_install_orphans(budget_s: float = 3.0) -> None:
    running = [t for t in _INSTALL_ORPHANS if t.isRunning()]
    if running:
        stop_threads([(type(t).__name__, t) for t in running], budget_s=budget_s, min_wait_s=0.5)


def _fit_dialog_to_contents(dialog: QDialog) -> None:
    """
    Size *dialog* to fit its polished widgets without using ``QWidget.adjustSize()``.

    Qt's ``QWidget.adjustSize()`` clamps top-level windows to 2/3 of the active
    screen (533 px on an 800x800 headless/offscreen display), and on Windows
    ``QPushButton.minimumSizeHint()`` can be narrower than ``sizeHint()``,
    squeezing footer buttons below their label width.  Pinning each non-table
    button's minimum size to its polished ``sizeHint()`` and expanding the
    dialog to ``sizeHint()`` keeps every control unclipped across Windows and
    macOS font scales.
    """
    for btn in dialog.findChildren(QPushButton):
        parent = btn.parentWidget()
        in_table = False
        while parent is not None and parent is not dialog:
            if isinstance(parent, QTableWidget):
                in_table = True
                break
            parent = parent.parentWidget()
        if in_table:
            continue
        btn.setMinimumSize(0, 0)
        btn.ensurePolished()
        btn.setMinimumSize(btn.sizeHint())

    layout = dialog.layout()
    if layout is not None:
        layout.activate()
    target = dialog.size().expandedTo(dialog.sizeHint()).expandedTo(dialog.minimumSizeHint())
    if layout is not None:
        target = target.expandedTo(layout.totalMinimumSize())
    if target != dialog.size():
        dialog.resize(target)


def _friendly_install_error(exc: BaseException) -> str:
    import socket
    import urllib.error

    if isinstance(exc, (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError)):
        return (
            "Couldn't reach the download server — check your internet connection "
            "and try again."
        )
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
        return f"Not enough free disk space on this {engine_env.platform_noun()}."
    if isinstance(exc, PermissionError):
        return "SetupTTS could not write to its local engine folder."
    return str(exc)


#: Curated starter choices offered in the Kokoro-82M quick-install popup.
_KOKORO_STARTERS: tuple[tuple[str, str], ...] = (
    ("af_heart", "Heart · Female · English (US) — Best (Grade A)"),
    ("af_bella", "Bella · Female · English (US) — Grade A-"),
    ("am_michael", "Michael · Male · English (US)"),
    ("bf_emma", "Emma · Female · English (UK)"),
    ("bm_george", "George · Male · English (UK)"),
    ("ef_dora", "Dora · Female · Spanish"),
    ("ff_siwis", "Siwis · Female · French"),
    ("hf_alpha", "Alpha · Female · Hindi"),
    ("if_sara", "Sara · Female · Italian"),
    ("pf_dora", "Dora · Female · Portuguese (Brazil)"),
)


class _EngineInstallerWorker(QThread):
    progress = Signal(int, str)
    succeeded = Signal(str)       # resulting voice ShortName
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, engine_id: str, voice_key: str = "") -> None:
        super().__init__()
        self._engine_id = engine_id
        self._voice_key = voice_key
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def _is_cancelled(self) -> bool:
        return self._cancel

    def run(self) -> None:
        try:
            if self._engine_id == "kokoro":
                self._install_kokoro()
            elif self._engine_id == "qwen3":
                qwen3_tts.install_engine(
                    progress=lambda p, msg: self.progress.emit(p, msg),
                    cancelled=self._is_cancelled,
                )
                target = self._voice_key or (qwen3_tts.QWEN3_PREFIX + qwen3_tts.DEFAULT_VOICE)
                if not target.startswith(qwen3_tts.QWEN3_PREFIX):
                    target = qwen3_tts.QWEN3_PREFIX + target
                self.succeeded.emit(target)
            elif self._engine_id == "chatterbox":
                chatterbox_tts.install_engine(
                    progress=lambda p, msg: self.progress.emit(p, msg),
                    cancelled=self._is_cancelled,
                )
                target = self._voice_key or (
                    chatterbox_tts.CHATTERBOX_PREFIX + chatterbox_tts.DEFAULT_VOICE
                )
                if not target.startswith(chatterbox_tts.CHATTERBOX_PREFIX):
                    target = chatterbox_tts.CHATTERBOX_PREFIX + target
                self.succeeded.emit(target)
            else:
                raise ValueError(f"Unsupported engine id: {self._engine_id}")
        except (kokoro_tts.DownloadCancelled, engine_env.EngineInstallCancelled):
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            if self._cancel:
                self.cancelled.emit()
                return
            logger.warning("Engine installation failed (%s)", self._engine_id, exc_info=True)
            self.failed.emit(_friendly_install_error(exc))

    def _install_kokoro(self) -> None:
        key = self._voice_key or kokoro_tts.DEFAULT_VOICE
        if key.startswith(kokoro_tts.KOKORO_PREFIX):
            key = key[len(kokoro_tts.KOKORO_PREFIX):]
        if key not in kokoro_tts.VOICES:
            key = kokoro_tts.DEFAULT_VOICE

        need_runtime = not kokoro_tts.kokoro_available()
        base_pct = 0
        if need_runtime:
            self.progress.emit(4, "Installing local ONNX speech runtime packages…")
            engine_env.install_kokoro_python_runtime(
                cancelled=self._is_cancelled,
                on_line=lambda ln: self.progress.emit(15, f"Runtime: {ln[:85]}"),
            )
            if not kokoro_tts.kokoro_available():
                raise engine_env.EngineInstallError(
                    "The ONNX speech runtime finished installing, but SetupTTS needs "
                    "to be restarted before loading it."
                )
            base_pct = 25

        voice = kokoro_tts.KokoroCatalogVoice(key)
        engine_env.check_free_disk_space(kokoro_tts.user_dir(), voice.size_bytes + 32_000_000)

        span = 100 - base_pct

        def _on_bytes(done: int, total: int) -> None:
            if total > 0:
                pct = min(99, base_pct + int(done * span / total))
                self.progress.emit(
                    pct,
                    f"Downloading Kokoro-82M — {int(done * 100 / total)}% "
                    f"({done / 1e6:.0f} of {total / 1e6:.0f} MB)",
                )

        self.progress.emit(base_pct + 1, "Connecting to download Kokoro-82M…")
        kokoro_tts.download_voice(voice, progress=_on_bytes, cancelled=self._is_cancelled)
        self.progress.emit(100, f"Kokoro-82M ({voice.display_name}) is installed and ready.")
        self.succeeded.emit(kokoro_tts.KOKORO_PREFIX + key)


# ══════════════════════════════════════════════════════════════════════ #
#  One-click GUI Install Popup                                           #
# ══════════════════════════════════════════════════════════════════════ #

class EngineInstallDialog(QDialog):
    """
    Focused GUI popup shown whenever Kokoro-82M, Qwen3-TTS, Chatterbox TTS,
    or Apple Premium Voices is not yet available on this Mac or PC.
    """

    def __init__(
        self,
        engine_id: str = "kokoro",
        parent: QWidget | None = None,
        *,
        requested_voice: str | None = None,
        startup_prompt: bool = False,
    ) -> None:
        super().__init__(parent)
        self._engine_id = engine_id
        self._requested_voice = requested_voice or ""
        self._startup_prompt = startup_prompt
        self._worker: _EngineInstallerWorker | None = None

        self.installed = False
        self.installed_voice: str | None = None
        self.dont_ask_again = False

        self.setMinimumWidth(500)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self._build_ui()

    def _build_ui(self) -> None:
        noun = engine_env.platform_noun()
        ly = QVBoxLayout(self)
        ly.setContentsMargins(24, 20, 24, 18)
        ly.setSpacing(10)

        kokoro_voice_only = (
            self._engine_id == "kokoro"
            and kokoro_tts.kokoro_available()
            and kokoro_tts.model_installed()
        )
        req_key = (
            self._requested_voice[len(kokoro_tts.KOKORO_PREFIX):]
            if self._requested_voice.startswith(kokoro_tts.KOKORO_PREFIX)
            else self._requested_voice
        )
        kokoro_heading = (
            f"Download Kokoro-82M voice ({kokoro_tts.display_name(req_key)})"
            if (kokoro_voice_only and req_key in kokoro_tts.VOICES)
            else f"Kokoro-82M is not available on this {noun} yet"
        )
        titles = {
            "kokoro": ("Install Kokoro-82M", kokoro_heading),
            "qwen3": ("Install Qwen3-TTS", "Qwen3-TTS is not installed on this " + noun + " yet"),
            "chatterbox": ("Install Chatterbox TTS", "Chatterbox TTS is not installed on this " + noun + " yet"),
            "apple_premium": ("Apple Premium Voices", "Native macOS Enhanced & Premium Voices"),
        }
        win_title, heading = titles.get(self._engine_id, ("Install Speech Engine", "Install Engine"))
        self.setWindowTitle(win_title)

        title_lbl = QLabel(heading)
        title_lbl.setObjectName("dialogTitle")
        title_lbl.setWordWrap(True)
        ly.addWidget(title_lbl)

        self._desc_lbl = QLabel(self._description_html(noun))
        self._desc_lbl.setObjectName("metaLabel")
        self._desc_lbl.setTextFormat(Qt.RichText)
        self._desc_lbl.setWordWrap(True)
        ly.addWidget(self._desc_lbl)

        # Starter voice selector for Kokoro-82M.
        self._voice_combo: QComboBox | None = None
        self._browse_all_btn: QPushButton | None = None
        if self._engine_id == "kokoro":
            pick_row = QHBoxLayout()
            pick_row.setSpacing(8)
            pick_lbl = QLabel("Starter voice to install")
            pick_lbl.setObjectName("dialogFieldLabel")
            pick_row.addWidget(pick_lbl)
            pick_row.addStretch()

            self._browse_all_btn = QPushButton("All 41 voices…")
            self._browse_all_btn.setObjectName("headerLinkButton")
            self._browse_all_btn.setToolTip("Browse all 41 Kokoro-82M voices in 7 languages")
            self._browse_all_btn.clicked.connect(self._open_all_voices)
            pick_row.addWidget(self._browse_all_btn)
            ly.addLayout(pick_row)

            combo = QComboBox()
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(18)
            combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            req_key = (
                self._requested_voice[len(kokoro_tts.KOKORO_PREFIX):]
                if self._requested_voice.startswith(kokoro_tts.KOKORO_PREFIX)
                else self._requested_voice
            )
            added_keys: set[str] = set()
            if req_key and req_key in kokoro_tts.VOICES and req_key not in dict(_KOKORO_STARTERS):
                combo.addItem(
                    f"{kokoro_tts.display_name(req_key)} · {kokoro_tts.gender_for(req_key)} · "
                    f"{kokoro_tts.locale_for(req_key)}",
                    userData=req_key,
                )
                added_keys.add(req_key)
            for key, label in _KOKORO_STARTERS:
                if key not in added_keys:
                    combo.addItem(label, userData=key)
                    added_keys.add(key)
            if req_key:
                idx = combo.findData(req_key)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            self._voice_combo = combo
            ly.addWidget(combo)

        self._python_btn: QPushButton | None = None
        if self._engine_id in ("qwen3", "chatterbox"):
            prefer_311 = self._engine_id == "chatterbox" and not engine_env.is_apple_silicon()
            host = engine_env.find_host_python(prefer_311=prefer_311)
            if host is None:
                warn = QLabel(
                    f"Python 3.11 or 3.12 was not detected on this {noun}. "
                    "Install Python from python.org first, then click Install."
                )
                warn.setObjectName("statusError")
                warn.setWordWrap(True)
                ly.addWidget(warn)
                py_btn = QPushButton("Open python.org/downloads…")
                py_btn.setObjectName("ghostButton")
                py_btn.clicked.connect(
                    lambda: QDesktopServices.openUrl(QUrl("https://www.python.org/downloads/"))
                )
                self._python_btn = py_btn
                ly.addWidget(py_btn, alignment=Qt.AlignLeft)

        self._dont_ask_cb: QCheckBox | None = None
        if self._startup_prompt and self._engine_id == "kokoro":
            cb = QCheckBox("Don't ask again at startup")
            self._dont_ask_cb = cb
            ly.addWidget(cb)

        self._status_lbl = QLabel("")
        self._status_lbl.setObjectName("dialogFieldLabel")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.hide()
        ly.addWidget(self._status_lbl)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setTextVisible(False)
        self._progress.setAccessibleName("Installation progress")
        self._progress.hide()
        ly.addWidget(self._progress)

        ly.addSpacing(4)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        self._cancel_btn = QPushButton("Not Now" if self._startup_prompt else "Cancel")
        self._cancel_btn.clicked.connect(self._on_cancel_clicked)
        btn_row.addWidget(self._cancel_btn)

        if self._engine_id == "apple_premium":
            self._refresh_btn = QPushButton("Refresh")
            self._refresh_btn.setToolTip("Check again for newly downloaded Enhanced or Premium voices")
            self._refresh_btn.clicked.connect(self._refresh_apple_voices)
            btn_row.addWidget(self._refresh_btn)

            self._install_btn = QPushButton("System Settings…")
            self._install_btn.setToolTip(
                "Open macOS System Settings ▸ Accessibility ▸ Spoken Content"
            )
            self._install_btn.setDefault(True)
            self._install_btn.clicked.connect(self._open_apple_settings)
            btn_row.addWidget(self._install_btn)
            self._cancel_btn.setText("Done")
        else:
            self._refresh_btn = None
            label_map = {
                "kokoro": "Install Kokoro-82M",
                "qwen3": "Install Qwen3-TTS",
                "chatterbox": "Install Chatterbox TTS",
            }
            self._install_btn = QPushButton(label_map.get(self._engine_id, "Install Now"))
            self._install_btn.setDefault(True)
            self._install_btn.clicked.connect(self._start_install)
            btn_row.addWidget(self._install_btn)

        ly.addLayout(btn_row)
        _fit_dialog_to_contents(self)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        _fit_dialog_to_contents(self)

    def _description_html(self, noun: str) -> str:
        if self._engine_id == "kokoro":
            need_rt = not kokoro_tts.kokoro_available()
            need_model = not kokoro_tts.model_installed()
            total_bytes = (kokoro_tts.MODEL_SIZE if need_model else 0) + kokoro_tts.VOICE_SIZE
            size_str = (
                f"~{total_bytes / 1e6:.0f} MB"
                if total_bytes >= 1_000_000
                else f"~{total_bytes / 1e3:.0f} KB"
            )
            rt_note = (
                "<br><b>Includes:</b> Local ONNX speech runtime packages plus the "
                "verified Kokoro-82M neural model."
                if need_rt
                else ""
            )
            return (
                "<b>Offline · Fast, lightweight audio generation</b><br>"
                "Kokoro-82M is an 82M-parameter offline neural speech engine that runs "
                f"directly on this {noun} at ~6× realtime — no internet or account needed "
                "once installed.<br>"
                f"<b>Download size:</b> {size_str} (verified by SHA-256; additional "
                "Kokoro voices are 522 KB each)."
                f"{rt_note}"
            )
        if self._engine_id == "qwen3":
            accel = (
                "Apple Silicon Metal (mlx-audio 4-bit · ~1.6 GB)"
                if engine_env.is_apple_silicon()
                else "Isolated PyTorch runtime (~3.6 GB)"
            )
            return (
                "<b>Offline · Designing a custom Cortana-like voice</b><br>"
                "Qwen3-TTS generates speech from natural-language voice descriptions "
                "(including a built-in <b>Cortana</b> preset and custom Voice Designer) "
                "plus multilingual preset speakers.<br>"
                f"<b>Runtime on this {noun}:</b> {accel}, installed in an isolated folder "
                "so SetupTTS stays clean and self-contained."
            )
        if self._engine_id == "chatterbox":
            accel = (
                "Apple Silicon Metal (mlx-audio 4-bit · ~1.4 GB)"
                if engine_env.is_apple_silicon()
                else "Isolated PyTorch runtime (~3.4 GB)"
            )
            return (
                "<b>Offline · Expressive, human-like narration</b><br>"
                "Chatterbox TTS delivers emotive audiobook narration with three "
                "expressiveness profiles: <b>Narrator</b>, <b>Expressive Storyteller</b>, "
                "and <b>Calm Reader</b>.<br>"
                f"<b>Runtime on this {noun}:</b> {accel}."
            )
        # apple_premium
        premium = system_tts.apple_premium_voices()
        status = (
            f"<b>{len(premium)} Enhanced/Premium voice(s)</b> currently installed on this Mac."
            if premium
            else "Only macOS compact voices are currently installed on this Mac."
        )
        return (
            "<b>Offline · Native macOS integration</b><br>"
            f"{status}<br><br>"
            "Apple distributes high-definition <b>Premium</b> and <b>Enhanced</b> voices "
            "(such as Zoe, Ava, Evan, and Samantha) through macOS System Settings:<br>"
            "1. Click <b>System Settings…</b> below.<br>"
            "2. Click <b>System Voice ▸ Manage Voices…</b> (or the ⓘ icon).<br>"
            "3. Download any <b>Premium</b> or <b>Enhanced</b> voice, then click "
            "<b>Refresh</b>."
        )

    # ------------------------------------------------------------------ #
    # Actions                                                              #
    # ------------------------------------------------------------------ #

    def _open_all_voices(self) -> None:
        from app.ui.dialogs.voice_manager_dialog import VoiceManagerDialog

        if self._dont_ask_cb is not None and self._dont_ask_cb.isChecked():
            self.dont_ask_again = True
        dlg = VoiceManagerDialog(self, initial_engine="kokoro")
        dlg.exec()
        if dlg.changed and kokoro_tts.is_installed():
            self.installed = True
            self.installed_voice = dlg.last_installed or (
                kokoro_tts.KOKORO_PREFIX + next(iter(kokoro_tts.installed_keys()))
            )
            self.accept()

    def _open_apple_settings(self) -> None:
        if not system_tts.open_macos_voice_settings():
            QMessageBox.information(
                self,
                "System Settings",
                "Open System Settings ▸ Accessibility ▸ Spoken Content ▸ System Voice "
                "to download Apple Premium or Enhanced voices.",
            )

    def _refresh_apple_voices(self) -> None:
        premium = system_tts.apple_premium_voices()
        self._desc_lbl.setText(self._description_html(engine_env.platform_noun()))
        self._status_lbl.show()
        if premium:
            names = ", ".join(
                system_tts.system_display_name(v["ShortName"]) for v in premium[:4]
            )
            self._status_lbl.setObjectName("statusSuccess")
            self._status_lbl.setText(
                f"Detected {len(premium)} Enhanced/Premium voice(s): {names}."
            )
            self.installed = True
            self.installed_voice = premium[0]["ShortName"]
        else:
            self._status_lbl.setObjectName("dialogFieldLabel")
            self._status_lbl.setText(
                "No Enhanced or Premium voices detected yet — finish the download in "
                "System Settings, then click Refresh Voices again."
            )
        self._repolish(self._status_lbl)

    def _start_install(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        voice_key = ""
        if self._voice_combo is not None:
            voice_key = str(self._voice_combo.currentData() or kokoro_tts.DEFAULT_VOICE)
            self._voice_combo.setEnabled(False)
        elif self._requested_voice:
            voice_key = self._requested_voice

        if self._browse_all_btn is not None:
            self._browse_all_btn.setEnabled(False)
        self._install_btn.setEnabled(False)
        self._install_btn.setText("Installing…")
        self._cancel_btn.setText("Cancel")
        _fit_dialog_to_contents(self)
        self._progress.setValue(0)
        self._progress.show()
        self._status_lbl.setObjectName("dialogFieldLabel")
        self._repolish(self._status_lbl)
        self._status_lbl.setText("Starting installation…")
        self._status_lbl.show()

        worker = _EngineInstallerWorker(self._engine_id, voice_key)
        worker.progress.connect(self._on_progress)
        worker.succeeded.connect(self._on_succeeded)
        worker.failed.connect(self._on_failed)
        worker.cancelled.connect(self._on_cancelled)
        self._worker = worker
        worker.start()

    def _on_progress(self, pct: int, message: str) -> None:
        self._progress.setValue(max(0, min(100, pct)))
        self._status_lbl.setText(message)

    def _on_succeeded(self, short_name: str) -> None:
        if self._worker is not None:
            self._worker.wait(2_000)
        self.installed = True
        self.installed_voice = short_name
        if self._dont_ask_cb is not None and self._dont_ask_cb.isChecked():
            self.dont_ask_again = True
        self._progress.setValue(100)
        self.accept()

    def _on_failed(self, message: str) -> None:
        if self._worker is not None:
            self._worker.wait(2_000)
        self._reset_controls()
        self._status_lbl.setObjectName("statusError")
        self._repolish(self._status_lbl)
        self._status_lbl.setText(f"Installation failed: {message}")
        self._status_lbl.show()

    def _on_cancelled(self) -> None:
        if self._worker is not None:
            self._worker.wait(2_000)
        self._reset_controls()
        self._status_lbl.setObjectName("metaLabel")
        self._repolish(self._status_lbl)
        self._status_lbl.setText("Installation cancelled.")
        self._status_lbl.show()

    def _reset_controls(self) -> None:
        self._progress.hide()
        if self._voice_combo is not None:
            self._voice_combo.setEnabled(True)
        if self._browse_all_btn is not None:
            self._browse_all_btn.setEnabled(True)
        self._install_btn.setEnabled(True)
        label_map = {
            "kokoro": "Install Kokoro-82M",
            "qwen3": "Install Qwen3-TTS",
            "chatterbox": "Install Chatterbox TTS",
        }
        self._install_btn.setText(label_map.get(self._engine_id, "Retry Install"))
        self._cancel_btn.setText("Not Now" if self._startup_prompt else "Close")
        _fit_dialog_to_contents(self)

    def _on_cancel_clicked(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._cancel_btn.setEnabled(False)
            self._status_lbl.setText("Cancelling…")
            self._worker.cancel()
            self._worker.wait(3_000)
            self._cancel_btn.setEnabled(True)
            return
        if self._dont_ask_cb is not None and self._dont_ask_cb.isChecked():
            self.dont_ask_again = True
        if self.installed:
            self.accept()
        else:
            self.reject()

    @staticmethod
    def _repolish(widget: QWidget) -> None:
        st = widget.style()
        st.unpolish(widget)
        st.polish(widget)

    def done(self, result: int) -> None:  # noqa: D401 - Qt override
        if self._worker is not None and self._worker.isRunning():
            answer = QMessageBox.question(
                self,
                "Installation in Progress",
                "An engine installation is still running. Stop it and close?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            self._worker.cancel()
            self._worker.wait(2_500)
        if self._worker is not None and self._worker.isRunning():
            for sig in ("progress", "succeeded", "failed", "cancelled"):
                try:
                    getattr(self._worker, sig).disconnect()
                except (AttributeError, RuntimeError, TypeError):
                    pass
            _adopt_installer(self._worker)
        if self._dont_ask_cb is not None and self._dont_ask_cb.isChecked():
            self.dont_ask_again = True
        super().done(result)


# ══════════════════════════════════════════════════════════════════════ #
#  Qwen3-TTS Custom Voice Designer                                       #
# ══════════════════════════════════════════════════════════════════════ #

class QwenVoiceDesignDialog(QDialog):
    """Create a custom Qwen3-TTS voice persona from a text description."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Design Custom Voice — Qwen3-TTS")
        self.setMinimumWidth(520)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.created_voice: str | None = None
        self.changed = False
        self._build_ui()

    def _build_ui(self) -> None:
        ly = QVBoxLayout(self)
        ly.setContentsMargins(24, 20, 24, 18)
        ly.setSpacing(8)

        title = QLabel("Design a custom voice (Qwen3-TTS)")
        title.setObjectName("dialogTitle")
        title.setWordWrap(True)
        ly.addWidget(title)

        intro = QLabel(
            "Describe the persona, tone, pitch and pacing in plain English — for "
            "example a calm, intelligent Cortana-like AI assistant or a warm audiobook "
            "narrator. Saved voices appear under Offline in the voice picker."
        )
        intro.setObjectName("metaLabel")
        intro.setWordWrap(True)
        ly.addWidget(intro)

        tmpl_lbl = QLabel("Start from a template")
        tmpl_lbl.setObjectName("dialogFieldLabel")
        ly.addWidget(tmpl_lbl)

        self._template_combo = QComboBox()
        self._template_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._template_combo.setMinimumContentsLength(18)
        for label, gender, locale, prompt in qwen3_tts.DESIGN_TEMPLATES:
            self._template_combo.addItem(label, userData=(label, gender, locale, prompt))
        self._template_combo.addItem("Blank custom prompt…", userData=("", "Female", "en-US", ""))
        self._template_combo.currentIndexChanged.connect(self._apply_template)
        ly.addWidget(self._template_combo)

        row = QHBoxLayout()
        row.setSpacing(8)

        name_col = QVBoxLayout()
        name_lbl = QLabel("Voice name")
        name_lbl.setObjectName("dialogFieldLabel")
        name_col.addWidget(name_lbl)
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("e.g. Cortana Custom")
        name_col.addWidget(self._name_edit)
        row.addLayout(name_col, 2)

        lang_col = QVBoxLayout()
        lang_lbl = QLabel("Language")
        lang_lbl.setObjectName("dialogFieldLabel")
        lang_col.addWidget(lang_lbl)
        self._lang_combo = QComboBox()
        self._lang_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._lang_combo.setMinimumContentsLength(10)
        for loc, (_lang_name, label) in qwen3_tts.LANGUAGES.items():
            self._lang_combo.addItem(label, userData=loc)
        lang_col.addWidget(self._lang_combo)
        row.addLayout(lang_col, 2)

        gen_col = QVBoxLayout()
        gen_lbl = QLabel("Gender")
        gen_lbl.setObjectName("dialogFieldLabel")
        gen_col.addWidget(gen_lbl)
        self._gender_combo = QComboBox()
        self._gender_combo.addItems(["Female", "Male"])
        gen_col.addWidget(self._gender_combo)
        row.addLayout(gen_col, 1)

        ly.addLayout(row)

        prompt_lbl = QLabel("Voice description prompt")
        prompt_lbl.setObjectName("dialogFieldLabel")
        ly.addWidget(prompt_lbl)

        self._prompt_edit = QPlainTextEdit()
        self._prompt_edit.setPlaceholderText(
            "Describe age, timbre, warmth, clarity, accent and speaking cadence…"
        )
        self._prompt_edit.setMinimumHeight(96)
        self._prompt_edit.setMaximumHeight(140)
        ly.addWidget(self._prompt_edit)

        if not qwen3_tts.is_installed():
            note = QLabel(
                f"Qwen3-TTS is not installed on this {engine_env.platform_noun()} yet. "
                "After saving your voice design, SetupTTS will offer to install Qwen3-TTS."
            )
            note.setObjectName("metaLabel")
            note.setWordWrap(True)
            ly.addWidget(note)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)
        save_btn = QPushButton("Save Voice Design")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._on_save)
        btns.addWidget(save_btn)
        ly.addLayout(btns)

        self._apply_template()
        _fit_dialog_to_contents(self)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        _fit_dialog_to_contents(self)

    def _apply_template(self) -> None:
        data = self._template_combo.currentData()
        if not data:
            return
        label, gender, locale, prompt = data
        if label:
            short = "Cortana" if "Cortana" in label else label
            self._name_edit.setText(short)
        else:
            self._name_edit.clear()
        g_idx = self._gender_combo.findText(gender)
        if g_idx >= 0:
            self._gender_combo.setCurrentIndex(g_idx)
        l_idx = self._lang_combo.findData(locale)
        if l_idx >= 0:
            self._lang_combo.setCurrentIndex(l_idx)
        self._prompt_edit.setPlainText(prompt)

    def _on_save(self) -> None:
        try:
            spec = qwen3_tts.add_custom_voice(
                self._name_edit.text(),
                self._prompt_edit.toPlainText(),
                locale=str(self._lang_combo.currentData() or "en-US"),
                gender=self._gender_combo.currentText(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Voice Design", str(exc))
            return

        self.changed = True
        self.created_voice = spec.short_name

        if not qwen3_tts.is_installed():
            install_dlg = EngineInstallDialog("qwen3", self, requested_voice=spec.short_name)
            install_dlg.exec()
            if not install_dlg.installed:
                # Keep the saved design on disk; it becomes active once Qwen3-TTS is installed.
                self.created_voice = None

        self.accept()


# ══════════════════════════════════════════════════════════════════════ #
#  TTS Engines Hub Dialog                                                #
# ══════════════════════════════════════════════════════════════════════ #

_HUB_ENGINE, _HUB_OFFLINE, _HUB_STRENGTH, _HUB_STATUS, _HUB_ACTION = range(5)


class EngineHubDialog(QDialog):
    """
    Side-by-side overview and GUI installer for all five speech engines:
    Kokoro-82M, Qwen3-TTS, Chatterbox TTS, Apple Premium Voices, and
    Microsoft Edge TTS.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("TTS Engines")
        self.setMinimumSize(640, 390)
        self.resize(780, 440)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self.changed = False
        self.selected_voice: str | None = None

        self._build_ui()
        self._populate()

    def _build_ui(self) -> None:
        ly = QVBoxLayout(self)
        ly.setContentsMargins(22, 18, 22, 16)
        ly.setSpacing(10)

        title = QLabel("Speech engines")
        title.setObjectName("dialogTitle")
        title.setWordWrap(True)
        ly.addWidget(title)

        intro = QLabel(
            "Install local neural engines that run directly on your computer with no "
            "cloud account or per-character fees, or stream Microsoft's online neural voices."
        )
        intro.setObjectName("metaLabel")
        intro.setWordWrap(True)
        ly.addWidget(intro)

        self._table = QTableWidget(0, 5)
        self._table.setObjectName("voiceCatalog")
        self._table.setHorizontalHeaderLabels(["Engine", "Offline", "Best For", "Status", ""])
        self._table.verticalHeader().hide()
        self._table.setSelectionMode(QAbstractItemView.NoSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.setShowGrid(False)
        self._table.setWordWrap(False)
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        hdr = self._table.horizontalHeader()
        hdr.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        hdr.setSectionResizeMode(_HUB_ENGINE, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(_HUB_OFFLINE, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(_HUB_STRENGTH, QHeaderView.Stretch)
        hdr.setSectionResizeMode(_HUB_STATUS, QHeaderView.Stretch)
        hdr.setSectionResizeMode(_HUB_ACTION, QHeaderView.Fixed)
        fm = self.fontMetrics()
        widest_action = max(
            fm.horizontalAdvance(lbl)
            for lbl in ("Get Voices…", "Voices…", "macOS only", "Install…", "Remove")
        )
        hdr.resizeSection(_HUB_ACTION, widest_action + 44)
        self._table.verticalHeader().setDefaultSectionSize(40)
        ly.addWidget(self._table, 1)

        foot = QHBoxLayout()
        self._design_btn = QPushButton("Design Cortana / Custom Voice…")
        self._design_btn.setObjectName("ghostButton")
        self._design_btn.clicked.connect(self._open_voice_designer)
        foot.addWidget(self._design_btn)
        foot.addStretch()
        done_btn = QPushButton("Done")
        done_btn.setDefault(True)
        done_btn.clicked.connect(self.accept)
        foot.addWidget(done_btn)
        ly.addLayout(foot)
        _fit_dialog_to_contents(self)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self._sync_table_action_metrics()
        _fit_dialog_to_contents(self)

    def _sync_table_action_metrics(self) -> None:
        action_w = 100
        row_h = 40
        for r in range(self._table.rowCount()):
            w = self._table.cellWidget(r, _HUB_ACTION)
            if w is not None:
                w.ensurePolished()
                hint = w.sizeHint()
                action_w = max(action_w, hint.width() + 32)
                row_h = max(row_h, hint.height() + 10)
        self._table.horizontalHeader().resizeSection(_HUB_ACTION, action_w)
        self._table.verticalHeader().setDefaultSectionSize(row_h)

    def _populate(self) -> None:
        overviews = tts_engines.engine_overviews()
        self._table.setUpdatesEnabled(False)
        self._table.setRowCount(len(overviews))

        for r, eng in enumerate(overviews):
            name_item = QTableWidgetItem(eng.name)
            name_item.setToolTip(f"{eng.name} ({eng.size_text})")
            self._table.setItem(r, _HUB_ENGINE, name_item)

            off_item = QTableWidgetItem("Yes" if eng.offline else "No")
            self._table.setItem(r, _HUB_OFFLINE, off_item)

            best_item = QTableWidgetItem(eng.best_for)
            best_item.setToolTip(eng.best_for)
            self._table.setItem(r, _HUB_STRENGTH, best_item)

            status_item = QTableWidgetItem(eng.status_text)
            status_item.setToolTip(eng.status_text)
            self._table.setItem(r, _HUB_STATUS, status_item)

            btn = self._action_widget(eng)
            self._table.setCellWidget(r, _HUB_ACTION, btn)

        self._sync_table_action_metrics()
        self._table.setUpdatesEnabled(True)

    def _action_widget(self, eng: tts_engines.EngineOverview) -> QWidget:
        btn = QPushButton()
        btn.setObjectName("ghostButton")

        if eng.id == "online":
            btn.setText("Active")
            btn.setEnabled(False)
            return btn

        if not eng.supported_on_this_os:
            btn.setText("macOS only")
            btn.setEnabled(False)
            return btn

        if eng.id == "apple_premium":
            btn.setText("Manage…" if eng.installed else "Get Voices…")
            btn.clicked.connect(lambda _=False: self._install("apple_premium"))
            return btn

        if not eng.installed:
            btn.setText("Install…")
            btn.clicked.connect(lambda _=False, eid=eng.id: self._install(eid))
            return btn

        if eng.id == "kokoro":
            btn.setText("Voices…")
            btn.setToolTip("Download or remove individual Kokoro-82M voices")
            btn.clicked.connect(self._open_kokoro_voices)
            return btn

        btn.setText("Remove")
        btn.setObjectName("dangerGhostButton")
        btn.clicked.connect(lambda _=False, eid=eng.id, nm=eng.name: self._remove(eid, nm))
        return btn

    def _install(self, engine_id: str) -> None:
        dlg = EngineInstallDialog(engine_id, self)
        dlg.exec()
        if dlg.installed:
            self.changed = True
            if dlg.installed_voice:
                self.selected_voice = dlg.installed_voice
        self._populate()

    def _open_kokoro_voices(self) -> None:
        from app.ui.dialogs.voice_manager_dialog import VoiceManagerDialog

        dlg = VoiceManagerDialog(self, initial_engine="kokoro")
        dlg.exec()
        if dlg.changed:
            self.changed = True
            if dlg.last_installed:
                self.selected_voice = dlg.last_installed
        self._populate()

    def _open_voice_designer(self) -> None:
        dlg = QwenVoiceDesignDialog(self)
        dlg.exec()
        if dlg.changed:
            self.changed = True
            if dlg.created_voice:
                self.selected_voice = dlg.created_voice
        self._populate()

    def _remove(self, engine_id: str, engine_name: str) -> None:
        used = engine_env.engine_disk_bytes(engine_id)
        size_note = f" and free ~{used / 1e9:.1f} GB" if used >= 1e8 else ""
        answer = QMessageBox.question(
            self,
            f"Remove {engine_name}",
            f"Remove {engine_name}{size_note}?\n\n"
            "You can reinstall it from this window at any time.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            engine_env.remove_engine(engine_id)
        except OSError:
            logger.warning("Could not remove engine %s", engine_id, exc_info=True)
            QMessageBox.warning(
                self,
                f"Remove {engine_name}",
                f"{engine_name} is currently in use by a running job. "
                "Wait for it to finish, then try again.",
            )
            return
        self.changed = True
        if self.selected_voice and self.selected_voice.startswith(f"{engine_id}:"):
            self.selected_voice = None
        self._populate()
