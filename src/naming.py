"""Nombres de archivo seguros para NTFS / Windows 11 (PLAN_DE_PRUEBAS.md TC-AUD-004/005)."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from src.parser import Track

_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_COMPONENT = 120


def sanitize_component(text: str, *, fallback: str = "sin_nombre") -> str:
    """Un componente de ruta válido: sin caracteres prohibidos, sin punto/espacio final, ≤ 120 chars."""
    clean = unicodedata.normalize("NFC", text)
    clean = clean.replace("/", " ").replace("\\", " ").replace(":", " -")
    clean = _FORBIDDEN_RE.sub("", clean)
    clean = " ".join(clean.split())
    if len(clean) > MAX_COMPONENT:
        clean = clean[:MAX_COMPONENT].rsplit(" ", 1)[0] or clean[:MAX_COMPONENT]
    clean = clean.rstrip(". ")
    if not clean:
        return fallback
    if clean.split(".")[0].upper() in _RESERVED:
        clean = "_" + clean
    return clean


def track_filename(track: Track, extension: str, suffix: str = "") -> str:
    """'Fuerza Regida - COQUETA.flac' (mismo estilo que la biblioteca Music\\500); suffix p. ej. ' [inflado]'."""
    ext = extension.lower().lstrip(".")
    return f"{sanitize_component(f'{track.primary_artist} - {track.title}{suffix}')}.{ext}"


def track_folder(output_dir: Path, track: Track) -> Path:
    """musica/<lista>/<categoría>/ — la categoría solo si la lista la tiene."""
    folder = output_dir / sanitize_component(Path(track.source_file).stem, fallback="lista")
    if track.category:
        folder = folder / sanitize_component(track.category)
    return folder


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        candidate = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Demasiadas copias de {path.name}")
