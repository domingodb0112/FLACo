"""Pruebas del orquestador con slskd y reloj simulados (PLAN_DE_PRUEBAS.md §4.6)."""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.audio_check import AudioReport, Verdict
from src.models import PeerResponse, RemoteFile
from src.orchestrator import Orchestrator, OrchestratorConfig, SessionError
from src.parser import Track
from src.query_builder import SearchPlan
from src.slskd_client import (
    SearchStatus,
    ServerStatus,
    SlskdConnectionError,
    SlskdEnqueueError,
    SlskdProtocolError,
    Transfer,
    map_transfer_state,
)
from src.state_store import StateStore, TrackStatus

MB = 1_000_000
OK = "Completed, Succeeded"


class FakeClock:
    """Reloj simulado: sleep() avanza el tiempo al instante. Seguro entre hilos."""

    def __init__(self) -> None:
        self.now = 0.0
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        with self._lock:
            self.now += seconds
        time.sleep(0)  # cede el turno a otros hilos


def remote(artist: str, title: str, n: int = 1) -> RemoteFile:
    return RemoteFile(f"@@s{n}\\{artist}\\Album\\0{n} - {title}.flac", 30 * MB, 16, 44100, 180)


def peer(user: str, *files: RemoteFile, speed: int = 1_000_000) -> PeerResponse:
    return PeerResponse(user, True, 0, speed, files)


@dataclass
class FakeSlskd:
    downloads: Path
    clock: FakeClock
    results: dict[str, list[PeerResponse]] = field(default_factory=dict)
    scripts: dict[str, list[str]] = field(default_factory=dict)  # username -> estados
    content: dict[str, bytes] = field(default_factory=dict)  # username -> bytes escritos
    logged_in: bool = True
    raise_on_search: dict[int, BaseException] = field(default_factory=dict)
    raise_on_status: BaseException | None = None
    raise_on_responses: BaseException | None = None
    raise_on_enqueue: dict[str, BaseException] = field(default_factory=dict)
    raise_on_downloads: BaseException | None = None
    search_times: list[float] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    enqueued: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    app_calls: int = 0
    _steps: dict[str, int] = field(default_factory=dict)
    _files: dict[str, RemoteFile] = field(default_factory=dict)
    # Búsquedas lentas/incompletas: duración hasta isComplete y respuestas que reporta mientras tanto.
    search_duration: float = 0.0
    partial_responses: int = 1
    responses_at: list[float] = field(default_factory=list)
    active_searches: int = 0
    max_active_searches: int = 0
    _search_started: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # Si se fija, cada búsqueda espera (tiempo real, máx. 2 s) a que arranque la siguiente antes de
    # entregar resultados: fuerza el solapamiento sin depender del orden de los hilos.
    overlap_total: int | None = None
    _started_cv: threading.Condition = field(default_factory=threading.Condition)

    def application(self) -> ServerStatus:
        self.app_calls += 1
        state = "Connected, LoggedIn" if self.logged_in else "Connected"
        return ServerStatus(self.logged_in, state)

    def start_search(self, text: str) -> str:
        with self._lock:
            n = len(self.queries)
            self.queries.append(text)
            self.search_times.append(self.clock.now)
            if n in self.raise_on_search:
                raise self.raise_on_search[n]
            sid = f"s{n}"
            self._search_started[sid] = self.clock.now
            self.active_searches += 1
            self.max_active_searches = max(self.max_active_searches, self.active_searches)
        with self._started_cv:
            self._started_cv.notify_all()
        return sid

    def search_status(self, search_id: str) -> SearchStatus:
        if self.raise_on_status is not None:
            raise self.raise_on_status
        elapsed = self.clock.now - self._search_started.get(search_id, 0.0)
        if elapsed < self.search_duration:
            return SearchStatus(search_id, "InProgress", False, self.partial_responses, 0)
        return SearchStatus(search_id, "Completed, TimedOut", True, 1, 1)

    def search_responses(self, search_id: str) -> tuple[PeerResponse, ...]:
        if self.overlap_total is not None:
            k, total = int(search_id[1:]), self.overlap_total
            with self._started_cv:
                self._started_cv.wait_for(lambda: len(self.queries) > k + 1 or k + 1 >= total, timeout=2.0)
        with self._lock:
            self.responses_at.append(self.clock.now - self._search_started.get(search_id, 0.0))
            self.active_searches -= 1
        if self.raise_on_responses is not None:
            raise self.raise_on_responses
        query = self.queries[int(search_id[1:])]
        return tuple(self.results.get(query, []))

    def delete_search(self, search_id: str) -> None:
        self.deleted.append(search_id)

    def enqueue_download(self, username: str, file: RemoteFile) -> None:
        self.enqueued.append(username)
        if username in self.raise_on_enqueue:
            raise self.raise_on_enqueue[username]
        self._files[username] = file
        self._steps[username] = -1

    def user_downloads(self, username: str) -> tuple[Transfer, ...]:
        if self.raise_on_downloads is not None:
            raise self.raise_on_downloads
        if username not in self._files:
            return ()
        self._steps[username] += 1
        script = self.scripts.get(username, [OK])
        idx = min(self._steps[username], len(script) - 1)
        raw = script[idx]
        file = self._files[username]
        if raw == OK:
            dest = self.downloads / "Album" / file.basename
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(self.content.get(username, b"fLaC" + b"\x00" * 64))
        stalled = raw == "InProgress, Stalled"
        state_raw = "InProgress" if stalled else raw
        transferred = 1000 if stalled else self._steps[username] * 1000  # avanza ~333 B/s
        return (Transfer(f"t-{username}", username, file.filename, map_transfer_state(state_raw), state_raw,
                         file.size, transferred),)

    def cancel_download(self, username: str, transfer_id: str) -> None:
        self.cancelled.append(username)


