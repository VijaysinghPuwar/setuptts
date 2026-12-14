"""
Output / Controls Panel — right sidebar.

Architecture
------------
All generation goes through a JobQueue (app/workers/job_queue.py).
The user can submit as many jobs as they like without waiting;
up to 2 run in parallel and the rest queue automatically.

The Generate button is always enabled whenever there is input text —
it never enters a global "busy" disabled state.

Per-job progress is shown in the ACTIVE JOBS section that appears
below the export card while at least one job is running or queued.
Completed jobs move to the history panel (bottom of main window).

Real progress
-------------
Progress goes from 3 % → 95 % driven by real WordBoundary events from
the edge_tts streaming API, then jumps to 100 % when the file is saved.
No fake static percentage.

Layout
------
Everything above the divider scrolls; the primary CTA is pinned below it so
it stays reachable at every window size, down to the 780x520 minimum.

  ┌─ VOICE ─────────────────────────────────────────────────┐ ╮
  │ [Search voices…_______________________________________] │ │
  │ [All Languages____________▾] [All▾]                     │ │
  │ [Ava · Female · English (US)__________________________▾]│ │
  │ [▶ Preview Voice]                                       │ │
  ├─ SPEED ─────────────────────────────────────────── +5% ─┤ │ scrolls
  │ Slower ●────────────────────────────────────── Faster   │ │
  ├─ EXPORT ────────────────────────────────────────────────┤ │
  │ File Name                                               │ │
  │ [output.mp3__________________________________________]  │ │
  │ Save To                                                 │ │
  │ [/Users/.../Desktop________________________________][Brw]│ │
  ├─ ACTIVE JOBS ──────────────────────────────── (hidden)  ┤ │
  │ ▶ chapter1.mp3                                    [✕]  │ │
  │   Ava · English (US)                             45%    │ │
  │   ▓▓▓▓▓▓▓▓▓░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░  │ │
  │   [REMOTE] streaming audio from server                  │ │
  │   812 chars/s · ETA 1:20 · chunk 3/~7                   │ ╯
  ├─────────────────────────────────────────────────────────┤
  │ [           Generate & Export MP3                    ]  │   pinned
  └─────────────────────────────────────────────────────────┘

Styling note
------------
Container widgets in this panel must not carry inline stylesheets.  A
widget-level stylesheet overrides the application stylesheet for the widget
*and every descendant*, which silently strips the background from all the
cards, inputs and buttons nested inside.  Use an objectName plus a rule in
app/assets/styles/app.qss instead.
"""

import logging
import re
import shutil
import time
import warnings
from html import escape as html_escape
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from app.config.settings import AppSettings
from app.models.job import Job, JobStatus
from app.models.voice import Voice, persona_name
from app.services.local_tts import (
    SOURCE_CHATTERBOX,
    SOURCE_KOKORO,
    SOURCE_ONLINE,
    SOURCE_PIPER,
    SOURCE_QWEN3,
    SOURCE_SYSTEM,
    list_local_voices,
    source_of,
)
from app.services import tts_engines
from app.services.history_service import HistoryService
from app.services.system_tts import current_short_name
from app.services.tts_quality import (
    VoiceCompatibilityAssessment,
    assess_voice_compatibility,
    build_guidance_profile,
)
from app.utils.errors import split_error
from app.utils.output_paths import (
    check_output_path,
    next_free_path,
    normalise_filename,
)
from app.utils.paths import AppPaths, default_output_dir, open_in_file_manager
from app.workers.job_queue import JobItem, JobQueue
from app.workers.chunk_store import ResumeCandidate, ChunkStore
from app.workers.preview_worker import PreviewWorker
from app.workers.thread_shutdown import stop_threads
from app.workers.voice_loader import VoiceLoaderWorker

logger = logging.getLogger(__name__)

_ROLE_SHORT_NAME = Qt.UserRole
_ROLE_IS_RECENT  = Qt.UserRole + 1


# ══════════════════════════════════════════════════════════════════════ #
#  Main panel                                                            #
# ══════════════════════════════════════════════════════════════════════ #

