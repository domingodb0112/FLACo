"""Pruebas del módulo parser (PLAN_DE_PRUEBAS.md §4.1, TC-PAR-001 a TC-PAR-019)."""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from src.parser import (
    PlaylistParseError,
    Track,
    parse_many,
    parse_playlist,
    parse_text,
)

BANDA_HEADER = """BANDA, ZAPATEADO Y TIERRA CALIENTE — 240 canciones (60 por categoría)
Sacado de playlists de Spotify, consultadas el 16-dic-2026.

FUENTES (abreviaturas)
  Playlists oficiales de Spotify (editoriales):
    B26 = "Banda 2026"
    CHZ = "Cumbias, Huapangos & Zapateados"
  Playlists de usuarios de Spotify (muy populares en el tema):
    PZ  = "PURO ZAPATEADO🔥🤠" (de Richard)
    ZTC = "Zapateados de Tierra Caliente👒🔥" (de Erika)
    1999 / 2001 / 2009 / 2014 = "Pop: éxitos de <año>" (Apple Music)

==================================================================
1) BANDA — ACTUAL
==================================================================
"""


def only(text: str) -> Track:
    result = parse_text(text)
    assert len(result.tracks) == 1, result
    return result.tracks[0]


# --- Happy path -----------------------------------------------------------------


def test_tc_par_001_formato_playlist_estandar() -> None:
    track = only("2. COQUETA — Fuerza Regida, Grupo Frontera\n")
    assert track.title == "COQUETA"
    assert track.artists == ("Fuerza Regida", "Grupo Frontera")
    assert track.primary_artist == "Fuerza Regida"
    assert track.category is None
    assert track.already_owned is False
    assert track.owned_ref is None


def test_tc_par_002_categoria_y_etiquetas() -> None:
    text = BANDA_HEADER + "48. El Gavilán — Chuy Lizárraga y su Banda Tierra Sinaloense  [B26, CHZ]\n"
    track = only(text)
    assert track.title == "El Gavilán"
    assert track.artists == ("Chuy Lizárraga y su Banda Tierra Sinaloense",)
    assert track.category == "1) BANDA — ACTUAL"


def test_tc_par_003_marcador_ya_la_tienes() -> None:
    track = only(
        "17. Mónaco — LAGOS & Danny Ocean  [MP]   <- YA LA TIENES (Reggaeton/Triste/Lagos - Mónaco.flac)\n"
    )
    assert track.already_owned is True
    assert track.artists == ("LAGOS & Danny Ocean",)
    assert track.owned_ref == "Reggaeton/Triste/Lagos - Mónaco.flac"


def test_tc_par_003b_ref_con_parentesis_internos() -> None:
    track = only(
        "18. Only Girl (In The World) — Rihanna  [NP]   "
        "<- YA LA TIENES (Pop Dance/Rihanna - Only Girl (In The World).flac)\n"
    )
    assert track.title == "Only Girl (In The World)"
    assert track.owned_ref == "Pop Dance/Rihanna - Only Girl (In The World).flac"


def test_tc_par_004_artistas_solo_se_separan_por_coma() -> None:
    track = only("7. SUBEME LA RADIO — Enrique Iglesias, Descemer Bueno & Zion & Lennox  [PSH]\n")
    assert track.artists == ("Enrique Iglesias", "Descemer Bueno & Zion & Lennox")
    assert track.primary_artist == "Enrique Iglesias"
    assert only("35. Leña de Pirul — Toño y Freddy  [TC]\n").artists == ("Toño y Freddy",)
    assert only("2. Cuando Yo Me Muera — Grupo Firme & El Esparza  [B26]\n").artists == (
        "Grupo Firme & El Esparza",
    )


def test_tc_par_005_limpia_y_mas() -> None:
    track = only(
        "47. Gente de Rancho — La Leyenda de Servando Montalva, La Dinastía, "
        "Beto y sus Canarios y más  [TC]\n"
    )
    assert track.artists == ("La Leyenda de Servando Montalva", "La Dinastía", "Beto y sus Canarios")


# --- Boundary -------------------------------------------------------------------


def test_tc_par_006_dedup_en_mismo_archivo() -> None:
    result = parse_text("9. Por Esos Ojos — Fuerza Regida\n17. Por Esos Ojos — Fuerza Regida\n")
    assert len(result.tracks) == 1
    assert result.raw_count == 2
    assert result.duplicates_skipped == 1
    assert result.tracks[0].line_no == 1


def test_tc_par_006b_dedup_ignora_mayusculas_acentos_y_etiquetas() -> None:
    result = parse_text("1. Soñé — Banda MS  [B26]\n2. sone — banda ms\n")
    assert len(result.tracks) == 1


def test_tc_par_007_homonimos_distinto_artista_se_conservan() -> None:
    result = parse_text("8. Leña de Pirul — Banda Machos  [VPB]\n35. Leña de Pirul — Toño y Freddy  [TC]\n")
    assert [t.primary_artist for t in result.tracks] == ["Banda Machos", "Toño y Freddy"]
    assert result.duplicates_skipped == 0


