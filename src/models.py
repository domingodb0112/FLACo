"""Modelos inmutables de resultados de búsqueda de slskd (/api/v0/searches/{id}/responses).

Se mantienen permisivos (no validan rangos): los datos vienen de peers arbitrarios y es el
selector quien descarta lo corrupto sin romper el lote.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RemoteFile:
    filename: str  # ruta completa del peer, normalmente con "\" (p. ej. "@@music\\Artista\\01 - X.flac")
    size: int
    bit_depth: int | None = None
    sample_rate: int | None = None
    length: int | None = None  # segundos
    bit_rate: int | None = None  # kbps (solo formatos con pérdida)
    is_locked: bool = False

    @property
    def basename(self) -> str:
        return self.filename.replace("\\", "/").rsplit("/", 1)[-1]

    @property
    def parent(self) -> str:
        parts = self.filename.replace("\\", "/").rsplit("/", 2)
        return parts[-2] if len(parts) >= 2 else ""

    @property
    def extension(self) -> str:
        name = self.basename
        return name.rsplit(".", 1)[-1].casefold() if "." in name else ""


@dataclass(frozen=True)
class PeerResponse:
    username: str
    has_free_upload_slot: bool
    queue_length: int
    upload_speed: int  # bytes/s
    files: tuple[RemoteFile, ...] = ()
