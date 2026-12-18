"""Pruebas de selector (PLAN_DE_PRUEBAS.md §4.3, TC-SEL-001 a TC-SEL-017)."""

import random
from dataclasses import FrozenInstanceError

import pytest

from src.models import PeerResponse, RemoteFile
from src.parser import Track
from src.query_builder import build_queries
from src.selector import MAX_BYTES, MIN_BYTES, Candidate, SelectorConfig, select_candidates, select_lossy

MB = 1_000_000
COQUETA = Track(title="COQUETA", artists=("Fuerza Regida", "Grupo Frontera"))
COQUETA_PATH = "@@music\\Fuerza Regida\\Pero No Te Enamores\\02 - COQUETA"


def f(
    name: str = COQUETA_PATH + ".flac",
    size: int = 30 * MB,
    *,
    bit_depth: int | None = None,
    sample_rate: int | None = None,
    length: int | None = None,
    bit_rate: int | None = None,
    is_locked: bool = False,
) -> RemoteFile:
    return RemoteFile(
        filename=name, size=size, bit_depth=bit_depth, sample_rate=sample_rate,
        length=length, bit_rate=bit_rate, is_locked=is_locked,
    )


def peer(
    user: str = "u1", *files: RemoteFile, slot: bool = True, queue: int = 0, speed: int = 1_000_000
) -> PeerResponse:
    return PeerResponse(
        username=user, has_free_upload_slot=slot, queue_length=queue, upload_speed=speed,
        files=files or (f(),),
    )


def select(
    track: Track, responses: list[PeerResponse], config: SelectorConfig | None = None
) -> tuple[Candidate, ...]:
    return select_candidates(responses, track, build_queries(track), config or SelectorConfig())


def names(cands: tuple[Candidate, ...]) -> list[str]:
    return [c.file.basename for c in cands]


# --- Happy path -----------------------------------------------------------------


def test_tc_sel_001_solo_flac_case_insensitive() -> None:
    exts = ["flac", "FLAC", "mp3", "wav", "m4a", "cue", "log"]
    files = [f(f"{COQUETA_PATH}.{e}") for e in exts]
    cands = select(COQUETA, [peer("u1", *files)])
    assert sorted(c.file.extension for c in cands) == ["flac", "flac"]
    assert all(not c.fallback_used for c in cands)


def test_tc_sel_002_excluye_bloqueados() -> None:
    locked = peer("rapido", f(is_locked=True), speed=9_000_000)
    free = peer("lento", f(), speed=100_000)
    assert [c.username for c in select(COQUETA, [locked, free])] == ["lento"]


def test_tc_sel_003_ranking_slot_cola_velocidad() -> None:
    a = peer("A", slot=True, queue=0, speed=500_000)
    b = peer("B", slot=False, queue=12, speed=5_000_000)
    c = peer("C", slot=True, queue=0, speed=2_000_000)
    assert [x.username for x in select(COQUETA, [a, b, c])] == ["C", "A", "B"]


def test_tc_sel_003b_menor_cola_gana_a_velocidad() -> None:
    a = peer("A", slot=False, queue=1, speed=100_000)
    b = peer("B", slot=False, queue=8, speed=9_000_000)
    assert [x.username for x in select(COQUETA, [b, a])] == ["A", "B"]


def test_tc_sel_004_artista_en_carpeta() -> None:
    track = Track(title="Soñé", artists=("Banda MS",))
    cands = select(track, [peer("u", f("\\FLAC\\Banda MS\\2024\\03 - Soñé.flac"))])
    assert names(cands) == ["03 - Soñé.flac"]


@pytest.mark.parametrize(
    "suffix",
    ["(Remix)", "(Karaoke)", "(Instrumental)", "(Cover)", "(Sped Up)", "(Slowed)", "(8D Audio)",
     "(Live)", "(En Vivo)"],
)
def test_tc_sel_005_rechaza_versiones_no_pedidas(suffix: str) -> None:
    bad = f(f"{COQUETA_PATH} {suffix}.flac")
    good = f(f"{COQUETA_PATH}.flac")
    assert names(select(COQUETA, [peer("u1", bad), peer("u2", good)])) == ["02 - COQUETA.flac"]


