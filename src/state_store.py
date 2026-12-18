"""Persistencia del progreso en progress.json (PLAN_DE_PRUEBAS.md §4.5).

Garantías:
  * Escritura atómica: temporal en la misma carpeta + fsync + os.replace. Si algo falla,
    el progress.json anterior queda intacto.
  * Un archivo corrupto NUNCA se sobrescribe: se lanza StateCorruptedError.
  * Reanudación idempotente: pending() devuelve solo lo que falta (PENDING, FAILED, nuevas y,
    con retry_missing, MISSING_FLAC).
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Self

from src.parser import Track

SCHEMA_VERSION = 1


class TrackStatus(StrEnum):
    PENDING = "PENDING"
    DOWNLOADED = "DOWNLOADED"
    MISSING_FLAC = "MISSING_FLAC"
    ALREADY_OWNED = "ALREADY_OWNED"
    FAILED = "FAILED"
    LOW_QUALITY = "LOW_QUALITY"  # no había FLAC real: se guardó MP3 o FLAC inflado (se mejora con retry)


class StateCorruptedError(Exception):
    """progress.json existe pero no es válido; se deja intacto para revisión manual."""


@dataclass(frozen=True)
class TrackRecord:
    title: str
    artists: tuple[str, ...]
    status: TrackStatus
    updated_at: str
    attempts: int = 0
    peer: str | None = None
    path: str | None = None
    reason: str | None = None


def _opt_str(raw: Mapping[str, object], field: str) -> str | None:
    value = raw.get(field)
    if value is None or isinstance(value, str):
        return value
    raise StateCorruptedError(f"Campo {field!r} inválido: {value!r}")


def _parse_record(key: str, raw: object) -> TrackRecord:
    if not isinstance(raw, dict):
        raise StateCorruptedError(f"Registro {key!r} no es un objeto")
    status_raw = raw.get("status")
    if not isinstance(status_raw, str) or status_raw not in TrackStatus.__members__:
        raise StateCorruptedError(f"Registro {key!r}: estado desconocido {status_raw!r}")
    status = TrackStatus(status_raw)
    title, artists, updated, attempts = (
        raw.get("title"), raw.get("artists"), raw.get("updated_at"), raw.get("attempts", 0)
    )
    if (
        not isinstance(title, str)
        or not isinstance(artists, list)
        or not all(isinstance(a, str) for a in artists)
        or not isinstance(updated, str)
        or not isinstance(attempts, int)
    ):
        raise StateCorruptedError(f"Registro {key!r} con campos inválidos")
    return TrackRecord(
        title=title,
        artists=tuple(str(a) for a in artists),
        status=status,
        updated_at=updated,
        attempts=attempts,
        peer=_opt_str(raw, "peer"),
        path=_opt_str(raw, "path"),
        reason=_opt_str(raw, "reason"),
    )


class StateStore:
    def __init__(self, path: Path, clock: Callable[[], datetime], records: dict[str, TrackRecord]):
        self._path = path
        self._clock = clock
        self._records = records
        # Las descargas en paralelo registran desde varios hilos: sin candado se perdían registros.
        self._lock = threading.RLock()

    @classmethod
    def open(cls, path: Path, *, clock: Callable[[], datetime]) -> Self:
        if not path.parent.is_dir():
            raise FileNotFoundError(f"La carpeta de estado no existe: {path.parent}")
        if not path.exists():
            return cls(path, clock, {})
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(f"{path} no es JSON válido: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") != SCHEMA_VERSION:
            raise StateCorruptedError(f"{path}: estructura o versión no soportada")
        tracks = data.get("tracks")
        if not isinstance(tracks, dict):
            raise StateCorruptedError(f"{path}: falta el objeto 'tracks'")
        return cls(path, clock, {str(k): _parse_record(str(k), v) for k, v in tracks.items()})

    @property
    def records(self) -> Mapping[str, TrackRecord]:
        with self._lock:
            return MappingProxyType(dict(self._records))

    def get(self, track: Track) -> TrackRecord | None:
        return self._records.get(track.dedup_key)

    def record(
        self,
        track: Track,
        status: TrackStatus,
        *,
        peer: str | None = None,
        path: str | None = None,
        reason: str | None = None,
    ) -> TrackRecord:
        with self._lock:
            return self._record_locked(track, status, peer=peer, path=path, reason=reason)

    def _record_locked(
        self, track: Track, status: TrackStatus, *, peer: str | None, path: str | None,
        reason: str | None,
    ) -> TrackRecord:
        previous = self._records.get(track.dedup_key)
        attempts = (previous.attempts if previous else 0) + (status is not TrackStatus.PENDING)
        rec = TrackRecord(
            title=track.title,
            artists=track.artists,
            status=status,
            updated_at=self._clock().isoformat(),
            attempts=attempts,
            peer=peer,
            path=path,
            reason=reason,
        )
        old_records = dict(self._records)
        self._records[track.dedup_key] = rec
        try:
            self.save()
        except OSError:
            self._records = old_records  # memoria y disco siguen coincidiendo
            raise
        return rec

    def pending(self, tracks: Iterable[Track], *, retry_missing: bool = False) -> tuple[Track, ...]:
        redo = {TrackStatus.PENDING, TrackStatus.FAILED}
        if retry_missing:
            redo |= {TrackStatus.MISSING_FLAC, TrackStatus.LOW_QUALITY}
        out: list[Track] = []
        for t in tracks:
            rec = self.get(t)
            if rec is None or rec.status in redo:
                out.append(t)
        return tuple(out)

    def summary(self) -> dict[TrackStatus, int]:
        counts = dict.fromkeys(TrackStatus, 0)
        with self._lock:
            values = list(self._records.values())
        for rec in values:
            counts[rec.status] += 1
        return counts

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def _save_locked(self) -> None:
        payload = {
            "version": SCHEMA_VERSION,
            "tracks": {
                k: {**asdict(r), "artists": list(r.artists), "status": r.status.value}
                for k, r in self._records.items()
            },
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp: str | None = None
        try:
            fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name + ".", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
            tmp = None
        except OSError as exc:
            raise type(exc)(f"No se pudo guardar {self._path}: {exc}") from exc
        finally:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)

    def write_missing_report(self, path: Path) -> None:
        lines = [
            f"{r.title} — {', '.join(r.artists)}  | {r.reason or 'sin motivo'}"
            for r in self._records.values()
            if r.status is TrackStatus.MISSING_FLAC
        ]
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def write_low_quality_report(self, path: Path) -> None:
        lines = [
            f"{r.title} — {', '.join(r.artists)}  | {r.reason or 'calidad baja'}  | {r.path or ''}"
            for r in self._records.values()
            if r.status is TrackStatus.LOW_QUALITY
        ]
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
