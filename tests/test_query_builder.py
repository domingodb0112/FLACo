"""Pruebas de query_builder (PLAN_DE_PRUEBAS.md §4.2, TC-QRY-001 a TC-QRY-010)."""

from dataclasses import FrozenInstanceError

import pytest

from src.parser import Track
from src.query_builder import MAX_QUERY_LEN, SearchPlan, build_queries


def t(title: str, *artists: str) -> Track:
    return Track(title=title, artists=artists)


# --- Happy path -----------------------------------------------------------------


def test_tc_qry_001_artista_principal_mas_titulo() -> None:
    plan = build_queries(t("COQUETA", "Fuerza Regida", "Grupo Frontera"))
    assert plan.passes[0] == "Fuerza Regida COQUETA"
    assert plan.wants_remix is False
    assert plan.wants_live is False


def test_tc_qry_002_pass1_con_acentos_pass2_sin_acentos() -> None:
    plan = build_queries(t("¿Qué Dijimos?", "Alfredo Olivas"))
    assert plan.passes[0] == "Alfredo Olivas Qué Dijimos"
    assert plan.passes[1] == "Alfredo Olivas Que Dijimos"


def test_tc_qry_002b_sin_pass2_duplicado_si_no_hay_acentos() -> None:
    plan = build_queries(t("TQM", "Fuerza Regida"))
    assert plan.passes == ("Fuerza Regida TQM",)


def test_tc_qry_002c_pass3_sin_stopwords() -> None:
    plan = build_queries(t("Leña de Pirul", "Banda Machos"))
    assert plan.passes == (
        "Banda Machos Leña de Pirul",
        "Banda Machos Lena de Pirul",
        "Banda Machos Lena Pirul",
    )


def test_tc_qry_003_remix_y_en_vivo_se_preservan() -> None:
    remix = build_queries(t("Mon Amour (Remix)", "zzoilo & Aitana"))
    assert remix.wants_remix is True
    assert remix.passes[0] == "zzoilo Mon Amour Remix"
    live = build_queries(t("Para Morir Iguales (En Vivo)", "Codiciado & Banda Estilo Maza"))
    assert live.wants_live is True
    assert live.passes[0] == "Codiciado Para Morir Iguales En Vivo"


def test_tc_qry_003b_en_vivo_dentro_de_parentesis_compuesto() -> None:
    plan = build_queries(t("El Pistolero / El Chinelito Borracho (Popurrí, En Vivo)", "Calibre 50"))
    assert plan.wants_live is True
    assert "En Vivo" in plan.passes[0]


def test_tc_qry_004_parentesis_de_ruido_se_eliminan() -> None:
    assert build_queries(t("Suzuki (from GTAVI: The Album)", "Fuerza Regida")).passes[0] == (
        "Fuerza Regida Suzuki"
    )
    assert build_queries(t("Que Se Te Quite Ese Orgullo (4 Meses)", "Antonio Aguilar")).passes[0] == (
        "Antonio Aguilar Que Se Te Quite Ese Orgullo"
    )


def test_tc_qry_004b_core_title_sin_ruido() -> None:
    plan = build_queries(t("Suzuki (from GTAVI: The Album)", "Fuerza Regida"))
    assert plan.core_title == "Suzuki"
    assert plan.artist_query == "Fuerza Regida"


def test_tc_qry_005_apodos_comillas_y_barras_en_artista() -> None:
    assert build_queries(t("No Fuimos Suficientes", 'Luis Alfonso Partida "El Yaki"')).passes[0] == (
        "Luis Alfonso Partida No Fuimos Suficientes"
    )
    assert build_queries(t("Golden", "HUNTR/X (KPop Demon Hunters)")).passes[0] == "HUNTR X Golden"


# --- Boundary -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [("1+1", "1+1"), ("7-3", "7-3"), ("PRC", "PRC"), ("AMG", "AMG"), ("TQM", "TQM")],
)
def test_tc_qry_006_titulos_cortos_simbolicos(title: str, expected: str) -> None:
    assert build_queries(t(title, "Peso Pluma")).passes[0] == f"Peso Pluma {expected}"


@pytest.mark.parametrize(
    ("artist", "expected"),
    [
        ("P!nk", "Pink"),
        ("Miranda!", "Miranda"),
        ("Los Player's de Tuzantla", "Los Player de Tuzantla"),
        ("Lil' Kim", "Lil Kim"),
        ("Banda R-15", "Banda R-15"),
        ("a-ha", "a-ha"),
    ],
)
def test_tc_qry_007_caracteres_especiales_en_artista(artist: str, expected: str) -> None:
    assert build_queries(t("Canción", artist)).artist_query == expected


def test_tc_qry_007b_apostrofe_y_signos_en_titulo() -> None:
    assert build_queries(t("Pa' Los Presentes", "La Explosiva Banda de Maza")).passes[0] == (
        "La Explosiva Banda de Maza Pa Los Presentes"
    )
    assert build_queries(t("Oops!...I Did It Again", "Britney Spears")).passes[0] == (
        "Britney Spears Oops I Did It Again"
    )


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Don't Start Now", "Dua Lipa Don Start Now"),
        ("NOBODY'S GIRL", "Dua Lipa NOBODY GIRL"),
        ("Can't Feel My Face", "Dua Lipa Can Feel My Face"),
        ("Livin' la Vida Loca", "Dua Lipa Livin la Vida Loca"),
    ],
)
def test_tc_qry_007c_contracciones_sin_letras_sueltas(title: str, expected: str) -> None:
    assert build_queries(t(title, "Dua Lipa")).passes[0] == expected