class OutputPanel(QWidget):
    """
    Right-side controls: voice picker, speed, export form, job queue.

    Signals
    -------
    job_completed(Job)   Forwarded to the history panel.
    status_message(str)  Short message for the window status bar.
    """

    job_completed  = Signal(object)   # Job model instance
    status_message = Signal(str)
    settings_requested = Signal()     # "Change" next to the compression level

    def __init__(
        self,
        settings: AppSettings,
        history:  HistoryService,
        parent:   QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._history  = history

        # Voice state
        self._all_voices:      list[Voice] = []
        self._filtered_voices: list[Voice] = []
        self._voice_loader: VoiceLoaderWorker | None = None
        self._preview_worker: PreviewWorker | None = None
        self._current_text = ""
        self._compatibility: VoiceCompatibilityAssessment | None = None
        self._guidance_cache: tuple[tuple[int, int], object] | None = None
        self._visible_recommended_voice: str | None = None
        self._resume_candidates: list[ResumeCandidate] = []
        self._generate_debouncing = False
        self._preview_failed = False
        # Keep old voice-loader workers alive until their thread exits.
        # Without this, replacing self._voice_loader on retry can cause
        # the old QThread object to be GC-collected mid-run → crash.
        self._finishing_workers: list[QThread] = []

        # Job queue — allows multiple concurrent exports
        self._queue    = JobQueue(parent=self)
        self._job_rows: dict[str, "_JobRowWidget"] = {}

        # Failure dialog queue — prevents stacking multiple error dialogs when
        # two concurrent jobs fail near-simultaneously (exec() re-enters the
        # event loop, which can fire a second _on_job_failed before the first
        # dialog is dismissed).
        self._failure_dialog_queue: list = []   # list[JobItem]
        self._failure_dialog_active = False

        # Debounce voice-filter rebuilds so rapid search typing doesn't
        # hammer the combo (400+ addItem() calls per keystroke).
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(150)
        self._filter_timer.timeout.connect(self._apply_filters)

        self.setObjectName("sidePanel")
        # Density level; MainWindow re-derives it from the window height on
        # every resize.  Comfortable until then.
        self._density = self.DENSITY_COMFORTABLE
        self._build_ui()
        self._connect_signals()
        self._apply_settings()
        self._start_voice_load()
        self._refresh_resume_jobs()

    # ------------------------------------------------------------------ #
    # Public API (used by MainWindow)                                     #
    # ------------------------------------------------------------------ #

    def get_selected_voice(self) -> str:
        idx = self._voice_combo.currentIndex()
        if 0 <= idx < self._voice_combo.count():
            name = self._voice_combo.itemData(idx, _ROLE_SHORT_NAME)
            if name:
                return name
        return self._settings.voice

    def _has_visible_voice(self) -> bool:
        idx = self._voice_combo.currentIndex()
        return (
            self._voice_combo.isEnabled()
            and 0 <= idx < self._voice_combo.count()
            and bool(self._voice_combo.itemData(idx, _ROLE_SHORT_NAME))
        )

    def get_rate_string(self) -> str:
        return self._settings.rate_string()

    def get_volume_string(self) -> str:
        return self._settings.volume_string()

    def get_output_path(self) -> str:
        folder = self._output_folder()
        return str(Path(folder) / normalise_filename(self._filename_edit.text()))

    def _output_folder(self) -> str:
        return self._folder_edit.text().strip() or default_output_dir()

    # ---- Lifecycle / queue state (used by MainWindow) -----------------

    def is_busy(self) -> bool:
        """True if any TTS jobs are running or pending."""
        return self._queue.is_busy()

    @property
    def running_count(self) -> int:
        return self._queue.running_count

    @property
    def pending_count(self) -> int:
        return self._queue.pending_count

    def shutdown(self) -> None:
        """
        Stop all workers cleanly.  Called from MainWindow.closeEvent before
        accepting the close — blocks briefly waiting for threads to exit.

        Signals are disconnected first so that queued cross-thread signals
        cannot fire on destroyed widget objects after we return.
        """
        self._queue.cancel_all()

        stopping: list[tuple[str, QThread]] = []
        for name, worker in [
            ("voice_loader", self._voice_loader),
            ("preview",      self._preview_worker),
        ]:
            if worker is None or not isinstance(worker, QThread):
                continue
            if not worker.isRunning():
                continue
            logger.info("Stopping worker: %s", name)
            stopping.append((name, worker))

            # Disconnect all signals first.  Any signals already queued in
            # the Qt event loop will become no-ops after disconnection, so
            # they cannot call back into widgets that are being destroyed.
            #
            # Disconnecting a signal that has no connections makes PySide6
            # emit a RuntimeWarning (via warnings.warn, so try/except cannot
            # catch it).  That is expected here — we disconnect defensively,
            # without tracking which signals were wired up — so the warning is
            # suppressed rather than left to spam the log on every shutdown.
            with warnings.catch_warnings():
                # PySide6 6.11 prefixes this with "libpyside: ", so match
                # anywhere in the message rather than anchoring at the start.
                warnings.filterwarnings(
                    "ignore",
                    message=".*Failed to disconnect.*",
                    category=RuntimeWarning,
                )
                for sig_name in ("loaded", "failed", "started_playing",
                                  "playback_finished", "progress",
                                  "status_changed", "completed"):
                    sig = getattr(worker, sig_name, None)
                    if sig is None:
                        continue
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):
                        pass

        stopping += [("finishing", w) for w in self._finishing_workers if w.isRunning()]
        # Interrupted, cancelled and waited for together; one that will not
        # stop in time is left to exit with the process (and kept referenced)
        # rather than terminate()d while it runs Python code.
        stop_threads(stopping, budget_s=4.0, min_wait_s=1.0)
        self._finishing_workers.clear()

        # Threads from closed Get Voices / GPU dialogs (a stuck download).
        from app.ui.dialogs.voice_manager_dialog import stop_orphans
        stop_orphans()

    # ------------------------------------------------------------------ #
    # UI construction                                                      #
    # ------------------------------------------------------------------ #

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # NOTE: do *not* set an inline stylesheet on the scroll area or its
        # inner widget.  A widget-level stylesheet takes precedence over the
        # application stylesheet for the widget *and all of its descendants*,
        # which silently strips every background in this panel (cards, inputs,
        # and the green Generate CTA all fall back to the bare window colour).
        # Transparency is expressed in app.qss via #sideScroll / #sideScrollInner.
        scroll = QScrollArea()
        scroll.setObjectName("sideScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        self._scroll = scroll

        inner = QWidget()
        inner.setObjectName("sideScrollInner")
        il = QVBoxLayout(inner)
        il.setContentsMargins(8, 8, 8, 8)
        il.setSpacing(6)
        self._scroll_inner_layout = il

        il.addWidget(self._build_voice_section())
        il.addWidget(self._build_speed_section())
        il.addWidget(self._build_export_section())

        # Active jobs card — hidden until first job is submitted
        self._jobs_card = self._build_jobs_section()
        il.addWidget(self._jobs_card)

        il.addStretch()
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # The primary CTA lives *outside* the scroll area so it can never be
        # pushed below the fold on a short window.
        root.addWidget(self._build_action_footer())

    # ── Voice ─────────────────────────────────────────────────────────── #

    def _build_voice_section(self) -> QFrame:
        card = _card()
        ly = QVBoxLayout(card)
        ly.setContentsMargins(12, 10, 12, 10)
        ly.setSpacing(5)

        # Header: label + count
        hdr = QHBoxLayout()
        hdr.addWidget(_section_label("VOICE"))
        hdr.addStretch()
        self._voice_count_label = QLabel("")
        self._voice_count_label.setObjectName("metaLabel")
        hdr.addWidget(self._voice_count_label)
        # Preview progress ("Playing…") takes the count's place while shown.
        self._preview_status = QLabel("")
        self._preview_status.setObjectName("metaLabel")
        self._preview_status.hide()
        hdr.addWidget(self._preview_status)
        self._get_voices_btn = QPushButton("+ Get voices")
        self._get_voices_btn.setObjectName("headerLinkButton")
        self._get_voices_btn.setToolTip(
            "Download and manage offline voices and local TTS engines\n"
            "(Kokoro-82M, Qwen3-TTS, Chatterbox TTS, and Piper)")
        hdr.addWidget(self._get_voices_btn)
        ly.addLayout(hdr)

        # Where the voice comes from: Microsoft's online service, an offline
        # neural voice (Kokoro HD or Piper), or a voice built into the OS.
        tabs = QFrame()
        tabs.setObjectName("sourceTabs")
        tl = QHBoxLayout(tabs)
        tl.setContentsMargins(1, 1, 1, 1)
        tl.setSpacing(1)
        self._source_group = QButtonGroup(self)
        self._source_group.setExclusive(True)
        self._source_buttons: dict[str, QPushButton] = {}
        for key, label, tip in _SOURCE_TABS:
            btn = _SourceTab(label)
            btn.setObjectName("sourceTab")
            btn.setCheckable(True)
            btn.setToolTip(tip)
            btn.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
            btn.setProperty("sourceKey", key)
            self._source_group.addButton(btn)
            self._source_buttons[key] = btn
            tl.addWidget(btn, 1)
        self._source_buttons[""].setChecked(True)
        ly.addWidget(tabs)

        # Search gets its own full-width row; the filters share the next one.
        # Packing all three onto one row let the language combo's sizeHint
        # (driven by its longest locale name) squeeze search down to a stub.
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Search voices…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setMinimumWidth(120)
        ly.addWidget(self._search_edit)

        sf = QHBoxLayout()
        sf.setSpacing(5)

        self._lang_combo = _ElidingComboBox()
        self._lang_combo.addItem("All Languages", userData="")
        self._lang_combo.setMaxVisibleItems(18)
        # Do not let the widest locale name dictate the layout width.
        self._lang_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._lang_combo.setMinimumContentsLength(10)
        self._lang_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        sf.addWidget(self._lang_combo, 1)

        self._gender_combo = QComboBox()
        self._gender_combo.addItems(["All", "Female", "Male"])
        self._gender_combo.setMinimumWidth(76)
        self._gender_combo.setMaximumWidth(96)
        sf.addWidget(self._gender_combo)
        ly.addLayout(sf)

        # Voice selector
        self._voice_combo = _ElidingComboBox()
        self._voice_combo.addItem("Loading voices…")
        self._voice_combo.setEnabled(False)
        self._voice_combo.setMaxVisibleItems(16)
        self._voice_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._voice_combo.setMinimumContentsLength(12)
        self._voice_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

        # Preview sits beside the picker rather than on a row of its own:
        # every row here is a row a short window cannot show.
        voice_row = QHBoxLayout()
        voice_row.setSpacing(5)
        voice_row.addWidget(self._voice_combo, 1)

        self._preview_btn = QPushButton("▶")
        self._preview_btn.setObjectName("previewIconButton")
        self._preview_btn.setEnabled(False)
        self._preview_btn.setToolTip("Preview — play a short sample of this voice")
        self._preview_btn.setAccessibleName("Preview voice")
        voice_row.addWidget(self._preview_btn)

        self._stop_preview_btn = QPushButton("■")
        self._stop_preview_btn.setObjectName("stopPreviewButton")
        self._stop_preview_btn.setToolTip("Stop the preview")
        self._stop_preview_btn.setAccessibleName("Stop preview")
        self._stop_preview_btn.hide()
        voice_row.addWidget(self._stop_preview_btn)
        ly.addLayout(voice_row)

        self._voice_warning = QFrame()
        self._voice_warning.setObjectName("voiceWarning")
        warning_layout = QVBoxLayout(self._voice_warning)
        warning_layout.setContentsMargins(10, 8, 10, 8)
        warning_layout.setSpacing(6)

        self._voice_warning_label = QLabel("")
        self._voice_warning_label.setObjectName("voiceWarningText")
        self._voice_warning_label.setWordWrap(True)
        warning_layout.addWidget(self._voice_warning_label)

        self._use_recommended_voice_btn = QPushButton("Use Recommended Voice")
        self._use_recommended_voice_btn.setObjectName("ghostButton")
        warning_layout.addWidget(self._use_recommended_voice_btn, alignment=Qt.AlignLeft)
        self._voice_warning.hide()
        ly.addWidget(self._voice_warning)

        # Error state
        self._voice_error_label = QLabel()
        self._voice_error_label.setObjectName("statusError")
        self._voice_error_label.setWordWrap(True)
        self._voice_error_label.hide()
        ly.addWidget(self._voice_error_label)

        self._retry_voices_btn = QPushButton("Retry")
        self._retry_voices_btn.setObjectName("ghostButton")
        self._retry_voices_btn.hide()
        ly.addWidget(self._retry_voices_btn, alignment=Qt.AlignLeft)

        self._pending_install_engine = ""
        self._pending_install_voice = ""
        self._install_engine_btn = QPushButton("Install Kokoro-82M…")
        self._install_engine_btn.setObjectName("ghostButton")
        self._install_engine_btn.hide()
        ly.addWidget(self._install_engine_btn, alignment=Qt.AlignLeft)


        return card

    # ── Speed ─────────────────────────────────────────────────────────── #

    def _build_speed_section(self) -> QFrame:
        card = _card()
        ly = QVBoxLayout(card)
        ly.setContentsMargins(12, 8, 12, 8)
        ly.setSpacing(3)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        hdr.addWidget(_section_label("SPEED"))
        hdr.addStretch()
        # Only offered when there is something to reset — at 0 % it would be
        # a button that does nothing.
        self._rate_reset_btn = QPushButton("Reset")
        self._rate_reset_btn.setObjectName("quietGhostButton")
        self._rate_reset_btn.setToolTip("Back to normal speed (0%)")
        self._rate_reset_btn.hide()
        hdr.addWidget(self._rate_reset_btn)
        self._rate_value_label = QLabel("+5%")
        self._rate_value_label.setObjectName("rateValue")
        hdr.addWidget(self._rate_value_label)
        ly.addLayout(hdr)

        self._rate_slider = QSlider(Qt.Horizontal)
        self._rate_slider.setRange(-50, 100)
        self._rate_slider.setValue(5)
        self._rate_slider.setSingleStep(5)
        self._rate_slider.setPageStep(10)
        self._rate_slider.setAccessibleName("Speaking speed")
        self._rate_slider.setToolTip("Speaking speed (−50% to +100%)")
        ly.addWidget(self._rate_slider)

        hints = QHBoxLayout()
        slow = QLabel("Slower"); slow.setObjectName("metaLabel")
        fast = QLabel("Faster"); fast.setObjectName("metaLabel")
        hints.addWidget(slow); hints.addStretch(); hints.addWidget(fast)
        ly.addLayout(hints)

        return card

    # ── Export form ───────────────────────────────────────────────────── #

    def _build_export_section(self) -> QFrame:
        card = _card()
        ly = QVBoxLayout(card)
        ly.setContentsMargins(12, 10, 12, 12)
        ly.setSpacing(0)

        ly.addWidget(_section_label("EXPORT"))
        ly.addSpacing(8)

        # File name
        ly.addWidget(_field_label("File Name"))
        ly.addSpacing(3)
        self._filename_edit = QLineEdit()
        self._filename_edit.setPlaceholderText("output.mp3")
        self._filename_edit.setText("output.mp3")
        ly.addWidget(self._filename_edit)
        ly.addSpacing(8)

        # Save location
        ly.addWidget(_field_label("Save To"))
        ly.addSpacing(3)
        folder_row = QHBoxLayout()
        folder_row.setSpacing(5)
        self._folder_edit = QLineEdit()
        self._folder_edit.setPlaceholderText("Choose folder…")
        self._folder_edit.setReadOnly(True)
        self._folder_edit.setMinimumWidth(120)
        self._folder_edit.setStyleSheet(
            "QLineEdit { color: #9A9A9F; } QLineEdit:focus { border-color: #2C2C30; }"
        )
        folder_row.addWidget(self._folder_edit, 1)
        self._browse_btn = QPushButton("Browse")
        folder_row.addWidget(self._browse_btn)
        ly.addLayout(folder_row)
        ly.addSpacing(8)

        # Audiobook compression in force, so a smaller file is no surprise.
        self._compression_label = QLabel()
        self._compression_label.setObjectName("compressionLabel")
        self._compression_label.setWordWrap(True)
        self._compression_label.setTextFormat(Qt.RichText)
        self._compression_label.setTextInteractionFlags(Qt.LinksAccessibleByMouse
                                                        | Qt.LinksAccessibleByKeyboard)
        self._compression_label.linkActivated.connect(lambda _l: self.settings_requested.emit())
        ly.addWidget(self._compression_label)
        self.refresh_compression_label()

        return card

    def refresh_compression_label(self) -> None:
        """Show the compression level new files will be saved with."""
        from app.services import compression

        level = self._settings.compression
        profile = compression.profile_for(level)
        if profile is None:
            summary = "Off (original quality)"
        else:
            summary = f"{profile.label} · ~{profile.mb_per_hour:.0f} MB/hour"
        self._compression_label.setText(
            f'<span style="color:#9A9A9F;">Compression: {summary}</span>'
            f'&nbsp;&nbsp;<a href="settings" style="color:#0A84FF; text-decoration:none;">'
            f'Change</a>'
        )
        self._compression_label.setAccessibleName(f"Audiobook compression: {summary}")
        self._compression_label.setToolTip(
            "Saved MP3 files are compressed for spoken word. Change the level in Settings."
        )

    # ── Pinned action footer (never scrolls away) ─────────────────────── #

    def _build_action_footer(self) -> QWidget:
        """
        Primary CTA + resume controls, pinned to the bottom of the sidebar.

        Kept outside the QScrollArea so that "Generate & Export MP3" stays
        reachable at every window height, including the window minimum.

        Everything below the CTA is *secondary*: it must never grow tall
        enough to starve the scroll viewport above it.  The footer is what
        the scroll area has to give way to, so a wrapping paragraph in here
        costs three lines of voice/speed/export controls.  Both hints are
        therefore single-line and elided, with the full text on the tooltip,
        and both collapse entirely in compact mode (see set_compact).
        """
        footer = QWidget()
        footer.setObjectName("actionFooter")
        ly = QVBoxLayout(footer)
        ly.setContentsMargins(12, 10, 12, 10)
        ly.setSpacing(0)
        self._footer_layout = ly

        # Generate button — always available when text exists.
        # "&&" renders as a literal ampersand; a single "&" would be swallowed
        # as a keyboard mnemonic and show up as "Generate Export MP3".
        self._generate_btn = _AdaptiveLabelButton([
            "Generate && Export MP3",
            "Generate MP3",
            "Generate",
        ])
        self._generate_btn.setObjectName("generateButton")
        self._generate_btn.setEnabled(False)
        self._generate_btn.setToolTip("Create the MP3 file  —  Ctrl+Enter")
        self._generate_btn.setAccessibleName("Generate and export MP3")
        ly.addWidget(self._generate_btn)

        # Hint shown when no text.  Elided rather than wrapped: a second line
        # here is a second line stolen from the controls above.
        self._generate_hint = _ElidingLabel(
            "Type or paste text on the left to get started", mode=Qt.ElideRight
        )
        self._generate_hint.setObjectName("hintLabel")
        self._generate_hint.setAlignment(Qt.AlignCenter)
        self._generate_hint.setToolTip("Type or paste text on the left to get started")
        ly.addSpacing(5)
        ly.addWidget(self._generate_hint)

        ly.addSpacing(6)
        self._resume_job_btn = _AdaptiveLabelButton(
            ["Resume Saved Job", "Resume Job", "Resume"]
        )
        self._resume_job_btn.setObjectName("ghostButton")
        self._resume_job_btn.hide()
        ly.addWidget(self._resume_job_btn)

        self._resume_job_hint = _ElidingLabel("", mode=Qt.ElideRight)
        self._resume_job_hint.setObjectName("resumeHint")
        self._resume_job_hint.hide()
        ly.addWidget(self._resume_job_hint)

        return footer

    # ── Height-aware density ──────────────────────────────────────────── #

    #: Density levels, loosest first.  MainWindow picks one from the window
    #: height; see DENSITY_* in app/ui/main_window.py for the thresholds.
    DENSITY_COMFORTABLE = "comfortable"
    DENSITY_COMPACT     = "compact"
    DENSITY_MINIMAL     = "minimal"

    _DENSITIES = (DENSITY_COMFORTABLE, DENSITY_COMPACT, DENSITY_MINIMAL)

    def set_density(self, level: str) -> None:
        """
        Trade padding, then secondary chrome, for scroll-viewport height.

        The sidebar is a scrollable column of controls above a pinned CTA, so
        the viewport between them is what a short window takes its space from.
        At full density that viewport held barely two controls and sliced the
        voice card in half against the footer edge.

        Space is given up in the order that costs the user least:

        ``comfortable``  full padding, both explanatory hints shown.
        ``compact``      tight control padding (app.qss ``[compact="true"]``),
                         hints kept — roughly two more controls fit.
        ``minimal``      also drops the two hints, whose text stays reachable
                         as the tooltip of the widget each one explains.

        The primary CTA keeps a large touch target at every level; it is the
        one control that must stay easy to hit.
        """
        if level not in self._DENSITIES:
            raise ValueError(f"unknown density level: {level!r}")
        if getattr(self, "_density", None) == level:
            return

        previous     = getattr(self, "_density", None)
        self._density = level
        tight        = level != self.DENSITY_COMFORTABLE
        show_hints   = level != self.DENSITY_MINIMAL

        margin = 6 if tight else 10
        self._footer_layout.setContentsMargins(12, margin, 12, margin)
        self._scroll_inner_layout.setSpacing(4 if tight else 6)

        self._generate_hint.setVisible(
            show_hints and not self._generate_btn.isEnabled()
        )
        self._resume_job_hint.setVisible(
            show_hints and bool(self._resume_job_hint.full_text())
        )

        # Tighter control padding — see the compact block in app.qss.  Skip
        # the re-polish when only the hint visibility changed: it walks the
        # whole subtree and runs on every resize that crosses a threshold.
        was_tight = previous is not None and previous != self.DENSITY_COMFORTABLE
        if previous is None or was_tight != tight:
            # A property change only re-evaluates the stylesheet for widgets
            # that are re-polished, and the rules target descendants, so the
            # whole subtree has to be re-polished, not just this panel.
            self.setProperty("compact", "true" if tight else "false")
            style = self.style()
            for widget in [self, *self.findChildren(QWidget)]:
                style.unpolish(widget)
                style.polish(widget)
            # The CTA font size changes with density, so its label has to be
            # re-chosen against the new metrics.
            self._generate_btn.refresh_label()
            self.updateGeometry()

    @property
    def density(self) -> str:
        return self._density

    # ── Active jobs list ──────────────────────────────────────────────── #

    def _build_jobs_section(self) -> QFrame:
        card = _card()
        self._jobs_outer_layout = QVBoxLayout(card)
        self._jobs_outer_layout.setContentsMargins(12, 8, 12, 8)
        self._jobs_outer_layout.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.addWidget(_section_label("ACTIVE JOBS"))
        hdr.addStretch()
        self._jobs_count_label = QLabel("")
        self._jobs_count_label.setObjectName("metaLabel")
        hdr.addWidget(self._jobs_count_label)
        self._jobs_outer_layout.addLayout(hdr)

        # Job rows are inserted here
        self._jobs_list_layout = QVBoxLayout()
        self._jobs_list_layout.setSpacing(4)
        self._jobs_outer_layout.addLayout(self._jobs_list_layout)

        card.hide()
        return card

    # ------------------------------------------------------------------ #
    # Signal wiring                                                        #
    # ------------------------------------------------------------------ #

    def _connect_signals(self) -> None:
        # Voice / filter — search is debounced; lang/gender fire immediately
        self._search_edit.textChanged.connect(
            lambda: self._filter_timer.start()   # restart 150 ms window
        )
        self._lang_combo.currentIndexChanged.connect(self._on_filter_changed)
        self._gender_combo.currentIndexChanged.connect(self._on_filter_changed)
        self._source_group.buttonClicked.connect(lambda _btn: self._on_filter_changed())
        self._get_voices_btn.clicked.connect(self._open_voice_manager)
        self._voice_combo.currentIndexChanged.connect(self._on_voice_selection_changed)
        # A filter can show a voice that isn't the saved one; picking that
        # same row changes no index, but it is a choice and must be saved.
        self._voice_combo.activated.connect(self._on_voice_selection_changed)

        # Speed
        self._rate_slider.valueChanged.connect(self._on_rate_changed)
        self._rate_reset_btn.clicked.connect(lambda: self._rate_slider.setValue(0))

        # Export form
        self._browse_btn.clicked.connect(self._browse_folder)
        self._generate_btn.clicked.connect(self._on_generate)
        self._resume_job_btn.clicked.connect(self._on_resume_saved_job)
        self._retry_voices_btn.clicked.connect(self._start_voice_load)
        self._install_engine_btn.clicked.connect(self._on_install_engine_clicked)

        # Preview
        self._preview_btn.clicked.connect(self._on_preview)
        self._stop_preview_btn.clicked.connect(self._on_stop_preview)
        self._use_recommended_voice_btn.clicked.connect(self._on_use_recommended_voice)

        # Job queue signals
        self._queue.job_submitted.connect(self._on_job_submitted)
        self._queue.job_started.connect(self._on_job_started)
        self._queue.job_progress.connect(self._on_job_progress)
        self._queue.job_status_changed.connect(self._on_job_status_changed)
        self._queue.job_stage_changed.connect(self._on_job_stage_changed)
        self._queue.job_speed_updated.connect(self._on_job_speed_updated)
        self._queue.job_telemetry_updated.connect(self._on_job_telemetry_updated)
        self._queue.job_resumable.connect(self._on_job_resumable)
        self._queue.job_completed.connect(self._on_job_completed)
        self._queue.job_failed.connect(self._on_job_failed)
        self._queue.job_cancelled.connect(self._on_job_cancelled)
        self._queue.worker_exited.connect(lambda _job_id: self._refresh_resume_jobs())

    # ------------------------------------------------------------------ #
    # Called by MainWindow when input text changes                        #
    # ------------------------------------------------------------------ #

    def on_has_text_changed(self, has_text: bool) -> None:
        """Immediate enable/disable of Generate as the editor fills or empties."""
        # Not during the post-click debounce: flushing pending typing on
        # Generate re-enabled the button and let a double-click submit twice.
        self._generate_btn.setEnabled(has_text and not self._generate_debouncing)
        self._generate_hint.setVisible(
            not has_text and self._density != self.DENSITY_MINIMAL
        )

    def on_text_changed(self, text: str) -> None:
        self._current_text = text
        self.on_has_text_changed(bool(text.strip()))
        self._refresh_voice_guidance()

    def trigger_generate(self) -> None:
        """Keyboard shortcut entry point — same rules as clicking the button."""
        if self._generate_btn.isEnabled():
            self._on_generate()

    # ------------------------------------------------------------------ #
    # Settings                                                             #
    # ------------------------------------------------------------------ #

    def _apply_settings(self) -> None:
        self._rate_slider.setValue(self._settings.rate)
        # valueChanged does not fire when the saved rate equals the slider's
        # initial value, so sync the label and Reset button explicitly.
        self._on_rate_changed(self._rate_slider.value())
        folder = self._settings.output_dir or default_output_dir()
        self._set_folder_text(folder)
        idx = self._gender_combo.findText(self._settings.gender_filter)
        if idx >= 0:
            # Silently: _on_filter_changed would save the language and source
            # filters from widgets not restored yet, wiping both at launch.
            self._gender_combo.blockSignals(True)
            self._gender_combo.setCurrentIndex(idx)
            self._gender_combo.blockSignals(False)
        btn = self._source_buttons.get(self._settings.source_filter)
        if btn is not None:
            btn.setChecked(True)

    # ------------------------------------------------------------------ #
    # Voice loading                                                        #
    # ------------------------------------------------------------------ #

    def _start_voice_load(self) -> None:
        # If a previous loader is still running (e.g. retry clicked quickly),
        # disconnect its callbacks so we don't get duplicate _on_voices_loaded
        # calls, and keep a strong Python reference until the thread exits to
        # prevent "QThread destroyed while running" crashes.
        old = self._voice_loader
        if old is not None and old.isRunning():
            old.requestInterruption()
            self._keep_until_finished(old)

        self._voice_error_label.hide()
        self._retry_voices_btn.hide()
        self._hide_voice_guidance()
        self._voice_combo.clear()
        self._voice_combo.addItem("Loading voices…")
        self._voice_combo.setEnabled(False)
        self._lang_combo.setEnabled(False)
        self._gender_combo.setEnabled(False)
        self._preview_btn.setEnabled(False)
        self._voice_combo.setToolTip("")
        self._voice_count_label.setText("Connecting…")

        loader = VoiceLoaderWorker(cache_path=AppPaths().cache_dir / "voices.json")
        # Results carry the loader that produced them: a list an old loader
        # had already queued (Retry clicked just as it finished) must not
        # replace the newer one, nor be read against the new loader's flags.
        loader.loaded.connect(
            lambda voices, w=loader: self._on_loader_result(w, self._on_voices_loaded, voices)
        )
        loader.failed.connect(
            lambda message, w=loader: self._on_loader_result(w, self._on_voices_failed, message)
        )
        self._voice_loader = loader
        loader.start()

    def _keep_until_finished(self, worker: QThread) -> None:
        if worker in self._finishing_workers:
            return
        self._finishing_workers.append(worker)
        worker.finished.connect(
            lambda w=worker: (
                self._finishing_workers.remove(w)
                if w in self._finishing_workers else None
            )
        )

    def _on_loader_result(self, loader, handler, payload) -> None:
        if loader is not self._voice_loader:
            logger.info("Ignoring the result of a replaced voice loader")
            return
        handler(payload)

    def _on_voices_loaded(self, voices: list[Voice]) -> None:
        self._all_voices = voices
        available = {v.short_name for v in voices}
        renamed = {
            old: new
            for old in [self._settings.voice, *self._settings.recently_used_voices]
            if old and (new := current_short_name(old, available)) != old
        }
        if renamed:
            logger.info("System voices renamed by the OS: %s", renamed)
            self._settings.replace_voice_ids(renamed)
        seen: dict[str, str] = {}
        for v in voices:
            if v.locale not in seen:
                seen[v.locale] = _locale_label(v.locale)

        self._lang_combo.blockSignals(True)
        self._lang_combo.clear()
        self._lang_combo.addItem("All Languages", userData="")
        for locale, label in sorted(seen.items(), key=lambda x: x[1]):
            self._lang_combo.addItem(label, userData=locale)
        saved = self._settings.language_filter
        if saved:
            idx = self._lang_combo.findData(saved)
            if idx >= 0:
                self._lang_combo.setCurrentIndex(idx)
        self._lang_combo.blockSignals(False)

        self._lang_combo.setEnabled(True)
        self._gender_combo.setEnabled(True)
        self._apply_filters()

        self._update_source_tabs()
        loader = self._voice_loader
        if loader is not None and getattr(loader, "online_unavailable", False):
            self._voice_error_label.setText(
                "No internet — showing the voices on this computer. Microsoft "
                "online voices come back when you reconnect and click Retry."
            )
            self._voice_error_label.setToolTip("")
            self._voice_error_label.show()
            self._retry_voices_btn.show()
            if self._settings.source_filter == SOURCE_ONLINE:
                self._source_buttons[""].setChecked(True)
                self._settings.source_filter = ""
                self._apply_filters()
            self.status_message.emit("Offline — using voices on this computer")
        elif loader is not None and getattr(loader, "from_cache", False):
            # Offline: the picker works from the saved list, but generating
            # needs the service — say so rather than fail at Generate.
            self._voice_error_label.setText(
                "Offline — online voices need an internet connection. Offline "
                "and Built-in voices still work."
            )
            self._voice_error_label.show()
            self._retry_voices_btn.show()
            self.status_message.emit("Speech service unreachable — using saved voice list")

    def _on_voices_failed(self, message: str) -> None:
        self._voice_combo.clear()
        self._voice_combo.addItem("Could not load voices")
        self._voice_count_label.setText("")
        err = split_error(message)
        self._voice_error_label.setText(err.summary)
        self._voice_error_label.setToolTip(err.details)
        self._voice_error_label.show()
        self._retry_voices_btn.show()
        self._hide_voice_guidance()
        self.status_message.emit("Couldn't load voices — check your internet connection")

    # ------------------------------------------------------------------ #
    # Filtering                                                            #
    # ------------------------------------------------------------------ #

    def _on_filter_changed(self) -> None:
        self._settings.language_filter = self._lang_combo.currentData(Qt.UserRole) or ""
        self._settings.gender_filter   = self._gender_combo.currentText()
        self._settings.source_filter   = self._current_source_filter()
        self._filter_timer.start()   # also debounced — consistent path

    def _apply_filters(self) -> None:
        query  = self._search_edit.text().lower().strip()
        locale = self._lang_combo.currentData(Qt.UserRole) or ""
        gender = self._gender_combo.currentText()
        source = self._current_source_filter()

        filtered = self._all_voices
        if source:
            kinds = _TAB_SOURCES.get(source, (source,))
            filtered = [v for v in filtered if v.source in kinds]
        if locale:
            filtered = [v for v in filtered if v.locale == locale]
        if gender != "All":
            filtered = [v for v in filtered if v.gender == gender]
        if query:
            filtered = [
                v for v in filtered
                if (query in v.short_name.lower()
                    or query in v.friendly_name.lower()
                    or query in v.locale.lower()
                    or query in _locale_label(v.locale).lower()
                    or query in v.gender.lower()
                    or query in v.source_label.lower())
            ]

        self._filtered_voices = filtered
        self._rebuild_voice_combo()

    def _rebuild_voice_combo(self) -> None:
        recent      = self._settings.recently_used_voices
        saved_voice = self._settings.voice

        self._voice_combo.blockSignals(True)
        self._voice_combo.clear()

        if not self._filtered_voices:
            source = self._current_source_filter()
            kinds = _TAB_SOURCES.get(source, (source,))
            query_engine = tts_engines.engine_for_search_query(self._search_edit.text())
            if source == SOURCE_PIPER and not any(v.source in kinds for v in self._all_voices):
                empty = "No offline voices yet — click + Get voices"
                self._show_install_engine_prompt(query_engine or "kokoro")
            elif query_engine:
                engine_title = _ENGINE_INSTALL_TITLES.get(query_engine, query_engine)
                empty = f"{engine_title} is not installed — click Install below"
                self._show_install_engine_prompt(query_engine)
            elif source and not any(v.source in kinds for v in self._all_voices):
                empty = "No voices of this kind on this computer"
                self._hide_install_engine_prompt()
            else:
                empty = "No voices match your search"
                self._hide_install_engine_prompt()
            self._voice_combo.addItem(empty)
            self._voice_combo.setEnabled(False)
            self._preview_btn.setEnabled(False)
            self._voice_count_label.setText("0 voices")
            self._voice_combo.blockSignals(False)
            return

        recent_in = [v for v in self._filtered_voices if v.short_name in recent]
        rest      = [v for v in self._filtered_voices if v.short_name not in recent]
        # Index of the saved voice if it survives the filter.  When it does
        # not, fall back to the first real voice — never row 0 blindly: with
        # recent voices shown, row 0 is the disabled "Recently Used" header,
        # which left the picker showing a header while Generate silently used
        # the saved voice that the filter had hidden.
        restore   = -1

        if recent_in:
            self._voice_combo.addItem("── Recently Used ──")
            item = self._voice_combo.model().item(self._voice_combo.count() - 1)
            if item:
                item.setEnabled(False)
                item.setForeground(Qt.darkGray)
            for v in recent_in:
                self._voice_combo.addItem(_voice_display(v) + "  ★")
                self._voice_combo.setItemData(
                    self._voice_combo.count() - 1, v.short_name, _ROLE_SHORT_NAME
                )
                if v.short_name == saved_voice:
                    restore = self._voice_combo.count() - 1

        # Group by source (Online, Offline, Built-in) when more than one is
        # listed, under disabled header rows like "Recently Used".
        # Kokoro voices list their best-rated first within each language.
        rest.sort(key=lambda v: (_SOURCE_ORDER.get(v.source, 9), v.locale,
                                 _kokoro_rank(v.short_name)))
        grouped = len({v.source for v in rest}) > 1
        first_real = 1 if recent_in else -1
        current_source = None
        for v in rest:
            if grouped and v.source != current_source:
                current_source = v.source
                self._voice_combo.addItem(f"── {_SOURCE_HEADERS.get(v.source, v.source)} ──")
                item = self._voice_combo.model().item(self._voice_combo.count() - 1)
                if item:
                    item.setEnabled(False)
                    item.setForeground(Qt.darkGray)
            self._voice_combo.addItem(_voice_display(v))
            self._voice_combo.setItemData(
                self._voice_combo.count() - 1, v.short_name, _ROLE_SHORT_NAME
            )
            if first_real < 0:
                first_real = self._voice_combo.count() - 1
            if v.short_name == saved_voice and restore < 0:
                restore = self._voice_combo.count() - 1

        if restore < 0:
            restore = max(0, first_real)
        self._voice_combo.setCurrentIndex(restore)
        self._voice_combo.setEnabled(True)
        self._voice_combo.blockSignals(False)

        total = len(self._filtered_voices)
        all_n = len(self._all_voices)
        self._voice_count_label.setText(
            f"{total} voices" if total == all_n else f"{total} of {all_n} voices"
        )
        self._preview_btn.setEnabled(True)
        query_engine = tts_engines.engine_for_search_query(self._search_edit.text())
        missing_saved = tts_engines.missing_engine_for_voice(saved_voice)
        if query_engine:
            self._show_install_engine_prompt(query_engine)
        elif missing_saved:
            self._show_install_engine_prompt(missing_saved, requested_voice=saved_voice)
        else:
            self._hide_install_engine_prompt()
        # Signals were blocked while rebuilding, so refresh what depends on
        # the visible selection — but don't save it: a search or filter that
        # hides the saved voice is not the user choosing another one, and
        # saving it here replaced their voice for good on every keystroke.
        self._refresh_for_selection()

    def _on_voice_selection_changed(self) -> None:
        selected = self.get_selected_voice()
        if selected:
            self._settings.voice = selected
        self._refresh_for_selection()

    def _refresh_for_selection(self) -> None:
        if not self._stop_preview_btn.isVisible():
            # A stale "Preview unavailable" belongs to the previous voice.
            self._set_preview_status("")
        self._refresh_source_note()
        self._refresh_voice_guidance()

    def _current_source_filter(self) -> str:
        btn = self._source_group.checkedButton()
        return (btn.property("sourceKey") or "") if btn is not None else ""

    def _update_source_tabs(self) -> None:
        """Show how many voices each source offers in the tab tooltips."""
        counts: dict[str, int] = {}
        for v in self._all_voices:
            counts[v.source] = counts.get(v.source, 0) + 1
        for key, _label, tip in _SOURCE_TABS:
            n = (len(self._all_voices) if key == "" else
                 sum(counts.get(k, 0) for k in _TAB_SOURCES.get(key, (key,))))
            plural = "" if n == 1 else "s"
            self._source_buttons[key].setToolTip(f"{tip}\n{n} voice{plural}")

    def _refresh_source_note(self) -> None:
        """Tooltip on the picker saying what the selected voice needs."""
        if not self._has_visible_voice():
            self._voice_combo.setToolTip("")
            return
        name = self.get_selected_voice()
        voice = next((v for v in self._all_voices if v.short_name == name), None)
        label = _voice_display(voice) if voice else persona_name(name)
        note = _SOURCE_NOTES.get(source_of(name), "")
        self._voice_combo.setToolTip(f"{label}\n{note}" if note else label)

    def _set_preview_status(self, text: str, *, tooltip: str = "") -> None:
        self._preview_status.setText(text)
        self._preview_status.setToolTip(tooltip)
        self._preview_status.setVisible(bool(text))
        self._voice_count_label.setVisible(not text)

    def _open_voice_manager(self) -> None:
        from app.ui.dialogs.voice_manager_dialog import VoiceManagerDialog

        dialog = VoiceManagerDialog(self)
        dialog.exec()
        if dialog.changed:
            if dialog.last_installed:
                # Show the voice just downloaded.
                self._settings.voice = dialog.last_installed
                self._settings.source_filter = SOURCE_PIPER
                self._source_buttons[SOURCE_PIPER].setChecked(True)
                self._settings.language_filter = ""
            self._sync_local_voices_immediately()
            self._start_voice_load()

    def _show_install_engine_prompt(self, engine_id: str, *, requested_voice: str = "") -> None:
        self._pending_install_engine = engine_id
        self._pending_install_voice = requested_voice
        title = _ENGINE_INSTALL_TITLES.get(engine_id, engine_id)
        if engine_id == "apple_premium":
            self._install_engine_btn.setText(f"Get {title}…")
        else:
            self._install_engine_btn.setText(f"Install {title}…")
        self._install_engine_btn.show()

    def _hide_install_engine_prompt(self) -> None:
        self._pending_install_engine = ""
        self._pending_install_voice = ""
        self._install_engine_btn.hide()

    def _on_install_engine_clicked(self) -> None:
        if self._pending_install_engine:
            self.install_engine_from_gui(
                self._pending_install_engine,
                requested_voice=self._pending_install_voice or None,
            )

    def _sync_local_voices_immediately(self) -> None:
        """Merge current installed local voices into _all_voices without waiting on network."""
        online = [v for v in self._all_voices if not v.is_local]
        local = [Voice.from_edge_dict(d) for d in list_local_voices() if d.get("ShortName")]
        self._on_voices_loaded(online + local)

    def install_engine_from_gui(
        self,
        engine_id: str = "kokoro",
        *,
        requested_voice: str | None = None,
        startup_prompt: bool = False,
    ) -> bool:
        """
        Show the GUI installation popup for *engine_id* and immediately activate
        the installed voice when successful.
        """
        from app.ui.dialogs.engine_install_dialog import EngineInstallDialog

        dlg = EngineInstallDialog(
            engine_id,
            self,
            requested_voice=requested_voice,
            startup_prompt=startup_prompt,
        )
        dlg.exec()
        if dlg.dont_ask_again:
            self._settings.kokoro_prompt_dismissed = True
            self._settings.save()
        if not dlg.installed:
            return False

        target = dlg.installed_voice or requested_voice
        if target:
            self._settings.voice = target
            if self._search_edit.text().strip():
                self._search_edit.blockSignals(True)
                self._search_edit.clear()
                self._search_edit.blockSignals(False)
            if not target.startswith("system:"):
                self._settings.source_filter = SOURCE_PIPER
                self._source_buttons[SOURCE_PIPER].setChecked(True)
            self._settings.language_filter = ""
        self._sync_local_voices_immediately()
        if target:
            self._select_voice_by_short_name(target)
        self.status_message.emit(
            f"{_ENGINE_INSTALL_TITLES.get(engine_id, engine_id)} is installed and ready"
        )
        return True

    def ensure_voice_engine_installed(self, short_name: str | None) -> bool:
        """
        If *short_name* requires a local engine or voice that is not yet
        available on this PC or Mac, pop up the GUI installer first.
        """
        missing = tts_engines.missing_engine_for_voice(short_name)
        if missing is None:
            return True
        return self.install_engine_from_gui(missing, requested_voice=short_name)

    def open_engines_hub(self) -> None:
        from app.ui.dialogs.engine_install_dialog import EngineHubDialog

        dlg = EngineHubDialog(self)
        dlg.exec()
        if dlg.changed:
            if dlg.selected_voice:
                self._settings.voice = dlg.selected_voice
                self._settings.language_filter = ""
            self._sync_local_voices_immediately()
            if dlg.selected_voice:
                self._select_voice_by_short_name(dlg.selected_voice)

    def open_voice_designer(self) -> None:
        from app.ui.dialogs.engine_install_dialog import QwenVoiceDesignDialog

        dlg = QwenVoiceDesignDialog(self)
        dlg.exec()
        if dlg.changed:
            if dlg.created_voice:
                self._settings.voice = dlg.created_voice
                self._settings.language_filter = ""
            self._sync_local_voices_immediately()
            if dlg.created_voice:
                self._select_voice_by_short_name(dlg.created_voice)

    def _refresh_voice_guidance(self) -> None:
        if not self._all_voices:
            self._hide_voice_guidance()
            return

        selected_voice = self.get_selected_voice()
        if not selected_voice or not self._current_text.strip():
            self._hide_voice_guidance()
            return

        text = self._current_text
        cache_key = (len(text), hash(text))
        if self._guidance_cache is not None and self._guidance_cache[0] == cache_key:
            profile = self._guidance_cache[1]
        else:
            profile = build_guidance_profile(text)
            self._guidance_cache = (cache_key, profile)
        assessment = assess_voice_compatibility(profile, selected_voice, self._all_voices)
        self._compatibility = assessment

        warning_message = ""
        recommended_voice = None

        if assessment.requires_confirmation:
            warning_message = assessment.message
            recommended_voice = assessment.recommended_voice
        else:
            long_job_warning = self._long_job_voice_warning(profile, selected_voice)
            if long_job_warning is None:
                self._hide_voice_guidance()
                return
            warning_message, recommended_voice = long_job_warning

        self._voice_warning_label.setText(warning_message)
        self._visible_recommended_voice = recommended_voice
        self._use_recommended_voice_btn.setVisible(bool(recommended_voice))
        if recommended_voice:
            self._use_recommended_voice_btn.setText(
                f"Use {_voice_label(recommended_voice)}"
            )
        self._voice_warning.show()

    def _hide_voice_guidance(self) -> None:
        self._compatibility = None
        self._visible_recommended_voice = None
        self._voice_warning.hide()
        self._voice_warning_label.clear()
        self._use_recommended_voice_btn.hide()

    def _long_job_voice_warning(
        self,
        profile,
        selected_voice: str,
    ) -> tuple[str, str | None] | None:
        # The guidance profile may be a sample of a long text, so measure the
        # editor text itself.
        if len(self._current_text.strip()) < 45_000 or "multilingual" not in selected_voice.lower():
            return None
        if profile.language_code not in {None, "en"}:
            return None
        if profile.script_code not in {None, "latin", ""}:
            return None

        parts = selected_voice.split("-")
        locale = "-".join(parts[:2]) if len(parts) >= 2 else selected_voice
        recommended_voice = next(
            (
                voice.short_name
                for voice in self._all_voices
                if voice.short_name != selected_voice
                and voice.locale == locale
                and "multilingual" not in voice.short_name.lower()
            ),
            None,
        )
        message = (
            f"{persona_name(selected_voice)} is a multilingual voice. For long English "
            "audiobooks it is less reliable than a standard voice, so SetupTTS will "
            "work in smaller sections (slower, but safer)."
        )
        if recommended_voice:
            message += f"\nMore reliable for long jobs: {_voice_label(recommended_voice)}"
        return message, recommended_voice

    def _on_use_recommended_voice(self) -> None:
        recommended_voice = self._visible_recommended_voice
        if not recommended_voice:
            return
        if self._select_voice_by_short_name(recommended_voice):
            self.status_message.emit(f"Using recommended voice: {_voice_label(recommended_voice)}")

    def _select_voice_by_short_name(self, short_name: str) -> bool:
        voice = next((item for item in self._all_voices if item.short_name == short_name), None)
        if voice is None:
            return False

        self._search_edit.blockSignals(True)
        self._search_edit.clear()
        self._search_edit.blockSignals(False)

        locale_idx = self._lang_combo.findData(voice.locale)
        if locale_idx >= 0:
            self._lang_combo.setCurrentIndex(locale_idx)
        if self._gender_combo.currentText() not in {"All", voice.gender}:
            all_idx = self._gender_combo.findText("All")
            if all_idx >= 0:
                self._gender_combo.setCurrentIndex(all_idx)
        # The voice may be on another source tab (a recommendation can be).
        tab = self._current_source_filter()
        if tab and voice.source not in _TAB_SOURCES.get(tab, (tab,)):
            self._source_buttons[""].setChecked(True)
            self._settings.source_filter = ""

        self._apply_filters()
        for idx in range(self._voice_combo.count()):
            if self._voice_combo.itemData(idx, _ROLE_SHORT_NAME) == short_name:
                self._voice_combo.setCurrentIndex(idx)
                # An explicit choice; the index may not have changed (the
                # rebuild can already sit on it), so save it here too.
                self._settings.voice = short_name
                return True
        return False

    # ------------------------------------------------------------------ #
    # Rate slider                                                          #
    # ------------------------------------------------------------------ #

    def _on_rate_changed(self, value: int) -> None:
        self._rate_value_label.setText(_format_rate(value))
        self._rate_reset_btn.setVisible(value != 0)
        self._settings.rate = value

    # ------------------------------------------------------------------ #
    # Folder browse                                                        #
    # ------------------------------------------------------------------ #

    def apply_default_folder(self) -> None:
        """Show the default save folder from Settings in the sidebar."""
        folder = self._settings.output_dir or default_output_dir()
        self._set_folder_text(folder)
        logger.info("Default save folder changed in Settings: %s", folder)

    def _set_folder_text(self, folder: str) -> None:
        """Show a folder path, scrolled to its end, with the full path as a tooltip."""
        self._folder_edit.setText(folder)
        self._folder_edit.setToolTip(folder)
        # Show the end of the path: "…/Downloads/Audiobooks" says where the
        # file goes; "/Users/name/" is the same for every folder.
        self._folder_edit.setCursorPosition(len(folder))

    def _browse_folder(self) -> None:
        current = self._folder_edit.text() or default_output_dir()
        folder = QFileDialog.getExistingDirectory(self, "Choose Save Location", current)
        if folder:
            self._set_folder_text(folder)
            self._settings.output_dir = folder

    # ------------------------------------------------------------------ #
    # Preview                                                              #
    # ------------------------------------------------------------------ #

    def _on_preview(self) -> None:
        old = self._preview_worker
        if old is not None and old.isRunning():
            if not self._stop_preview_btn.isHidden():
                return   # still generating or playing
            # It has reported playback_finished (that is what brought the
            # Preview button back) and is only returning from run(); a click
            # in that moment used to be silently dropped.
            if not old.wait(1_000):
                self._keep_until_finished(old)
        voice = self.get_selected_voice()
        if not self.ensure_voice_engine_installed(voice):
            return
        voice = self.get_selected_voice()
        rate  = self.get_rate_string()
        self._preview_btn.hide()
        self._stop_preview_btn.show()
        self._set_preview_status("Generating preview…")
        self._preview_failed = False
        self._preview_worker = PreviewWorker(voice=voice, rate=rate)
        self._preview_worker.started_playing.connect(
            lambda: self._set_preview_status("Playing…")
        )
        self._preview_worker.playback_finished.connect(self._on_preview_done)
        self._preview_worker.failed.connect(self._on_preview_failed)
        self._preview_worker.start()

    def _on_stop_preview(self) -> None:
        if self._preview_worker:
            self._preview_worker.stop_playback()

    def _on_preview_done(self) -> None:
        self._stop_preview_btn.hide()
        self._preview_btn.show()
        # The worker reports a failure and then playback_finished; the
        # "Preview unavailable" note must outlive the second signal.
        if not self._preview_failed:
            self._set_preview_status("")
        self._refresh_source_note()

    def _on_preview_failed(self, message: str) -> None:
        logger.warning("Preview failed: %s", message)
        self._preview_failed = False
        self._on_preview_done()
        self._preview_failed = True
        self._set_preview_status("Preview unavailable", tooltip=split_error(message).summary)
        self.status_message.emit("Preview unavailable — " + split_error(message).summary)

    # ------------------------------------------------------------------ #
    # Submit generation job                                                #
    # ------------------------------------------------------------------ #

    def _on_generate(self) -> None:
        # ── Debounce: disable for 1.5 s to prevent rapid double-click ──── #
        # Button is re-enabled by _restore_generate_btn after the timer fires.
        if self._generate_debouncing:
            return
        self._generate_debouncing = True
        self._generate_btn.setEnabled(False)
        QTimer.singleShot(1500, self._restore_generate_btn)

        parent_win = self.window()
        text = parent_win.get_input_text() if hasattr(parent_win, "get_input_text") else ""

        if not text:
            QMessageBox.warning(self, "No Text",
                "Please add some text on the left before generating.")
            return

        if not self._has_visible_voice():
            if self._pending_install_engine:
                if not self.install_engine_from_gui(
                    self._pending_install_engine,
                    requested_voice=self._pending_install_voice or None,
                ):
                    return
            if not self._has_visible_voice():
                # Voices still loading, failed to load, or filtered down to none:
                # get_selected_voice() would fall back to the saved voice, which
                # the user cannot see.
                logger.info("Generate blocked: no voice selected in the picker")
                QMessageBox.information(
                    self, "Choose a Voice",
                    "No voice is selected.\n\nWait for the voice list to load (or "
                    "click Retry if it failed), and make sure the language, gender "
                    "and search filters show at least one voice.",
                )
                return

        voice = self.get_selected_voice()
        if not self.ensure_voice_engine_installed(voice):
            return
        voice        = self.get_selected_voice()
        output_path  = self.get_output_path()
        rate         = self.get_rate_string()
        volume       = self.get_volume_string()
        allow_voice_mismatch = False

        self._refresh_voice_guidance()
        assessment = self._compatibility
        if assessment and assessment.requires_confirmation:
            if (
                self._settings.auto_switch_recommended_voice
                and assessment.recommended_voice
                and self._select_voice_by_short_name(assessment.recommended_voice)
            ):
                self.status_message.emit(
                    f"Auto-switched to recommended voice: {assessment.recommended_voice}"
                )
                voice = self.get_selected_voice()
                self._refresh_voice_guidance()
            else:
                prompt = QMessageBox(self)
                prompt.setIcon(QMessageBox.Icon.Warning)
                prompt.setWindowTitle("Voice May Not Match Text")
                prompt.setText(assessment.message)

                use_recommended_btn = None
                if assessment.recommended_voice:
                    use_recommended_btn = prompt.addButton(
                        "Use Recommended Voice",
                        QMessageBox.ButtonRole.AcceptRole,
                    )
                generate_anyway_btn = prompt.addButton(
                    "Generate Anyway",
                    QMessageBox.ButtonRole.ActionRole,
                )
                cancel_btn = prompt.addButton(QMessageBox.StandardButton.Cancel)
                prompt.exec()

                clicked = prompt.clickedButton()
                if clicked == cancel_btn:
                    return
                if use_recommended_btn is not None and clicked == use_recommended_btn:
                    if not self._select_voice_by_short_name(assessment.recommended_voice or ""):
                        return
                    voice = self.get_selected_voice()
                    self._refresh_voice_guidance()
                elif clicked == generate_anyway_btn:
                    allow_voice_mismatch = True
                else:
                    return

        # ── Destination checks — before anything is queued ─────────────── #
        problem = check_output_path(self._output_folder(), self._filename_edit.text())
        if problem is not None:
            QMessageBox.warning(self, problem.title, problem.message)
            return

        # ── Duplicate output-path guard ─────────────────────────────────── #
        if self._queue.has_active_output_path(output_path):
            QMessageBox.warning(
                self,
                "Job Already Active",
                f"A job writing to\n\n"
                f"  {Path(output_path).name}\n\n"
                "is already running or queued.\n\n"
                "Please wait for it to finish, cancel it first, or choose "
                "a different output file name.",
            )
            return

        # ── Never silently replace a finished file ──────────────────────── #
        # The default name is output.mp3 in the last-used folder, so without
        # this each new job quietly overwrote the previous audiobook.
        if Path(output_path).exists():
            output_path = self._confirm_existing_output(output_path)
            if not output_path:
                return

        voice_display = _job_voice_display(voice)

        # Persist settings
        self._settings.voice      = voice
        self._settings.output_dir = str(Path(output_path).parent)
        self._settings.add_recently_used_voice(voice)
        self._settings.save()

        logger.info(
            "Submitting job: voice=%s output=%s rate=%s",
            voice, output_path, rate,
        )
        try:
            self._queue.submit(
                text=text, voice=voice, voice_display=voice_display,
                rate=rate, volume=volume, output_path=output_path,
                allow_voice_mismatch=allow_voice_mismatch,
                compression=self._settings.compression,
            )
        except ValueError:
            QMessageBox.warning(
                self,
                "Job Already Active",
                f"A job writing to\n\n"
                f"  {Path(output_path).name}\n\n"
                "is already running or queued.\n\n"
                "Please wait for it to finish, cancel it first, or choose "
                "a different output file name.",
            )

    def _confirm_existing_output(self, output_path: str) -> str:
        """
        Ask what to do about a file that already exists at *output_path*.

        Returns the path to write to, or "" if the user cancelled.  "Keep
        Both" picks the next free "name (N).mp3" that is neither on disk nor
        claimed by a queued job.  The existing file is only replaced once the
        new one is complete — the worker assembles into a temp file first.
        """
        existing = Path(output_path)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("File Already Exists")
        box.setText(f"“{existing.name}” already exists in this folder.")
        box.setInformativeText(
            "Do you want to replace it, or save the new audio as a separate file?"
        )
        keep_btn = box.addButton("Keep Both", QMessageBox.ButtonRole.AcceptRole)
        replace_btn = box.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep_btn)
        box.exec()

        clicked = box.clickedButton()
        if clicked == replace_btn:
            return output_path
        if clicked != keep_btn:
            return ""

        candidate = next_free_path(existing)
        if self._queue.has_active_output_path(str(candidate)):
            candidate = self._next_unclaimed(candidate)
        self._filename_edit.setText(candidate.name)
        return str(candidate)

    def _next_unclaimed(self, taken: Path) -> Path:
        """Next 'name (N).mp3' after *taken* that is free on disk and in the queue."""
        match = re.search(r" \((\d+)\)$", taken.stem)
        stem = taken.stem[: match.start()] if match else taken.stem
        n = int(match.group(1)) + 1 if match else 2
        while True:
            candidate = taken.with_name(f"{stem} ({n}){taken.suffix}")
            if not candidate.exists() and not self._queue.has_active_output_path(str(candidate)):
                return candidate
            n += 1

    def _restore_generate_btn(self) -> None:
        """Re-enable the Generate button after the debounce timer fires."""
        self._generate_debouncing = False
        parent_win = self.window()
        has_text = bool(
            parent_win.get_input_text()
            if hasattr(parent_win, "get_input_text") else ""
        )
        self._generate_btn.setEnabled(has_text)

    def _refresh_resume_jobs(self) -> None:
        try:
            self._resume_candidates = [
                c for c in ChunkStore.list_resume_candidates(AppPaths().staging_dir)
                # Queued or still running: offering it again would start a
                # second job on the same saved progress.
                if not self._queue.has_active_job(c.job_id, str(c.staging_dir))
            ]
        except Exception:
            logger.warning("Could not load resumable jobs", exc_info=True)
            self._resume_candidates = []

        if not self._resume_candidates:
            self._resume_job_btn.hide()
            self._resume_job_btn.setToolTip("")
            self._resume_job_hint.hide()
            self._resume_job_hint.setText("")
            return

        latest = self._resume_candidates[0]
        count = len(self._resume_candidates)
        suffix = "" if count == 1 else f" ({count})"
        self._resume_job_btn.set_labels([
            f"Resume Unfinished Job{suffix}",
            f"Resume Job{suffix}",
            f"Resume{suffix}",
        ])
        detail = (
            f"Unfinished: {_candidate_label(latest)}"
            if count == 1 else
            f"{count} unfinished jobs — latest: {_candidate_label(latest)}"
        )
        self._resume_job_hint.setText(detail)
        # The hint elides to one line and collapses in compact mode, so the
        # full detail has to stay reachable from the button it belongs to.
        self._resume_job_btn.setToolTip(detail)
        self._resume_job_hint.setToolTip(detail)
        self._resume_job_btn.show()
        self._resume_job_hint.setVisible(self._density != self.DENSITY_MINIMAL)

    def _on_resume_saved_job(self) -> None:
        if not self._resume_candidates:
            self._refresh_resume_jobs()
        if not self._resume_candidates:
            QMessageBox.information(
                self,
                "No Saved Job",
                "There is no unfinished job to resume.",
            )
            return

        menu = QMenu(self)
        for candidate in self._resume_candidates:
            action = menu.addAction(f"Resume {_candidate_label(candidate)}")
            action.setToolTip(candidate.text_preview)
            action.triggered.connect(
                lambda _checked=False, c=candidate: self._resume_candidate(c)
            )
        menu.addSeparator()
        discard_menu = menu.addMenu("Discard Saved Progress")
        for candidate in self._resume_candidates:
            action = discard_menu.addAction(_candidate_label(candidate))
            action.triggered.connect(
                lambda _checked=False, c=candidate: self._discard_candidate(c)
            )
        menu.exec(self._resume_job_btn.mapToGlobal(self._resume_job_btn.rect().bottomLeft()))

    def _candidate_in_use(self, candidate: ResumeCandidate) -> bool:
        if not self._queue.has_active_job(candidate.job_id, str(candidate.staging_dir)):
            return False
        QMessageBox.warning(
            self,
            "Job Already Active",
            "This saved job is already running or queued.",
        )
        self._refresh_resume_jobs()
        return True

    def _discard_candidate(self, candidate: ResumeCandidate) -> None:
        if self._candidate_in_use(candidate):
            return
        name = Path(candidate.output_path).name
        if QMessageBox.question(
            self,
            "Discard Saved Progress",
            f"Delete the saved progress for “{name}”?\n\n"
            "The audio generated so far for this job will be deleted and "
            "can't be resumed. Finished MP3 files are not affected.",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        ) != QMessageBox.Yes:
            return
        shutil.rmtree(candidate.staging_dir, ignore_errors=True)
        logger.info("Discarded saved job %s (%s)", candidate.job_id, candidate.staging_dir)
        self.status_message.emit(f"Discarded saved progress for {name}")
        self._refresh_resume_jobs()

    def _resume_candidate(self, candidate: ResumeCandidate) -> None:
        if self._candidate_in_use(candidate):
            return
        if self._queue.has_active_output_path(candidate.output_path):
            QMessageBox.warning(
                self,
                "Job Already Active",
                "A job for this output file is already running or queued.",
            )
            return

        output_path = Path(candidate.output_path)
        problem = check_output_path(str(output_path.parent), output_path.name)
        if problem is not None:
            # The original destination is gone or not writable (an unplugged
            # drive, a moved folder, blocked access) — without a way to pick a
            # new one, the saved progress could never be finished.
            reason = "\n".join(
                line for line in problem.message.splitlines()
                if "Click Browse" not in line
            ).strip()
            QMessageBox.information(
                self, problem.title,
                f"{reason}\n\nChoose where to save the finished audio instead.",
            )
            chosen, _ = QFileDialog.getSaveFileName(
                self, "Save Resumed Audio As",
                str(Path(self._output_folder()) / output_path.name),
                "MP3 Audio (*.mp3)",
            )
            if not chosen:
                return
            output_path = Path(chosen).with_suffix(".mp3")
            problem = check_output_path(str(output_path.parent), output_path.name)
            if problem is not None:
                QMessageBox.warning(self, problem.title, problem.message)
                return

        if output_path.exists():
            # Something was saved there after the job stopped (often another
            # job using the default "output.mp3"): ask, as Generate does,
            # instead of silently replacing it when the resume finishes.
            chosen = self._confirm_existing_output(str(output_path))
            if not chosen:
                return
            output_path = Path(chosen)

        voice = candidate.voice
        if not self.ensure_voice_engine_installed(voice):
            return
        self._select_voice_by_short_name(voice)
        self._filename_edit.setText(output_path.name)
        self._set_folder_text(str(output_path.parent))
        self._settings.output_dir = str(output_path.parent)

        parent_win = self.window()
        if hasattr(parent_win, "set_input_text"):
            current = ""
            if hasattr(parent_win, "get_input_text"):
                try:
                    current = parent_win.get_input_text() or ""
                except Exception:
                    current = ""
            replace_editor = True
            if current.strip() and current.strip() != candidate.text.strip():
                # The resume uses the saved text either way; only the editor
                # contents are at stake, so ask before discarding them.
                answer = QMessageBox.question(
                    self, "Replace Editor Text?",
                    "The editor contains different text.\n\nShow the saved job's "
                    "text in the editor instead? (The job resumes with its saved "
                    "text either way.)",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                replace_editor = answer == QMessageBox.StandardButton.Yes
            if replace_editor:
                try:
                    parent_win.set_input_text(candidate.text)
                except Exception:
                    logger.warning("Could not load resumable text into the editor",
                                   exc_info=True)

        voice_display = _job_voice_display(voice)

        try:
            self._queue.submit(
                text=candidate.text,
                voice=voice,
                voice_display=voice_display,
                rate=candidate.rate,
                volume=candidate.volume,
                output_path=str(output_path),
                allow_voice_mismatch=False,
                job_id=candidate.job_id,
                resume_staging_dir=str(candidate.staging_dir),
                compression=self._settings.compression,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Job Already Active", str(exc))
            return

        self.status_message.emit(f"Resuming saved job: {output_path.name}")
        self._refresh_resume_jobs()

    # ------------------------------------------------------------------ #
    # Job queue event handlers                                             #
    # ------------------------------------------------------------------ #

    def _on_job_submitted(self, item: JobItem) -> None:
        row = _JobRowWidget(item, parent=self)
        row.cancel_requested.connect(self._queue.cancel)
        self._job_rows[item.id] = row
        self._jobs_list_layout.addWidget(row)
        first_job = not self._jobs_card.isVisible()
        self._jobs_card.setVisible(True)
        self._update_jobs_header()
        self.status_message.emit(f"Queued: {item.filename}")

        # ACTIVE JOBS sits at the bottom of the scrollable column, so on a
        # short window it lands below the fold and the user watches a blank
        # sidebar while their export runs.  Bring it into view for the first
        # job of a batch.  Deferred: the card has just been shown, so its
        # geometry is only valid after the pending layout pass.
        if first_job:
            QTimer.singleShot(0, self._scroll_to_jobs)

    def _scroll_to_jobs(self) -> None:
        """Scroll the sidebar so the ACTIVE JOBS card is visible."""
        if self._jobs_card.isVisible():
            self._scroll.ensureWidgetVisible(self._jobs_card, 0, 0)

    def _on_job_started(self, item: JobItem) -> None:
        if item.id in self._job_rows:
            self._job_rows[item.id].set_running()
        self._update_jobs_header()

    def _on_job_progress(self, job_id: str, pct: int) -> None:
        if job_id in self._job_rows:
            self._job_rows[job_id].update_progress(pct)

    def _on_job_status_changed(self, job_id: str, text: str) -> None:
        if job_id in self._job_rows:
            self._job_rows[job_id].update_status(text)

    def _on_job_stage_changed(self, job_id: str, kind: str, text: str) -> None:
        if job_id in self._job_rows:
            self._job_rows[job_id].update_stage(kind, text)

    def _on_job_speed_updated(self, job_id: str, cps: float) -> None:
        if job_id in self._job_rows:
            self._job_rows[job_id].update_speed(cps)

    def _on_job_telemetry_updated(self, job_id: str, telemetry: object) -> None:
        if job_id in self._job_rows:
            self._job_rows[job_id].update_telemetry(telemetry)

    def _on_job_resumable(self, item: JobItem) -> None:
        self.status_message.emit(
            f"Partial progress preserved for {item.filename} — resume from chunk {item.failed_chunk or (item.preserved_chunks + 1)}"
        )
        QTimer.singleShot(0, self._refresh_resume_jobs)

    def _on_job_completed(self, item: JobItem) -> None:
        self._remove_job_row(item.id)

        # Persist to SQLite history
        job = Job(
            id=None,
            text_preview=item.text[:80],
            voice=item.voice,
            rate=item.rate,
            output_path=item.output_path,
            duration_seconds=item.duration,
            status=JobStatus.COMPLETED,
            audio_seconds=item.audio_seconds,
        )
        try:
            job = self._history.add_job(job)
        except Exception:
            logger.warning("History write failed", exc_info=True)

        self.job_completed.emit(job)
        self.status_message.emit(f"Saved: {item.filename}")
        self._refresh_resume_jobs()

    def _on_job_failed(self, item: JobItem) -> None:
        self._remove_job_row(item.id)
        self._refresh_resume_jobs()
        self._failure_dialog_queue.append(item)
        if not self._failure_dialog_active:
            self._show_next_failure_dialog()

    def _show_next_failure_dialog(self) -> None:
        if not self._failure_dialog_queue:
            self._failure_dialog_active = False
            return

        self._failure_dialog_active = True
        item = self._failure_dialog_queue.pop(0)

        err = split_error(item.error)
        prompt = QMessageBox(self)
        prompt.setIcon(QMessageBox.Icon.Warning)
        prompt.setWindowTitle("Couldn't Finish the Audio")
        prompt.setText(f"“{item.filename}” could not be completed.")
        prompt.setInformativeText(err.summary)
        if err.details:
            # Raw exception text stays one click away (and in the log) instead
            # of being the first thing a non-technical user reads.
            prompt.setDetailedText(err.details)
        resume_btn = None
        if item.resumable and item.resume_staging_dir:
            resume_btn = prompt.addButton(
                "Resume",
                QMessageBox.ButtonRole.AcceptRole,
            )
            resume_btn.setToolTip("Continue from where it stopped — finished audio is kept")
        logs_btn = prompt.addButton("Open Logs Folder", QMessageBox.ButtonRole.HelpRole)
        close_btn = prompt.addButton(QMessageBox.StandardButton.Close)
        prompt.setDefaultButton(resume_btn or close_btn)
        prompt.setEscapeButton(close_btn)
        prompt.exec()

        if prompt.clickedButton() == logs_btn:
            _open_path(str(AppPaths().log_dir))

        if resume_btn is not None and prompt.clickedButton() == resume_btn:
            candidate = next(
                (
                    saved
                    for saved in self._resume_candidates
                    if str(saved.staging_dir) == item.resume_staging_dir
                ),
                None,
            )
            if candidate is not None:
                self._resume_candidate(candidate)
                # Show next failure dialog (if any) after a brief delay so the
                # resume job can start before the next error dialog interrupts.
                QTimer.singleShot(400, self._show_next_failure_dialog)
                return

        if item.resumable and item.preserved_chunks > 0:
            self.status_message.emit(
                f"Generation failed at chunk {item.failed_chunk}; {item.preserved_chunks} chunk(s) preserved"
            )
        else:
            self.status_message.emit(f"Generation failed: {item.filename}")

        # Show the next queued failure dialog, if any.
        self._show_next_failure_dialog()

    def _on_job_cancelled(self, item: JobItem) -> None:
        self._remove_job_row(item.id)
        self.status_message.emit(f"Cancelled: {item.filename}")
        QTimer.singleShot(300, self._refresh_resume_jobs)

    def _remove_job_row(self, job_id: str) -> None:
        row = self._job_rows.pop(job_id, None)
        if row:
            self._jobs_list_layout.removeWidget(row)
            row.deleteLater()
        self._update_jobs_header()
        if not self._job_rows:
            self._jobs_card.setVisible(False)

    def _update_jobs_header(self) -> None:
        running = self._queue.running_count
        queued  = self._queue.pending_count
        parts = []
        if running:
            parts.append(f"{running} running")
        if queued:
            parts.append(f"{queued} waiting")
        self._jobs_count_label.setText(" · ".join(parts))


# ══════════════════════════════════════════════════════════════════════ #
#  Per-job row widget                                                    #
# ══════════════════════════════════════════════════════════════════════ #

class _JobRowWidget(QWidget):
    """
    One job in the ACTIVE JOBS list.

      ● chapter-01.mp3                                   [Cancel]
        Andrew · English (US)                                42%
        ▓▓▓▓▓▓▓▓▓▓▓▓▓▓░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░
        REMOTE  Generating audio
        Chunk 82 of ~194 · 74 chars/s · about 21 min left

    The stage line is plain language.  The worker's own stage text is written
    for troubleshooting ("Sending chunk 3/~7 to Microsoft (8,960 chars / …)"),
    so it is kept as the line's tooltip rather than shown directly.
    """

    cancel_requested = Signal(str)   # job_id

    # ETA is withheld until the rate has had time to settle: the first chunks
    # run at a small warm-up size, so an early estimate is badly wrong.
    _ETA_MIN_CHUNK   = 3
    _ETA_MIN_SECONDS = 45.0

    # Stage-kind → (hex color, badge label)
    # Neutral tags; amber is reserved for the one state that is a warning.
    _STAGE_STYLE: dict[str, tuple[str, str]] = {
        "local":   ("#8E8E93", "LOCAL"),    # work on your machine
        "remote":  ("#8E8E93", "REMOTE"),   # waiting on Microsoft's servers
        "waiting": ("#FF9F0A", "RETRY"),    # connection problem, retrying
    }

    def __init__(self, item: JobItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._job_id    = item.id
        self._has_stage = False   # True once first stage_changed event arrives
        self._telemetry = None
        self._started_at: float | None = None
        self._cps = 0.0
        self._build(item)

    def _build(self, item: JobItem) -> None:
        self.setObjectName("jobRow")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 4)
        root.setSpacing(3)

        # ── Line 1: state dot, file name, cancel ───────────────────── #
        top = QHBoxLayout()
        top.setSpacing(6)
        top.setContentsMargins(0, 0, 0, 0)

        self._icon_lbl = QLabel("●")
        self._icon_lbl.setObjectName("jobDotQueued")
        self._icon_lbl.setFixedWidth(12)
        top.addWidget(self._icon_lbl)

        self._name_lbl = _ElidingLabel(item.filename)
        self._name_lbl.setObjectName("jobName")
        self._name_lbl.setToolTip(item.output_path)
        top.addWidget(self._name_lbl, 1)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("jobCancelButton")
        self._cancel_btn.setToolTip(
            "Stop this job. Audio made so far is kept, so you can resume later."
        )
        self._cancel_btn.setAccessibleName(f"Cancel {item.filename}")
        self._cancel_btn.clicked.connect(self._on_cancel_clicked)
        top.addWidget(self._cancel_btn)
        root.addLayout(top)

        # ── Line 2: voice + percentage ─────────────────────────────── #
        mid = QHBoxLayout()
        mid.setSpacing(6)
        mid.setContentsMargins(18, 0, 0, 0)
        self._voice_lbl = _ElidingLabel(item.voice_display, mode=Qt.ElideRight)
        self._voice_lbl.setObjectName("jobMeta")
        self._voice_lbl.setToolTip(item.voice)
        mid.addWidget(self._voice_lbl, 1)

        self._pct_lbl = QLabel("")
        self._pct_lbl.setObjectName("jobPercent")
        self._pct_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._pct_lbl.hide()
        mid.addWidget(self._pct_lbl)
        root.addLayout(mid)

        # ── Line 3: progress bar ───────────────────────────────────── #
        bar_row = QHBoxLayout()
        bar_row.setContentsMargins(18, 1, 0, 1)
        bar_row.setSpacing(0)
        self._progress_bar = QProgressBar()
        self._progress_bar.setObjectName("jobProgress")
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setFixedHeight(6)
        self._progress_bar.setAccessibleName(f"Progress of {item.filename}")
        self._progress_bar.hide()
        bar_row.addWidget(self._progress_bar)
        root.addLayout(bar_row)

        # ── Line 4: stage ──────────────────────────────────────────── #
        self._status_lbl = QLabel()
        self._status_lbl.setObjectName("jobStage")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setContentsMargins(18, 0, 0, 0)
        root.addWidget(self._status_lbl)
        self._set_plain_status(
            "Waiting to start — up to 2 jobs run at the same time"
            if item.status == "queued" else item.status_text
        )

        # ── Line 5: chunk / speed / ETA ────────────────────────────── #
        self._speed_lbl = QLabel("")
        self._speed_lbl.setObjectName("jobMetrics")
        self._speed_lbl.setWordWrap(True)
        self._speed_lbl.setContentsMargins(18, 0, 0, 0)
        self._speed_lbl.hide()
        root.addWidget(self._speed_lbl)

    # ------------------------------------------------------------------ #

    def _on_cancel_clicked(self) -> None:
        # One click is enough: a second click while the worker winds down
        # would be a no-op anyway, and a disabled button says "heard you".
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.setText("Stopping…")
        self.cancel_requested.emit(self._job_id)

    def _set_plain_status(self, text: str) -> None:
        self._status_lbl.setTextFormat(Qt.PlainText)
        self._status_lbl.setText(text)

    def set_running(self) -> None:
        self._started_at = time.monotonic()
        self._icon_lbl.setObjectName("jobDotRunning")
        self._icon_lbl.style().unpolish(self._icon_lbl)
        self._icon_lbl.style().polish(self._icon_lbl)
        self._progress_bar.show()
        self._pct_lbl.show()
        self._set_plain_status("Connecting…")

    def update_progress(self, pct: int) -> None:
        self._progress_bar.setValue(pct)
        self._pct_lbl.setText(f"{pct}%")

    def update_status(self, text: str) -> None:
        # Only update with plain text if no stage event has arrived yet.
        # Once stage events are flowing they carry richer information.
        if not self._has_stage:
            self._set_plain_status(text)

    def update_stage(self, kind: str, text: str) -> None:
        """Show a colour-coded LOCAL / REMOTE / RETRY badge + a plain stage."""
        friendly = _friendly_stage(kind, text)
        if friendly is None:
            return   # informational note — keep the current stage on screen
        self._has_stage = True
        color, badge = self._STAGE_STYLE.get(kind, ("#7A7A80", kind.upper()))
        html = (
            f'<span style="color:{color};font-weight:bold;font-size:9px">'
            f'{badge}</span>'
            f'<span style="color:#A0A0A6"> &nbsp;{html_escape(friendly)}</span>'
        )
        self._status_lbl.setTextFormat(Qt.RichText)
        self._status_lbl.setText(html)
        self._status_lbl.setToolTip(text)

    def update_speed(self, cps: float) -> None:
        """Speed arrives more often than telemetry; keep the latest for the metrics line."""
        if cps > 0:
            self._cps = cps
            if self._telemetry is None:
                self._speed_lbl.setText(f"{cps:,.0f} chars/s")
                self._speed_lbl.show()

    def update_telemetry(self, telemetry: object) -> None:
        self._telemetry = telemetry
        cps = getattr(telemetry, "rolling_chars_per_second", 0.0) or self._cps
        current_chunk = getattr(telemetry, "current_chunk", 0) or 0
        estimated_total = getattr(telemetry, "estimated_total_chunks", None)
        eta_seconds = getattr(telemetry, "eta_seconds", None)

        parts: list[str] = []
        if current_chunk > 0:
            if estimated_total and estimated_total > 1 and estimated_total >= current_chunk:
                parts.append(f"Chunk {current_chunk} of ~{estimated_total}")
            else:
                parts.append(f"Chunk {current_chunk}")
        if cps > 0:
            parts.append(f"{cps:,.0f} chars/s")
        if self._eta_is_reliable(current_chunk) and eta_seconds is not None and eta_seconds > 1:
            parts.append(_format_eta_words(eta_seconds))

        if parts:
            self._speed_lbl.setText(" · ".join(parts))
            self._speed_lbl.show()

    def _eta_is_reliable(self, current_chunk: int) -> bool:
        if self._started_at is None or current_chunk < self._ETA_MIN_CHUNK:
            return False
        return time.monotonic() - self._started_at >= self._ETA_MIN_SECONDS


# Worker stage text → what a listener needs to know.  Matched by prefix, in
# order; the first match wins.  ``None`` means "informational, don't replace
# the current stage".
_STAGE_RULES: list[tuple[str, str | None]] = [
    ("note:",                        None),
    ("preparing adaptive",           "Planning the job"),
    ("preparing",                    "Preparing text"),
    ("cleaning",                     "Preparing text"),
    ("validating",                   "Checking the voice"),
    ("checking",                     "Checking the voice"),
    ("resuming",                     "Resuming from saved progress"),
    ("connecting",                   "Connecting to the speech service"),
    ("sending",                      "Generating audio"),
    ("receiving",                    "Receiving audio"),
    ("streaming",                    "Receiving audio"),
    ("retrying",                     "Recovering a difficult section"),
    ("recovering",                   "Recovering a difficult section"),
    ("saved progress",               "Saved progress couldn't be reused — starting over"),
    ("writing",                      "Saving audio"),
    ("saved",                        "Saving audio"),
    ("assembling",                   "Finalizing the MP3 file"),
    ("finalis",                      "Finalizing the MP3 file"),
    ("finaliz",                      "Finalizing the MP3 file"),
    ("verifying",                    "Checking the finished file"),
    ("checking final",               "Checking the finished file"),
]

_RETRY_RE = re.compile(r"retry (\d+)/(\d+) on (chunk \d+)", re.IGNORECASE)


def _friendly_stage(kind: str, text: str) -> str | None:
    low = (text or "").strip().lower()
    match = _RETRY_RE.search(low)
    if match:
        attempt, total, chunk = match.groups()
        return f"Connection problem — retrying {chunk} ({attempt} of {total})"
    for prefix, friendly in _STAGE_RULES:
        if low.startswith(prefix):
            return friendly
    if kind == "waiting":
        return "Waiting for the speech service"
    if kind == "remote":
        return "Generating audio"
    return text.strip() or None


def _format_eta_words(seconds: float) -> str:
    """Coarse remaining-time text — second precision would be false precision."""
    minutes = int(round(seconds / 60))
    if minutes < 1:
        return "less than a minute left"
    if minutes < 60:
        return f"about {minutes} min left"
    hours, minutes = divmod(minutes, 60)
    return f"about {hours} h {minutes:02d} min left"


# ══════════════════════════════════════════════════════════════════════ #
#  Module-level helpers                                                  #
# ══════════════════════════════════════════════════════════════════════ #

# Built once at import time — previously recreated on every _locale_label() call.
_LOCALE_MAP: dict[str, str] = {
    "af-ZA": "Afrikaans (South Africa)", "am-ET": "Amharic",
    "ar-AE": "Arabic (UAE)", "ar-BH": "Arabic (Bahrain)",
    "ar-DZ": "Arabic (Algeria)", "ar-EG": "Arabic (Egypt)",
    "ar-IQ": "Arabic (Iraq)", "ar-JO": "Arabic (Jordan)",
    "ar-KW": "Arabic (Kuwait)", "ar-LB": "Arabic (Lebanon)",
    "ar-LY": "Arabic (Libya)", "ar-MA": "Arabic (Morocco)",
    "ar-OM": "Arabic (Oman)", "ar-QA": "Arabic (Qatar)",
    "ar-SA": "Arabic (Saudi Arabia)", "ar-SY": "Arabic (Syria)",
    "ar-TN": "Arabic (Tunisia)", "ar-YE": "Arabic (Yemen)",
    "az-AZ": "Azerbaijani", "bg-BG": "Bulgarian",
    "bn-BD": "Bengali (Bangladesh)", "bn-IN": "Bengali (India)",
    "bs-BA": "Bosnian", "ca-ES": "Catalan", "cs-CZ": "Czech",
    "cy-GB": "Welsh", "da-DK": "Danish",
    "de-AT": "German (Austria)", "de-CH": "German (Switzerland)",
    "de-DE": "German", "el-GR": "Greek",
    "en-AU": "English (Australia)", "en-CA": "English (Canada)",
    "en-GB": "English (UK)", "en-HK": "English (Hong Kong)",
    "en-IE": "English (Ireland)", "en-IN": "English (India)",
    "en-KE": "English (Kenya)", "en-NG": "English (Nigeria)",
    "en-NZ": "English (New Zealand)", "en-PH": "English (Philippines)",
    "en-SG": "English (Singapore)", "en-TZ": "English (Tanzania)",
    "en-US": "English (US)", "en-ZA": "English (South Africa)",
    "es-AR": "Spanish (Argentina)", "es-BO": "Spanish (Bolivia)",
    "es-CL": "Spanish (Chile)", "es-CO": "Spanish (Colombia)",
    "es-CR": "Spanish (Costa Rica)", "es-CU": "Spanish (Cuba)",
    "es-DO": "Spanish (Dom. Rep.)", "es-EC": "Spanish (Ecuador)",
    "es-ES": "Spanish (Spain)", "es-GT": "Spanish (Guatemala)",
    "es-HN": "Spanish (Honduras)", "es-MX": "Spanish (Mexico)",
    "es-NI": "Spanish (Nicaragua)", "es-PA": "Spanish (Panama)",
    "es-PE": "Spanish (Peru)", "es-PR": "Spanish (Puerto Rico)",
    "es-PY": "Spanish (Paraguay)", "es-SV": "Spanish (El Salvador)",
    "es-US": "Spanish (US)", "es-UY": "Spanish (Uruguay)",
    "es-VE": "Spanish (Venezuela)", "et-EE": "Estonian",
    "eu-ES": "Basque", "fa-IR": "Persian", "fi-FI": "Finnish",
    "fil-PH": "Filipino", "fr-BE": "French (Belgium)",
    "fr-CA": "French (Canada)", "fr-CH": "French (Switzerland)",
    "fr-FR": "French", "ga-IE": "Irish", "gl-ES": "Galician",
    "gu-IN": "Gujarati", "he-IL": "Hebrew", "hi-IN": "Hindi",
    "hr-HR": "Croatian", "hu-HU": "Hungarian", "hy-AM": "Armenian",
    "id-ID": "Indonesian", "is-IS": "Icelandic",
    "it-CH": "Italian (Switzerland)", "it-IT": "Italian",
    "ja-JP": "Japanese", "jv-ID": "Javanese", "ka-GE": "Georgian",
    "kk-KZ": "Kazakh", "km-KH": "Khmer", "kn-IN": "Kannada",
    "ko-KR": "Korean", "lo-LA": "Lao", "lt-LT": "Lithuanian",
    "lv-LV": "Latvian", "mk-MK": "Macedonian", "ml-IN": "Malayalam",
    "mn-MN": "Mongolian", "mr-IN": "Marathi", "ms-MY": "Malay",
    "mt-MT": "Maltese", "my-MM": "Burmese", "nb-NO": "Norwegian",
    "ne-NP": "Nepali", "nl-BE": "Dutch (Belgium)", "nl-NL": "Dutch",
    "or-IN": "Odia", "pa-IN": "Punjabi", "pl-PL": "Polish",
    "ps-AF": "Pashto", "pt-BR": "Portuguese (Brazil)",
    "pt-PT": "Portuguese (Portugal)", "ro-RO": "Romanian",
    "ru-RU": "Russian", "si-LK": "Sinhala", "sk-SK": "Slovak",
    "sl-SI": "Slovenian", "so-SO": "Somali", "sq-AL": "Albanian",
    "sr-RS": "Serbian", "su-ID": "Sundanese", "sv-SE": "Swedish",
    "sw-KE": "Swahili (Kenya)", "sw-TZ": "Swahili (Tanzania)",
    "ta-IN": "Tamil (India)", "ta-LK": "Tamil (Sri Lanka)",
    "ta-MY": "Tamil (Malaysia)", "ta-SG": "Tamil (Singapore)",
    "te-IN": "Telugu", "th-TH": "Thai", "tr-TR": "Turkish",
    "uk-UA": "Ukrainian", "ur-IN": "Urdu (India)",
    "ur-PK": "Urdu (Pakistan)", "uz-UZ": "Uzbek", "vi-VN": "Vietnamese",
    "wuu-CN": "Shanghainese", "yue-CN": "Cantonese",
    "zh-CN": "Chinese (Mainland)", "zh-CN-liaoning": "Chinese (Liaoning)",
    "zh-CN-shaanxi": "Chinese (Shaanxi)", "zh-HK": "Chinese (HK)",
    "zh-TW": "Chinese (Taiwan)", "zu-ZA": "Zulu",
}


class _AdaptiveLabelButton(QPushButton):
    """
    Push button that steps down to a shorter label rather than clipping.

    Qt neither elides nor wraps a button label: a button narrower than its
    text simply cuts the text off.  The sidebar is narrow by design and font
    metrics differ sharply by platform — "Generate & Export MP3" needs about
    330 px in Windows' Segoe UI against roughly 290 px of usable sidebar,
    while the same string fits comfortably in macOS's SF Pro — so the button
    carries labels from longest to shortest and shows the longest that fits.

    Labels use Qt's "&&" escape for a literal ampersand; the mnemonic form is
    what gets measured, since that is what is drawn.
    """

    def __init__(self, labels: list[str], parent: QWidget | None = None) -> None:
        super().__init__(labels[0], parent)
        self._labels = list(labels)
        # Preferred, not Ignored: Ignored makes Qt discard minimumSizeHint too,
        # so the sidebar never learned that even the shortest label needs more
        # width than it was giving, and the button clipped instead of the
        # sidebar widening.  The honest floor is reported by minimumSizeHint
        # below — the shortest label — while sizeHint tracks the current one.
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def set_labels(self, labels: list[str]) -> None:
        """Replace the label set, then re-choose from it."""
        self._labels = list(labels)
        self.refresh_label()

    def refresh_label(self) -> None:
        """Re-choose the label — call after anything that changes the font."""
        metrics = QFontMetrics(self.font())

        # Derive the chrome (padding, border, and whatever minimum the style
        # imposes) from the live size hint rather than guessing it from the
        # stylesheet: the guess was wrong by enough to step the label down
        # while the full one still fitted.
        drawn  = self.text().replace("&&", "&")
        chrome = max(0, self.sizeHint().width() - metrics.horizontalAdvance(drawn))
        available = self.width() - chrome

        chosen = self._labels[-1]
        for label in self._labels:
            if metrics.horizontalAdvance(label.replace("&&", "&")) <= available:
                chosen = label
                break
        if self.text() != chosen:
            self.setText(chosen)

    def minimumSizeHint(self):  # type: ignore[override]
        """
        The width below which even the shortest label would be cut off.

        Reporting this — rather than the current label's width — lets the
        sidebar widen just enough to render the button, without the longest
        label pinning the sidebar wide whenever there is text to spare.
        """
        hint = super().minimumSizeHint()
        hint.setWidth(max(hint.width(), self._width_for(self._labels[-1])))
        return hint

    def _width_for(self, label: str) -> int:
        metrics = QFontMetrics(self.font())
        drawn   = self.text().replace("&&", "&")
        chrome  = max(0, self.sizeHint().width() - metrics.horizontalAdvance(drawn))
        return metrics.horizontalAdvance(label.replace("&&", "&")) + chrome

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self.refresh_label()


class _SourceTab(QPushButton):
    """
    Segment of the All / Online / Offline / Built-in switch.

    QPushButton's size hint includes the platform's minimum button width
    (75 px+ on Windows), so four of them overflowed a narrow sidebar.  A tab
    only needs its label plus the stylesheet padding.
    """

    def sizeHint(self):  # noqa: N802 - Qt override
        hint = super().sizeHint()
        fm = self.fontMetrics()
        hint.setWidth(fm.horizontalAdvance(self.text()) + 16)
        return hint

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        return self.sizeHint()


class _ElidingComboBox(QComboBox):
    """Combo box whose closed label ends in "…" instead of being cut mid-letter."""

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        painter.drawComplexControl(QStyle.CC_ComboBox, opt)
        field = self.style().subControlRect(
            QStyle.CC_ComboBox, opt, QStyle.SC_ComboBoxEditField, self,
        )
        opt.currentText = self.fontMetrics().elidedText(
            opt.currentText, Qt.ElideRight, max(0, field.width() - 4),
        )
        painter.drawControl(QStyle.CE_ComboBoxLabel, opt)


class _ElidingLabel(QLabel):
    """
    Single-line label that elides overflow instead of forcing its parent wider.

    A plain QLabel reports its full text width as a minimum, so one long
    filename can push the whole sidebar past its maximum width and clip.

    ``mode`` picks where the ellipsis goes: the default middle elide keeps both
    ends of a filename readable, while running prose should elide at the end
    (a sentence cut in the middle reads as two fragments).
    """

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        mode: Qt.TextElideMode = Qt.ElideMiddle,
    ) -> None:
        super().__init__(parent)
        self._full_text = text
        self._elide_mode = mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(40)
        self._apply_elide()

    def setText(self, text: str) -> None:  # type: ignore[override]
        self._full_text = text
        self._apply_elide()

    def full_text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self) -> None:
        metrics = QFontMetrics(self.font())
        super().setText(
            metrics.elidedText(self._full_text, self._elide_mode, max(30, self.width()))
        )


