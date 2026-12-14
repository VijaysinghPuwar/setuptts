"""
Lightweight audio signal processing helpers for local TTS engines.

Provides pitch-preserving time stretching (WSOLA — Waveform Similarity
Overlap-Add) in pure NumPy so engines that synthesize at a fixed speaking pace
(Qwen3-TTS and Chatterbox TTS) honour SetupTTS's −50% … +100% Speed slider
without shifting the speaker's vocal pitch.
"""

from __future__ import annotations

import re

import numpy as np

_RATE_RE = re.compile(r"\s*([+-]?\d+)\s*%\s*")


def rate_to_speed(rate: str | None, *, low: float = 0.5, high: float = 2.0) -> float:
    """Convert an edge-style rate string ('+20%', '-25%') to a speed multiplier."""
    match = _RATE_RE.fullmatch(rate or "")
    pct = int(match.group(1)) if match else 0
    return min(high, max(low, 1.0 + pct / 100.0))


def time_stretch_pcm(pcm: bytes, sample_rate: int, speed: float) -> bytes:
    """
    Pitch-preserving time stretch of 16-bit little-endian mono *pcm*.

    *speed* > 1.0 shortens the audio (faster speech); *speed* < 1.0 lengthens
    it (slower speech).  When *speed* is within 1% of 1.0, *pcm* is returned
    unchanged.
    """
    if not pcm or abs(speed - 1.0) < 0.01 or sample_rate <= 0:
        return pcm
    if len(pcm) % 2:
        pcm = pcm[:-1]
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    n_in = samples.size

    # 30 ms Hann window with 15 ms synthesis hop covers male and female pitch
    # periods cleanly at 16–48 kHz; +/- 8 ms correlation search aligns phases.
    win_len = max(64, int(round(sample_rate * 0.030)))
    if win_len % 2:
        win_len += 1
    if n_in < win_len * 2:
        return pcm

    hop_s = win_len // 2
    hop_a = max(1, int(round(hop_s * speed)))
    seek = max(4, int(round(sample_rate * 0.008)))
    window = np.hanning(win_len).astype(np.float32)

    est_frames = max(2, int(np.ceil((n_in - win_len) / max(1, hop_a))) + 3)
    out_cap = est_frames * hop_s + win_len
    out = np.zeros(out_cap, dtype=np.float32)
    norm = np.zeros(out_cap, dtype=np.float32)

    in_pos = 0
    out_pos = 0
    out[:win_len] = samples[:win_len] * window
    norm[:win_len] = window
    prev_natural = hop_s
    in_pos = hop_a
    out_pos = hop_s

    while in_pos + win_len < n_in and out_pos + win_len < out_cap:
        lo = max(0, in_pos - seek)
        hi = min(n_in - win_len, in_pos + seek)
        best = in_pos
        if hi > lo and prev_natural + win_len <= n_in:
            ref = samples[prev_natural:prev_natural + hop_s]
            ref_energy = float(np.dot(ref, ref))
            if ref_energy > 1e-3:
                # Vectorized sliding dot-product across candidate offsets.
                span = samples[lo:hi + hop_s]
                candidates = np.lib.stride_tricks.sliding_window_view(span, hop_s)
                dots = candidates @ ref
                energies = np.einsum("ij,ij->i", candidates, candidates) + 1e-6
                best = lo + int(np.argmax(dots / np.sqrt(energies)))

        frame = samples[best:best + win_len]
        out[out_pos:out_pos + win_len] += frame * window
        norm[out_pos:out_pos + win_len] += window
        prev_natural = best + hop_s
        in_pos += hop_a
        out_pos += hop_s

    valid = out_pos + hop_s
    valid = min(valid, out_cap)
    mask = norm[:valid] > 1e-4
    stretched = np.zeros(valid, dtype=np.float32)
    stretched[mask] = out[:valid][mask] / norm[:valid][mask]
    return np.clip(np.rint(stretched), -32768, 32767).astype("<i2").tobytes()
