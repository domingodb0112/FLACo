"""Pruebas de state_store (PLAN_DE_PRUEBAS.md §4.5, TC-STA-001 a TC-STA-008)."""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.parser import Track
from src.state_store import StateCorruptedError, StateStore, TrackStatus


def make_clock(start: datetime = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)) -> Callable[[], datetime]:
    state = {"now": start}

    def clock() -> datetime:
        state["now"] += timedelta(seconds=1)
        return state["now"]

    return clock


def tr(title: str, artist: str = "Artista") -> Track:
    return Track(title=title, artists=(artist,))


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "progress.json"


# --- Happy path -----------------------------------------------------------------


def test_tc_sta_001_creacion_inicial(store_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.save()
    raw = store_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    data = json.loads(raw.decode("utf-8"))
    assert data == {"version": 1, "tracks": {}}


def test_tc_sta_002_estados_terminales_sobreviven_recarga(store_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.record(tr("A"), TrackStatus.DOWNLOADED, peer="user1", path="downloads/A.flac")
    store.record(tr("B"), TrackStatus.MISSING_FLAC, reason="0 resultados FLAC")
    store.record(tr("C"), TrackStatus.ALREADY_OWNED, path="Music/500/C.flac")
    store.record(tr("D"), TrackStatus.FAILED, peer="user9", reason="TimedOut")

    reloaded = StateStore.open(store_path, clock=make_clock())
    assert reloaded.records == store.records
    a = reloaded.get(tr("A"))
    assert a is not None
    assert a.status is TrackStatus.DOWNLOADED
    assert a.peer == "user1"
    assert a.path == "downloads/A.flac"
    assert a.updated_at == "2026-12-16T12:00:01+00:00"


def test_tc_sta_002b_intentos_se_acumulan(store_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.record(tr("A"), TrackStatus.FAILED, reason="x")
    store.record(tr("A"), TrackStatus.DOWNLOADED, peer="p")
    rec = store.get(tr("A"))
    assert rec is not None
    assert rec.attempts == 2
    assert rec.status is TrackStatus.DOWNLOADED


def test_tc_sta_003_reporte_missing_flac(store_path: Path, tmp_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.record(tr("¿Qué Dijimos?", "Alfredo Olivas"), TrackStatus.MISSING_FLAC, reason="sin FLAC")
    store.record(tr("Soñé", "Banda MS"), TrackStatus.MISSING_FLAC, reason="solo MP3")
    store.record(tr("Bátelo Morena", "Los Player's"), TrackStatus.MISSING_FLAC, reason="0 resultados")
    store.record(tr("Otra"), TrackStatus.DOWNLOADED, peer="p")
    report = tmp_path / "missing_flac.txt"
    store.write_missing_report(report)
    lines = report.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "¿Qué Dijimos? — Alfredo Olivas  | sin FLAC",
        "Soñé — Banda MS  | solo MP3",
        "Bátelo Morena — Los Player's  | 0 resultados",
    ]


# --- Boundary -------------------------------------------------------------------


def test_tc_sta_004_reanudacion_idempotente(store_path: Path) -> None:
    tracks = [tr(f"Canción {i}") for i in range(50)]
    store = StateStore.open(store_path, clock=make_clock())
    for t in tracks[:20]:
        store.record(t, TrackStatus.DOWNLOADED, peer="p")
    for t in tracks[20:23]:
        store.record(t, TrackStatus.ALREADY_OWNED)
    for t in tracks[23:25]:
        store.record(t, TrackStatus.FAILED, reason="x")
    for t in tracks[25:]:
        store.record(t, TrackStatus.PENDING)

    reloaded = StateStore.open(store_path, clock=make_clock())
    todo = reloaded.pending(tracks)
    assert len(todo) == 27
    assert todo == tuple(tracks[23:])


def test_tc_sta_004b_pistas_nuevas_cuentan_como_pendientes(store_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.record(tr("A"), TrackStatus.DOWNLOADED, peer="p")
    assert store.pending([tr("A"), tr("Nueva")]) == (tr("Nueva"),)


def test_tc_sta_008_retry_missing(store_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    missing = [tr(f"M{i}") for i in range(5)]
    for t in missing:
        store.record(t, TrackStatus.MISSING_FLAC, reason="x")
    assert store.pending(missing) == ()
    assert store.pending(missing, retry_missing=True) == tuple(missing)


def test_tc_sta_009_calidad_baja_se_reintenta_solo_con_retry(store_path: Path, tmp_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    lossy = tr("Amor", "Emmanuel Cortes")
    store.record(lossy, TrackStatus.LOW_QUALITY, peer="p", path="x.mp3", reason="MP3 320 kbps (no había FLAC)")
    assert store.pending([lossy]) == ()
    assert store.pending([lossy], retry_missing=True) == (lossy,)
    report = tmp_path / "calidad_baja.txt"
    store.write_low_quality_report(report)
    assert report.read_text(encoding="utf-8").splitlines() == [
        "Amor — Emmanuel Cortes  | MP3 320 kbps (no había FLAC)  | x.mp3"
    ]


def test_tc_sta_010_escrituras_concurrentes_no_pierden_registros(store_path: Path) -> None:
    import threading

    store = StateStore.open(store_path, clock=make_clock())
    tracks = [tr(f"C{i}") for i in range(60)]

    def worker(chunk: list[Track]) -> None:
        for t in chunk:
            store.record(t, TrackStatus.DOWNLOADED, peer="p")

    threads = [threading.Thread(target=worker, args=(tracks[i::4],)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    reloaded = StateStore.open(store_path, clock=make_clock())
    assert len(reloaded.records) == 60


def test_summary_cuenta_por_estado(store_path: Path) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.record(tr("A"), TrackStatus.DOWNLOADED, peer="p")
    store.record(tr("B"), TrackStatus.DOWNLOADED, peer="p")
    store.record(tr("C"), TrackStatus.FAILED, reason="x")
    summary = store.summary()
    assert summary[TrackStatus.DOWNLOADED] == 2
    assert summary[TrackStatus.FAILED] == 1
    assert summary[TrackStatus.MISSING_FLAC] == 0


# --- Failure injection / Negative -------------------------------------------------


def test_tc_sta_005_escritura_atomica(store_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = StateStore.open(store_path, clock=make_clock())
    store.record(tr("A"), TrackStatus.DOWNLOADED, peer="p")
    before = store_path.read_bytes()

    def boom(src: object, dst: object) -> None:
        raise OSError("disco lleno (simulado)")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disco lleno"):
        store.record(tr("B"), TrackStatus.DOWNLOADED, peer="p")
    assert store_path.read_bytes() == before
    assert not list(store_path.parent.glob("*.tmp"))  # sin temporales huérfanos
    monkeypatch.undo()
    assert StateStore.open(store_path, clock=make_clock()).get(tr("B")) is None


@pytest.mark.parametrize(
    "content",
    [
        "{corrupt",
        "[]",
        '{"version": 1}',
        '{"version": 99, "tracks": {}}',
        '{"version": 1, "tracks": {"k": {"status": "INVENTADO"}}}',
        '{"version": 1, "tracks": {"k": "no es objeto"}}',
        '{"version": 1, "tracks": {"k": {"status": "FAILED", "title": 5, "artists": [],'
        ' "updated_at": "t"}}}',
        '{"version": 1, "tracks": {"k": {"status": "FAILED", "title": "T", "artists": ["A"],'
        ' "updated_at": "t", "peer": 123}}}',
    ],
)
def test_tc_sta_006_json_corrupto_no_se_sobrescribe(store_path: Path, content: str) -> None:
    store_path.write_text(content, encoding="utf-8")
    with pytest.raises(StateCorruptedError):
        StateStore.open(store_path, clock=make_clock())
    assert store_path.read_text(encoding="utf-8") == content


def test_tc_sta_007_ruta_padre_inexistente(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="no existe"):
        StateStore.open(tmp_path / "no" / "existe" / "progress.json", clock=make_clock())


def test_tc_sta_007b_permiso_denegado(store_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = StateStore.open(store_path, clock=make_clock())

    def denied(*args: object, **kwargs: object) -> int:
        raise PermissionError("acceso denegado (simulado)")

    monkeypatch.setattr(os, "open", denied)
    with pytest.raises(PermissionError, match=r"progress\.json"):
        store.save()