def test_tc_sel_005b_version_no_pedida_en_carpeta_padre() -> None:
    bad = f("@@m\\Fuerza Regida - Karaoke Hits\\02 - COQUETA.flac")
    assert select(COQUETA, [peer("u1", bad)]) == ()


def test_tc_sel_006_remix_pedido_se_exige() -> None:
    track = Track(title="Mon Amour (Remix)", artists=("zzoilo & Aitana",))
    remix = f("@@m\\zzoilo\\Mon Amour (Remix) - zzoilo, Aitana.flac")
    original = f("@@m\\zzoilo\\Mon Amour - zzoilo.flac")
    assert names(select(track, [peer("u1", original), peer("u2", remix)])) == [remix.basename]


def test_tc_sel_006b_en_vivo_pedido_se_exige() -> None:
    track = Track(title="Para Morir Iguales (En Vivo)", artists=("Codiciado & Banda Estilo Maza",))
    live = f("@@m\\Codiciado\\Para Morir Iguales (En Vivo).flac")
    studio = f("@@m\\Codiciado\\Para Morir Iguales.flac")
    assert names(select(track, [peer("u1", studio), peer("u2", live)])) == [live.basename]


def test_tc_sel_007_estricto_vs_fallback_mp3_320() -> None:
    mp3_320 = f(f"{COQUETA_PATH}.mp3", size=8 * MB, bit_rate=320)
    mp3_128 = f(f"{COQUETA_PATH} .mp3", size=4 * MB, bit_rate=128)
    responses = [peer("u1", mp3_320), peer("u2", mp3_128)]
    assert select(COQUETA, responses) == ()
    cands = select(COQUETA, responses, SelectorConfig(strict_flac=False))
    assert [c.username for c in cands] == ["u1"]
    assert cands[0].fallback_used is True


def test_tc_sel_007b_fallback_no_se_usa_si_hay_flac() -> None:
    responses = [peer("u1", f(f"{COQUETA_PATH}.mp3", size=8 * MB, bit_rate=320)), peer("u2", f())]
    cands = select(COQUETA, responses, SelectorConfig(strict_flac=False))
    assert [c.username for c in cands] == ["u2"]
    assert cands[0].fallback_used is False


def test_tc_sel_008_homonimos_por_artista() -> None:
    track = Track(title="Leña de Pirul", artists=("Banda Machos",))
    machos = f("@@m\\Banda Machos\\Exitos\\08 - Leña de Pirul.flac")
    freddy = f("@@m\\Toño y Freddy\\Calentanos\\05 - Leña de Pirul.flac")
    sin_artista = f("@@m\\Varios\\Leña de Pirul.flac")
    cands = select(track, [peer("u1", freddy), peer("u2", machos), peer("u3", sin_artista)])
    assert [c.username for c in cands] == ["u2"]


@pytest.mark.parametrize("folder", ["P!nk", "Pink", "PINK - Greatest Hits"])
def test_tc_sel_008c_alias_de_artista(folder: str) -> None:
    track = Track(title="Lady Marmalade", artists=("Christina Aguilera", "Lil' Kim", "Mýa & P!nk"))
    assert len(select(track, [peer("u1", f(f"@@m\\{folder}\\Lady Marmalade.flac"))])) == 1


def test_tc_sel_008b_artista_largo_tolera_palabras_faltantes() -> None:
    track = Track(title="Pa' Los Presentes", artists=("La Explosiva Banda de Maza & Los Dos Carnales",))
    file = f("@@m\\Explosiva Banda De Maza\\Pa Los Presentes.flac")
    assert len(select(track, [peer("u1", file)])) == 1


# --- Boundary -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("size", "accepted"),
    [
        (0, False),
        (MIN_BYTES - 10_000, False),
        (MIN_BYTES, True),
        (MAX_BYTES - 100_000, True),
        (MAX_BYTES, True),
        (MAX_BYTES + 100_000, False),
    ],
)
def test_tc_sel_009_limites_de_tamano(size: int, accepted: bool) -> None:
    assert (len(select(COQUETA, [peer("u1", f(size=size))])) == 1) is accepted


def test_tc_sel_010_metadatos_ausentes_no_crashean() -> None:
    file = f(size=28 * MB, bit_depth=None, sample_rate=None, length=None)
    assert len(select(COQUETA, [peer("u1", file)])) == 1


