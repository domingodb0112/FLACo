"""Validación de FLAC descargados (PLAN_DE_PRUEBAS.md §4.7).

Tres filtros, del más barato al más caro:
  1. Cabecera: el archivo debe empezar con b"fLaC" (un MP3 renombrado empieza con ID3 o 0xFFFB).
  2. Integridad: se decodifica completo; si salen menos muestras de las que declara la
     cabecera, está truncado.
  3. Espectro (lógica de verificar_calidad.py): un FLAC hecho desde un MP3/YouTube conserva el
     corte de frecuencias del MP3 (~16-19 kHz). Un FLAC real de CD llega a ~20.5-22 kHz.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import numpy as np
import numpy.typing as npt
import soundfile as sf

N_FFT = 4096
REAL_MIN_HZ = 20_500.0
DUDOSO_MIN_HZ = 19_000.0
THRESHOLD_DB = 50.0
TRUNCATION_TOLERANCE = 0.99


class Verdict(StrEnum):
    REAL = "REAL"
    REAL_INFLADO = "REAL_INFLADO"  # lossless de origen 44.1/48 kHz re-muestreado a 88.2/96+ kHz
    DUDOSO = "DUDOSO"
    FAKE = "FAKE"


class AudioTooShortError(Exception):
    """El archivo no tiene suficientes muestras para analizar el espectro."""


@dataclass(frozen=True)
class CutoffResult:
    cutoff_hz: float
    sample_rate: int
    frames_read: int
    frames_declared: int


@dataclass(frozen=True)
class AudioReport:
    ok: bool
    reason: str
    verdict: Verdict | None = None
    cutoff_hz: float | None = None
    sample_rate: int | None = None


def has_flac_header(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) == b"fLaC"
    except OSError:
        return False


def classify(cutoff_hz: float, sample_rate: int) -> Verdict:
    nyquist = sample_rate / 2
    if sample_rate > 48_000 and REAL_MIN_HZ <= cutoff_hz < 24_500:
        return Verdict.REAL_INFLADO
    if cutoff_hz >= min(REAL_MIN_HZ, nyquist - 500):
        return Verdict.REAL
    if cutoff_hz >= DUDOSO_MIN_HZ:
        return Verdict.DUDOSO
    return Verdict.FAKE


def estimate_cutoff(path: Path) -> CutoffResult:
    """Frecuencia donde 'se acaba el sonido': último bin a menos de 50 dB del nivel de 1-10 kHz."""
    info = sf.info(str(path))
    sr = int(info.samplerate)
    declared = int(info.frames)
    window = np.hanning(N_FFT)
    spectra: list[npt.NDArray[np.float32]] = []
    frames_read = 0
    for i, block in enumerate(
        sf.blocks(str(path), blocksize=N_FFT, overlap=0, dtype="float32", always_2d=True)
    ):
        frames_read += int(block.shape[0])
        if block.shape[0] < N_FFT:
            break
        if i % 2 == 0:  # la mitad de los bloques basta y ahorra memoria
            mono = block.mean(axis=1) * window
            spectra.append(10 * np.log10(np.abs(np.fft.rfft(mono)) ** 2 + 1e-12).astype(np.float32))
    if not spectra:
        raise AudioTooShortError(f"{path.name}: demasiado corto para analizar ({declared} muestras)")

    # percentil 75 por frecuencia: el sonido "normal" de la canción, sin picos sueltos
    level = np.percentile(np.array(spectra), 75, axis=0)
    freqs = np.fft.rfftfreq(N_FFT, 1 / sr)
    ref = float(np.median(level[(freqs > 1000) & (freqs < 10000)]))
    smooth = np.convolve(level, np.ones(9) / 9, mode="same")
    valid = np.where((smooth > ref - THRESHOLD_DB) & (freqs < sr / 2 - 200))[0]
    cutoff = float(freqs[valid[-1]]) if len(valid) else 0.0
    return CutoffResult(cutoff_hz=cutoff, sample_rate=sr, frames_read=frames_read, frames_declared=declared)


def check_flac(path: Path) -> AudioReport:
    if not has_flac_header(path):
        return AudioReport(ok=False, reason="la cabecera no es FLAC (posible MP3 renombrado)")
    try:
        result = estimate_cutoff(path)
    except AudioTooShortError as exc:
        return AudioReport(ok=False, reason=f"demasiado corto: {exc}")
    except (RuntimeError, sf.LibsndfileError, OSError) as exc:
        return AudioReport(ok=False, reason=f"no decodifica: {exc}")
    if result.frames_read < result.frames_declared * TRUNCATION_TOLERANCE:
        return AudioReport(
            ok=False,
            reason=f"truncado: {result.frames_read} de {result.frames_declared} muestras",
            sample_rate=result.sample_rate,
        )
    verdict = classify(result.cutoff_hz, result.sample_rate)
    khz = result.cutoff_hz / 1000
    reasons = {
        Verdict.REAL: f"FLAC real (corte {khz:.1f} kHz)",
        Verdict.REAL_INFLADO: f"lossless pero inflado a {result.sample_rate / 1000:g} kHz (corte {khz:.1f} kHz)",
        Verdict.DUDOSO: f"dudoso: corte {khz:.1f} kHz (posible MP3 320/AAC o grabación con pocos agudos)",
        Verdict.FAKE: f"FLAC falso: corte {khz:.1f} kHz (viene de MP3/YouTube)",
    }
    return AudioReport(
        ok=verdict is not Verdict.FAKE,
        reason=reasons[verdict],
        verdict=verdict,
        cutoff_hz=result.cutoff_hz,
        sample_rate=result.sample_rate,
    )
