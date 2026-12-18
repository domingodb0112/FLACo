"""Flujo completo por canción (PLAN_DE_PRUEBAS.md §4.6).

Para cada pista pendiente:
  1. Marcada "YA LA TIENES" o encontrada en la biblioteca local -> ALREADY_OWNED (0 búsquedas).
  2. Búsqueda en Soulseek por pases (Pass 1, 2, 3) respetando el intervalo mínimo entre
     búsquedas; cada búsqueda se borra de slskd al terminar (bloque finally).
  3. Hasta max_peer_attempts peers distintos: encolar, vigilar la transferencia (cola máxima,
     descarga estancada), localizar el archivo en disco, validar el audio y moverlo a
     musica/<lista>/<categoría>/Artista - Título.flac.
  4. Sin candidatos -> MISSING_FLAC. Todos los peers fallan -> FAILED (se reintenta la próxima vez).

Un fallo de conexión/autenticación con slskd o Ctrl+C abortan el lote; lo ya registrado queda
guardado y la siguiente ejecución continúa donde se quedó.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from src.audio_check import AudioReport, Verdict
from src.models import PeerResponse, RemoteFile
from src.naming import sanitize_component, track_filename, track_folder, unique_path
from src.parser import Track
from src.query_builder import SearchPlan, build_queries
from src.selector import Candidate, SelectorConfig, select_candidates, select_lossy
from src.slskd_client import (
    SearchStatus,
    ServerStatus,
    SlskdAuthError,
    SlskdConnectionError,
    SlskdError,
    Transfer,
    TransferState,
)
from src.state_store import StateStore, TrackStatus

log = logging.getLogger(__name__)

LOCATE_RETRIES = 3

_WAITING = frozenset({TransferState.REQUESTED, TransferState.INITIALIZING, TransferState.QUEUED,
                      TransferState.UNKNOWN})


class SessionError(Exception):
    """slskd no tiene sesión en Soulseek (p. ej. otro cliente usa la misma cuenta)."""


class SlskdApi(Protocol):
    def application(self) -> ServerStatus: ...
    def start_search(self, text: str) -> str: ...
    def search_status(self, search_id: str) -> SearchStatus: ...
    def search_responses(self, search_id: str) -> tuple[PeerResponse, ...]: ...
    def delete_search(self, search_id: str) -> None: ...
    def enqueue_download(self, username: str, file: RemoteFile) -> None: ...
    def user_downloads(self, username: str) -> tuple[Transfer, ...]: ...
    def cancel_download(self, username: str, transfer_id: str) -> None: ...


OwnedLookup = Callable[[Track, SearchPlan], Path | None]
AudioChecker = Callable[[Path], AudioReport]


@dataclass(frozen=True)
class Step:
    """Avance de una pista para la interfaz. kind: find, get, check, progress o info."""

    kind: str
    text: str = ""
    done: int = 0
    size: int = 0


Notify = Callable[[Track, Step], None]


@dataclass(frozen=True)
class OrchestratorConfig:
    min_search_interval_sec: float = 15.0
    search_poll_sec: float = 2.0
    search_max_wait_sec: float = 30.0
    # Corte temprano: con muchas respuestas ya no vale la pena esperar; sin ninguna, tampoco.
    search_min_wait_sec: float = 6.0
    search_enough_responses: int = 50
    search_empty_cutoff_sec: float = 15.0
    transfer_poll_sec: float = 3.0
    queue_timeout_sec: float = 180.0  # máximo esperando a que el peer empiece a enviar
    stall_timeout_sec: float = 120.0  # máximo sin recibir bytes nuevos
    max_peer_attempts: int = 3
    slow_check_after_sec: float = 60.0  # tras 1 min de transferencia se evalúa la velocidad
    max_transfer_sec: float = 600.0  # si va a tardar más de 10 min y hay otro peer, se cambia
    selector: SelectorConfig = field(default_factory=SelectorConfig)
    # "Lo que haya": si no hay FLAC real, guardar un FLAC inflado o, si no, el MP3 de mayor bitrate.
    best_effort: bool = False
    lossy_selector: SelectorConfig = field(default_factory=lambda: SelectorConfig(fallback_min_bitrate=128))
    # Descargas simultáneas. Las búsquedas siguen siendo una por una (protección anti-flood).
    parallel_downloads: int = 1
    # Búsquedas activas a la vez (cada inicio sigue separado por min_search_interval_sec).
    parallel_searches: int = 1


@dataclass(frozen=True)
class AttemptResult:
    ok: bool
    reason: str
    path: Path | None = None
    fake_path: Path | None = None  # FLAC inflado rechazado (en _rechazados), por si no hay otro


@dataclass(frozen=True)
class _Prepared:
    """Resultado de la fase de búsqueda: lo que se va a intentar descargar."""

    candidates: tuple[Candidate, ...]
    lossy: tuple[Candidate, ...]
    plan: SearchPlan | None = None


class _Stopped(Exception):
    """El lote se detiene (Ctrl+C o error fatal en otra descarga); la pista queda pendiente."""


@dataclass
class Orchestrator:
    client: SlskdApi
    store: StateStore
    downloads_dir: Path
    output_dir: Path
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    audio_checker: AudioChecker | None = None
    owned_lookup: OwnedLookup | None = None
    # MP3 que ya tienes (biblioteca o musica/): si no aparece FLAC real, no se baja otro MP3.
    lossy_lookup: OwnedLookup | None = None
    config: OrchestratorConfig = field(default_factory=OrchestratorConfig)
    notify: Notify | None = None
    # Pistas que el usuario pausó: se sueltan en el siguiente paso, sin detener el lote.
    skip: Callable[[Track], bool] | None = None
    _last_search_at: float | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _rate_lock: threading.Lock = field(default_factory=threading.Lock)

    def stop(self) -> None:
        """Detiene el lote desde otro hilo; lo que no terminó queda pendiente."""
        self._stop.set()

    def _halted(self, track: Track | None) -> bool:
        return self._stop.is_set() or (track is not None and self.skip is not None and self.skip(track))

    def _tell(self, track: Track, kind: str, text: str = "", *, done: int = 0, size: int = 0) -> None:
        if self.notify is not None:
            self.notify(track, Step(kind, text, done, size))

    # --- Lote ---

    def check_session(self) -> None:
        status = self.client.application()
        if not status.is_logged_in:
            raise SessionError(
                f"slskd no tiene sesión en Soulseek (estado: {status.state}). "
                "Cierra cualquier otro cliente Soulseek que use la misma cuenta y vuelve a intentar."
            )

    def run(self, tracks: Iterable[Track], *, retry_missing: bool = False,
            limit: int | None = None) -> dict[TrackStatus, int]:
        todo = self.store.pending(tracks, retry_missing=retry_missing)
        if limit is not None:
            todo = todo[:limit]
        if not todo:
            log.info("No hay pistas pendientes.")
            return self.store.summary()
        self.check_session()
        self._stop.clear()
        if self.config.parallel_downloads > 1 or self.config.parallel_searches > 1:
            self._run_parallel(todo)
            return self.store.summary()
        for i, track in enumerate(todo, start=1):
            log.info("[%d/%d] %s — %s", i, len(todo), track.title, ", ".join(track.artists))
            self.process(track)
        return self.store.summary()

    def _run_parallel(self, todo: tuple[Track, ...]) -> None:
        """Hasta S búsquedas y N descargas a la vez. Las búsquedas arrancan en orden y separadas
        por el intervalo mínimo; cada pista encontrada pasa al grupo de descargas."""
        n = max(1, self.config.parallel_downloads)
        s = max(1, self.config.parallel_searches)
        search_pool = ThreadPoolExecutor(max_workers=s, thread_name_prefix="busqueda")
        dl_pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="descarga")
        searching: dict[Future[TrackStatus | _Prepared], Track] = {}
        downloading: set[Future[TrackStatus]] = set()
        total = len(todo)

        def pump(block: bool) -> None:
            if block:
                waitable: set[Future[object]] = {*searching, *downloading}  # type: ignore[arg-type]
                wait(waitable, return_when=FIRST_COMPLETED)
            for fut in [f for f in searching if f.done()]:
                track = searching.pop(fut)
                prepared = fut.result()  # propaga errores fatales (conexión, autenticación)
                if isinstance(prepared, _Prepared):
                    downloading.add(dl_pool.submit(self._download_phase, track, prepared))
            for done in [f for f in downloading if f.done()]:
                downloading.discard(done)
                done.result()

        try:
            for i, track in enumerate(todo, start=1):
                while len(searching) >= s or len(downloading) >= n:
                    pump(block=True)
                if self._stop.is_set():
                    break
                searching[search_pool.submit(self._search_phase, i, total, track)] = track
                pump(block=False)
            while searching or downloading:
                pump(block=True)
        except BaseException:
            self._stop.set()  # las demás búsquedas/descargas se cancelan y quedan pendientes
            search_pool.shutdown(wait=True, cancel_futures=True)
            dl_pool.shutdown(wait=True, cancel_futures=True)
            raise
        search_pool.shutdown(wait=True)
        dl_pool.shutdown(wait=True)

    def _search_phase(self, i: int, total: int, track: Track) -> TrackStatus | _Prepared:
        log.info("[%d/%d] %s — %s", i, total, track.title, ", ".join(track.artists))
        try:
            return self._prepare(track)
        except _Stopped:
            return TrackStatus.PENDING

    # --- Pista ---

    def process(self, track: Track) -> TrackStatus:
        prepared = self._prepare(track)
        if isinstance(prepared, TrackStatus):
            return prepared
        return self._download_phase(track, prepared)

    def _prepare(self, track: Track) -> TrackStatus | _Prepared:
        """Fase de búsqueda (siempre en el hilo principal). Devuelve el estado final si ya terminó."""
        if track.already_owned:
            self.store.record(track, TrackStatus.ALREADY_OWNED, path=track.owned_ref,
                              reason="marcada en la lista")
            log.info("   ya la tienes (marcada en la lista)")
            return TrackStatus.ALREADY_OWNED
        try:
            plan = build_queries(track)
        except ValueError as exc:
            self.store.record(track, TrackStatus.MISSING_FLAC, reason=f"no buscable: {exc}")
            return TrackStatus.MISSING_FLAC
        if self.owned_lookup is not None:
            owned = self.owned_lookup(track, plan)
            if owned is not None:
                self.store.record(track, TrackStatus.ALREADY_OWNED, path=str(owned), reason="en biblioteca")
                log.info("   ya la tienes: %s", owned)
                return TrackStatus.ALREADY_OWNED
        try:
            candidates, lossy = self._search(track, plan)
            if not candidates and not lossy:
                old = self._previous_low_quality(track, plan)
                if old is not None:
                    return self._keep_previous(track, old, "sin resultados")
                reason = f"sin FLAC válido tras {len(plan.passes) + len(plan.fallback_passes)} búsqueda(s)"
                self.store.record(track, TrackStatus.MISSING_FLAC, reason=reason)
                log.info("   [%s] no encontrada: %s", track.title, reason)
                return TrackStatus.MISSING_FLAC
            return _Prepared(candidates, lossy, plan)
        except (SlskdConnectionError, SlskdAuthError):
            raise
        except SlskdError as exc:
            self.store.record(track, TrackStatus.FAILED, reason=f"error de slskd: {exc}")
            log.warning("   error: %s", exc)
            return TrackStatus.FAILED

    def _download_phase(self, track: Track, prepared: _Prepared) -> TrackStatus:
        """Fase de descarga (en el hilo principal o en un hilo del grupo paralelo)."""
        try:
            return self._try_candidates(track, prepared.candidates, prepared.lossy, prepared.plan)
        except _Stopped:
            log.info("   [%s] detenida; queda pendiente", track.title)
            return TrackStatus.PENDING
        except (SlskdConnectionError, SlskdAuthError):
            raise
        except SlskdError as exc:
            self.store.record(track, TrackStatus.FAILED, reason=f"error de slskd: {exc}")
            log.warning("   [%s] error: %s", track.title, exc)
            return TrackStatus.FAILED

    def _attempts(self, candidates: tuple[Candidate, ...]) -> Iterable[tuple[int, Candidate]]:
        """Un intento por usuario, hasta max_peer_attempts."""
        tried: set[str] = set()
        for cand in candidates:
            if len(tried) >= self.config.max_peer_attempts:
                return
            if cand.username in tried:
                continue
            tried.add(cand.username)
            yield len(tried), cand

    def _previous_low_quality(self, track: Track, plan: SearchPlan | None = None) -> Path | None:
        """Copia de calidad baja que ya tienes: la guardada en una corrida anterior (MP3 o FLAC
        inflado) o un MP3 en la biblioteca / musica/."""
        rec = self.store.get(track)
        if rec is not None and rec.status is TrackStatus.LOW_QUALITY and rec.path:
            path = Path(rec.path)
            if path.is_file():
                return path
        if self.lossy_lookup is not None and plan is not None:
            return self.lossy_lookup(track, plan)
        return None

    def _keep_previous(self, track: Track, old: Path, why: str) -> TrackStatus:
        rec = self.store.get(track)
        known = rec is not None and rec.status is TrackStatus.LOW_QUALITY
        self.store.record(track, TrackStatus.LOW_QUALITY, peer=rec.peer if rec and known else None, path=str(old),
                          reason=rec.reason if rec and known else "ya la tienes en MP3; no apareció FLAC real")
        log.info("   [%s] sin mejora (%s); se conserva %s", track.title, why[:120], old.name)
        return TrackStatus.LOW_QUALITY

    def _try_candidates(
        self, track: Track, candidates: tuple[Candidate, ...], lossy: tuple[Candidate, ...] = (),
        plan: SearchPlan | None = None,
    ) -> TrackStatus:
        reasons: list[str] = []
        kept_fake: tuple[Candidate, Path, str] | None = None
        old = self._previous_low_quality(track, plan)  # ya hay copia de calidad baja: solo se acepta mejora
        flac_attempts = list(self._attempts(candidates))
        for n, cand in flac_attempts:
            log.info("   [%s] intento %d: %s (%s)", track.title, n, cand.username, cand.file.basename)
            result = self._download(track, cand, allow_slow_cutoff=n < len(flac_attempts))
            if result.ok:
                status = TrackStatus.LOW_QUALITY if cand.fallback_used else TrackStatus.DOWNLOADED
                if old is not None and status is TrackStatus.DOWNLOADED and old.is_relative_to(self.output_dir):
                    self._reject(old)  # el anterior va a _rechazados; la biblioteca nunca se toca
                self.store.record(track, status, peer=cand.username, path=str(result.path), reason=result.reason)
                log.info("   [%s] descargada: %s", track.title, result.path)
                return status
            log.info("   [%s] falló: %s", track.title, result.reason)
            self._tell(track, "info", result.reason)
            reasons.append(f"{cand.username}: {result.reason}")
            if result.fake_path is not None and kept_fake is None:
                kept_fake = (cand, result.fake_path, result.reason)

        if old is not None:
            return self._keep_previous(track, old, "; ".join(reasons) or "sin FLAC real")

        if self.config.best_effort and kept_fake is not None:
            cand, fake, why = kept_fake
            target = self._place(fake, track, suffix=" [inflado]")
            self.store.record(track, TrackStatus.LOW_QUALITY, peer=cand.username, path=str(target),
                              reason=f"FLAC inflado, no había FLAC real ({why})")
            log.info("   [%s] sin FLAC real; se guardó el inflado: %s", track.title, target)
            return TrackStatus.LOW_QUALITY

        if self.config.best_effort:
            lossy_attempts = list(self._attempts(lossy))
            for n, cand in lossy_attempts:
                kbps = f"{cand.file.bit_rate} kbps" if cand.file.bit_rate else "bitrate desconocido"
                log.info("   [%s] MP3 intento %d: %s (%s, %s)", track.title, n, cand.username, cand.file.basename, kbps)
                result = self._download(track, cand, allow_slow_cutoff=n < len(lossy_attempts))
                if result.ok:
                    self.store.record(track, TrackStatus.LOW_QUALITY, peer=cand.username, path=str(result.path),
                                      reason=f"MP3 {kbps} (no había FLAC)")
                    log.info("   [%s] sin FLAC; se guardó MP3: %s", track.title, result.path)
                    return TrackStatus.LOW_QUALITY
                log.info("   [%s] falló: %s", track.title, result.reason)
                self._tell(track, "info", result.reason)
                reasons.append(f"{cand.username} (MP3): {result.reason}")

        self.store.record(track, TrackStatus.FAILED, reason="; ".join(reasons))
        return TrackStatus.FAILED

    # --- Búsqueda ---

    def _start_search(self, query: str) -> str:
        """Inicia la búsqueda respetando el intervalo mínimo entre inicios, también entre hilos.

        El candado se mantiene durante start_search y el instante se toma después, así que dos
        inicios nunca quedan a menos de min_search_interval_sec.
        """
        while True:
            if self._stop.is_set():
                raise _Stopped
            with self._rate_lock:
                remaining = 0.0
                if self._last_search_at is not None:
                    remaining = self._last_search_at + self.config.min_search_interval_sec - self.monotonic()
                if remaining <= 0:
                    try:
                        return self.client.start_search(query)
                    finally:
                        self._last_search_at = self.monotonic()
            self.sleep(remaining)
            if self._stop.is_set():
                raise _Stopped

    def _search_done(self, status: SearchStatus, elapsed: float) -> bool:
        cfg = self.config
        if status.is_complete or elapsed >= cfg.search_max_wait_sec:
            return True
        if elapsed >= cfg.search_min_wait_sec and status.response_count >= cfg.search_enough_responses:
            return True
        return elapsed >= cfg.search_empty_cutoff_sec and status.response_count == 0

    def _search(self, track: Track, plan: SearchPlan) -> tuple[tuple[Candidate, ...], tuple[Candidate, ...]]:
        """(candidatos FLAC, candidatos MP3 de último recurso). Se detiene en el primer pase con FLAC."""
        lossy: dict[tuple[str, str], Candidate] = {}
        for i, query in enumerate(plan.passes + plan.fallback_passes):
            label = "buscando" if i < len(plan.passes) else "búsqueda de respaldo"
            if self._halted(track):
                raise _Stopped
            search_id = self._start_search(query)
            log.info("   %s: %s", label, query)
            self._tell(track, "find", f"Buscando: {query}")
            try:
                started = self.monotonic()
                while True:
                    self.sleep(self.config.search_poll_sec)
                    if self._halted(track):
                        raise _Stopped
                    status = self.client.search_status(search_id)
                    if self._search_done(status, self.monotonic() - started):
                        break
                responses = self.client.search_responses(search_id)
            finally:
                with contextlib.suppress(SlskdError):
                    self.client.delete_search(search_id)
            candidates = select_candidates(responses, track, plan, self.config.selector)
            if self.config.best_effort:
                for c in select_lossy(responses, track, plan, self.config.lossy_selector):
                    lossy.setdefault((c.username, c.file.filename), c)
            log.info("   [%s] %d peers respondieron, %d candidatos FLAC%s", track.title, len(responses),
                     len(candidates), f", {len(lossy)} MP3" if self.config.best_effort else "")
            extra = f", {len(lossy)} en MP3" if self.config.best_effort else ""
            self._tell(track, "info", f"{len(responses)} usuarios respondieron: {len(candidates)} en FLAC{extra}")
            if candidates:
                return candidates, tuple(sorted(lossy.values(), key=Candidate.sort_key))
        return (), tuple(sorted(lossy.values(), key=Candidate.sort_key))

    # --- Descarga ---

    def _snapshot(self) -> set[Path]:
        if not self.downloads_dir.exists():
            return set()
        return {p for p in self.downloads_dir.rglob("*") if p.is_file()}

    def _locate(self, file: RemoteFile, before: set[Path]) -> Path | None:
        """Archivo nuevo en downloads/ que corresponde a la transferencia.

        slskd puede añadir un sufijo si el nombre ya existe, o cambiar caracteres no válidos en
        Windows; si no hay coincidencia por nombre se usa el único archivo nuevo con esa extensión.
        Se reintenta brevemente porque slskd mueve el archivo de incomplete/ al terminar.
        """
        stem, _, ext = file.basename.rpartition(".")
        for _ in range(LOCATE_RETRIES):
            new = [p for p in self._snapshot() - before if p.suffix.lower() == f".{ext.lower()}"]
            by_name = [p for p in new if p.stem.startswith(stem)]
            single_ok = self.config.parallel_downloads <= 1
            matches = by_name or (new if len(new) == 1 and single_ok else [])
            if matches:
                return max(matches, key=lambda p: p.stat().st_mtime)
            self.sleep(1.0)
        return None

    def _find_transfer(self, cand: Candidate) -> Transfer | None:
        for t in self.client.user_downloads(cand.username):
            if t.filename == cand.file.filename:
                return t
        return None

    def _cancel(self, cand: Candidate, transfer: Transfer | None) -> None:
        if transfer is not None and not transfer.state.is_terminal:
            with contextlib.suppress(SlskdError):
                self.client.cancel_download(cand.username, transfer.id)

    def _too_slow(self, transfer: Transfer, since: float, bytes_at_start: int, now: float) -> bool:
        """Visto en vivo: peers a ~47 KB/s tardan 15 min por canción. Se proyecta el tiempo total."""
        elapsed = now - since
        if elapsed < self.config.slow_check_after_sec:
            return False
        speed = (transfer.bytes_transferred - bytes_at_start) / elapsed
        if speed <= 0:
            return False  # sin progreso: de eso se encarga stall_timeout
        projected_total = elapsed + (transfer.size - transfer.bytes_transferred) / speed
        return projected_total > self.config.max_transfer_sec

    def _wait_transfer(self, cand: Candidate, *, allow_slow_cutoff: bool = False,
                       track: Track | None = None) -> AttemptResult:
        started = last_progress = self.monotonic()
        last_bytes = -1
        transfer: Transfer | None = None
        progress_since: float | None = None
        bytes_at_start = 0
        try:
            while True:
                self.sleep(self.config.transfer_poll_sec)
                if self._halted(track):
                    self._cancel(cand, transfer or self._find_transfer(cand))
                    raise _Stopped
                now = self.monotonic()
                transfer = self._find_transfer(cand)
                if transfer is None or transfer.state in _WAITING:
                    if now - started > self.config.queue_timeout_sec:
                        self._cancel(cand, transfer)
                        return AttemptResult(False, "demasiado tiempo en cola")
                    continue
                if transfer.state is TransferState.SUCCEEDED:
                    return AttemptResult(True, "transferencia completa")
                if transfer.state.is_terminal:
                    return AttemptResult(False, f"transferencia terminó en {transfer.raw_state}")
                if progress_since is None:
                    progress_since, bytes_at_start = now, transfer.bytes_transferred
                if track is not None:
                    self._tell(track, "progress", done=transfer.bytes_transferred, size=transfer.size)
                if transfer.bytes_transferred > last_bytes:
                    last_bytes, last_progress = transfer.bytes_transferred, now
                elif now - last_progress > self.config.stall_timeout_sec:
                    self._cancel(cand, transfer)
                    return AttemptResult(False, "descarga estancada")
                if allow_slow_cutoff and self._too_slow(transfer, progress_since, bytes_at_start, now):
                    self._cancel(cand, transfer)
                    return AttemptResult(False, "peer demasiado lento; se prueba otro")
        except KeyboardInterrupt:
            self._cancel(cand, transfer)
            raise

    def _download(self, track: Track, cand: Candidate, *, allow_slow_cutoff: bool = False) -> AttemptResult:
        if self._halted(track):
            raise _Stopped
        before = self._snapshot()
        self._tell(track, "get", f"Elegido: {cand.file.extension.upper()} de {cand.file.size / 1e6:.0f} MB, "
                   f"de {cand.username}", size=cand.file.size)
        try:
            self.client.enqueue_download(cand.username, cand.file)
        except (SlskdConnectionError, SlskdAuthError):
            raise
        except SlskdError as exc:
            return AttemptResult(False, f"no se pudo encolar: {exc}")
        waited = self._wait_transfer(cand, allow_slow_cutoff=allow_slow_cutoff, track=track)
        if not waited.ok:
            return waited
        self._tell(track, "check", "Descarga completa, revisando calidad")
        path = self._locate(cand.file, before)
        if path is None or path.stat().st_size == 0:
            return AttemptResult(False, "slskd dijo completada pero el archivo no está o pesa 0 B")
        note = "MP3 320 (fallback)" if cand.fallback_used else ""
        if self.audio_checker is not None and path.suffix.lower() == ".flac":
            report = self.audio_checker(path)
            if not report.ok:
                rejected = self._reject(path)
                fake = rejected if report.verdict is Verdict.FAKE else None
                return AttemptResult(False, report.reason, fake_path=fake)
            if report.verdict in (Verdict.DUDOSO, Verdict.REAL_INFLADO):
                note = report.reason
        return AttemptResult(True, note or "ok", self._place(path, track))

    def _place(self, path: Path, track: Track, *, suffix: str = "") -> Path:
        """Mueve el archivo a musica/<lista>/<categoría>/Artista - Título<suffix>.<ext>."""
        target = unique_path(track_folder(self.output_dir, track) / track_filename(track, path.suffix, suffix))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))
        return target

    def _reject(self, path: Path) -> Path:
        folder = self.output_dir / "_rechazados"
        folder.mkdir(parents=True, exist_ok=True)
        dest = unique_path(folder / sanitize_component(path.name))
        shutil.move(str(path), str(dest))
        log.info("   archivo rechazado movido a %s", dest)
        return dest
