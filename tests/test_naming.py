"""Pruebas de naming (PLAN_DE_PRUEBAS.md TC-AUD-004 y TC-AUD-005)."""

from pathlib import Path

import pytest

from src.naming import sanitize_component, track_filename, track_folder, unique_path
from src.parser import Track


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("¿Qué Dijimos?", "¿Qué Dijimos"),
        ("Amigos? No.", "Amigos No"),
        ("HUNTR/X - Golden", "HUNTR X - Golden"),
        ('Luis "El Yaki" Partida', "Luis El Yaki Partida"),
        ("a*b<c>d|e", "abcde"),
        ("Título: Subtítulo", "Título - Subtítulo"),
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        ("...", "sin_nombre"),
        ("", "sin_nombre"),
    ],
)
def test_tc_aud_004_caracteres_prohibidos_ntfs(raw: str, expected: str) -> None:
    assert sanitize_component(raw) == expected


def test_tc_aud_004b_longitud_maxima_corta_por_palabra() -> None:
    long = " ".join(["palabra"] * 40)
    out = sanitize_component(long)
    assert len(out) <= 120
    assert out.endswith("palabra")


@pytest.mark.parametrize("name", ["Acábame de Matar", "La Niña Fresa", "Íñigo Quintero"])
def test_tc_aud_005_acentos_y_enies_en_disco(tmp_path: Path, name: str) -> None:
    track = Track(title=name, artists=("Artista",))
    target = tmp_path / track_filename(track, "FLAC")
    target.write_bytes(b"fLaC")
    assert target.name == f"Artista - {name}.flac"
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_carpeta_por_lista_y_categoria(tmp_path: Path) -> None:
    track = Track(title="X", artists=("A",), category="1) BANDA — ACTUAL",
                  source_file="C:/listas/banda_zapateado_tierracaliente.txt")
    assert track_folder(tmp_path, track) == tmp_path / "banda_zapateado_tierracaliente" / "1) BANDA — ACTUAL"
    sin_categoria = Track(title="X", artists=("A",), source_file="playlist_Mi_lista_10.txt")
    assert track_folder(tmp_path, sin_categoria) == tmp_path / "playlist_Mi_lista_10"


def test_unique_path(tmp_path: Path) -> None:
    p = tmp_path / "A - X.flac"
    assert unique_path(p) == p
    p.write_bytes(b"1")
    assert unique_path(p) == tmp_path / "A - X (2).flac"
    (tmp_path / "A - X (2).flac").write_bytes(b"1")
    assert unique_path(p) == tmp_path / "A - X (3).flac"