def test_tc_par_008_guion_corto_no_es_separador() -> None:
    a = only("27. Si Tu Boquita Fuera — Banda R-15  [VPB, CHZ]\n")
    b = only("56. 7-3 — Peso Pluma, Tito Double P\n")
    assert a.artists == ("Banda R-15",)
    assert b.title == "7-3"
    assert b.artists == ("Peso Pluma", "Tito Double P")


@pytest.mark.parametrize(
    "title",
    ["1+1", "Amigos? No.", "¿Qué Dijimos?", "Oops!...I Did It Again", "Man! I Feel Like A Woman!"],
)
def test_tc_par_009_signos_en_titulo_intactos(title: str) -> None:
    assert only(f"1. {title} — Artista\n").title == title


def test_tc_par_010_encabezados_y_emojis_no_generan_pistas() -> None:
    result = parse_text(BANDA_HEADER)
    assert result.tracks == ()
    assert result.warnings == ()


def test_tc_par_012_bom_y_crlf(tmp_path: Path) -> None:
    plain = "1. COQUETA — Fuerza Regida\n2. ¿Qué Dijimos? — Alfredo Olivas\n"
    f = tmp_path / "bom.txt"
    f.write_bytes(("﻿" + plain.replace("\n", "\r\n")).encode("utf-8"))
    assert parse_playlist(f).tracks == parse_text(plain, source=str(f)).tracks


@pytest.mark.parametrize("text", ["", "\n   \n", "Título sin pistas\n====\n"])
def test_tc_par_013_vacio(text: str) -> None:
    result = parse_text(text)
    assert result.tracks == ()
    assert result.raw_count == 0


def test_tc_par_020_texto_sin_sangria_cierra_la_categoria() -> None:
    text = (
        "1) REGGAETÓN ACTUAL\n"
        "   (en la playlist: Omar Courtz, Myke Towers...)\n"
        "   1. CANDELA — YOVNGCHIMI  [MR]\n"
        "\n"
        "TOTAL RECOMENDADAS: 90 canciones\n"
        "=====================\n"
        "LAS 58 CANCIONES DE LA PLAYLIST ORIGINAL\n"
        "=====================\n"
        "   1. Otra Vez — Zion & Lennox  [DJ]\n"
    )
    tracks = parse_text(text).tracks
    assert [t.category for t in tracks] == ["1) REGGAETÓN ACTUAL", None]


def test_tc_par_019_numero_con_espacio_inicial() -> None:
    assert only(" 4. ¿Qué Dijimos? — Alfredo Olivas  [B26]\n").title == "¿Qué Dijimos?"


def test_tc_par_018_dedup_entre_archivos(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1. COQUETA — Fuerza Regida, Grupo Frontera\n2. TQM — Fuerza Regida\n", encoding="utf-8")
    b.write_text(
        "1. coqueta — Fuerza Regida, Grupo Frontera  [X]\n2. Amor — Emmanuel Cortes\n", encoding="utf-8"
    )
    result = parse_many([a, b])
    assert [t.title for t in result.tracks] == ["COQUETA", "TQM", "Amor"]
    assert result.raw_count == 4
    assert result.duplicates_skipped == 1
    assert result.tracks[2].source_file == str(b)


# --- Negative -------------------------------------------------------------------


def test_tc_par_014_linea_malformada_genera_warning_y_continua() -> None:
    result = parse_text("1. COQUETA — Fuerza Regida\n12. Canción Sin Artista\n3. TQM — Fuerza Regida\n")
    assert [t.title for t in result.tracks] == ["COQUETA", "TQM"]
    assert len(result.warnings) == 1
    assert result.warnings[0].line_no == 2
    assert "Canción Sin Artista" in result.warnings[0].line


@pytest.mark.parametrize("line", ["5.  — Artista", "6. Título — ", "7. Título —  [B26]"])
def test_tc_par_014b_titulo_o_artista_vacio(line: str) -> None:
    result = parse_text(line + "\n")
    assert result.tracks == ()
    assert len(result.warnings) == 1


def test_tc_par_015_ruta_inexistente(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        parse_playlist(tmp_path / "no_existe.txt")


def test_tc_par_015b_directorio(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        parse_playlist(tmp_path)


def test_tc_par_016_encoding_corrupto(tmp_path: Path) -> None:
    f = tmp_path / "bad.txt"
    f.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(PlaylistParseError):
        parse_playlist(f)


# --- Contract -------------------------------------------------------------------


def test_tc_par_017_track_inmutable() -> None:
    track = only("1. COQUETA — Fuerza Regida\n")
    with pytest.raises(FrozenInstanceError):
        track.title = "x"  # type: ignore[misc]


@pytest.mark.parametrize(("title", "artists"), [("  ", ("A",)), ("T", ()), ("T", ("A", " "))])
def test_tc_par_017c_precondiciones_de_track(title: str, artists: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        Track(title=title, artists=artists)


def test_tc_par_017b_resultados_son_tuplas() -> None:
    result = parse_text("1. COQUETA — Fuerza Regida, Grupo Frontera\n")
    assert isinstance(result.tracks, tuple)
    assert isinstance(result.tracks[0].artists, tuple)