@pytest.mark.parametrize(
    "file", [f(bit_depth=8), f(sample_rate=8000), f(length=12), f(sample_rate=22050)]
)
def test_tc_sel_011_metadatos_fuera_de_rango(file: RemoteFile) -> None:
    assert select(COQUETA, [peer("u1", file)]) == ()


def test_tc_sel_011b_titulo_solo_stopwords() -> None:
    track = Track(title="La La", artists=("Artista",))
    ok = f("@@m\\Artista\\01 - La La.flac")
    otra = f("@@m\\Artista\\02 - Otra.flac")
    assert names(select(track, [peer("u1", ok, otra)])) == ["01 - La La.flac"]


def test_tc_sel_012_valores_extremos_de_peer() -> None:
    huge_queue = peer("cola", slot=False, queue=999_999, speed=10_000_000)
    zero_speed = peer("cero", slot=True, queue=0, speed=0)
    normal = peer("normal", slot=True, queue=0, speed=500_000)
    assert [c.username for c in select(COQUETA, [huge_queue, zero_speed, normal])] == [
        "normal", "cero", "cola",
    ]


def test_tc_sel_012b_cola_maxima_opcional_descarta() -> None:
    huge_queue = peer("cola", slot=False, queue=600)
    assert select(COQUETA, [huge_queue], SelectorConfig(max_queue_length=500)) == ()


def test_tc_sel_013_prefiere_16_bit_en_mismo_peer() -> None:
    cd = f(COQUETA_PATH + " [16-44].flac", size=30 * MB, bit_depth=16, sample_rate=44100)
    hires = f(COQUETA_PATH + " [24-96].flac", size=120 * MB, bit_depth=24, sample_rate=96000)
    cands = select(COQUETA, [peer("u1", hires, cd)])
    assert [c.file.bit_depth for c in cands] == [16, 24]


@pytest.mark.parametrize("responses", [[], [PeerResponse("u", True, 0, 1, ())]])
def test_tc_sel_014_respuestas_vacias(responses: list[PeerResponse]) -> None:
    assert select(COQUETA, responses) == ()


# --- Negative -------------------------------------------------------------------


def test_tc_sel_015_valores_negativos_se_descartan() -> None:
    corrupt = [
        peer("neg_size", f(size=-100)),
        peer("neg_queue", queue=-1),
        peer("neg_speed", speed=-50),
    ]
    good = peer("ok")
    assert [c.username for c in select(COQUETA, [*corrupt, good])] == ["ok"]


def test_tc_sel_016_spam_de_otra_cancion() -> None:
    spam = f("@@m\\Fuerza Regida\\Pero No Te Enamores\\01 - Intro.flac")
    assert select(COQUETA, [peer("spam", spam)]) == ()


def test_tc_sel_016b_titulo_solo_en_carpeta_no_cuenta() -> None:
    album_mismo_nombre = f("@@m\\Fuerza Regida - Suzuki\\01 - Intro.flac")
    track = Track(title="Suzuki (from GTAVI: The Album)", artists=("Fuerza Regida",))
    assert select(track, [peer("u", album_mismo_nombre)]) == ()


def test_tc_sel_016c_titulo_con_palabras_extra_se_rechaza() -> None:
    track = Track(title="Amor", artists=("Emmanuel Cortes",))
    otra = f("@@m\\Emmanuel Cortes\\05 - Amor Prohibido Para Siempre.flac")
    exacta = f("@@m\\Emmanuel Cortes\\03 - Emmanuel Cortes - Amor.flac")
    assert names(select(track, [peer("u1", otra), peer("u2", exacta)])) == [exacta.basename]


TQM = Track(title="TQM", artists=("Fuerza Regida",))
ALBUM = "Pa Las Baby's Y Belikeada"