def test_tc_qry_007d_pass3_no_deja_titulo_de_una_palabra() -> None:
    plan = build_queries(t("Pa' Él", "Los Ángeles Azules"))
    assert plan.passes == ("Los Ángeles Azules Pa Él", "Los Angeles Azules Pa El")


def test_tc_qry_008_truncado_seguro_por_palabras() -> None:
    long_title = " ".join(["palabra"] * 40)  # 319 caracteres
    plan = build_queries(t(long_title, "Artista"))
    for q in plan.passes:
        assert len(q) <= MAX_QUERY_LEN
        assert q.endswith("palabra")


# --- Negative -------------------------------------------------------------------


@pytest.mark.parametrize("title", ["???", "¿¡!?", "(Remix)"])
def test_tc_qry_009_titulo_sin_contenido(title: str) -> None:
    with pytest.raises(ValueError):
        build_queries(t(title, "Artista"))


def test_tc_qry_009b_artista_sin_contenido_buscable() -> None:
    with pytest.raises(ValueError):
        build_queries(t("Canción", '"???"'))


def test_tc_qry_010_sin_artistas() -> None:
    with pytest.raises(ValueError):
        build_queries(Track(title="Canción", artists=()))


def test_tc_qry_011_respaldos_solo_titulo_y_solo_artista() -> None:
    plan = build_queries(t("SABOR FRESA", "Fuerza Regida"))
    assert plan.passes == ("Fuerza Regida SABOR FRESA",)
    assert plan.fallback_passes == ("Regida SABOR FRESA", "SABOR FRESA", "Fuerza Regida")


def test_tc_qry_011b_respaldo_titulo_sin_acentos_y_sin_version() -> None:
    plan = build_queries(t("Ella Baila Sola (En Vivo)", "Eslabon Armado", "Peso Pluma"))
    assert plan.fallback_passes == ("Armado Ella Baila Sola En Vivo", "Ella Baila Sola En Vivo", "Eslabon Armado")
    sone = build_queries(t("Soñé Contigo", "Banda MS"))
    assert sone.fallback_passes == ("Sone Contigo", "Banda MS")


@pytest.mark.parametrize("title", ["TQM", "2+2", "PRC", "Amor", "M&M", "Yo y Tú"])
def test_tc_qry_011c_sin_respaldo_de_titulo_si_es_muy_corto(title: str) -> None:
    plan = build_queries(t(title, "Peso Pluma"))
    assert len(plan.fallback_passes) == 2
    assert plan.fallback_passes[0].startswith("Pluma ")  # apellido + título sí es específico
    assert plan.fallback_passes[1] == "Peso Pluma"


@pytest.mark.parametrize(("title", "artist", "expected"), [
    ("Abracadabra", "Lady Gaga", "Gaga Abracadabra"),
    ("Housewife", "Tate McRae", "McRae Housewife"),
    ("Blue Moon", "Zara Larsson", "Larsson Blue Moon"),
])
def test_tc_qry_012_respaldo_apellido_mas_titulo(title: str, artist: str, expected: str) -> None:
    # Soulseek bloquea frases como "lady gaga": la búsqueda con el nombre completo da 0 peers,
    # pero "Abracadabra Gaga" trae cientos (verificado en vivo el 16-dic-2026).
    assert build_queries(t(title, artist)).fallback_passes[0] == expected


@pytest.mark.parametrize(("artist", "first", "surname"), [
    ("Emi Blue x Dani Flow", "Emi Blue DR DOCTOR", "Blue DR DOCTOR"),
    ("Calle 24 X Chino Pacas", "Calle 24 DR DOCTOR", None),
    ("Omar Camacho x Victor Mendivil", "Omar Camacho DR DOCTOR", "Camacho DR DOCTOR"),
])
def test_tc_qry_013_x_separa_artistas(artist: str, first: str, surname: str | None) -> None:
    plan = build_queries(t("DR. DOCTOR", artist))
    assert plan.passes[0] == first
    if surname:
        assert plan.fallback_passes[0] == surname
    assert not any(" x " in q.casefold() for q in plan.passes + plan.fallback_passes)


@pytest.mark.parametrize("artist", ["Banda MS", "Feid", "Peso Pluma Jr"])
def test_tc_qry_012b_sin_apellido_corto_o_artista_de_una_palabra(artist: str) -> None:
    plan = build_queries(t("Contigo", artist))
    assert not any(q.startswith(("MS ", "Feid Contigo")) for q in plan.fallback_passes)


# --- Contract -------------------------------------------------------------------


def test_search_plan_inmutable_y_sin_duplicados() -> None:
    plan = build_queries(t("Soñé", "Banda MS"))
    assert isinstance(plan, SearchPlan)
    assert isinstance(plan.passes, tuple)
    assert len(set(plan.passes)) == len(plan.passes)
    with pytest.raises(FrozenInstanceError):
        plan.core_title = "x"  # type: ignore[misc]
