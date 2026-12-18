"""Título y artista a partir de un link de YouTube. Solo lee los datos públicos del video, no lo descarga."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx

from src.parser import normalize

OEMBED = "https://www.youtube.com/oembed"
HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"})
_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_NOISE = re.compile(r"\b(?:oficial|official|videos?|videoclip|audio|lyrics?|letras?|visuali[sz]er|visualizador|"
                    r"hd|hq|4k|mv|clip|remaster(?:ed|izado)?|estreno)\b", re.IGNORECASE)
_VERSION = re.compile(r"\bremix\b|\ben vivo\b|\blive\b", re.IGNORECASE)
_GROUP = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
_DASH = re.compile(r"\s+[-–—]+\s+|(?<=\w)[-–—]\s+|\s+[-–—]+$")
_BAR = re.compile(r"\s*(?:\||//)\s*")
_FEAT = re.compile(r"\s+(?:ft|feat|featuring)\b\.?\s+", re.IGNORECASE)
_PAIR = re.compile(r"\s+(?:y|&|e|and)\s+", re.IGNORECASE)
_CHANNEL_EXTRA = re.compile(r"\s*\b(?:oficial|official)\b\s*", re.IGNORECASE)


class LinkError(Exception):
    """El link no sirve; el texto se le muestra al usuario."""


@dataclass(frozen=True)
class Guess:
    title: str
    artist: str


def video_id(link: str) -> str:
    text = link.strip()
    try:
        url = urlsplit(text if "://" in text else f"https://{text}")
        host = url.hostname or ""
    except ValueError:
        host = ""
    if host in HOSTS:
        parts = url.path.strip("/").split("/")
        if parts[0] in ("shorts", "live", "embed") and len(parts) > 1:
            found = parts[1]
        else:
            found = parse_qs(url.query).get("v", [""])[0]
            if not found and "list" in parse_qs(url.query):
                raise LinkError("Ese link es de una lista completa. Abre una canción de la lista y pega su link.")
    elif host in ("youtu.be", "www.youtu.be"):
        found = url.path.strip("/").split("/")[0]
    else:
        raise LinkError("Ese no es un link de YouTube.")
    if not _ID.fullmatch(found):
        raise LinkError("El link está incompleto. Cópialo otra vez desde YouTube.")
    return found


def look_up(link: str, *, transport: httpx.BaseTransport | None = None) -> Guess:
    watch = f"https://www.youtube.com/watch?v={video_id(link)}"
    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            res = client.get(OEMBED, params={"format": "json", "url": watch})
    except httpx.HTTPError as exc:
        raise LinkError("No se pudo consultar YouTube. Revisa tu internet e inténtalo de nuevo.") from exc
    if res.status_code in (400, 401, 403, 404):
        raise LinkError("Ese video no existe, es privado o no permite leer su título. Escribe la canción a mano.")
    try:
        data: object = res.json() if res.status_code == 200 else None
    except ValueError:
        data = None
    title, channel = (data.get("title"), data.get("author_name")) if isinstance(data, dict) else (None, None)
    if not isinstance(title, str) or not isinstance(channel, str):
        raise LinkError("YouTube no respondió bien. Inténtalo de nuevo en un momento.")
    return guess(title, channel)


def _key(text: str) -> str:
    return re.sub(r"\W", "", normalize(text))


def _clean(text: str) -> str:
    """Quita "(Video Oficial)" y similares; conserva Remix, En Vivo y los demás paréntesis."""
    def group(m: re.Match[str]) -> str:
        inside = m.group(1) if m.group(1) is not None else m.group(2)
        if not _NOISE.search(inside):
            return m.group(0)
        version = _VERSION.search(inside)
        return f"({version.group(0)})" if version else " "
    return " ".join(_GROUP.sub(group, text).split()).strip(" -–—\"“”")


def _channel(name: str) -> str:
    name = name.removesuffix(" - Topic")
    if name.upper().endswith("VEVO"):
        name = re.sub(r"(?<=[^\W\d_A-Z])(?=[A-Z])", " ", name[:-4])
    return _CHANNEL_EXTRA.sub(" ", name).strip() or name


def _artists(text: str, channel: str) -> str:
    names = re.split(r"\s+[xX]\s+|\s*,\s*", _FEAT.sub(", ", text))
    out: list[str] = []
    for name in names:
        pair = _PAIR.split(name, maxsplit=1)  # "Eslabon Armado y Peso Pluma" sí se separa; "Mau y Ricky" no
        out += pair if len(pair) == 2 and _key(channel) in map(_key, pair) else [name]
    return ", ".join(n.strip() for n in out if n.strip())


def guess(raw: str, channel_name: str) -> Guess:
    """La mejor suposición; el usuario la revisa antes de descargar."""
    channel = _channel(channel_name)
    if channel_name.endswith(" - Topic"):  # canal automático: el título es solo la canción
        return Guess(_clean(raw) or raw.strip(), channel)
    # Un guion o una barra dentro de un paréntesis no separa la canción del artista.
    whole = _GROUP.sub(lambda m: _DASH.sub(", ", _BAR.sub(", ", m.group(0))), _clean(raw))
    bars = [b for b in map(_clean, _BAR.split(whole)) if b]
    text = next((b for b in bars if _DASH.search(b)), bars[0] if bars else raw.strip())
    parts = [p for p in map(_clean, _DASH.split(text)) if p and _NOISE.sub("", p).strip()]
    if len(parts) < 2:
        title, artist = (parts or [text])[0], channel
    else:
        who = _key(channel)

        def mentions(part: str) -> bool:
            key = _key(part)
            return bool(who and key) and (who in key or (len(key) > 3 and key in who))

        title, artist = parts[1], parts[0]
        if mentions(parts[1]) and not mentions(parts[0]):
            title, artist = artist, title
    title, *guests = _FEAT.split(title, maxsplit=1)
    for i, guest in enumerate(guests):  # "Uno ft. Leo (Remix)": la versión es de la canción
        for m in _GROUP.finditer(guest):
            if _VERSION.search(m.group(0)):
                title += f" {m.group(0)}"
        guests[i] = _GROUP.sub(" ", guest).strip()
    artist = _artists(", ".join([artist, *guests]), channel)
    return Guess(title.strip() or text, artist or channel)