@pytest.mark.parametrize(
    "path",
    [  # patrones reales capturados de una búsqueda en slskd (rutas anonimizadas)
        f"@@a\\Fuerza Regida\\{ALBUM}\\Fuerza Regida_{ALBUM}_28_TQM.flac",
        f"@@b\\Fuerza Regida - {ALBUM} (2023)\\Fuerza Regida - {ALBUM} - 28 - TQM.flac",
        f"@@c\\Compilations\\{ALBUM}\\28 - {ALBUM} - Fuerza Regida - Tqm.flac",
        f"@@d\\Fuerza Regida - {ALBUM} (2023) [Album] [Digital Media] [FLAC]\\"
        "28 - TQM [FLAC 16bit - 975 kbps - 44.1kHz].flac",
        "@@e\\Fuerza Regida - TQM (2023) [Single] [Digital Media] [FLAC]\\"
        "01 - TQM [FLAC 16bit - 969 kbps - 44.1kHz].flac",
        "@@f\\Fuerza Regida\\28 - Fuerza Regida - TQM(Explicit).flac",
    ],
)
def test_tc_sel_018_nombre_de_album_y_etiquetas_tecnicas(path: str) -> None:
    assert len(select(TQM, [peer("u", f(path, size=19 * MB, bit_depth=16, length=157))])) == 1


POR_ESOS_OJOS = Track(title="Por Esos Ojos", artists=("Fuerza Regida",))


def test_tc_sel_019_nombres_permisivos_con_muchas_palabras_extra() -> None:
    raro = f("@@m\\Varios\\Fuerza Regida - Por Esos Ojos - Edicion Especial Deluxe Bonus Coleccion.flac")
    assert len(select(POR_ESOS_OJOS, [peer("u1", raro)])) == 1


def test_tc_sel_019b_coincidencia_exacta_va_primero_aunque_sea_mas_lenta() -> None:
    raro = f("@@m\\Varios\\Fuerza Regida - Por Esos Ojos - Edicion Especial Deluxe Bonus Coleccion.flac")
    exacto = f("@@m\\Fuerza Regida\\03 - Por Esos Ojos.flac")
    cands = select(POR_ESOS_OJOS, [peer("rapido", raro, speed=9_000_000), peer("lento", exacto, speed=100)])
    assert [c.username for c in cands] == ["lento", "rapido"]


def test_tc_sel_019c_permisivo_exige_titulo_en_orden() -> None:
    desordenado = f("@@m\\Fuerza Regida\\Ojos Que No Ven Por Esos Caminos Del Barrio Viejo.flac")
    assert select(POR_ESOS_OJOS, [peer("u1", desordenado)]) == ()


def test_tc_sel_019d_permisivo_sigue_rechazando_versiones() -> None:
    live = f("@@m\\Fuerza Regida\\Por Esos Ojos (En Vivo Desde El Palenque Edicion Especial).flac")
    assert select(POR_ESOS_OJOS, [peer("u1", live)]) == ()


def test_tc_sel_019e_modo_estricto_de_nombres_configurable() -> None:
    raro = f("@@m\\Varios\\Fuerza Regida - Por Esos Ojos - Edicion Especial Deluxe Bonus Coleccion.flac")
    assert select(POR_ESOS_OJOS, [peer("u1", raro)], SelectorConfig(permissive_names=False)) == ()


SHAKE = Track(title="Shake It Off", artists=("Taylor Swift",))
TV = "@@m\\Taylor Swift\\1989 (Taylor's Version)\\06 - Shake It Off (Taylor's Version).flac"
ORIGINAL = "@@m\\Taylor Swift\\1989\\06 - Shake It Off.flac"


def test_tc_sel_020_regrabacion_va_despues_del_original() -> None:
    cands = select(SHAKE, [peer("rapido", f(TV), speed=9_000_000), peer("lento", f(ORIGINAL), speed=100)])
    assert [c.username for c in cands] == ["lento", "rapido"]
    assert cands[1].is_rerecording is True


def test_tc_sel_020b_regrabacion_se_acepta_si_no_hay_original() -> None:
    assert [c.username for c in select(SHAKE, [peer("u", f(TV))])] == ["u"]


def test_tc_sel_020c_regrabacion_pedida_no_se_penaliza() -> None:
    track = Track(title="Shake It Off (Taylor's Version)", artists=("Taylor Swift",))
    cands = select(track, [peer("rapido", f(TV), speed=9_000_000), peer("lento", f(ORIGINAL), speed=100)])
    assert cands[0].username == "rapido"
    assert cands[0].is_rerecording is False


