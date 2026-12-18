"""Construcción de búsquedas Soulseek a partir de un Track (PLAN_DE_PRUEBAS.md §4.2).

Soulseek hace AND de todas las palabras contra la ruta completa del archivo, así que menos
palabras = más resultados. Por eso:
  * se usa solo el artista principal (y solo la primera parte de "A & B");
  * se quitan los paréntesis de ruido, salvo Remix / En Vivo, que cambian la versión;
  * Pass 1 conserva acentos, Pass 2 los quita, Pass 3 además quita stopwords del título.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from src.parser import Track

MAX_QUERY_LEN = 200

ARTIST_ALIASES: dict[str, str] = {"p!nk": "Pink"}
STOPWORDS = frozenset({"el", "la", "los", "las", "de", "del", "y", "e", "a", "en", "un", "una",
                       "the", "of", "and"})

_PARENS_RE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
_QUOTED_RE = re.compile(r"[\"“”][^\"“”]*[\"“”]")
# Contracciones inglesas ('s, 't, 're, 'll, 've, 'd, 'm): se quitan para no dejar letras sueltas.
_CONTRACTION_RE = re.compile(r"(?<=\w)'(?:s|t|re|ll|ve|d|m)\b", re.IGNORECASE)
_NON_TOKEN_RE = re.compile(r"[^\w\s+\-]|_")
_LOOSE_SIGN_RE = re.compile(r"(?<![^\W_])[+\-]|[+\-](?![^\W_])")
_REMIX_RE = re.compile(r"\bremix\b", re.IGNORECASE)
_LIVE_RE = re.compile(r"\ben vivo\b|\blive\b", re.IGNORECASE)


@dataclass(frozen=True)
class SearchPlan:
    passes: tuple[str, ...]
    core_title: str
    artist_query: str
    wants_remix: bool
    wants_live: bool
    # Respaldos si los pases normales no dan candidatos. Visto en vivo: "Fuerza Regida Sabor Fresa"
    # devuelve 0 resultados aunque "Fuerza Regida" sola trae 73 archivos de Sabor Fresa. El selector
    # sigue exigiendo título y artista en la ruta, así que buscar más amplio es seguro.
    fallback_passes: tuple[str, ...] = ()


def fold(text: str) -> str:
    """Quita diacríticos conservando mayúsculas (Ñ→N, é→e)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if not unicodedata.combining(c)))


def tokens(text: str) -> list[str]:
    """Palabras buscables: sin signos, conservando '+' y '-' internos (1+1, 7-3, R-15)."""
    cleaned = _CONTRACTION_RE.sub("", text.replace("’", "'"))
    cleaned = _NON_TOKEN_RE.sub(" ", cleaned)
    cleaned = _LOOSE_SIGN_RE.sub(" ", cleaned)
    return cleaned.split()


def _strip_parens(text: str) -> tuple[str, list[str]]:
    groups = [m.group(1) if m.group(1) is not None else m.group(2) for m in _PARENS_RE.finditer(text)]
    return " ".join(_PARENS_RE.sub(" ", text).split()), groups


_ARTIST_SPLIT_RE = re.compile(r"\s+(?:&|x|X)\s+")  # "Zion & Lennox", "Emi Blue x Dani Flow"


def _artist_tokens(track: Track) -> list[str]:
    primary = track.primary_artist.strip()
    alias = ARTIST_ALIASES.get(primary.casefold())
    if alias:
        return tokens(alias)
    primary = _QUOTED_RE.sub(" ", primary)
    primary, _ = _strip_parens(primary)
    primary = _ARTIST_SPLIT_RE.split(primary)[0].replace("/", " ")
    return tokens(primary)


def _join_truncated(words: list[str]) -> str:
    out = ""
    for w in words:
        candidate = f"{out} {w}" if out else w
        if len(candidate) > MAX_QUERY_LEN:
            break
        out = candidate
    return out


def build_queries(track: Track) -> SearchPlan:
    # Precondición: Track ya garantiza título y al menos un artista no vacíos (ver Track.__post_init__).
    core, groups = _strip_parens(track.title)
    wants_remix = any(_REMIX_RE.search(g) for g in groups)
    wants_live = any(_LIVE_RE.search(g) for g in groups)
    version = (["Remix"] if wants_remix else []) + (["En", "Vivo"] if wants_live else [])

    title_toks = tokens(core.replace("/", " "))
    if not title_toks:
        raise ValueError(f"Título sin palabras buscables: {track.title!r}")
    artist_toks = _artist_tokens(track)
    if not artist_toks:
        raise ValueError(f"Artista sin palabras buscables: {track.primary_artist!r}")

    first_segment = tokens(core.split("/")[0]) or title_toks
    reduced = [w for w in first_segment if fold(w).casefold() not in STOPWORDS]
    if len(reduced) < 2:  # un título de 1 palabra corta tras quitar stopwords es demasiado ambiguo
        reduced = first_segment

    candidates = [
        _join_truncated(artist_toks + title_toks + version),
        fold(_join_truncated(artist_toks + title_toks + version)),
        fold(_join_truncated(artist_toks + reduced + version)),
    ]
    passes = tuple(dict.fromkeys(candidates))

    fallbacks: list[str] = []
    # Soulseek bloquea frases como "lady gaga" (0 peers), pero "Gaga Abracadabra" sí llega:
    # apellido del artista principal + título. El selector igual verifica el artista completo.
    primary_toks = [fold(w) for w in artist_toks]
    if len(primary_toks) >= 2 and len(primary_toks[-1]) >= 3:
        fallbacks.append(fold(_join_truncated([primary_toks[-1], *title_toks, *version])))
    content_words = [w for w in title_toks if fold(w).casefold() not in STOPWORDS]
    # "TQM" o "Amor" solos traerían miles de canciones ajenas; "M M" ni siquiera lo acepta slskd (HTTP 400).
    if len(content_words) >= 2 and any(len(w) >= 3 for w in content_words):
        fallbacks.append(fold(_join_truncated(title_toks + version)))
    fallbacks.append(fold(" ".join(artist_toks)))
    fallback_passes = tuple(q for q in dict.fromkeys(fallbacks) if q not in passes)

    return SearchPlan(
        passes=passes,
        fallback_passes=fallback_passes,
        core_title=core,
        artist_query=" ".join(artist_toks),
        wants_remix=wants_remix,
        wants_live=wants_live,
    )
