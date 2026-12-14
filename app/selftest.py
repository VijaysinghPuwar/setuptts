"""
Packaged-build self test:  SetupTTS --selftest <result.json> [--network] [--kokoro]

Run by CI against the *frozen* app — the .app bundle, the installed Windows
EXE and the portable EXE — to catch what only breaks after PyInstaller: a
missing data file, an unbundled Qt plugin, a hidden import, or TLS failing
because the CA bundle wasn't found.  A windowed Windows build has no console,
so results are written to a JSON file rather than printed.

With --network it also fetches the voice list and synthesises one short
sentence through the same code the app uses, verifying the audio is complete.

Offline voices are always checked: the Piper runtime must load, the bundled
voice must speak when present (--bundled-voice makes its absence a failure),
and the OS built-in voices are listed and the first one spoken.  Kokoro's
pronunciation step (espeak-ng through Piper's bridge) is always checked;
--kokoro also downloads the Kokoro model and its best voice into a temporary
folder and speaks a sentence with them.
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path


def run(argv: list[str]) -> int:
    idx = argv.index("--selftest")
    out = Path(argv[idx + 1]) if len(argv) > idx + 1 and not argv[idx + 1].startswith("--") \
        else Path("setuptts-selftest.json")
    network = "--network" in argv
    require_bundled = "--bundled-voice" in argv
    # CI on Windows with GPU support downloaded but no graphics card: start
    # up exactly as the app does with "Graphics card" chosen, then the
    # offline-voice check must still speak — on the processor, with the
    # card's failure recorded.
    gpu_startup = "--gpu-startup" in argv
    kokoro_download = "--kokoro" in argv

    results: dict = {"checks": {}, "ok": False}

    def check(name: str, fn) -> None:
        started = time.monotonic()
        try:
            detail = fn()
            results["checks"][name] = {"ok": True, "detail": detail,
                                       "seconds": round(time.monotonic() - started, 2)}
        except Exception as exc:  # noqa: BLE001 — every failure is reported
            results["checks"][name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                                       "trace": traceback.format_exc(limit=6)}

    if gpu_startup:
        from app.services import gpu_accel
        results["gpu_startup"] = {"activated": gpu_accel.startup("gpu"),
                                  "reason": gpu_accel.reason()}

    from app import APP_VERSION
    results["version"] = APP_VERSION
    results["frozen"] = bool(getattr(sys, "frozen", False))
    results["platform"] = sys.platform

    def assets():
        from app.utils.paths import resource_path
        needed = ["app/assets/styles/app.qss", "app/assets/icons/app.png",
                  "app/assets/icons/chevron-down.svg"]
        missing = [p for p in needed if not resource_path(p).exists()]
        if missing:
            raise FileNotFoundError(", ".join(missing))
        return "all bundled"

    def qt_gui():
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QApplication
        from app.ui.style import stylesheet_text
        from app.utils.paths import resource_path
        app = QApplication.instance() or QApplication([sys.argv[0]])
        app.setStyleSheet(stylesheet_text())
        # SVG needs the qsvg image-format plugin — the dropdown chevrons
        # silently vanish without it.
        chevron = QPixmap(str(resource_path("app/assets/icons/chevron-down.svg")))
        if chevron.isNull():
            raise RuntimeError("SVG image plugin missing (chevron did not load)")
        icon = QPixmap(str(resource_path("app/assets/icons/app.png")))
        if icon.isNull():
            raise RuntimeError("app icon did not load")
        from app.ui.main_window import MainWindow  # imports the whole UI
        return f"Qt {__import__('PySide6').__version__}, platform {app.platformName()}"

    def tls():
        import ssl
        import certifi
        import edge_tts.communicate
        import edge_tts.voices
        from app.services import tts_service
        bundled = len(ssl.create_default_context(cafile=certifi.where()).get_ca_certs())
        # The app's context must be the one edge_tts uses, or the system
        # store is ignored again and antivirus/proxy setups lose every voice.
        ours = edge_tts.voices._SSL_CTX
        if ours is not edge_tts.communicate._SSL_CTX:
            raise RuntimeError("edge_tts voices and synthesis use different TLS contexts")
        total = len(ours.get_ca_certs())
        if total < bundled:
            raise RuntimeError(f"edge_tts trusts {total} CAs, fewer than certifi's {bundled}")
        return (f"{bundled} CA certs via certifi, {total} with the system store; "
                f"proxy {tts_service.system_proxy() or 'none'}")

    def imports():
        import aiohttp  # noqa: F401
        import edge_tts
        import sqlite3  # noqa: F401
        from PySide6 import QtNetwork  # noqa: F401
        return f"edge_tts {getattr(edge_tts, '__version__', '?')}, aiohttp {aiohttp.__version__}"

    def offline_voice():
        import tempfile
        from app.services import piper_tts
        from app.services.local_tts import synthesize_to_mp3
        from app.utils.mp3_duration import mp3_duration_seconds

        import lameenc  # noqa: F401 - MP3 encoder for every local voice
        if not piper_tts.piper_available():
            raise RuntimeError("Piper runtime failed to import")
        if piper_tts.model_path(piper_tts.BUNDLED_VOICE) is None:
            if require_bundled:
                raise FileNotFoundError(f"bundled voice {piper_tts.BUNDLED_VOICE} missing")
            return "runtime ok; no bundled voice in this build"
        out = Path(tempfile.gettempdir()) / "setuptts-selftest-piper.mp3"
        try:
            synthesize_to_mp3(piper_tts.PIPER_PREFIX + piper_tts.BUNDLED_VOICE,
                              "SetupTTS offline voice check. The quick brown fox.", "+0%", out)
            seconds = mp3_duration_seconds(out)
        finally:
            out.unlink(missing_ok=True)
        if not seconds or seconds < 1.5:
            raise RuntimeError(f"implausible duration {seconds}")
        if gpu_startup:
            from app.services import gpu_accel
            results["gpu_startup"]["failure_after_voice"] = gpu_accel.failure()
        return f"{piper_tts.BUNDLED_VOICE}: {seconds:.1f} s"

    def system_voices():
        import tempfile
        from app.services import system_tts
        from app.services.local_tts import synthesize_to_mp3

        found = system_tts.list_system_voices()
        if not found:
            return "none installed"
        out = Path(tempfile.gettempdir()) / "setuptts-selftest-system.mp3"
        try:
            seconds = synthesize_to_mp3(found[0]["ShortName"], "Built-in voice check.", "+0%", out)
        finally:
            out.unlink(missing_ok=True)
        if seconds < 0.3:
            raise RuntimeError(f"implausible duration {seconds}")
        return f"{len(found)} voices; {system_tts.system_display_name(found[0]['ShortName'])}: {seconds:.1f} s"

    def kokoro_runtime():
        from app.services import kokoro_tts

        if not kokoro_tts.kokoro_available():
            raise RuntimeError("Kokoro runtime (onnxruntime / espeak-ng) failed to import")
        pieces = kokoro_tts.plan_pieces("SetupTTS checks Kokoro. Bonjour!", "a")
        if not pieces or not kokoro_tts.tokenize(pieces[0].phonemes):
            raise RuntimeError("espeak-ng produced no phonemes")
        french = kokoro_tts.plan_pieces("Bonjour tout le monde.", "f")
        if not french:
            raise RuntimeError("espeak-ng produced no French phonemes")
        return f"{len(kokoro_tts.VOICES)} voices; phonemes ok"

    def tts_engines_check():
        from app.services import audio_dsp, chatterbox_tts, qwen3_tts, tts_engines
        from app.ui.dialogs import engine_install_dialog  # noqa: F401

        overviews = tts_engines.engine_overviews()
        ids = [e.id for e in overviews]
        if ids != ["kokoro", "qwen3", "chatterbox", "apple_premium", "online"]:
            raise RuntimeError(f"unexpected engine list: {ids}")
        if "cortana" not in qwen3_tts.BUILTIN_VOICES:
            raise RuntimeError("Qwen3-TTS Cortana preset missing")
        if "narrator" not in chatterbox_tts.VOICES:
            raise RuntimeError("Chatterbox Narrator preset missing")
        stretched = audio_dsp.time_stretch_pcm(b"\x00\x10" * 4800, 24000, 1.25)
        if not stretched:
            raise RuntimeError("WSOLA time stretch returned empty audio")
        return f"{len(overviews)} engines registered"

    def kokoro_voice():
        import shutil
        import tempfile
        from app.services import kokoro_tts
        from app.services.local_tts import synthesize_to_mp3
        from app.utils.mp3_duration import mp3_duration_seconds

        root = Path(tempfile.mkdtemp(prefix="setuptts-kokoro-"))
        (root / "voices").mkdir()
        kokoro_tts.user_dir = lambda: root         # leave the user's voices alone
        out = root / "kokoro.mp3"
        try:
            kokoro_tts.download_voice(kokoro_tts.KokoroCatalogVoice(kokoro_tts.DEFAULT_VOICE))
            short = kokoro_tts.KOKORO_PREFIX + kokoro_tts.DEFAULT_VOICE
            synthesize_to_mp3(short, "SetupTTS Kokoro voice check. The quick brown fox "
                              "jumps over the lazy dog.", "+0%", out)
            seconds = mp3_duration_seconds(out)
        finally:
            kokoro_tts._evict_all()
            shutil.rmtree(root, ignore_errors=True)
        if not seconds or seconds < 2:
            raise RuntimeError(f"implausible duration {seconds}")
        return f"{kokoro_tts.DEFAULT_VOICE}: {seconds:.1f} s"

    def compression():
        # Audiobook compression decodes with miniaudio (a cffi extension) and
        # re-encodes with lameenc: both must load inside the frozen bundle.
        import math
        import struct
        import tempfile
        from app.services import compression as audio_compression
        from app.services.local_tts import Mp3Writer
        from app.utils.mp3_duration import mp3_duration_seconds

        import miniaudio  # noqa: F401
        out = Path(tempfile.gettempdir()) / "setuptts-selftest-compress.mp3"
        try:
            writer = Mp3Writer(out, 24000, 48)
            rate = 24000
            pcm = b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 330 * i / rate)
                                                 * (0.6 + 0.4 * math.sin(2 * math.pi * 3 * i / rate))))
                           for i in range(rate * 6))
            writer.write(pcm)
            writer.finish()
            before = mp3_duration_seconds(out)
            result = audio_compression.compress_mp3_in_place(
                out, audio_compression.DEFAULT_LEVEL, source_bitrate_kbps=48)
            if result is None:
                raise RuntimeError("compression made no smaller file")
            after = mp3_duration_seconds(out)
        finally:
            out.unlink(missing_ok=True)
        if not after or abs(after - before) > 0.5:
            raise RuntimeError(f"length changed {before} -> {after}")
        return (f"{result.original_bytes} -> {result.compressed_bytes} bytes, "
                f"{after:.1f} s")

    check("assets", assets)
    check("imports", imports)
    check("tls", tls)
    check("qt_gui", qt_gui)
    check("offline_voice", offline_voice)
    check("compression", compression)
    check("system_voices", system_voices)
    check("kokoro_runtime", kokoro_runtime)
    check("tts_engines", tts_engines_check)
    if kokoro_download:
        check("kokoro_voice", kokoro_voice)

    if network:
        import asyncio

        def voices():
            from app.services.tts_service import list_voices
            found = asyncio.run(list_voices(force_refresh=True))
            names = {v.get("ShortName") for v in found}
            for required in ("en-US-AndrewNeural", "en-US-AvaNeural"):
                if required not in names:
                    raise RuntimeError(f"{required} missing from {len(found)} voices")
            return f"{len(found)} voices"

        def synthesis():
            from app.services.tts_service import build_communicate
            from app.utils.mp3_duration import mp3_duration_from_bytes
            from app.workers.tts_worker import _stream_incomplete_reason

            text = "SetupTTS packaged build check. The quick brown fox jumps over the lazy dog."

            async def go(voice):
                comm = build_communicate(text=text, voice=voice,
                                         rate="+0%", volume="+0%")
                audio, bounds = b"", []
                async for ev in comm.stream():
                    if ev["type"] == "audio":
                        audio += ev["data"]
                    else:
                        bounds.append((ev["offset"], ev["duration"], ev["text"]))
                return audio, bounds

            def attempt(voice):
                audio, bounds = asyncio.run(go(voice))
                problem = _stream_incomplete_reason(text, bounds, len(audio))
                if problem:
                    raise RuntimeError(f"incomplete audio: {problem}")
                seconds = mp3_duration_from_bytes(audio)
                if not seconds or seconds < 2:
                    raise RuntimeError(f"implausible duration {seconds}")
                return f"{len(audio)} bytes, {seconds:.1f} s"

            # The service now and then refuses a datacenter address (HTTP 403)
            # or drops a stream; the app retries those, so the check does too.
            # One refusal failed the v1.7.2 release build on a good bundle.
            failures = []
            for n, (voice, wait) in enumerate([("en-US-AndrewNeural", 0), ("en-US-AvaNeural", 10),
                                               ("en-US-AndrewNeural", 30), ("en-US-AvaNeural", 60)]):
                time.sleep(wait)
                try:
                    result = attempt(voice)
                    return result + (f" (after {n} retries: {'; '.join(failures)})" if failures else "")
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{type(exc).__name__}: {str(exc)[:80]}")
            raise RuntimeError("all attempts failed: " + " | ".join(failures))

        check("voices", voices)
        check("synthesis", synthesis)

    results["ok"] = all(c["ok"] for c in results["checks"].values())
    out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0 if results["ok"] else 1
