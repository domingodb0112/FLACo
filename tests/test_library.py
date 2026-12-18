"""Pruebas de library (PLAN_DE_PRUEBAS.md TC-ORC-013)."""

from pathlib import Path

from src.library import LOSSY_EXTENSIONS, LibraryIndex
from src.parser import Track
from src.query_builder import build_queries

MB = 1_000_000


def _make(root: Path, rel: str, size: int = 20 * MB) -> Path:
    p = root.joinpath(*rel.split("/"))
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("wb") as fh:
        fh.truncate(size)  # archivo disperso: no ocupa espacio real
    return p


def test_encuentra_cancion_en_biblioteca(tmp_path: Path) -> None:
    lib = tmp_path / "500"
    target = _make(lib, "Regional Mexicano/General/Fuerza Regida - TQM.flac")
    _make(lib, "Regional Mexicano/General/Peso Pluma - PRC.flac")
    _make(lib, "Regional Mexicano/General/notas.txt", size=10)
    index = LibraryIndex.build(lib)
    assert len(index) == 2
    track = Track(title="TQM", artists=("Fuerza Regida",))
    assert index.find(track, build_queries(track)) == target


def test_no_confunde_homonimos_ni_archivos_chicos(tmp_path: Path) -> None:
    lib = tmp_path / "500"
    _make(lib, "Calentano/Toño y Freddy - Leña de Pirul.flac")
    _make(lib, "Banda/Banda Machos - Leña de Pirul.flac", size=1 * MB)  # demasiado chico
    track = Track(title="Leña de Pirul", artists=("Banda Machos",))
    assert LibraryIndex.build(lib).find(track, build_queries(track)) is None


def test_biblioteca_vacia(tmp_path: Path) -> None:
    track = Track(title="X", artists=("A",))
    index = LibraryIndex.build(tmp_path)
    assert len(index) == 0
    assert index.find(track, build_queries(track)) is None


def test_tc_lib_002_indice_de_mp3_para_no_duplicar(tmp_path: Path) -> None:
    lib = tmp_path / "500"
    mp3 = _make(lib, "Urbano/Emi Blue - LOBA.mp3", size=6 * MB)
    _make(lib, "Urbano/Peso Pluma - PRC.flac")
    index = LibraryIndex.build(lib, extensions=LOSSY_EXTENSIONS)
    assert len(index) == 1  # solo los MP3
    loba = Track(title="LOBA", artists=("Emi Blue",))
    assert index.find_lossy(loba, build_queries(loba)) == mp3
    assert index.find(loba, build_queries(loba)) is None  # un MP3 nunca cuenta como "ya la tienes"
