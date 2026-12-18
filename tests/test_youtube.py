"""Links de YouTube: se lee el título público y se separan canción y artista."""

from __future__ import annotations

import httpx
import pytest

from src.downloads import read_list
from src.youtube import Guess, LinkError, guess, look_up, video_id

ID = "cIXnslm1D9Y"


@pytest.mark.parametrize("link", [
    f"https://www.youtube.com/watch?v={ID}", f"  youtube.com/watch?list=PL1&v={ID}&t=3s ", f"https://youtu.be/{ID}?si=x",
    f"https://music.youtube.com/watch?v={ID}", f"https://m.youtube.com/shorts/{ID}", f"https://youtube.com/live/{ID}?a=1",
])
def test_links_validos(link: str) -> None:
    assert video_id(link) == ID


@pytest.mark.parametrize(("link", "message"), [
    ("", "no es un link"), ("hola", "no es un link"), (f"https://youtube.com.malo.com/watch?v={ID}", "no es un link"),
    (f"https://open.spotify.com/track/{ID}", "no es un link"), ("http://[mal", "no es un link"),
    ("https://youtube.com/playlist?list=PL123", "lista completa"), ("https://youtu.be/corto", "incompleto"),
    ("https://youtube.com/", "incompleto"),
])
def test_links_que_no_sirven(link: str, message: str) -> None:
    with pytest.raises(LinkError, match=message):
        video_id(link)


@pytest.mark.parametrize(("raw", "channel", "title", "artist"), [
    ("Suzuki", "Fuerza Regida - Topic", "Suzuki", "Fuerza Regida"),
    ("Fuerza Regida - EXCESOS [Video Oficial]", "FUERZA REGIDA", "EXCESOS", "Fuerza Regida"),
    ("Dos Días - Tito Double P, Peso Pluma (Video Oficial)", "Tito Double P", "Dos Días", "Tito Double P, Peso Pluma"),
    ("SR. SMITH (Lyric Video) - Peso Pluma, Luis R Conriquez", "Peso Pluma", "SR. SMITH",
     "Peso Pluma, Luis R Conriquez"),
    ("Natanael Cano - Amor Tumbado (En Vivo)", "Natanael Cano", "Amor Tumbado (En Vivo)", "Natanael Cano"),
    ("Ella Baila Sola  - (Video Con Letras) - Eslabon Armado y Peso Pluma - DEL Records 2023", "Eslabon Armado",
     "Ella Baila Sola", "Eslabon Armado, Peso Pluma"),
    ("Danny Ocean - Fuera del mercado | OFFICIAL VIDEO", "Danny Ocean", "Fuera del mercado", "Danny Ocean"),
    ("Nadie- Tito Double P (Video Oficial)", "Tito Double P", "Nadie", "Tito Double P"),
    ("Grupo Frontera x Grupo Firme - EL AMOR DE SU VIDA", "Grupo Frontera", "EL AMOR DE SU VIDA",
     "Grupo Frontera, Grupo Firme"),
    ("Ana - Uno ft. Leo (Official Remix Video)", "AnaVEVO", "Uno (Remix)", "Ana, Leo"),
    ("Dueles (Video Oficial)", "SabrinaCarpenterVEVO", "Dueles", "Sabrina Carpenter"),
    ("(Video Oficial)", "Ana", "(Video Oficial)", "Ana"),
])
def test_separa_cancion_y_artista(raw: str, channel: str, title: str, artist: str) -> None:
    assert guess(raw, channel) == Guess(title, artist)


def answer(status: int, **body: object) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "www.youtube.com"
        assert req.url.params["url"] == f"https://www.youtube.com/watch?v={ID}"
        return httpx.Response(status, json=body)
    return httpx.MockTransport(handler)


def test_consulta() -> None:
    ok = answer(200, title="Ana - Uno (Video Oficial)", author_name="Ana")
    assert look_up(f"https://youtu.be/{ID}", transport=ok) == Guess("Uno", "Ana")
    for transport, message in ((answer(404), "no existe"), (answer(500), "no respondió bien"),
                               (answer(200, title=3), "no respondió bien")):
        with pytest.raises(LinkError, match=message):
            look_up(f"https://youtu.be/{ID}", transport=transport)

    def offline(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sin red")
    with pytest.raises(LinkError, match="internet"):
        look_up(f"https://youtu.be/{ID}", transport=httpx.MockTransport(offline))


def test_una_sola_cancion_se_lee_como_lista() -> None:
    tracks = read_list("1. 7 Años - En Vivo — Ana, Leo", "Mi lista").tracks
    assert [(t.title, t.artists) for t in tracks] == [("7 Años - En Vivo", ("Ana", "Leo"))]
