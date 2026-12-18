"""Cola de descargas de la app: listas (buscando en Soulseek) y carpetas o listas de un amigo.

Dos hilos independientes, uno por origen. La cola se guarda en disco: al volver a abrir la app,
lo que no terminó queda pendiente y continúa.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from src.audio_check import check_flac, has_flac_header
from src.library import LOSSY_EXTENSIONS, LibraryIndex
from src.models import PeerResponse, RemoteFile
from src.naming import sanitize_component, track_filename, track_folder, unique_path
from src.orchestrator import AudioChecker, Orchestrator, OrchestratorConfig, SessionError, SlskdApi, Step
from src.parser import ParseResult, Track, parse_text
from src.query_builder import SearchPlan, build_queries
from src.selector import SelectorConfig, select_candidates, select_lossy
from src.slskd_client import SlskdAuthError, SlskdConnectionError, SlskdError, Transfer, TransferState
from src.state_store import StateStore, TrackRecord, TrackStatus

log = logging.getLogger(__name__)

AUDIO = frozenset({"flac", "wav", "aiff", "aif", "alac", "mp3", "m4a", "ogg", "opus", "aac"})
LOSSLESS = frozenset({"flac", "wav", "aiff", "aif", "alac"})
FINAL = frozenset({"flac", "mp3", "miss", "fail", "own", "cancel"})
HELD = frozenset({"paused", "cancel"})  # el usuario la detuvo: se suelta lo que esté en curso
BATCH = 12  # canciones por tanda de búsqueda: lo nuevo o reanudado no espera a toda la lista
WINDOW = 6  # archivos pedidos a la vez a un amigo
MAX_TRIES = 3
STALL_SEC = 120.0
LOST_SEC = 60.0
MAX_LOG = 60
GUESS_BYTES = 30_000_000  # tamaño supuesto de una canción aún no encontrada
_NUMBERED = re.compile(r"^\s*\d+\.\s")
_DASH = re.compile(r"\s+[-–—]\s+")


class CatalogNeeded(SlskdError):
    """De este amigo se baja por conexión directa y aún no se ha pedido su catálogo."""


class DownloadsApi(SlskdApi, Protocol):
    def browse(self, username: str) -> tuple[RemoteFile, ...]: ...
    def is_online(self, username: str) -> bool: ...
    def close(self) -> None: ...


@dataclass
class Item:
    id: str
    title: str
    artist: str
    friend: str = ""  # vacío: se busca en todo Soulseek
    remote: str = ""
    size: int = 0
    target: str = ""
    artists: list[str] = field(default_factory=list)
    category: str = ""
    source: str = ""
    best_effort: bool = True
    state: str = "wait"
    label: str = ""
    progress: int = 0
    received: int = 0
    tries: int = 0
    log: list[list[str]] = field(default_factory=list)
    rev: int = 0

    def track(self) -> Track:
        return Track(title=self.title, artists=tuple(self.artists), category=self.category or None,
                     source_file=self.source)


@dataclass
class _Active:
    item: Item
    known: frozenset[str]
    since: float
    last_bytes: int = -1
    last_progress: float = 0.0
    transfer_id: str | None = None


class _Store(StateStore):
    on_record: Callable[[Track, TrackRecord], None] | None = None

    def record(self, track: Track, status: TrackStatus, *, peer: str | None = None, path: str | None = None,
               reason: str | None = None) -> TrackRecord:
        rec = super().record(track, status, peer=peer, path=path, reason=reason)
        if self.on_record is not None:
            self.on_record(track, rec)
        return rec


def read_list(text: str, name: str) -> ParseResult:
    """Como parse_text, pero acepta también 'Título - Artista' y listas sin numerar."""
    lines = text.lstrip("﻿").splitlines()
    numbered = any(_NUMBERED.match(line) for line in lines)
    out: list[str] = []
    for line in lines:
        is_track = bool(_NUMBERED.match(line)) if numbered else bool(line.strip())
        if is_track and " — " not in line:
            line = _DASH.sub(" — ", line, count=1)
        if is_track and not numbered:
            line = f" 1. {line.strip()}"
        out.append(line)
    return parse_text("\n".join(out), source=name)


def friendly(reason: str) -> str:
    low = reason.casefold()
    if "too many" in low:
        return "Tu amigo tiene que agregarte en su FLACo para que puedas bajar sin límites"
    for key, text in (("rejected", "El usuario rechazó la descarga"), ("en cola", "Demasiado tiempo en cola"),
                      ("encolar", "El usuario no respondió"), ("errored", "Se cortó la conexión con el usuario"),
                      ("timedout", "El usuario dejó de responder"), ("estancada", "La descarga se quedó detenida"),
                      ("lento", "El usuario enviaba demasiado lento")):
        if key in low.replace(" ", "") or key in low:
            return text
    return reason[:1].upper() + reason[1:200]


def megabytes(size: int) -> str:
    return f"{size / 1_000_000:.0f} MB"


def common_folder(files: Iterable[RemoteFile]) -> int:
    """Cuántas carpetas iniciales comparten todos los archivos (p. ej. la raíz compartida)."""
    folders = [f.filename.replace("/", "\\").split("\\")[:-1] for f in files]
    if not folders:
        return 0
    low, high = min(folders), max(folders)
    n = 0
    while n < min(len(low), len(high)) and low[n] == high[n]:
        n += 1
    return n


def _relative(file: RemoteFile, skip: int) -> list[str]:
    return file.filename.replace("/", "\\").split("\\")[skip:]


def group_of(file: RemoteFile, skip: int) -> str:
    parts = _relative(file, skip)
    return parts[0] if len(parts) > 1 else "Sin carpeta"


class DownloadManager:
    def __init__(self, *, connect: Callable[[], DownloadsApi | None], output_dir: Callable[[], Path],
                 incoming: Path, state_dir: Path, config: OrchestratorConfig | None = None,
                 audio_checker: AudioChecker | None = check_flac,
                 monotonic: Callable[[], float] = time.monotonic, poll_sec: float = 2.0) -> None:
        self._connect, self._output_dir, self._incoming = connect, output_dir, incoming
        self._state_dir, self._checker = state_dir, audio_checker
        self._config = config or OrchestratorConfig(parallel_downloads=3, parallel_searches=2)
        self._monotonic, self._poll = monotonic, poll_sec
        self._lock = threading.RLock()
        self._closing, self._halt = threading.Event(), threading.Event()
        self._items: list[Item] = []
        self._rev = 0
        self._dirty = self.paused = False
        self._received = 0
        self._samples: deque[tuple[float, int]] = deque(maxlen=12)
        self._shares: dict[str, tuple[RemoteFile, ...]] = {}
        self._threads: list[threading.Thread] = []
        self._direct_path = state_dir / "directos.json"
        self._direct: set[str] = set()  # amigos a los que se llega por conexión directa
        self._parts = state_dir / "partes"
        self._path, self._pause_mark = state_dir / "descargas.json", state_dir / "en_pausa"
        state_dir.mkdir(parents=True, exist_ok=True)
        if self._pause_mark.exists():  # se cerró en pausa: no arranca sola
            self.pause(True)
        self._load()

    # --- Ciclo de vida ---

    def start(self) -> None:
        for work in (self._search_once, self._friend_once):
            thread = threading.Thread(target=self._loop, args=(work,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def close(self) -> None:
        self._closing.set()
        self._halt.set()
        for thread in self._threads:
            thread.join(15)
        self._flush()

    def _loop(self, work: Callable[[], float]) -> None:
        while not self._closing.is_set():
            try:
                delay = 1.0 if self.paused else work()
            except Exception:
                log.exception("error inesperado en la cola")
                delay = 10.0
            self._flush()
            self._closing.wait(delay)

    def _load(self) -> None:
        try:
            users = json.loads(self._direct_path.read_text(encoding="utf-8"))
            self._direct = {u for u in users if isinstance(u, str)}
        except (OSError, ValueError, TypeError):
            self._direct = set()
        self._load_queue()

    def _load_queue(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            names = {f.name for f in fields(Item)}
            self._items = [Item(**{k: v for k, v in r.items() if k in names}) for r in raw]
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError):
            log.exception("la cola guardada está dañada; se aparta y se empieza otra")
            os.replace(self._path, self._path.with_suffix(".danada"))
            return
        for item in self._items:
            self._rev += 1
            item.rev = self._rev
            if item.state not in FINAL and item.state != "paused":
                item.state, item.progress, item.received = "wait", 0, 0

    def _flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            text = json.dumps([asdict(i) for i in self._items], ensure_ascii=False)
            self._dirty = False
        tmp = self._path.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self._path)

    # --- Para la interfaz ---

    def changes(self, since: int) -> dict[str, object]:
        with self._lock:
            now = self._monotonic()
            self._samples.append((now, self._received))
            t0, b0 = self._samples[0]
            speed = (self._received - b0) / (now - t0) if now > t0 else 0.0
            left = sum(max(0, (i.size or GUESS_BYTES) - i.received) for i in self._items
                       if i.state not in FINAL and i.state != "paused")
            return {
                "rev": self._rev, "pausado": self.paused, "velocidad": speed,
                "restante": left / speed if speed > 10_000 else None,
                "canciones": [
                    {"id": i.id, "t": i.title, "a": i.artist, "s": i.state, "p": i.progress, "label": i.label,
                     "log": [list(entry) for entry in i.log]}
                    for i in self._items if i.rev > since
                ],
            }

    def pause(self, on: bool) -> None:
        with self._lock:
            self.paused = on
            if on:
                self._halt.set()
                self._pause_mark.touch()
            else:
                self._halt.clear()
                self._pause_mark.unlink(missing_ok=True)

    def pause_item(self, item_id: str, on: bool) -> None:
        with self._lock:
            item = next((i for i in self._items if i.id == item_id), None)
            if item is None:
                return
            if on and item.state not in FINAL and item.state != "paused":
                self._set(item, "paused", say="En pausa")
            elif not on and item.state in HELD:
                item.tries = 0
                self._set(item, "wait", say="Continúa")

    def cancel_item(self, item_id: str) -> None:
        with self._lock:
            self._cancel_items([i for i in self._items if i.id == item_id])
        self._flush()

    def cancel_all(self) -> int:
        """Cancela todo lo que no terminó, también lo pausado. Lo ya descargado no se toca."""
        with self._lock:
            count = self._cancel_items(self._items)
            self.pause(False)  # sin nada en la fila, lo que se agregue después debe arrancar solo
        self._flush()
        return count

    def _cancel_items(self, items: Iterable[Item]) -> int:
        chosen = [i for i in items if i.state not in FINAL]
        for item in chosen:
            self._set(item, "cancel", say="Cancelada")
            self._discard_part(item)
        return len(chosen)

    def _discard_part(self, item: Item) -> None:
        if item.friend in self._direct:
            with contextlib.suppress(OSError):  # si se está escribiendo, se borra en direct_end
                self._part(item).unlink(missing_ok=True)

    def unfinished(self) -> int:
        """Canciones que se están bajando o siguen en la fila (no cuenta las pausadas)."""
        with self._lock:
            if self.paused:
                return 0
            return sum(i.state not in FINAL and i.state != "paused" for i in self._items)

    def retry(self) -> int:
        with self._lock:
            again = [i for i in self._items if i.state in ("miss", "fail") and (i.remote or not i.friend)]
            for item in again:
                item.tries = 0
                self._set(item, "wait", say="Reintentando")
            self.pause(False)
            return len(again)

    def browse(self, username: str) -> list[dict[str, object]]:
        """Carpetas de primer nivel de un amigo, con cantidad y tamaño."""
        files = self._fetch_share(username)
        skip = common_folder(files)
        groups: dict[str, list[int]] = {}
        for f in files:
            entry = groups.setdefault(group_of(f, skip), [0, 0])
            entry[0] += 1
            entry[1] += f.size
        return [{"n": n, "c": c, "g": size / 1e9} for n, (c, size) in sorted(groups.items())]

    def add_folders(self, username: str, groups: Sequence[str]) -> int:
        files = self._shares.get(username) or self._fetch_share(username)
        skip, wanted = common_folder(files), set(groups)
        root = self._output_dir() / sanitize_component(username)
        items = []
        for f in files:
            if group_of(f, skip) not in wanted:
                continue
            parts = [sanitize_component(p) for p in _relative(f, skip)]  # nunca sale de la carpeta elegida
            stem = f.basename.rpartition(".")[0]
            artist, sep, title = stem.partition(" - ")
            items.append(Item(id=uuid.uuid4().hex, title=title if sep else stem, artist=artist if sep else f.parent,
                              friend=username, remote=f.filename, size=f.size, target=str(root.joinpath(*parts))))
        return self._add(items)

    def add_list(self, text: str, name: str, *, best_effort: bool, friend: str = "") -> int:
        tracks = read_list(text, name).tracks
        if not friend:
            return self._add([self._item(t, best_effort) for t in tracks])
        peer = PeerResponse(friend, True, 0, 0, self._fetch_share(friend))
        items = []
        for track in tracks:
            item = self._item(track, best_effort)
            item.friend = friend
            file = self._match(peer, track, best_effort)
            if file is None:
                item.state = "miss"
                item.log.append([self._now(), f"{friend} no tiene esta canción en su carpeta"])
            else:
                item.remote, item.size = file.filename, file.size
                item.target = str(track_folder(self._output_dir(), track) / track_filename(track, file.extension))
            items.append(item)
        return self._add(items)

    @staticmethod
    def _match(peer: PeerResponse, track: Track, best_effort: bool) -> RemoteFile | None:
        try:
            plan = build_queries(track)
        except ValueError:
            return None
        found = select_candidates([peer], track, plan, SelectorConfig())
        if not found and best_effort:
            found = select_lossy([peer], track, plan, SelectorConfig(fallback_min_bitrate=0, mp3_min_bytes=1_000_000))
        return found[0].file if found else None

    @staticmethod
    def _item(track: Track, best_effort: bool) -> Item:
        item = Item(id=uuid.uuid4().hex, title=track.title, artist=", ".join(track.artists),
                    artists=list(track.artists), category=track.category or "", source=track.source_file,
                    best_effort=best_effort)
        if track.already_owned:
            item.state = "own"
        return item

    # --- Conexión directa: la página pide qué sigue y entrega los bloques ---

    def is_direct(self, username: str) -> bool:
        return username in self._direct

    def set_catalog(self, username: str, files: Iterable[tuple[str, int]]) -> None:
        """Catálogo recibido de un amigo por conexión directa."""
        share = tuple(f for name, size in files if size > 0
                      and (f := RemoteFile(filename=name, size=size)).extension in AUDIO)
        with self._lock:
            self._shares[username] = share
            self._direct.add(username)
            self._direct_path.write_text(json.dumps(sorted(self._direct)), encoding="utf-8")

    def direct_waiting(self) -> list[str]:
        if self.paused:
            return []
        return list(dict.fromkeys(i.friend for i in self._waiting(friend=True) if i.friend in self._direct))

    def direct_next(self, username: str) -> dict[str, object] | None:
        with self._lock:
            while not self.paused and not self._closing.is_set():
                item = next((i for i in self._waiting(friend=True) if i.friend == username), None)
                if item is None:
                    return None
                target = Path(item.target)
                if target.is_file() and target.stat().st_size == item.size:
                    self._set(item, "own", say="Ya está en tu carpeta: se omite")
                    continue
                part = self._part(item)
                have = part.stat().st_size if part.is_file() else 0
                if have > item.size:
                    part.unlink()
                    have = 0
                kind = item.remote.rpartition(".")[2].upper()
                resumed = f", continúa desde {megabytes(have)}" if have else ""
                what = f"{kind} de {megabytes(item.size)}{resumed}"
                self._set(item, "get", say=f"Conexión directa con {username}: {what}")
                item.received = have
                return {"id": item.id, "p": item.remote, "from": have}
        return None

    def direct_write(self, item_id: str, offset: int, data: bytes) -> bool:
        """Guarda un bloque. False: la canción se pausó o el bloque no corresponde."""
        item = next((i for i in self._items if i.id == item_id), None)
        if item is None or item.state != "get" or self._halt.is_set() or offset + len(data) > item.size:
            return False
        part = self._part(item)
        part.parent.mkdir(parents=True, exist_ok=True)
        with part.open("ab") as fh:
            if fh.tell() != offset:
                return False
            fh.write(data)
        self._bytes(item, offset + len(data), item.size)
        return True

    def direct_end(self, item_id: str, error: str) -> None:
        item = next((i for i in self._items if i.id == item_id), None)
        if item is None:
            return
        if item.state == "cancel":
            self._discard_part(item)
        if item.state != "get":
            return  # pausada o ya resuelta; la parte descargada se conserva
        part = self._part(item)
        if self._halt.is_set():
            self._set(item, "wait")
        elif error == "enlace":
            self._set(item, "wait", say="Se cortó la conexión; continuará sola")
        elif error:
            self._failed(item, error)
        elif not part.is_file() or part.stat().st_size != item.size:
            part.unlink(missing_ok=True)
            self._failed(item, "el archivo no llegó completo")
        else:
            problem = self._keep(item, part)
            if problem:
                part.unlink(missing_ok=True)
                self._failed(item, problem)
        self._flush()

    def _part(self, item: Item) -> Path:
        ext = sanitize_component(item.remote.rpartition(".")[2])
        return self._parts / f"{item.id}.{ext}"

    def _fetch_share(self, username: str) -> tuple[RemoteFile, ...]:
        if username in self._direct:
            if username in self._shares:
                return self._shares[username]
            raise CatalogNeeded(username)
        client = self._connect()
        if client is None:
            raise SlskdConnectionError("sin conexión")
        try:
            files = tuple(f for f in client.browse(username) if f.extension in AUDIO and not f.is_locked)
        finally:
            client.close()
        self._shares[username] = files
        return files

    def _add(self, items: list[Item]) -> int:
        """Agrega lo nuevo; lo repetido que falló se reintenta y lo que está en curso se deja igual."""
        def key(i: Item) -> tuple[str, str]:
            return i.friend, i.target or f"{i.title}|{i.artist}".casefold()

        count = 0
        with self._lock:
            existing = {key(i): i for i in self._items}
            for item in items:
                old = existing.get(key(item))
                if old is None:
                    existing[key(item)] = item
                    self._items.append(item)
                    item.log.insert(0, [self._now(), "Agregada a la lista"])
                    self._set(item, item.state)
                    count += 1
                elif old.state in FINAL and item.state == "wait":
                    old.remote, old.size, old.tries = item.remote, item.size, 0
                    self._set(old, "wait", say="Agregada otra vez")
                    count += 1
        self._flush()
        return count

    # --- Estado ---

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%H:%M:%S")

    def _set(self, item: Item, state: str | None = None, *, say: str = "", label: str | None = None) -> None:
        with self._lock:
            if state is not None:
                item.state = state
                if state in ("wait", "get", "paused", "cancel"):
                    item.progress = item.received = 0
                    item.label = ""
            if label is not None:
                item.label = label
            if say and len(item.log) < MAX_LOG:
                item.log.append([self._now(), say])
            self._rev += 1
            item.rev = self._rev
            self._dirty = True

    def _bytes(self, item: Item, done: int, size: int) -> None:
        with self._lock:
            self._received += max(0, done - item.received)
            item.received, item.size = done, size or item.size
            item.progress = min(100, done * 100 // size) if size else 0
            self._rev += 1
            item.rev = self._rev

    def _waiting(self, friend: bool) -> list[Item]:
        with self._lock:
            return [i for i in self._items if i.state == "wait" and bool(i.friend) is friend]

    def _release(self, items: Iterable[Item]) -> None:
        """Lo que no alcanzó a terminar vuelve a la cola."""
        with self._lock:
            for item in items:
                if item.state not in FINAL and item.state not in ("wait", "paused"):
                    self._set(item, "wait")

    # --- Búsqueda en Soulseek ---

    def _search_once(self) -> float:
        waiting = self._waiting(friend=False)
        if not waiting:
            return 1.0
        client = self._connect()
        if client is None:
            return 3.0
        best = waiting[0].best_effort
        batch = {i.track().dedup_key: i for i in [w for w in waiting if w.best_effort is best][:BATCH]}
        try:
            self._run_orchestrator(client, batch, best)
        except (SessionError, SlskdConnectionError, SlskdAuthError) as exc:
            log.warning("búsqueda interrumpida: %s", exc)
            return 5.0
        except Exception:
            log.exception("error inesperado en la búsqueda")
            for item in batch.values():
                if item.state not in FINAL:
                    self._set(item, "fail", say="Ocurrió un error inesperado")
        finally:
            self._release(batch.values())
            client.close()
        return 0.5

    def _run_orchestrator(self, client: DownloadsApi, batch: dict[str, Item], best_effort: bool) -> None:
        store = _Store.open(self._state_dir / "progress.json", clock=lambda: datetime.now(UTC))
        output = self._output_dir()
        tracks = [i.track() for i in batch.values()]
        for track in tracks:
            store.record(track, TrackStatus.PENDING)

        def recorded(track: Track, rec: TrackRecord) -> None:
            item = batch.get(track.dedup_key)
            if item is None or rec.status is TrackStatus.PENDING:
                return
            saved = rec.status in (TrackStatus.DOWNLOADED, TrackStatus.LOW_QUALITY)
            if item.state != "cancel" or saved:  # cancelada justo al terminar: el archivo sí se guardó
                self._finish_search(item, rec)

        def step(track: Track, s: Step) -> None:
            item = batch.get(track.dedup_key)
            if item is None or item.state in HELD:
                return
            if s.kind == "progress":
                self._bytes(item, s.done, s.size)
            else:
                self._set(item, None if s.kind == "info" else s.kind, say=friendly(s.text))
                if s.kind == "get":
                    item.size = s.size

        def nap(seconds: float) -> None:
            if self._halt.wait(seconds):
                orch.stop()

        def held(track: Track) -> bool:
            item = batch.get(track.dedup_key)
            return item is not None and item.state in HELD

        store.on_record = recorded
        flac = LibraryIndex.build(output)
        lossy = LibraryIndex.build(output, extensions=LOSSY_EXTENSIONS)

        def owned(track: Track, plan: SearchPlan) -> Path | None:
            return flac.find(track, plan)

        def owned_lossy(track: Track, plan: SearchPlan) -> Path | None:
            return lossy.find_lossy(track, plan)

        config = replace(self._config, best_effort=best_effort)
        orch = Orchestrator(client=client, store=store, downloads_dir=self._incoming, output_dir=output,
                            monotonic=self._monotonic, sleep=nap, audio_checker=self._checker,
                            owned_lookup=owned, lossy_lookup=owned_lossy, config=config, notify=step, skip=held)
        orch.run(tracks)

    def _finish_search(self, item: Item, rec: TrackRecord) -> None:
        suffix = Path(rec.path).suffix.casefold() if rec.path else ""
        if rec.status is TrackStatus.DOWNLOADED:
            self._set(item, "flac", say="FLAC comprobado. Guardada en tu carpeta de música")
        elif rec.status is TrackStatus.LOW_QUALITY:
            label = "FLAC inflado" if suffix == ".flac" else "MP3"
            self._set(item, "mp3", label=label, say=f"Guardada como {label}: no apareció un FLAC real")
        elif rec.status is TrackStatus.ALREADY_OWNED:
            self._set(item, "own", say="Ya está en tu carpeta: se omite")
        elif rec.status is TrackStatus.MISSING_FLAC:
            self._set(item, "miss", say="Nadie la tiene conectado ahora")
        else:
            self._set(item, "fail", say="No se pudo bajar de ningún usuario")

    # --- Descarga de un amigo ---

    def _friend_once(self) -> float:
        waiting = [i for i in self._waiting(friend=True) if i.friend not in self._direct]
        if not waiting:
            return 1.0
        client = self._connect()
        if client is None:
            return 3.0
        try:
            for user in dict.fromkeys(i.friend for i in waiting):
                if client.is_online(user):
                    self._friend_batch(client, user)
                    return 0.5
                first = next(i for i in waiting if i.friend == user)
                message = f"{user} no está conectado; continuará cuando vuelva"
                if not first.log or first.log[-1][1] != message:
                    self._set(first, say=message)
            return 15.0
        except SlskdError as exc:
            log.warning("descarga de amigo interrumpida: %s", exc)
            return 5.0
        finally:
            client.close()

    def _friend_batch(self, client: DownloadsApi, user: str) -> None:
        active: dict[str, _Active] = {}
        delayed: dict[str, float] = {}
        try:
            while True:
                if self._halt.is_set():
                    self._cancel(client, user, active)
                    return
                transfers: dict[str, list[Transfer]] = {}
                for t in client.user_downloads(user):
                    transfers.setdefault(t.filename, []).append(t)
                now = self._monotonic()
                for name, a in list(active.items()):
                    if a.item.state in HELD:
                        self._drop(client, transfers.get(name, []))
                        del active[name]
                        continue
                    outcome = self._advance(client, a, transfers.get(name, []), now)
                    if outcome is None:
                        continue
                    del active[name]
                    if outcome and self._failed(a.item, outcome):
                        delayed[a.item.id] = now + 5.0
                queue = [i for i in self._waiting(friend=True) if i.friend == user]
                for item in queue:
                    if len(active) >= WINDOW:
                        break
                    if item.remote in active or delayed.get(item.id, 0.0) > now:
                        continue
                    if not self._begin(client, user, item, transfers.get(item.remote, []), active, now):
                        if not client.is_online(user):
                            return
                        delayed[item.id] = now + 5.0
                if not active and not queue:
                    return
                self._flush()
                self._halt.wait(self._poll)
        finally:
            self._release(a.item for a in active.values())

    def _begin(self, client: DownloadsApi, user: str, item: Item, previous: list[Transfer],
               active: dict[str, _Active], now: float) -> bool:
        """Pide un archivo. False si el amigo no respondió."""
        if item.state != "wait":
            return True
        target = Path(item.target)
        if target.is_file() and target.stat().st_size == item.size:
            self._set(item, "own", say="Ya está en tu carpeta: se omite")
            return True
        running = any(not t.state.is_terminal for t in previous)
        if not running:
            try:
                client.enqueue_download(user, RemoteFile(filename=item.remote, size=item.size))
            except (SlskdConnectionError, SlskdAuthError):
                raise
            except SlskdError as exc:
                self._failed(item, f"no se pudo encolar: {exc}")
                return False
        kind = item.remote.rpartition(".")[2].upper()
        with self._lock:
            if item.state == "wait":  # si se pausó mientras se pedía, la siguiente vuelta la cancela
                self._set(item, "get", say=f"Pedida a {user}: {kind} de {megabytes(item.size)}")
        known = frozenset(t.id for t in previous if t.state.is_terminal)
        active[item.remote] = _Active(item, known, now, last_progress=now)
        return True

    def _advance(self, client: DownloadsApi, a: _Active, found: list[Transfer], now: float) -> str | None:
        """None: sigue en curso; '': terminó bien; otro texto: motivo del fallo."""
        fresh = [t for t in found if t.id not in a.known]
        if not fresh:
            return "se perdió la solicitud" if now - a.since > LOST_SEC else None
        t = next((x for x in fresh if not x.state.is_terminal), fresh[-1])
        a.transfer_id = t.id
        if t.state is TransferState.SUCCEEDED:
            return self._store_file(a.item)
        if t.state.is_terminal:
            return f"{t.raw_state} {t.error}"
        if t.state is not TransferState.IN_PROGRESS:
            a.last_progress = now  # en la cola de tu amigo: se espera lo que haga falta
            return None
        if t.bytes_transferred > a.last_bytes:
            a.last_bytes, a.last_progress = t.bytes_transferred, now
            self._bytes(a.item, t.bytes_transferred, t.size or a.item.size)
        elif now - a.last_progress > STALL_SEC:
            client.cancel_download(t.username, t.id)
            return "descarga estancada"
        return None

    def _failed(self, item: Item, reason: str) -> bool:
        """Registra el fallo; True si se volverá a intentar."""
        with self._lock:
            if item.state == "cancel":
                return False
            item.tries += 1
            if item.tries >= MAX_TRIES:
                self._set(item, "fail", say=friendly(reason))
                return False
            self._set(item, "wait", say=f"{friendly(reason)}. Se intentará de nuevo")
            return True

    @staticmethod
    def _drop(client: DownloadsApi, transfers: list[Transfer]) -> None:
        for t in transfers:
            if not t.state.is_terminal:
                try:
                    client.cancel_download(t.username, t.id)
                except SlskdError as exc:
                    log.warning("no se pudo cancelar: %s", exc)

    def _cancel(self, client: DownloadsApi, user: str, active: dict[str, _Active]) -> None:
        for a in active.values():
            if a.transfer_id:
                try:
                    client.cancel_download(user, a.transfer_id)
                except SlskdError as exc:
                    log.warning("no se pudo cancelar: %s", exc)

    def _store_file(self, item: Item) -> str:
        path = self._arrived(item)
        return "el archivo no llegó completo" if path is None else self._keep(item, path)

    def _keep(self, item: Item, path: Path) -> str:
        """Revisa el archivo y lo pasa a la carpeta de música; devuelve el problema, si hubo."""
        ext = path.suffix.casefold().lstrip(".")
        if ext == "flac" and not has_flac_header(path):
            path.unlink()
            return "el archivo llegó dañado"
        target = unique_path(Path(item.target))
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(target))
        except OSError as exc:
            return f"no se pudo guardar: {exc.strerror}"
        self._bytes(item, item.size, item.size)
        self._set(item, "flac" if ext in LOSSLESS else "mp3", label=ext.upper(),
                  say="Descarga completa. Guardada en tu carpeta de música")
        return ""

    def _arrived(self, item: Item) -> Path | None:
        """El archivo recién llegado: mismo tamaño y extensión (slskd puede cambiarle el nombre)."""
        name = RemoteFile(filename=item.remote, size=item.size).basename
        stem, _, ext = name.rpartition(".")
        for _ in range(5):
            same = [p for p in self._incoming.rglob("*") if p.is_file()
                    and p.suffix.casefold() == f".{ext.casefold()}" and p.stat().st_size == item.size]
            if same:
                return next((p for p in same if p.stem.startswith(stem)), same[0])
            self._closing.wait(min(1.0, self._poll))
        return None
