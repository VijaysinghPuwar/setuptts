# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for the Windows PORTABLE build of SetupTTS.

Why a separate spec?
--------------------
The main setuptts.spec produces an onedir build (a folder of files) which
is correct for the guided installer — Inno Setup copies the whole folder to
Program Files and users launch via Start Menu / desktop shortcut.

For the PORTABLE release, onedir creates a serious UX problem:
  - The zip contains SetupTTS.exe + _internal/ (hundreds of DLLs/data).
  - Windows Explorer lets users "run" files from inside a zip without fully
    extracting — so the EXE runs but _internal/ stays in the zip, causing:
        Failed to load Python DLL ... python312.dll
        LoadLibrary: The specified module could not be found
  - Users who copy only the EXE (not the whole folder) hit the same error.

This spec builds a ONEFILE EXE — the entire runtime is embedded inside the
single EXE, which self-extracts to %TEMP% at launch.  Users can run it from
anywhere (double-click from the zip, the desktop, a USB drive, …) with zero
folder-management overhead.

Usage (CI / local build):
    python -m PyInstaller setuptts_portable.spec --noconfirm --distpath dist_portable

Output:
    dist_portable/SetupTTS.exe   ← fully self-contained; goes into the portable zip

This spec is Windows-only.  Do not run it on macOS.
"""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

if sys.platform != "win32":
    raise SystemExit("setuptts_portable.spec is for Windows only. "
                     "Use setuptts.spec on macOS.")

ROOT = Path(SPECPATH)

# ── Version: single source of truth is app/__init__.py ──────────────── #
import re as _re
APP_VERSION = _re.search(
    r'^APP_VERSION\s*=\s*"([^"]+)"',
    (ROOT / "app" / "__init__.py").read_text(encoding="utf-8"),
    _re.M,
).group(1)


def _windows_version_file() -> str:
    """
    Write a VERSIONINFO resource so Explorer's Properties ▸ Details shows the
    version — otherwise every SetupTTS.exe looks identical, and an old copy
    launched from a stale shortcut can't be told apart.
    """
    parts = [int(p) for p in _re.findall(r"\d+", APP_VERSION)[:3]] + [0]
    while len(parts) < 4:
        parts.append(0)
    t = tuple(parts[:4])
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'SetupTTS'),
      StringStruct('FileDescription', 'SetupTTS'),
      StringStruct('FileVersion', '{APP_VERSION}'),
      StringStruct('InternalName', 'SetupTTS'),
      StringStruct('OriginalFilename', 'SetupTTS.exe'),
      StringStruct('ProductName', 'SetupTTS'),
      StringStruct('ProductVersion', '{APP_VERSION}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    path = ROOT / "build" / "file_version_info.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


# ── Collect data files ─────────────────────────────────────────────── #
edge_tts_datas = collect_data_files("edge_tts")
certifi_datas  = collect_data_files("certifi")

# aiohttp hard dependencies — same as setuptts.spec
_aio_d, _aio_b, _aio_h = collect_all("aiohttp")
_sig_d, _sig_b, _sig_h = collect_all("aiosignal")
_fzl_d, _fzl_b, _fzl_h = collect_all("frozenlist")
_mdi_d, _mdi_b, _mdi_h = collect_all("multidict")
_yrl_d, _yrl_b, _yrl_h = collect_all("yarl")

# Offline voices: Piper (native espeak-ng bridge + its espeak-ng-data folder),
# the ONNX runtime that runs the voice models, and numpy, which both use.
# lameenc encodes local-voice audio to MP3.
_pip_d, _pip_b, _pip_h = collect_all("piper")
# Unused parts of piper: the Hebrew phonemizer model (21 MB; Hebrew voices are
# not offered), training code and the HTTP server's templates.
_PIPER_UNUSED = ("hebrew", "train", "templates")
_pip_d = [(src, dst) for src, dst in _pip_d
          if not any(part in Path(dst).parts for part in _PIPER_UNUSED)]
_pip_h = [m for m in _pip_h
          if not any(m.startswith(f"piper.{part}") for part in _PIPER_UNUSED)
          and m not in ("piper.http_server", "piper.phonemize_hebrew")]
_onx_d, _onx_b, _onx_h = collect_all("onnxruntime")
_lam_d, _lam_b, _lam_h = collect_all("lameenc")
# miniaudio decodes online-voice MP3 for audiobook compression; it is a cffi
# extension, so cffi's _cffi_backend has to travel with it.
_mia_d, _mia_b, _mia_h = collect_all("miniaudio")

# ── Hidden imports (identical to setuptts.spec) ───────────────────── #
_hidden = [
    *collect_submodules("edge_tts"),
    *_aio_h, *_sig_h, *_fzl_h, *_mdi_h, *_yrl_h,
    *_pip_h, *_onx_h, *_lam_h, *_mia_h,
    "piper", "piper.voice", "onnxruntime", "numpy", "lameenc", "wave",
    "miniaudio", "_miniaudio", "_cffi_backend",
    "aiohttp", "aiosignal", "frozenlist", "multidict", "yarl",
    "attrs", "attr",
    "asyncio",
    "typing_extensions",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "PySide6.QtNetwork",
    "platformdirs",
    "ssl",
    "certifi",
    "ctypes",
    "ctypes.util",
    "threading",
    "tempfile",
    "re",
    # Windows async I/O
    "ctypes.windll",
    "asyncio.proactor_events",
    "asyncio.windows_events",
]

block_cipher = None

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[
        *_aio_b, *_sig_b, *_fzl_b, *_mdi_b, *_yrl_b,
        *_pip_b, *_onx_b, *_lam_b, *_mia_b,
    ],
    datas=[
        # Everything in app/assets except the bundled offline voice: a onefile
        # EXE unpacks itself on every launch, and 63 MB more of that is felt
        # each time.  Portable users download voices from Get Voices instead.
        *[(str(d), str(d.relative_to(ROOT).as_posix()))
          for d in (ROOT / "app" / "assets").iterdir()
          if d.is_dir() and d.name != "piper"],
        *edge_tts_datas,
        *certifi_datas,
        *_aio_d, *_sig_d, *_fzl_d, *_mdi_d, *_yrl_d,
        *_pip_d, *_onx_d, *_lam_d, *_mia_d,
    ],
    hiddenimports=_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "PySide6.QtWebEngine",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtMultimedia",
        "PySide6.QtBluetooth",
        "PySide6.QtNfc",
        "PySide6.QtLocation",
        "PySide6.QtPositioning",
        "PySide6.QtSensors",
        "PySide6.QtSerialPort",
        "PySide6.QtTest",
        "matplotlib",
        "pandas",
        "scipy",
        "PIL",
        "cv2",
        "tkinter",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

_ico = ROOT / "app" / "assets" / "icons" / "app.ico"

# ── Windows onefile EXE ────────────────────────────────────────────── #
# All binaries, data, and the Python runtime are embedded inside this
# single EXE.  On launch, the bootloader extracts them to %TEMP% and
# then starts the app.  No external folder required.
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="SetupTTS",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(_ico) if _ico.exists() else None,
    version=_windows_version_file(),
)