def test_tc_sel_021_lossy_ordena_por_bitrate_antes_que_velocidad() -> None:
    files = [
        peer("r128", f(f"{COQUETA_PATH}.mp3", size=4 * MB, bit_rate=128), speed=9_000_000),
        peer("r320", f(f"{COQUETA_PATH}.mp3", size=8 * MB, bit_rate=320), speed=100),
        peer("r256", f(f"{COQUETA_PATH}.mp3", size=6 * MB, bit_rate=256), speed=5_000_000),
        peer("rflac", f()),
    ]
    cands = select_lossy(files, COQUETA, build_queries(COQUETA), SelectorConfig(fallback_min_bitrate=128))
    assert [c.username for c in cands] == ["r320", "r256", "r128"]
    assert all(c.fallback_used for c in cands)


def test_tc_sel_021b_lossy_respeta_bitrate_minimo_y_desconocido_al_final() -> None:
    files = [
        peer("r96", f(f"{COQUETA_PATH}.mp3", size=3 * MB, bit_rate=96)),
        peer("rnone", f(f"{COQUETA_PATH}.mp3", size=5 * MB, bit_rate=None)),
        peer("r192", f(f"{COQUETA_PATH}.mp3", size=5 * MB, bit_rate=192)),
    ]
    cands = select_lossy(files, COQUETA, build_queries(COQUETA), SelectorConfig(fallback_min_bitrate=128))
    assert [c.username for c in cands] == ["r192", "rnone"]


def test_tc_sel_021c_lossy_sigue_rechazando_versiones_y_otro_artista() -> None:
    files = [
        peer("karaoke", f(f"{COQUETA_PATH} (Karaoke).mp3", size=8 * MB, bit_rate=320)),
        peer("otro", f("@@m\\Otro Artista\\COQUETA.mp3", size=8 * MB, bit_rate=320)),
    ]
    assert select_lossy(files, COQUETA, build_queries(COQUETA), SelectorConfig(fallback_min_bitrate=128)) == ()


NETON = "@@m\\Neton Vega\\Mi Vida Mi Muerte\\"


def test_tc_sel_022_titulo_numerico_no_casa_con_numero_de_pista() -> None:
    tres = Track(title="3", artists=("Neton Vega",))
    otra = f(NETON + "3 - La Capi.flac")
    buena = f(NETON + "07 - 3.flac")
    sola = f(NETON + "3.flac")
    cands = select(tres, [peer("u1", otra), peer("u2", buena), peer("u3", sola)])
    assert sorted(names(cands)) == ["07 - 3.flac", "3.flac"]
    assert select(tres, [peer("u1", otra)]) == ()


def test_tc_sel_022b_titulo_de_letras_sueltas_exige_palabra_exacta() -> None:
    mm = Track(title="M&M", artists=("Neton Vega",))
    assert select(mm, [peer("u1", f(NETON + "05 - Mi Vida.flac"))]) == ()
    assert names(select(mm, [peer("u2", f(NETON + "05 - M&M.flac"))])) == ["05 - M&M.flac"]


def test_tc_sel_022c_contracciones_siguen_funcionando_sin_apostrofo() -> None:
    track = Track(title="Don't Start Now", artists=("Dua Lipa",))
    assert len(select(track, [peer("u1", f("@@m\\Dua Lipa\\Future Nostalgia\\02 - Dont Start Now.flac"))])) == 1


def test_tc_sel_018b_cancion_titulo_de_otro_album_se_rechaza() -> None:
    track = Track(title="Amor", artists=("Emmanuel Cortes",))
    otra = f("@@m\\Emmanuel Cortes\\Amor Prohibido Para Siempre\\05 - Amor Prohibido Para Siempre.flac")
    assert select(track, [peer("u1", otra)]) == ()


# --- Contract -------------------------------------------------------------------


def test_tc_sel_017_orden_determinista() -> None:
    peers = [peer(f"user{i}", slot=i % 2 == 0, queue=i % 3, speed=1000 * (i % 4)) for i in range(12)]
    expected = select(COQUETA, peers)
    rng = random.Random(42)
    for _ in range(5):
        shuffled = peers[:]
        rng.shuffle(shuffled)
        assert select(COQUETA, shuffled) == expected


def test_tc_sel_017b_candidato_inmutable() -> None:
    cand = select(COQUETA, [peer()])[0]
    with pytest.raises(FrozenInstanceError):
        cand.username = "x"  # type: ignore[misc]