def _card() -> QFrame:
    f = QFrame()
    f.setObjectName("card")
    # Minimum, not the default Preferred: a QScrollArea sizes its inner widget
    # to the viewport expanded to the widget's *minimum* hint, not its size
    # hint.  With Preferred the cards absorbed the difference by shrinking
    # below their content — clipping the Browse and Preview buttons by a few
    # pixels — instead of the scroll area growing and offering a scrollbar.
    f.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
    return f


def _candidate_label(candidate: ResumeCandidate) -> str:
    """“chapter-01.mp3” — 42% done"""
    name = Path(candidate.output_path).name
    total = max(candidate.total_chars, 1)
    pct = int(100 * min(candidate.chars_consumed, total) / total)
    return f"“{name}” — {pct}% done"


def _format_rate(value: int) -> str:
    """'+5%', '−10%', or 'Normal' at 0 — the label next to the speed slider."""
    if value == 0:
        return "Normal (0%)"
    return f"+{value}%" if value > 0 else f"{value}%"


def _format_eta(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


def _section_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("sectionLabel")
    return lbl


def _field_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet("color: #9A9A9F; font-size: 11px; background: transparent;")
    return lbl


_ENGINE_INSTALL_TITLES = {
    "kokoro": "Kokoro-82M",
    "qwen3": "Qwen3-TTS",
    "chatterbox": "Chatterbox TTS",
    "apple_premium": "Apple Premium Voices",
}

_SOURCE_TABS = (
    ("", "All", "Every voice"),
    (SOURCE_ONLINE, "Online", "Microsoft neural voices — best quality, need internet"),
    (SOURCE_PIPER, "Offline",
     "Offline neural voices (Kokoro-82M, Qwen3-TTS, Chatterbox and Piper) — no internet needed"),
    (SOURCE_SYSTEM, "Built-in", "Voices built into your computer (Apple Premium, Cortana, David…)"),
)
#: The Offline tab lists every offline neural engine.
_TAB_SOURCES = {
    SOURCE_PIPER: (SOURCE_PIPER, SOURCE_KOKORO, SOURCE_QWEN3, SOURCE_CHATTERBOX),
}
_SOURCE_ORDER = {
    SOURCE_ONLINE: 0,
    SOURCE_KOKORO: 1,
    SOURCE_QWEN3: 2,
    SOURCE_CHATTERBOX: 3,
    SOURCE_PIPER: 4,
    SOURCE_SYSTEM: 5,
}
_SOURCE_HEADERS = {
    SOURCE_ONLINE: "Microsoft Online",
    SOURCE_KOKORO: "Offline HD (Kokoro)",
    SOURCE_QWEN3: "Qwen3-TTS (Voice Design)",
    SOURCE_CHATTERBOX: "Chatterbox TTS",
    SOURCE_PIPER: "Offline Neural",
    SOURCE_SYSTEM: "Built into this computer",
}
_SOURCE_NOTES = {
    SOURCE_ONLINE: "Online voice (Microsoft Edge TTS) · needs internet",
    SOURCE_KOKORO: "Offline HD voice (Kokoro-82M) · fast, lightweight local generation",
    SOURCE_QWEN3: "Offline voice (Qwen3-TTS) · custom Voice Design & multilingual speakers",
    SOURCE_CHATTERBOX: "Offline voice (Chatterbox TTS) · expressive, human-like narration",
    SOURCE_PIPER: "Offline voice (Piper) · runs on this computer, no internet needed",
    SOURCE_SYSTEM: "Built-in OS voice · native integration, works offline",
}
_SOURCE_TAGS = {
    SOURCE_KOKORO: "Offline HD",
    SOURCE_QWEN3: "Qwen3-TTS",
    SOURCE_CHATTERBOX: "Chatterbox",
    SOURCE_PIPER: "Offline",
    SOURCE_SYSTEM: "Built-in",
}


def _kokoro_rank(short_name: str) -> int:
    from app.services import kokoro_tts

    if not kokoro_tts.is_kokoro_voice(short_name):
        return 0
    return kokoro_tts.grade_rank(short_name[len(kokoro_tts.KOKORO_PREFIX):])


def _voice_display(v: Voice) -> str:
    # The source tag goes right after the name so a narrow picker, which
    # elides the end, still shows whether the voice needs internet.
    parts = [v.persona]
    tag = _SOURCE_TAGS.get(v.source)
    if tag:
        parts.append(tag)
    if v.gender:
        parts.append(v.gender)
    parts.append(_locale_label(v.locale))
    return "  ·  ".join(parts)


def _job_voice_display(short_name: str) -> str:
    """Compact 'Andrew (Multilingual) · English (US)' label for a job row."""
    tag = _SOURCE_TAGS.get(source_of(short_name))
    if tag:
        return f"{persona_name(short_name)} · {tag}"
    parts  = short_name.split("-")
    locale = "-".join(parts[:2]) if len(parts) >= 2 else short_name
    return f"{persona_name(short_name)} · {_locale_label(locale)}"


def _voice_label(short_name: str) -> str:
    """Readable name for a voice in messages, e.g. 'Andrew (English (US))'."""
    return _job_voice_display(short_name)


def _open_path(path: str) -> None:
    open_in_file_manager(path)


def _locale_label(locale: str) -> str:
    return _LOCALE_MAP.get(locale, locale)
