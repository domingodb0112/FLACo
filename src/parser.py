"""Lectura de listas .txt de canciones y deduplicación (PLAN_DE_PRUEBAS.md §4.1).

Formato de línea de pista:
    ``<n>. <Título> — <Artista>[, <Artista>...]  [ETIQUETAS]   <- YA LA TIENES (<ruta>)``

Las categorías son líneas tipo ``1) BANDA — ACTUAL``. Todo lo demás (encabezados,
leyenda de fuentes, separadores ``===``) se ignora.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

SEPARATOR = " — "  # em-dash con espacios: único separador título/artistas
OWNED_MARKER = "<- YA LA TIENES"

_TRACK_RE = re.compile(r"^\s*(\d+)\.\s+(.*\S)?\s*$")
_CATEGORY_RE = re.compile(r"^\s*\d+\)\s+\S")
_TAGS_RE = re.compile(r"\s*\[[^\[\]]*\]\s*$")
_Y_MAS_RE = re.compile(r"\s+y\s+más$", re.IGNORECASE)


class PlaylistParseError(Exception):
    """El archivo no se pudo interpretar como lista de canciones (p. ej. encoding inválido)."""


@dataclass(frozen=True)
class Track:
    title: str
    artists: tuple[str, ...]
    category: str | None = None
    already_owned: bool = False
    owned_ref: str | None = None
    source_file: str = "<memoria>"
    line_no: int = 0

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise ValueError("Track.title no puede estar vacío")
        if not self.artists or any(not a.strip() for a in self.artists):
            raise ValueError("Track.artists debe tener al menos un artista no vacío")

    @property
    def primary_artist(self) -> str:
        return self.artists[0]

    @property
    def dedup_key(self) -> str:
        return normalize(self.title) + "|" + ",".join(normalize(a) for a in self.artists)


@dataclass(frozen=True)
class ParseWarning:
    source_file: str
    line_no: int
    line: str
    reason: str


@dataclass(frozen=True)
class ParseResult:
    tracks: tuple[Track, ...]
    warnings: tuple[ParseWarning, ...]
    raw_count: int
    duplicates_skipped: int


def normalize(text: str) -> str:
    """Minúsculas, sin diacríticos y con espacios colapsados (para comparar, no para mostrar)."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.split())


def _split_owned(body: str) -> tuple[str, bool, str | None]:
    idx = body.find(OWNED_MARKER)
    if idx < 0:
        return body, False, None
    rest = body[idx + len(OWNED_MARKER) :].strip()
    ref: str | None = None
    if rest.startswith("(") and rest.endswith(")"):
        ref = rest[1:-1].strip() or None
    return body[:idx].rstrip(), True, ref


def _parse_body(
    body: str, *, category: str | None, source: str, line_no: int
) -> Track | str:
    """Devuelve un Track o, si la línea está malformada, el motivo como texto."""
    body, owned, ref = _split_owned(body)
    body = _TAGS_RE.sub("", body)
    # Se rellena con espacios para que "— Artista" o "Título —" también se detecten como separador.
    title, sep, artists_raw = f" {body} ".partition(SEPARATOR)
    if not sep:
        return "sin separador ' — ' entre título y artista"
    title = title.strip()
    artists_raw = _Y_MAS_RE.sub("", _TAGS_RE.sub("", artists_raw.strip()))
    artists = tuple(a.strip() for a in artists_raw.split(",") if a.strip())
    if not title or not artists:
        return "título o artista vacío"
    return Track(
        title=title,
        artists=artists,
        category=category,
        already_owned=owned,
        owned_ref=ref,
        source_file=source,
        line_no=line_no,
    )


def _iter_parsed(text: str, source: str) -> Iterable[Track | ParseWarning]:
    category: str | None = None
    for line_no, line in enumerate(text.lstrip("﻿").splitlines(), start=1):
        if _CATEGORY_RE.match(line):
            category = line.strip()
            continue
        match = _TRACK_RE.match(line)
        if not match:
            # Un texto sin sangría (p. ej. "LAS 58 CANCIONES DE LA PLAYLIST ORIGINAL") cierra la
            # categoría; las notas con sangría y los separadores "====" no.
            if line.strip() and not line[0].isspace() and set(line.strip()) != {"="}:
                category = None
            continue
        body = match.group(2) or ""
        parsed = _parse_body(body, category=category, source=source, line_no=line_no)
        if isinstance(parsed, Track):
            yield parsed
        else:
            yield ParseWarning(source_file=source, line_no=line_no, line=line.strip(), reason=parsed)


def _collect(items: Iterable[tuple[str, str]]) -> ParseResult:
    tracks: list[Track] = []
    warnings: list[ParseWarning] = []
    seen: set[str] = set()
    raw = 0
    dupes = 0
    for text, source in items:
        for item in _iter_parsed(text, source):
            if isinstance(item, ParseWarning):
                warnings.append(item)
                continue
            raw += 1
            if item.dedup_key in seen:
                dupes += 1
                continue
            seen.add(item.dedup_key)
            tracks.append(item)
    return ParseResult(tuple(tracks), tuple(warnings), raw, dupes)


def parse_text(text: str, source: str = "<memoria>") -> ParseResult:
    return _collect([(text, source)])


def _read(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"No existe el archivo de lista: {path}")
    try:
        return path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PlaylistParseError(f"{path} no es UTF-8 válido: {exc}") from exc


def parse_playlist(path: Path) -> ParseResult:
    return _collect([(_read(path), str(path))])


def parse_many(paths: Iterable[Path]) -> ParseResult:
    """Parsea varios archivos deduplicando también entre ellos (gana la primera aparición)."""
    return _collect([(_read(p), str(p)) for p in paths])
