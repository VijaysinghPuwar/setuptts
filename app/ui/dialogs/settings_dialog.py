"""Settings dialog."""

import logging
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app import APP_NAME, APP_VERSION
from app.config.settings import AppSettings
from app.services import compression
from app.utils.app_logging import log_file_path
from app.utils.diagnostics import build_kind, environment_text
from app.utils.paths import AppPaths, default_output_dir, open_in_file_manager

logger = logging.getLogger(__name__)


class SettingsDialog(QDialog):
    """
    Simple settings dialog.

    Changes are applied immediately to the settings object when the user
    clicks Save; the caller is responsible for reacting to changed values.
    """

    def __init__(
        self,
        settings: AppSettings,
        paths: AppPaths | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._paths = paths or AppPaths()
        self.engines_changed = False
        self.selected_engine_voice: str | None = None
        self.setWindowTitle(f"Settings — {APP_NAME} {APP_VERSION}")
        self.setMinimumWidth(520)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self._build_ui()
        self._load_values()

    # ------------------------------------------------------------------ #

    def _build_ui(self) -> None:
        # The settings content scrolls, with the button row pinned below it.
        # Word-wrapped labels report a height-for-width that a plain dialog
        # layout underestimates, which previously clipped both the note under
        # the checkbox and the Save/Cancel row. Scrolling also keeps the dialog
        # usable on short screens and at large system font sizes.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("dialogScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        content = QWidget()
        content.setObjectName("dialogScrollInner")
        root = QVBoxLayout(content)
        root.setContentsMargins(28, 22, 28, 20)
        root.setSpacing(8)

        # Version first, above the fold: "which version are you on?" is the
        # first question in any support conversation.
        self._version_banner = QLabel(f"{APP_NAME} version {APP_VERSION}")
        self._version_banner.setObjectName("dialogVersion")
        self._version_banner.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._version_banner.setAccessibleName(f"Installed version {APP_VERSION}")
        root.addWidget(self._version_banner)

        # ── General ────────────────────────────────────────────────── #
        root.addWidget(self._section_title("General"))

        folder_label = QLabel("Default save folder")
        folder_label.setObjectName("dialogFieldLabel")
        root.addWidget(folder_label)
        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self._output_dir_edit = QLineEdit()
        self._output_dir_edit.setPlaceholderText(default_output_dir())
        self._output_dir_edit.setAccessibleName("Default save folder")
        dir_row.addWidget(self._output_dir_edit, 1)
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse_output_dir)
        dir_row.addWidget(browse_btn)
        root.addLayout(dir_row)
        root.addWidget(self._note(
            "New audio files are saved here unless you pick another folder "
            "in the Export section."
        ))

        # ── Voice ──────────────────────────────────────────────────── #
        root.addWidget(self._section_title("Voice"))
        root.addWidget(self._note(
            "Your voice and speed are remembered automatically between sessions."
        ))

        # Kept short: a checkbox label can't wrap, so its width is a hard
        # minimum for the whole dialog (the long form overflowed on Windows).
        self._auto_voice_checkbox = QCheckBox("Auto-match voice to text")
        root.addWidget(self._auto_voice_checkbox)
        root.addWidget(self._note(
            "When the selected voice doesn't suit the text's language (for "
            "example an English voice for Hindi text), switch to the "
            "recommended voice instead of asking first."
        ))

        engines_btn = QPushButton("TTS Engines…")
        engines_btn.setToolTip(
            "Install or manage Kokoro-82M, Qwen3-TTS, Chatterbox TTS, and "
            "Apple Premium Voices"
        )
        engines_btn.clicked.connect(self._open_engines_dialog)
        engines_row = QHBoxLayout()
        engines_row.addWidget(engines_btn)
        engines_row.addStretch()
        root.addLayout(engines_row)

        # ── Audio file size ────────────────────────────────────────── #
        root.addWidget(self._section_title("Audiobook compression"))
        root.addWidget(self._note(
            "Saved MP3 files are compressed for spoken word, so long "
            "audiobooks take far less space. Applies to new files."
        ))
        self._compression_combo = QComboBox()
        self._compression_combo.setAccessibleName("Audiobook compression")
        for level in compression.LEVELS:
            self._compression_combo.addItem(compression_choice_text(level), level)
        self._compression_combo.currentIndexChanged.connect(self._update_compression_note)
        # Sized by a character count, not by its longest entry: a combo box
        # otherwise demands that entry's full width, which under Windows'
        # wider font (or large text) forced the dialog past its 520 px.
        self._compression_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._compression_combo.setMinimumContentsLength(18)
        self._compression_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        root.addWidget(self._compression_combo)
        self._compression_note = self._note("")
        root.addWidget(self._compression_note)

        # ── Graphics card (Windows only) ───────────────────────────── #
        self._gpu_status_label: QLabel | None = None
        if sys.platform == "win32":
            root.addWidget(self._section_title("Graphics card"))
            root.addWidget(self._note(
                "Run offline voices on an NVIDIA graphics card — often several "
                "times faster."
            ))
            self._gpu_status_label = QLabel()
            self._gpu_status_label.setObjectName("dialogFieldLabel")
            self._gpu_status_label.setWordWrap(True)
            root.addWidget(self._gpu_status_label)
            gpu_btn = QPushButton("GPU Settings…")
            gpu_btn.clicked.connect(self._open_gpu_dialog)
            gpu_row = QHBoxLayout()
            gpu_row.addWidget(gpu_btn)
            gpu_row.addStretch()
            root.addLayout(gpu_row)
            self._refresh_gpu_status()

        # ── Logs ───────────────────────────────────────────────────── #
        root.addWidget(self._section_title("Logs & Troubleshooting"))
        root.addWidget(self._note(
            "If something goes wrong, the log file helps explain why. You can "
            "attach it when reporting a problem."
        ))

        self._log_file_label = _PathLabel()
        root.addWidget(self._log_file_label)

        # One button per row: under Windows' wider font even two abreast
        # came close to overflowing a 520 px dialog.
        open_folder_btn = QPushButton("Open Logs Folder")
        open_folder_btn.clicked.connect(self._open_logs_folder)
        open_file_btn = QPushButton("Open Current Log")
        open_file_btn.clicked.connect(self._open_log_file)
        self._copy_path_btn = QPushButton("Copy Log Path")
        self._copy_path_btn.clicked.connect(self._copy_log_path)
        self._copy_diag_btn = QPushButton("Copy Diagnostic Info")
        self._copy_diag_btn.setToolTip(
            "Copies the app version, operating system and log location — "
            "paste it into a bug report."
        )
        self._copy_diag_btn.clicked.connect(self._copy_diagnostics)
        column = QVBoxLayout()   # shared column → equal button widths
        column.setSpacing(6)
        for btn in (open_folder_btn, open_file_btn, self._copy_path_btn,
                    self._copy_diag_btn):
            column.addWidget(btn)
        row = QHBoxLayout()
        row.addLayout(column)
        row.addStretch()
        root.addLayout(row)

        # ── About ──────────────────────────────────────────────────── #
        root.addWidget(self._section_title("About"))

        version_lbl = QLabel(f"Version {APP_VERSION} · {build_kind()}")
        version_lbl.setObjectName("dialogVersion")
        version_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(version_lbl)
        root.addWidget(self._note(
            "Online voices are generated by Microsoft's neural voice service "
            "and need an internet connection; offline voices run entirely on "
            "this computer."
        ))

        data_row = QHBoxLayout()
        data_row.setSpacing(8)
        data_caption = QLabel("App data:")
        data_caption.setObjectName("metaLabel")
        data_row.addWidget(data_caption)
        self._data_dir_label = _PathLabel()
        data_row.addWidget(self._data_dir_label, 1)
        root.addLayout(data_row)
        root.addStretch()

        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        # ── Buttons (pinned below the scroll area) ─────────────────── #
        button_bar = QWidget()
        button_bar.setObjectName("dialogButtonBar")
        bl = QHBoxLayout(button_bar)
        bl.setContentsMargins(28, 12, 28, 16)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        bl.addWidget(buttons)
        outer.addWidget(button_bar)

        self.resize(560, 620)

    # ------------------------------------------------------------------ #

    def _load_values(self) -> None:
        self._output_dir_edit.setText(self._settings.output_dir)
        self._auto_voice_checkbox.setChecked(
            self._settings.auto_switch_recommended_voice
        )
        index = self._compression_combo.findData(self._settings.compression)
        self._compression_combo.setCurrentIndex(max(0, index))
        self._update_compression_note()
        self._data_dir_label.set_path(str(self._paths.data_dir))
        self._log_file_label.set_path(str(self._log_file_path()))

    def _browse_output_dir(self) -> None:
        current = self._output_dir_edit.text() or default_output_dir()
        path = QFileDialog.getExistingDirectory(self, "Select Default Output Folder", current)
        if path:
            self._output_dir_edit.setText(path)

    def _save(self) -> None:
        self._settings.output_dir = self._output_dir_edit.text().strip()
        self._settings.auto_switch_recommended_voice = self._auto_voice_checkbox.isChecked()
        level = self._compression_combo.currentData()
        if level != self._settings.compression:
            self._settings.compression_user_set = True
        self._settings.compression = level
        self._settings.save()
        self.accept()

    def _update_compression_note(self) -> None:
        level = self._compression_combo.currentData()
        self._compression_note.setText(compression_note_text(level))

    # ------------------------------------------------------------------ #
    # Graphics card                                                        #
    # ------------------------------------------------------------------ #

    def _refresh_gpu_status(self) -> None:
        if self._gpu_status_label is not None:
            self._gpu_status_label.setText(gpu_status_text(self._settings))

    def _open_gpu_dialog(self) -> None:
        from app.ui.dialogs.gpu_dialog import GpuDialog

        dialog = GpuDialog(self._settings, self)
        dialog.exec()
        self._refresh_gpu_status()

    def _open_engines_dialog(self) -> None:
        from app.ui.dialogs.engine_install_dialog import EngineHubDialog

        dialog = EngineHubDialog(self)
        dialog.exec()
        if dialog.changed:
            self.engines_changed = True
            if dialog.selected_voice:
                self.selected_engine_voice = dialog.selected_voice

    # ------------------------------------------------------------------ #
    # Log shortcuts                                                        #
    # ------------------------------------------------------------------ #

    def _log_file_path(self) -> Path:
        return log_file_path(self._paths.log_dir)

    def _open_logs_folder(self) -> None:
        log_dir = self._paths.log_dir
        if not log_dir.exists():
            QMessageBox.information(
                self, "Logs Folder",
                f"The logs folder does not exist yet:\n\n{log_dir}"
            )
            return
        open_in_file_manager(log_dir)

    def _open_log_file(self) -> None:
        log_file = self._log_file_path()
        if not log_file.exists():
            QMessageBox.information(
                self, "Log File",
                "No log file has been created yet.\n\n"
                f"Expected location:\n{log_file}"
            )
            return
        # Open it in the default text viewer; fall back to showing it in its
        # folder if no app is associated with .log files.
        if not open_in_file_manager(log_file):
            open_in_file_manager(log_file, reveal=True)

    def _copy_log_path(self) -> None:
        log_file = self._log_file_path()
        QApplication.clipboard().setText(str(log_file))
        # Briefly rename button text as a visual confirmation
        btn = self._copy_path_btn
        btn.setText("Copied ✓")
        QTimer.singleShot(1500, btn, lambda: btn.setText("Copy Log Path"))

    def _copy_diagnostics(self) -> None:
        text = environment_text({
            "Log file": str(self._log_file_path()),
            "App data": str(self._paths.data_dir),
        })
        QApplication.clipboard().setText(text)
        logger.info("Diagnostic info copied to clipboard")
        btn = self._copy_diag_btn
        btn.setText("Copied ✓")
        QTimer.singleShot(1500, btn, lambda: btn.setText("Copy Diagnostic Info"))

    # ------------------------------------------------------------------ #

    @staticmethod
    def _section_title(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("dialogSectionTitle")
        return lbl

    @staticmethod
    def _note(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setObjectName("metaLabel")
        return lbl


def compression_choice_text(level: str) -> str:
    """Short combo-box entry for a compression level."""
    profile = compression.profile_for(level)
    if profile is None:
        return "Off — original quality"
    suffix = " (recommended)" if level == compression.DEFAULT_LEVEL else ""
    return f"{profile.label} — about {profile.mb_per_hour:.0f} MB per hour{suffix}"


def compression_note_text(level: str) -> str:
    """What a compression level means in practice, for the note under the box."""
    profile = compression.profile_for(level)
    if profile is None:
        return ("Files keep the voice's native quality: 48 kbit/s for online "
                "voices (about 22 MB per hour), 64 kbit/s for offline voices.")
    return f"{profile.description}. {profile.bitrate_kbps} kbit/s MP3."


def gpu_status_text(settings: AppSettings) -> str:
    """One-line GPU support status, cheap enough for opening Settings (no nvidia-smi)."""
    from app.services import gpu_accel

    try:
        mode = settings.gpu_mode
        if mode == "cpu":
            return "Processor"
        installed = gpu_accel.pack_installed()
        if not installed:
            # Nothing downloaded (or no NVIDIA card at all): the processor
            # is what runs, and that is not a problem worth flagging.
            return "Processor"
        check = gpu_accel.load_check()
        use, _why = gpu_accel.decide(mode, installed, check)
        if mode == "gpu":
            text = "Graphics card"
        elif use:
            name = str((check or {}).get("gpu_name") or "NVIDIA graphics card")
            text = f"Automatic — graphics card ({name})"
        else:
            text = "Automatic — processor"
        if use and gpu_accel.failure():
            text += " (stopped working this session; using the processor)"
        return text
    except Exception:  # noqa: BLE001 - never break Settings over this
        logger.warning("Could not read GPU support status", exc_info=True)
        return "Unknown"


# ---------------------------------------------------------------------- #
# Elide-aware path label                                                  #
# ---------------------------------------------------------------------- #

class _PathLabel(QLabel):
    """
    Single-line label that elides a long filesystem path in the middle.

    A plain QLabel reports the full path as its minimum width, which blows
    out the form layout and pushes the row labels out of the dialog.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pathLabel")
        self._full_path = ""
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(120)

    def sizeHint(self):  # type: ignore[override]
        # Elided text should never ask for more width than it is given —
        # the full path is what the tooltip is for.
        hint = super().sizeHint()
        hint.setWidth(self.minimumWidth())
        return hint

    def set_path(self, path: str) -> None:
        self._full_path = path
        self.setToolTip(path)
        self._apply_elide()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self) -> None:
        if not self._full_path:
            self.setText("")
            return
        metrics = QFontMetrics(self.font())
        self.setText(
            metrics.elidedText(self._full_path, Qt.ElideMiddle, max(60, self.width()))
        )
