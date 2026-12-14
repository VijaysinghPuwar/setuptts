"""Persistent JSON-backed application settings with sane defaults."""

import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Any

from app.services.compression import DEFAULT_LEVEL, PREVIOUS_DEFAULT_LEVEL, normalize_level
from app.utils.paths import AppPaths

logger = logging.getLogger(__name__)

_DEFAULTS: dict[str, Any] = {
    "voice": "en-US-AvaNeural",
    "rate": 5,                      # integer -50..+100  (percent offset)
    "volume": 0,                    # integer -50..+50
    "language_filter": "en-US",
    "gender_filter": "All",         # "All" | "Female" | "Male"
    "source_filter": "",            # "" (all) | "online" | "piper" | "system"
    "voice_search": "",             # last search query (cleared on start)
    "recently_used_voices": [],     # list of ShortName strings, max 5
    "auto_switch_recommended_voice": False,
    "output_dir": "",               # empty = user's Desktop
    "window_width": 1100,
    "window_height": 660,
    "window_x": None,
    "window_y": None,
    "window_maximized": False,
    "show_history": True,
    "history_panel_height": 200,
    # Windows + NVIDIA, offline voices: "auto" (the faster of card and
    # processor, from the speed check) | "gpu" | "cpu".
    "gpu_mode": "auto",
    # Audiobook compression of the saved MP3: "off" | "light" | "balanced"
    # | "smallest" (see app.services.compression).  Light by default — spoken
    # word does not need the voices' native bitrate, but stronger levels
    # audibly degrade the already-compressed online audio.
    "compression": DEFAULT_LEVEL,
    # True once the user has picked a compression level in Settings, so a
    # later change of default never overrides their choice.
    "compression_user_set": False,
    # True once the user dismisses the startup Kokoro-82M installation prompt.
    "kokoro_prompt_dismissed": False,
}

GPU_MODES = ("auto", "gpu", "cpu")


#: Allowed ranges for numeric settings; out-of-range values are clamped.
_RANGES: dict[str, tuple[int, int]] = {
    "rate": (-50, 100),
    "volume": (-50, 50),
    "window_width": (320, 20_000),
    "window_height": (240, 20_000),
    "history_panel_height": (0, 5_000),
}


def _coerce(key: str, value: Any) -> Any:
    """Return *value* as the type of the key's default, or raise ValueError.

    A hand-edited or damaged settings.json ("rate": "abc", window_width: null)
    used to reach int() in a property getter while the main window was being
    built, so the app crashed at every launch until the file was deleted.
    """
    default = _DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        raise ValueError(f"{key}: expected true/false")
    if isinstance(default, int) or key in ("window_x", "window_y"):
        if value is None and default is None:
            return None
        if isinstance(value, bool):
            raise ValueError(f"{key}: expected a number")
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
            number = int(float(value))
        else:
            raise ValueError(f"{key}: expected a number")
        low, high = _RANGES.get(key, (-1_000_000, 1_000_000))
        return max(low, min(high, number))
    if isinstance(default, str):
        if isinstance(value, str):
            return value
        raise ValueError(f"{key}: expected text")
    if isinstance(default, list):
        if isinstance(value, list):
            return [v for v in value if isinstance(v, str)]
        raise ValueError(f"{key}: expected a list")
    return value