def fake_checker(path: Path) -> AudioReport:
    data = path.read_bytes()
    if not data.startswith(b"fLaC"):
        return AudioReport(False, "la cabecera no es FLAC")
    if b"FAKE" in data:
        return AudioReport(False, "FLAC falso: corte 16.0 kHz", Verdict.FAKE, 16000.0, 44100)
    if b"DUDOSO" in data:
        return AudioReport(True, "dudoso: corte 19.5 kHz", Verdict.DUDOSO, 19500.0, 44100)
    return AudioReport(True, "FLAC real", Verdict.REAL, 21800.0, 44100)


@dataclass
class Env:
    tmp: Path
    clock: FakeClock
    slskd: FakeSlskd
    store: StateStore
    orch: Orchestrator

    @property
    def output(self) -> Path:
        return self.tmp / "musica"


def make_env(tmp_path: Path, owned: dict[str, Path] | None = None) -> Env:
    clock = FakeClock()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    slskd = FakeSlskd(downloads=downloads, clock=clock)
    store = StateStore.open(state_dir / "progress.json", clock=lambda: datetime(2026, 12, 16, tzinfo=UTC))

    def lookup(track: Track, plan: SearchPlan) -> Path | None:
        return (owned or {}).get(track.title)

    orch = Orchestrator(
        client=slskd, store=store, downloads_dir=downloads, output_dir=tmp_path / "musica",
        monotonic=clock.monotonic, sleep=clock.sleep, audio_checker=fake_checker, owned_lookup=lookup,
        config=OrchestratorConfig(min_search_interval_sec=15.0, queue_timeout_sec=60.0, stall_timeout_sec=30.0),
    )
    return Env(tmp_path, clock, slskd, store, orch)


COQUETA = Track(title="COQUETA", artists=("Fuerza Regida",), source_file="lista.txt")
Q_COQUETA = "Fuerza Regida COQUETA"


