"""Pruebas de audio_check (PLAN_DE_PRUEBAS.md §4.7, TC-AUD-001..003 y 006..010)."""

from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest
import soundfile as sf

from src.audio_check import (
    AudioTooShortError,
    Verdict,
    check_flac,
    classify,
    estimate_cutoff,
    has_flac_header,
)


def _noise(sr: int, cutoff_hz: float, seconds: float = 3.0, seed: int = 1) -> npt.NDArray[np.float32]:
    """Ruido blanco con filtro paso-bajo ideal en cutoff_hz (simula el corte de un MP3)."""
    rng = np.random.default_rng(seed)
    n = int(sr * seconds)
    spec = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1 / sr)
    spec[freqs > cutoff_hz] = 0
    sig = np.fft.irfft(spec, n)
    out: npt.NDArray[np.float32] = (0.3 * sig / np.max(np.abs(sig))).astype(np.float32)
    return out


def _write(path: Path, sr: int, cutoff: float, subtype: str = "PCM_16") -> Path:
    sf.write(path, np.column_stack([_noise(sr, cutoff), _noise(sr, cutoff, seed=2)]), sr,
             format="FLAC", subtype=subtype)
    return path


@pytest.fixture(scope="module")
def audio_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("audio")
    _write(d / "real.flac", 44100, 21500)
    _write(d / "fake16k.flac", 44100, 16000)
    _write(d / "inflado96k.flac", 96000, 22000, subtype="PCM_24")
    return d


# --- Cabecera (TC-AUD-001/002) ----------------------------------------------------


def test_tc_aud_001_magic_bytes_flac(audio_dir: Path) -> None:
    assert has_flac_header(audio_dir / "real.flac") is True


@pytest.mark.parametrize("head", [b"ID3\x04\x00", b"\xff\xfb\x90\x00", b""])
def test_tc_aud_002_mp3_renombrado(tmp_path: Path, head: bytes) -> None:
    fake = tmp_path / "x.flac"
    fake.write_bytes(head + b"\x00" * 100)
    assert has_flac_header(fake) is False
    report = check_flac(fake)
    assert report.ok is False
    assert "cabecera" in report.reason


# --- Integridad (TC-AUD-003) ------------------------------------------------------


def test_tc_aud_003_flac_truncado(audio_dir: Path, tmp_path: Path) -> None:
    data = (audio_dir / "real.flac").read_bytes()
    cut = tmp_path / "cortado.flac"
    cut.write_bytes(data[: len(data) // 2])
    report = check_flac(cut)
    assert report.ok is False
    assert "truncado" in report.reason or "decodifica" in report.reason


# --- Espectro (TC-AUD-006..010) ---------------------------------------------------


def test_tc_aud_006_flac_real(audio_dir: Path) -> None:
    report = check_flac(audio_dir / "real.flac")
    assert report.verdict is Verdict.REAL
    assert report.ok is True
    assert report.cutoff_hz is not None and report.cutoff_hz >= 20500


def test_tc_aud_007_flac_inflado_desde_mp3(audio_dir: Path) -> None:
    report = check_flac(audio_dir / "fake16k.flac")
    assert has_flac_header(audio_dir / "fake16k.flac") is True  # la cabecera NO basta
    assert report.verdict is Verdict.FAKE
    assert report.ok is False
    assert report.cutoff_hz is not None and 15500 <= report.cutoff_hz <= 16500


@pytest.mark.parametrize(
    ("cutoff", "expected"),
    [
        (15000, Verdict.FAKE),
        (18990, Verdict.FAKE),
        (19000, Verdict.DUDOSO),
        (20490, Verdict.DUDOSO),
        (20500, Verdict.REAL),
        (21800, Verdict.REAL),
    ],
)
def test_tc_aud_008_fronteras_de_veredicto(cutoff: float, expected: Verdict) -> None:
    assert classify(cutoff, 44100) is expected


def test_tc_aud_008b_dudoso_se_acepta_pero_se_reporta() -> None:
    assert classify(19500, 44100) is Verdict.DUDOSO


def test_tc_aud_009_hires_inflado(audio_dir: Path) -> None:
    report = check_flac(audio_dir / "inflado96k.flac")
    assert report.verdict is Verdict.REAL_INFLADO
    assert report.ok is True
    assert report.sample_rate == 96000


@pytest.mark.parametrize(("cutoff", "expected"), [(23000, Verdict.REAL_INFLADO), (40000, Verdict.REAL)])
def test_tc_aud_009b_clasificacion_96k(cutoff: float, expected: Verdict) -> None:
    assert classify(cutoff, 96000) is expected


def test_tc_aud_010_archivo_demasiado_corto(tmp_path: Path) -> None:
    short = tmp_path / "corto.flac"
    sf.write(short, np.zeros(1000, dtype=np.float32), 44100, format="FLAC")
    with pytest.raises(AudioTooShortError):
        estimate_cutoff(short)
    report = check_flac(short)
    assert report.ok is False
    assert "corto" in report.reason


def test_archivo_inexistente(tmp_path: Path) -> None:
    report = check_flac(tmp_path / "no.flac")
    assert report.ok is False