class AppSettings:
    """
    Thin wrapper around a JSON settings file.

    Usage
    -----
    settings = AppSettings(paths)
    settings.voice          # read
    settings.voice = "..."  # write (call .save() to persist)
    settings.save()
    """

    def __init__(self, paths: AppPaths) -> None:
        self._path: Path = paths.settings_path
        self._data: dict[str, Any] = dict(_DEFAULTS)
        # Set when settings.json exists but could not be read (locked by a
        # backup or sync tool): saving defaults over it would lose it for good.
        self._load_failed = False
        self._load()

    # ------------------------------------------------------------------ #
    # Convenience properties                                               #
    # ------------------------------------------------------------------ #

    @property
    def voice(self) -> str:
        return self._data["voice"]

    @voice.setter
    def voice(self, value: str) -> None:
        self._data["voice"] = value

    @property
    def rate(self) -> int:
        return int(self._data["rate"])

    @rate.setter
    def rate(self, value: int) -> None:
        self._data["rate"] = int(value)

    @property
    def volume(self) -> int:
        return int(self._data["volume"])

    @volume.setter
    def volume(self, value: int) -> None:
        self._data["volume"] = int(value)

    @property
    def language_filter(self) -> str:
        return self._data["language_filter"]

    @language_filter.setter
    def language_filter(self, value: str) -> None:
        self._data["language_filter"] = value

    @property
    def output_dir(self) -> str:
        return self._data["output_dir"]

    @output_dir.setter
    def output_dir(self, value: str) -> None:
        self._data["output_dir"] = value

    @property
    def window_width(self) -> int:
        return int(self._data.get("window_width", 1100))

    @window_width.setter
    def window_width(self, v: int) -> None:
        self._data["window_width"] = v

    @property
    def window_height(self) -> int:
        return int(self._data.get("window_height", 720))

    @window_height.setter
    def window_height(self, v: int) -> None:
        self._data["window_height"] = v

    @property
    def window_x(self) -> int | None:
        v = self._data.get("window_x")
        return int(v) if v is not None else None

    @window_x.setter
    def window_x(self, v: int | None) -> None:
        self._data["window_x"] = v

    @property
    def window_y(self) -> int | None:
        v = self._data.get("window_y")
        return int(v) if v is not None else None

    @window_y.setter
    def window_y(self, v: int | None) -> None:
        self._data["window_y"] = v

    @property
    def window_maximized(self) -> bool:
        return bool(self._data.get("window_maximized", False))

    @window_maximized.setter
    def window_maximized(self, v: bool) -> None:
        self._data["window_maximized"] = bool(v)

    @property
    def show_history(self) -> bool:
        return bool(self._data.get("show_history", True))

    @show_history.setter
    def show_history(self, v: bool) -> None:
        self._data["show_history"] = v

    @property
    def history_panel_height(self) -> int:
        return int(self._data.get("history_panel_height", 200))

    @history_panel_height.setter
    def history_panel_height(self, v: int) -> None:
        self._data["history_panel_height"] = v

    # ------------------------------------------------------------------ #
    # Rate/volume as edge_tts format strings                               #
    # ------------------------------------------------------------------ #

    @property
    def gender_filter(self) -> str:
        return self._data.get("gender_filter", "All")

    @gender_filter.setter
    def gender_filter(self, value: str) -> None:
        self._data["gender_filter"] = value

    @property
    def source_filter(self) -> str:
        value = self._data.get("source_filter", "")
        return value if value in ("", "online", "piper", "system") else ""

    @source_filter.setter
    def source_filter(self, value: str) -> None:
        self._data["source_filter"] = value

    @property
    def recently_used_voices(self) -> list[str]:
        return list(self._data.get("recently_used_voices", []))

    def replace_voice_ids(self, mapping: dict[str, str]) -> None:
        """Point the saved and recent voices at renamed ids."""
        if self.voice in mapping:
            self.voice = mapping[self.voice]
        recent = [mapping.get(v, v) for v in self.recently_used_voices]
        self._data["recently_used_voices"] = list(dict.fromkeys(recent))[:5]

    def add_recently_used_voice(self, short_name: str) -> None:
        recent: list[str] = self.recently_used_voices
        if short_name in recent:
            recent.remove(short_name)
        recent.insert(0, short_name)
        self._data["recently_used_voices"] = recent[:5]

    @property
    def auto_switch_recommended_voice(self) -> bool:
        return bool(self._data.get("auto_switch_recommended_voice", False))

    @auto_switch_recommended_voice.setter
    def auto_switch_recommended_voice(self, value: bool) -> None:
        self._data["auto_switch_recommended_voice"] = bool(value)

    @property
    def gpu_mode(self) -> str:
        mode = self._data.get("gpu_mode", "auto")
        return mode if mode in GPU_MODES else "auto"

    @gpu_mode.setter
    def gpu_mode(self, value: str) -> None:
        self._data["gpu_mode"] = value if value in GPU_MODES else "auto"

    @property
    def compression(self) -> str:
        return normalize_level(self._data.get("compression"))

    @compression.setter
    def compression(self, value: str) -> None:
        self._data["compression"] = normalize_level(value)

    @property
    def compression_user_set(self) -> bool:
        return bool(self._data.get("compression_user_set", False))

    @compression_user_set.setter
    def compression_user_set(self, value: bool) -> None:
        self._data["compression_user_set"] = bool(value)

    @property
    def kokoro_prompt_dismissed(self) -> bool:
        return bool(self._data.get("kokoro_prompt_dismissed", False))

    @kokoro_prompt_dismissed.setter
    def kokoro_prompt_dismissed(self, value: bool) -> None:
        self._data["kokoro_prompt_dismissed"] = bool(value)

    def rate_string(self) -> str:
        """Return rate as edge_tts expects: '+5%' or '-10%'."""
        r = self.rate
        return f"+{r}%" if r >= 0 else f"{r}%"

    def volume_string(self) -> str:
        """Return volume as edge_tts expects: '+0%'."""
        v = self.volume
        return f"+{v}%" if v >= 0 else f"{v}%"

    # ------------------------------------------------------------------ #
    # Persistence                                                          #
    # ------------------------------------------------------------------ #

    def _load(self) -> None:
        if self._path.exists():
            raw = None
            for attempt in range(5):
                try:
                    raw = self._path.read_bytes()
                    break
                except FileNotFoundError:
                    return
                except OSError:
                    if attempt == 4:
                        self._load_failed = True
                        logger.warning("Could not read settings; using defaults for this "
                                       "session and leaving the file as it is.", exc_info=True)
                        return
                    time.sleep(0.1 * (attempt + 1))
            try:
                # utf-8-sig: Notepad and Windows PowerShell write a BOM, which
                # json.loads rejects — and every preference was reset.
                loaded = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(loaded, dict):
                    raise ValueError("settings.json is not a JSON object")
                # Merge; unknown keys from future versions are dropped,
                # missing keys keep the default, and a bad value only resets
                # its own key.
                for key in _DEFAULTS:
                    if key in loaded:
                        try:
                            self._data[key] = _coerce(key, loaded[key])
                        except (TypeError, ValueError, OverflowError):
                            logger.warning("Ignoring invalid setting %s=%r; using default %r",
                                           key, loaded[key], _DEFAULTS[key])
                self._migrate_compression_default()
            except Exception:
                logger.warning("Could not load settings; using defaults.", exc_info=True)
                try:
                    self._path.replace(self._path.with_name(self._path.name + ".corrupt"))
                except OSError:
                    pass

    def _migrate_compression_default(self) -> None:
        """
        Move users still on v2.2.0's default (Balanced) to the new one.

        v2.2.0 saved its default into settings.json like any other value, so
        "balanced" there usually means "never touched".  Balanced re-encodes
        online audio hard enough to sound echoey; only a level the user
        picked in Settings (compression_user_set) is kept.
        """
        if (not self._data.get("compression_user_set")
                and self._data.get("compression") == PREVIOUS_DEFAULT_LEVEL):
            logger.info("Compression: moving the old default %r to %r",
                        PREVIOUS_DEFAULT_LEVEL, DEFAULT_LEVEL)
            self._data["compression"] = DEFAULT_LEVEL

    def save(self) -> None:
        """
        Persist settings atomically.

        settings.save() runs on every generate and again during shutdown.  A
        plain write_text() truncates the file first, so a crash or power loss
        mid-write leaves a half-written file that fails to parse on the next
        launch and silently resets every preference.  Writing to a temp file
        in the same directory and renaming makes the swap atomic.
        """
        if self._load_failed:
            logger.info("Not saving settings: the existing file could not be read at startup")
            return
        payload = json.dumps(self._data, indent=2, ensure_ascii=False)
        tmp_path = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _replace_with_retry(tmp_path, self._path)
        except Exception:
            logger.error("Failed to save settings.", exc_info=True)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def reset(self) -> None:
        self._data = dict(_DEFAULTS)
        self._load_failed = False   # an explicit reset may replace the file
        self.save()


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    """os.replace that survives a read-only target and brief Windows locks.

    Antivirus and cloud-sync tools (OneDrive, Dropbox) open files for a moment
    after they change; a read-only settings.json failed every save silently.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            try:
                if dst.exists() and not os.access(dst, os.W_OK):
                    os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
                    logger.info("Cleared read-only flag on %s", dst)
            except OSError:
                pass
            if attempt == attempts - 1:
                raise
            time.sleep(0.1 * (attempt + 1))