def status_of(env: Env, track: Track) -> TrackStatus:
    rec = env.store.get(track)
    assert rec is not None
    return rec.status


# --- Happy path -----------------------------------------------------------------


def test_tc_orc_001_ciclo_completo(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    summary = env.orch.run([COQUETA])
    assert summary[TrackStatus.DOWNLOADED] == 1
    assert env.slskd.deleted == ["s0"]
    final = env.output / "lista" / "Fuerza Regida - COQUETA.flac"
    assert final.read_bytes().startswith(b"fLaC")
    assert not list(env.slskd.downloads.rglob("*.flac"))  # movido fuera de downloads/
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.peer == "p1" and rec.path == str(final)


def test_tc_orc_002_fallback_si_el_primero_rechaza(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.scripts["p1"] = ["Queued, Remotely", "Completed, Rejected"]
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == ["p1", "p2"]
    assert env.slskd.cancelled == []  # ya terminal, no hace falta cancelar
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


def test_tc_orc_003_cola_excesiva_cancela_y_pasa_al_siguiente(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.scripts["p1"] = ["Queued, Remotely"]
    env.orch.run([COQUETA])
    assert env.slskd.cancelled == ["p1"]
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


def test_tc_orc_004_pass2_si_pass1_vacio(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    sone = Track(title="Soñé", artists=("Banda MS",), source_file="lista.txt")
    env.slskd.results["Banda MS Sone"] = [peer("p1", remote("Banda MS", "Sone"))]
    env.orch.run([sone])
    assert env.slskd.queries == ["Banda MS Soñé", "Banda MS Sone"]
    assert env.slskd.search_times[1] - env.slskd.search_times[0] >= 15.0
    assert env.slskd.deleted == ["s0", "s1"]
    assert status_of(env, sone) is TrackStatus.DOWNLOADED


def test_tc_orc_005_ya_la_tienes_sin_llamadas(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    owned = Track(title="Un Puño de Tierra", artists=("Antonio Aguilar",), already_owned=True,
                  owned_ref="Viejito/Antonio Aguilar - Un Puño De Tierra.flac")
    env.orch.run([owned])
    assert env.slskd.queries == []
    assert status_of(env, owned) is TrackStatus.ALREADY_OWNED


def test_tc_orc_013_biblioteca_local_sin_llamadas(tmp_path: Path) -> None:
    lib_file = tmp_path / "Fuerza Regida - COQUETA.flac"
    env = make_env(tmp_path, owned={"COQUETA": lib_file})
    env.orch.run([COQUETA])
    assert env.slskd.queries == []
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.ALREADY_OWNED and rec.path == str(lib_file)


def test_dudoso_se_acepta_y_se_anota(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.slskd.content["p1"] = b"fLaC DUDOSO"
    env.orch.run([COQUETA])
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.DOWNLOADED
    assert rec.reason is not None and "dudoso" in rec.reason


def test_sin_candidatos_es_missing_flac(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("p1", RemoteFile("@@x\\Otro\\Intro.flac", 30 * MB))]
    env.orch.run([COQUETA])
    assert status_of(env, COQUETA) is TrackStatus.MISSING_FLAC
    assert env.slskd.enqueued == []
    assert env.slskd.queries == [Q_COQUETA, "Regida COQUETA", "Fuerza Regida"]  # 1 palabra: sin respaldo de título


def test_tc_orc_014_respaldo_solo_titulo_cuando_artista_mas_titulo_da_cero(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    track = Track(title="SABOR FRESA", artists=("Fuerza Regida",), source_file="lista.txt")
    env.slskd.results["SABOR FRESA"] = [peer("p1", remote("Fuerza Regida", "SABOR FRESA"))]
    env.orch.run([track])
    assert env.slskd.queries == ["Fuerza Regida SABOR FRESA", "Regida SABOR FRESA", "SABOR FRESA"]
    assert status_of(env, track) is TrackStatus.DOWNLOADED


def test_tc_orc_014b_respaldo_solo_artista_al_final(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    track = Track(title="SABOR FRESA", artists=("Fuerza Regida",), source_file="lista.txt")
    env.slskd.results["Fuerza Regida"] = [peer("p1", remote("Fuerza Regida", "SABOR FRESA"))]
    env.orch.run([track])
    assert env.slskd.queries == ["Fuerza Regida SABOR FRESA", "Regida SABOR FRESA", "SABOR FRESA", "Fuerza Regida"]
    assert all(b - a >= 15.0 for a, b in itertools.pairwise(env.slskd.search_times))
    assert status_of(env, track) is TrackStatus.DOWNLOADED


# --- Boundary -------------------------------------------------------------------


def test_tc_orc_006_rate_limit_entre_todas_las_busquedas(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    tracks = [Track(title=f"Cancion{i}", artists=("Artista",), source_file="l.txt") for i in range(5)]
    env.orch.run(tracks)
    times = env.slskd.search_times
    assert len(times) == 10  # 5 pistas x (búsqueda + respaldo por artista)
    assert all(b - a >= 15.0 for a, b in itertools.pairwise(times))


def test_tc_orc_007_max_intentos_de_peers(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer(f"p{i}", remote("Fuerza Regida", "COQUETA", i), speed=10_000 - i) for i in range(1, 5)
    ]
    env.slskd.scripts.update({"p1": ["Completed, TimedOut"], "p2": ["Completed, Errored"],
                              "p3": ["Completed, Rejected"]})
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == ["p1", "p2", "p3"]
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.FAILED
    assert rec.reason is not None and "Rejected" in rec.reason


def test_tc_orc_007b_un_solo_intento_por_usuario(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), remote("Fuerza Regida", "COQUETA", 2)),
    ]
    env.slskd.scripts["p1"] = ["Completed, Rejected"]
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == ["p1"]


def test_tc_orc_008_lote_vacio_sin_llamadas(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.store.record(COQUETA, TrackStatus.DOWNLOADED, peer="x")
    env.orch.run([COQUETA])
    env.orch.run([])
    assert env.slskd.app_calls == 0
    assert env.slskd.queries == []


def test_limite_de_pistas(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    tracks = [Track(title=f"Cancion{i}", artists=("Artista",), source_file="l.txt") for i in range(5)]
    env.orch.run(tracks, limit=2)
    assert env.slskd.queries == ["Artista Cancion0", "Artista", "Artista Cancion1", "Artista"]


def test_descarga_estancada_se_cancela(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.slskd.scripts["p1"] = ["InProgress", "InProgress, Stalled"]
    env.orch.run([COQUETA])
    assert env.slskd.cancelled == ["p1"]
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.reason is not None and "estancada" in rec.reason


def test_tc_orc_017_peer_demasiado_lento_se_cambia_si_hay_otro(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("lento", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("rapido", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.scripts["lento"] = ["InProgress"]  # ~333 B/s: 30 MB tardarían más de un día
    env.orch.run([COQUETA])
    assert env.slskd.cancelled == ["lento"]
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.DOWNLOADED and rec.peer == "rapido"
    assert env.clock.now < 200  # no esperó más de lo necesario


def test_tc_orc_017b_ultimo_flac_lento_se_espera(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("lento", remote("Fuerza Regida", "COQUETA"))]
    env.slskd.scripts["lento"] = ["InProgress"] * 400 + [OK]
    env.orch.run([COQUETA])
    assert env.slskd.cancelled == []
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


# --- Descargas en paralelo ----------------------------------------------------------


def parallel(env: Env, n: int = 3) -> None:
    env.orch.config = OrchestratorConfig(min_search_interval_sec=15.0, queue_timeout_sec=60.0,
                                         stall_timeout_sec=30.0, parallel_downloads=n)


def many_tracks(env: Env, n: int) -> list[Track]:
    tracks = [Track(title=f"Cancion{i}", artists=("Artista",), source_file="l.txt") for i in range(n)]
    for i in range(n):
        env.slskd.results[f"Artista Cancion{i}"] = [peer(f"p{i}", remote("Artista", f"Cancion{i}"))]
        env.slskd.scripts[f"p{i}"] = ["Queued, Remotely"] * 3 + ["InProgress"] * 3 + [OK]
    return tracks


def test_tc_orc_018_paralelo_descarga_todo_y_busca_en_fila(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    parallel(env)
    tracks = many_tracks(env, 8)
    summary = env.orch.run(tracks)
    assert summary[TrackStatus.DOWNLOADED] == 8
    assert sorted(env.slskd.enqueued) == sorted(f"p{i}" for i in range(8))
    for i in range(8):
        assert (env.output / "l" / f"Artista - Cancion{i}.flac").is_file()
    # las búsquedas siguen siendo una por una, con el intervalo mínimo
    assert env.slskd.queries == [f"Artista Cancion{i}" for i in range(8)]
    assert all(b - a >= 15.0 - 1e-6 for a, b in itertools.pairwise(env.slskd.search_times))
    assert not list(env.slskd.downloads.rglob("*.flac"))


def test_tc_orc_018b_paralelo_registra_estados_mixtos(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    parallel(env)
    tracks = many_tracks(env, 4)
    env.slskd.results.pop("Artista Cancion1")  # no encontrada
    env.slskd.scripts["p2"] = ["Completed, Rejected"]  # falla
    env.orch.run(tracks)
    assert [status_of(env, t) for t in tracks] == [
        TrackStatus.DOWNLOADED, TrackStatus.MISSING_FLAC, TrackStatus.FAILED, TrackStatus.DOWNLOADED,
    ]


def test_tc_orc_018c_paralelo_error_fatal_detiene_el_lote(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    parallel(env)
    tracks = many_tracks(env, 6)
    env.slskd.raise_on_enqueue["p1"] = SlskdConnectionError("slskd apagado")
    with pytest.raises(SlskdConnectionError):
        env.orch.run(tracks)
    assert env.store.get(tracks[1]) is None  # queda pendiente para la próxima


def test_tc_orc_018d_paralelo_ya_la_tienes_no_ocupa_descarga(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    parallel(env)
    owned = Track(title="X", artists=("A",), already_owned=True)
    tracks = [owned, *many_tracks(env, 2)]
    env.orch.run(tracks)
    assert status_of(env, owned) is TrackStatus.ALREADY_OWNED
    assert len(env.slskd.enqueued) == 2


# --- Búsquedas más rápidas ------------------------------------------------------------


def test_tc_orc_019_corte_temprano_con_muchas_respuestas(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.search_duration = 30.0  # slskd tardaría 30 s en marcarla completa
    env.slskd.partial_responses = 120  # pero a los pocos segundos ya hay 120 peers
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA])
    assert env.slskd.responses_at == [pytest.approx(6.0)]
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


def test_tc_orc_019b_busqueda_vacia_se_corta_a_los_15s(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.search_duration = 30.0
    env.slskd.partial_responses = 0
    env.orch.run([COQUETA])
    assert env.slskd.responses_at == [pytest.approx(16.0)] * 3  # pase + 2 respaldos


def test_tc_orc_019c_pocas_respuestas_espera_a_que_termine(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.search_duration = 20.0
    env.slskd.partial_responses = 5
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA])
    assert env.slskd.responses_at == [pytest.approx(20.0)]


def test_tc_orc_020_busquedas_encadenadas_respetan_intervalo(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.orch.config = OrchestratorConfig(min_search_interval_sec=15.0, queue_timeout_sec=60.0,
                                         stall_timeout_sec=30.0, parallel_downloads=3, parallel_searches=2)
    env.slskd.search_duration = 22.0
    env.slskd.partial_responses = 5
    env.slskd.overlap_total = 6
    tracks = many_tracks(env, 6)
    summary = env.orch.run(tracks)
    assert summary[TrackStatus.DOWNLOADED] == 6
    assert sorted(env.slskd.queries) == sorted(f"Artista Cancion{i}" for i in range(6))
    starts = sorted(env.slskd.search_times)
    assert all(b - a >= 15.0 - 1e-6 for a, b in itertools.pairwise(starts))
    assert env.slskd.max_active_searches == 2  # se solaparon, pero nunca más de 2


# --- Failure injection ------------------------------------------------------------


def test_sesion_no_iniciada_aborta_antes_de_buscar(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.logged_in = False
    with pytest.raises(SessionError, match="otro cliente Soulseek"):
        env.orch.run([COQUETA])
    assert env.slskd.queries == []


def test_tc_orc_009_slskd_se_cae_a_mitad_y_se_reanuda(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    tracks = [Track(title=f"Cancion{i}", artists=("Artista",), source_file="l.txt") for i in range(5)]
    for i in range(5):
        env.slskd.results[f"Artista Cancion{i}"] = [peer(f"p{i}", remote("Artista", f"Cancion{i}"))]
    env.slskd.raise_on_search[2] = SlskdConnectionError("slskd apagado")
    with pytest.raises(SlskdConnectionError):
        env.orch.run(tracks)
    assert [status_of(env, t) for t in tracks[:2]] == [TrackStatus.DOWNLOADED] * 2
    assert env.store.get(tracks[2]) is None

    reopened = StateStore.open(env.store._path, clock=lambda: datetime(2026, 12, 16, tzinfo=UTC))
    env.slskd.raise_on_search.clear()
    env.slskd.queries.clear()
    env.orch.store = reopened
    env.orch.run(tracks)
    assert env.slskd.queries == ["Artista Cancion2", "Artista Cancion3", "Artista Cancion4"]


def test_tc_orc_010_ctrl_c_durante_busqueda_limpia(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.raise_on_status = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        env.orch.run([COQUETA])
    assert env.slskd.deleted == ["s0"]
    assert env.store.get(COQUETA) is None  # sigue pendiente para la próxima


def test_tc_orc_010b_ctrl_c_durante_descarga_cancela(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.slskd.scripts["p1"] = ["InProgress"]
    calls = {"n": 0}
    original = env.slskd.user_downloads

    def interrupting(username: str) -> tuple[Transfer, ...]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return original(username)

    env.slskd.user_downloads = interrupting  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        env.orch.run([COQUETA])
    assert env.slskd.cancelled == ["p1"]


def test_tc_orc_011_busqueda_se_borra_aunque_falle(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.raise_on_responses = SlskdProtocolError("JSON truncado")
    env.orch.run([COQUETA])
    assert env.slskd.deleted == ["s0"]
    assert status_of(env, COQUETA) is TrackStatus.FAILED


def test_tc_orc_012_completada_pero_0_bytes(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.content["p1"] = b""
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == ["p1", "p2"]
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


def test_flac_falso_se_rechaza_y_se_prueba_otro(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.content["p1"] = b"fLaC FAKE"
    env.orch.run([COQUETA])
    assert [p.name for p in (env.output / "_rechazados").iterdir()] == ["01 - COQUETA.flac"]
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


def test_encolado_rechazado_pasa_al_siguiente(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.raise_on_enqueue["p1"] = SlskdEnqueueError("rechazado")
    env.orch.run([COQUETA])
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED


def test_conexion_perdida_al_encolar_aborta(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.slskd.raise_on_enqueue["p1"] = SlskdConnectionError("caído")
    with pytest.raises(SlskdConnectionError):
        env.orch.run([COQUETA])


# --- Modo "lo que haya" (best effort) -----------------------------------------------


def remote_mp3(artist: str, title: str, n: int = 1, bitrate: int = 320) -> RemoteFile:
    return RemoteFile(f"@@m{n}\\{artist}\\Album\\0{n} - {title}.mp3", 8 * MB, bit_rate=bitrate)


def best_effort(env: Env) -> None:
    env.orch.config = OrchestratorConfig(min_search_interval_sec=15.0, queue_timeout_sec=60.0,
                                         stall_timeout_sec=30.0, best_effort=True)


def test_tc_orc_015_solo_flac_inflados_se_guarda_uno_marcado(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.content.update({"p1": b"fLaC FAKE uno", "p2": b"fLaC FAKE dos"})
    env.orch.run([COQUETA])
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.LOW_QUALITY
    final = env.output / "lista" / "Fuerza Regida - COQUETA [inflado].flac"
    assert final.read_bytes() == b"fLaC FAKE uno"  # se queda el primero (mejor peer)
    assert rec.path == str(final)
    assert rec.reason is not None and "inflado" in rec.reason
    assert [p.name for p in (env.output / "_rechazados").iterdir()] == ["02 - COQUETA.flac"]


def test_tc_orc_015b_flac_real_despues_de_un_inflado_gana(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    env.slskd.results[Q_COQUETA] = [
        peer("p1", remote("Fuerza Regida", "COQUETA", 1), speed=9_000_000),
        peer("p2", remote("Fuerza Regida", "COQUETA", 2), speed=1_000),
    ]
    env.slskd.content["p1"] = b"fLaC FAKE"
    env.orch.run([COQUETA])
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED
    assert (env.output / "lista" / "Fuerza Regida - COQUETA.flac").is_file()


def test_tc_orc_016_sin_flac_baja_mp3_de_mayor_bitrate(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    env.slskd.results[Q_COQUETA] = [
        peer("m128", remote_mp3("Fuerza Regida", "COQUETA", 1, 128), speed=9_000_000),
        peer("m320", remote_mp3("Fuerza Regida", "COQUETA", 2, 320), speed=1_000),
    ]
    env.slskd.content.update({"m128": b"ID3 128", "m320": b"ID3 320"})
    env.orch.run([COQUETA])
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.LOW_QUALITY and rec.peer == "m320"
    assert rec.reason is not None and "MP3 320" in rec.reason
    assert (env.output / "lista" / "Fuerza Regida - COQUETA.mp3").read_bytes() == b"ID3 320"


def test_tc_orc_016b_flac_fallan_y_se_usa_mp3(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    env.slskd.results[Q_COQUETA] = [
        peer("f1", remote("Fuerza Regida", "COQUETA", 1)),
        peer("m1", remote_mp3("Fuerza Regida", "COQUETA", 2)),
    ]
    env.slskd.scripts["f1"] = ["Completed, Rejected"]
    env.slskd.content["m1"] = b"ID3"
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == ["f1", "m1"]
    assert status_of(env, COQUETA) is TrackStatus.LOW_QUALITY


def test_tc_orc_016c_mp3_de_pases_anteriores_se_conservan(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    sone = Track(title="Soñé", artists=("Banda MS",), source_file="lista.txt")
    env.slskd.results["Banda MS Soñé"] = [peer("m1", remote_mp3("Banda MS", "Soñé"))]
    env.slskd.content["m1"] = b"ID3"
    env.orch.run([sone])
    assert env.slskd.queries == ["Banda MS Soñé", "Banda MS Sone", "Banda MS"]  # buscó FLAC en todos
    assert status_of(env, sone) is TrackStatus.LOW_QUALITY


def test_tc_orc_016d_sin_best_effort_mp3_no_se_baja(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.slskd.results[Q_COQUETA] = [peer("m1", remote_mp3("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == []
    assert status_of(env, COQUETA) is TrackStatus.MISSING_FLAC


def test_tc_orc_016e_todo_falla_es_failed(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    env.slskd.results[Q_COQUETA] = [peer("m1", remote_mp3("Fuerza Regida", "COQUETA"))]
    env.slskd.scripts["m1"] = ["Completed, Errored"]
    env.orch.run([COQUETA])
    assert status_of(env, COQUETA) is TrackStatus.FAILED


def previous_low_quality(env: Env, name: str = "Fuerza Regida - COQUETA.mp3") -> Path:
    old = env.output / "lista" / name
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"ID3 viejo")
    env.store.record(COQUETA, TrackStatus.LOW_QUALITY, peer="viejo", path=str(old), reason="MP3 320 kbps")
    return old


def test_tc_orc_021_reintento_sin_flac_conserva_lo_que_habia(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    old = previous_low_quality(env)
    env.slskd.results[Q_COQUETA] = [peer("m1", remote_mp3("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA], retry_missing=True)
    assert env.slskd.enqueued == []  # no vuelve a bajar otro MP3
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.LOW_QUALITY and rec.path == str(old)
    assert sorted(p.name for p in old.parent.iterdir()) == [old.name]  # sin copias "(2)"


def test_tc_orc_021b_reintento_sin_resultados_no_degrada_a_missing(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    old = previous_low_quality(env)
    env.orch.run([COQUETA], retry_missing=True)
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.LOW_QUALITY and rec.path == str(old)


def test_tc_orc_021c_reintento_inflado_otra_vez_no_duplica(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    old = previous_low_quality(env, "Fuerza Regida - COQUETA [inflado].flac")
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.slskd.content["p1"] = b"fLaC FAKE"
    env.orch.run([COQUETA], retry_missing=True)
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.LOW_QUALITY and rec.path == str(old)
    assert sorted(p.name for p in old.parent.iterdir()) == [old.name]


def test_tc_orc_021d_reintento_con_flac_real_reemplaza_el_viejo(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    old = previous_low_quality(env)
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA], retry_missing=True)
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED
    assert sorted(p.name for p in old.parent.iterdir()) == ["Fuerza Regida - COQUETA.flac"]
    assert (env.output / "_rechazados" / old.name).read_bytes() == b"ID3 viejo"  # reversible


def test_tc_orc_022_mp3_en_biblioteca_solo_acepta_flac_real(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    lib_mp3 = tmp_path / "500" / "Fuerza Regida - COQUETA.mp3"
    lib_mp3.parent.mkdir(parents=True)
    lib_mp3.write_bytes(b"ID3 biblioteca")
    env.orch.lossy_lookup = lambda track, plan: lib_mp3
    env.slskd.results[Q_COQUETA] = [peer("m1", remote_mp3("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA])
    assert env.slskd.enqueued == []  # no baja otro MP3
    rec = env.store.get(COQUETA)
    assert rec is not None and rec.status is TrackStatus.LOW_QUALITY and rec.path == str(lib_mp3)


def test_tc_orc_022b_flac_real_no_toca_la_biblioteca(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    best_effort(env)
    lib_mp3 = tmp_path / "500" / "Fuerza Regida - COQUETA.mp3"
    lib_mp3.parent.mkdir(parents=True)
    lib_mp3.write_bytes(b"ID3 biblioteca")
    env.orch.lossy_lookup = lambda track, plan: lib_mp3
    env.slskd.results[Q_COQUETA] = [peer("p1", remote("Fuerza Regida", "COQUETA"))]
    env.orch.run([COQUETA])
    assert status_of(env, COQUETA) is TrackStatus.DOWNLOADED
    assert lib_mp3.read_bytes() == b"ID3 biblioteca"  # la biblioteca nunca se modifica


def test_titulo_no_buscable(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    weird = Track(title="???", artists=("Artista",))
    env.orch.run([weird])
    assert status_of(env, weird) is TrackStatus.MISSING_FLAC
    assert env.slskd.queries == []
