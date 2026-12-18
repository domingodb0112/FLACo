"""Filtrado estricto FLAC y ranking de candidatos (PLAN_DE_PRUEBAS.md §4.3).

Filosofía: es mejor marcar MISSING_FLAC que descargar la canción equivocada. Un archivo solo
es candidato si:
  * es .flac (o MP3 >= 320 kbps en modo fallback, y solo si no hubo ningún FLAC);
  * su nombre de archivo contiene el título y la ruta completa contiene al artista;
  * no es una versión no pedida (karaoke, remix, en vivo, sped up...);
  * su tamaño y metadatos son plausibles para una canción completa.

Orden: coincidencia exacta > slot libre > menor cola > mayor velocidad > CD antes que Hi-Res
> usuario > nombre (desempate determinista).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

from src.models import PeerResponse, RemoteFile
from src.parser import Track, normalize
from src.query_builder import ARTIST_ALIASES, STOPWORDS, SearchPlan

MIN_BYTES = 5_000_000
MAX_BYTES = 300_000_000
MP3_MIN_BYTES = 3_000_000
MIN_LENGTH_SEC = 30
VALID_BIT_DEPTHS = frozenset({16, 24, 32})
MIN_SAMPLE_RATE = 44_100

UNWANTED_VERSIONS = ("remix", "karaoke", "instrumental", "cover", "sped up", "slowed", "8d",
                     "live", "en vivo", "acapella", "a capella", "nightcore")
# Regrabaciones: se aceptan, pero solo se eligen si no hay versión original disponible.
REREC_PHRASES = ("taylor s version", "re recorded", "rerecorded", "re record", "regrabada",
                 "regrabacion", "nueva version")
REMIX_WORDS = ("remix",)
LIVE_WORDS = ("live", "en vivo")
NOISE_WORDS = frozenset({
    "feat", "ft", "featuring", "con", "vs", "x", "official", "oficial", "audio", "video",
    "lyric", "lyrics", "letra", "flac", "khz", "bit", "hz", "remaster", "remastered", "remasterizado",
    "version", "original", "explicit", "clean", "album", "single", "cd", "disc", "disco", "track",
    "bonus", "hq", "hd", "lossless", "hi", "res", "mix", "prod", "edit", "radio", "studio",
    "kbps", "digital", "media", "web",
})

_QUOTED_RE = re.compile(r"[\"“”]([^\"“”]*)[\"“”]")
_PARENS_RE = re.compile(r"\(([^()]*)\)")
_BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")


@dataclass(frozen=True)
class SelectorConfig:
    strict_flac: bool = True
    min_bytes: int = MIN_BYTES
    max_bytes: int = MAX_BYTES
    mp3_min_bytes: int = MP3_MIN_BYTES
    fallback_min_bitrate: int = 320  # modo "lo que haya": 128
    min_length_sec: int = MIN_LENGTH_SEC
    max_queue_length: int | None = None
    max_extra_words: int = 2  # hasta aquí siempre se acepta; más allá, solo en modo permisivo
    permissive_names: bool = True


@dataclass(frozen=True)
class Candidate:
    username: str
    file: RemoteFile
    has_free_upload_slot: bool
    queue_length: int
    upload_speed: int
    extra_words: int
    fallback_used: bool = False
    is_rerecording: bool = False  # p. ej. "(Taylor's Version)" sin haberla pedido: va al final

    @property
    def is_hires(self) -> bool:
        return (self.file.bit_depth or 16) > 16 or (self.file.sample_rate or MIN_SAMPLE_RATE) > 48_000

    def sort_key(self) -> tuple[bool, bool, int, bool, int, int, bool, str, str]:
        # En MP3 manda la calidad (320 > 256 > 192...); en FLAC bit_rate es None y no influye.
        bitrate_tier = min(self.file.bit_rate or 0, 320) // 64
        return (
            self.is_rerecording,
            self.extra_words > 0,
            -bitrate_tier,
            not self.has_free_upload_slot,
            self.queue_length,
            -self.upload_speed,
            self.is_hires,
            self.username,
            self.file.filename,
        )


# --- Coincidencia de texto --------------------------------------------------------


def _words(text: str) -> list[str]:
    return re.sub(r"[^0-9a-z]+", " ", normalize(text)).split()


def _has_phrase(words: list[str], phrase: str) -> bool:
    return f" {phrase} " in f" {' '.join(words)} "


def _matches(word: str, pool: Iterable[str]) -> bool:
    """Coincidencia por prefijo: 'don' (de Don't) casa con 'dont'; 'sone' con 'sone'."""
    return any(p.startswith(word) for p in pool)


def _content(words: list[str]) -> list[str]:
    kept = [w for w in words if w not in STOPWORDS]
    return kept or words


def _artist_groups(track: Track) -> list[list[str]]:
    groups: list[list[str]] = []
    for artist in track.artists:
        extras = _QUOTED_RE.findall(artist) + _PARENS_RE.findall(artist)
        base = _PARENS_RE.sub(" ", _QUOTED_RE.sub(" ", artist))
        for part in [*base.split(" & "), *extras]:
            alias = ARTIST_ALIASES.get(part.strip().casefold())
            for name in (part, alias) if alias else (part,):
                words = _content(_words(name))
                if words:
                    groups.append(words)
    return groups


def _artist_ok(groups: list[list[str]], path_words: list[str]) -> bool:
    for group in groups:
        needed = math.ceil(len(group) * 2 / 3)
        if sum(_matches(w, path_words) for w in group) >= needed:
            return True
    return False


def _title_words(core_title: str) -> list[str]:
    """Palabras del título que deben aparecer en el nombre del archivo.

    Si hay alguna palabra "de verdad" (> 2 letras), se ignoran letras sueltas que salen de
    contracciones ("Don't" -> "don", "t"), porque muchos archivos escriben "Dont".
    """
    words = _content(_words(core_title))
    if any(len(w) > 2 for w in words):
        words = [w for w in words if not (len(w) == 1 and w.isalpha())]
    return words


def _title_found(title_words: list[str], words: list[str]) -> bool:
    """Palabras largas casan por prefijo; las de 1-2 caracteres (3, M&M, 1+1) solo exactas.

    En títulos hechos solo de palabras cortas, el número de pista inicial no cuenta: así "3" no
    casa con "3 - La Capi.flac" pero sí con "07 - 3.flac" o "3.flac".
    """
    pool = words
    if title_words and all(len(w) <= 2 for w in title_words) and len(words) > 1 and words[0].isdigit():
        pool = words[1:]
    return all((w in pool) if len(w) <= 2 else _matches(w, pool) for w in title_words)


def _album_block(file: RemoteFile, groups: list[list[str]]) -> list[str]:
    """Palabras del nombre del álbum según la carpeta padre, sin (año), [etiquetas] ni artista."""
    parent = _BRACKETS_RE.sub(" ", file.parent)
    artist_words = {w for g in groups for w in g}
    return [
        w for w in _words(parent)
        if not any(c.isdigit() for c in w) and w not in NOISE_WORDS and w not in artist_words
    ]


def _remove_block(words: list[str], block: list[str]) -> list[str] | None:
    n = len(block)
    if n == 0:
        return None
    for i in range(len(words) - n + 1):
        if words[i : i + n] == block:
            return words[:i] + words[i + n :]
    return None


def _text_check(
    file: RemoteFile, track: Track, plan: SearchPlan, groups: list[list[str]]
) -> _TextMatch | None:
    """Palabras extra en el nombre y si el título va en orden; None si el archivo no corresponde."""
    stem = file.basename.rsplit(".", 1)[0]
    full_words = _words(stem)
    near_words = full_words + _words(file.parent)
    title_full = _words(track.title)
    title_words = _title_words(plan.core_title)

    # Si el nombre incluye el álbum (= carpeta padre), se descarta ese bloque, pero solo si el
    # título sigue apareciendo fuera de él: así "Amor" no casa con la canción "Amor Prohibido"
    # dentro del álbum "Amor Prohibido".
    base_words = full_words
    remainder = _remove_block(full_words, _album_block(file, groups))
    if remainder is not None and _title_found(title_words, remainder):
        base_words = remainder
    elif not _title_found(title_words, full_words):
        return None
    if not _artist_ok(groups, _words(file.filename)):
        return None

    allowed_versions = (REMIX_WORDS if plan.wants_remix else ()) + (LIVE_WORDS if plan.wants_live else ())
    for phrase in UNWANTED_VERSIONS:
        if phrase in allowed_versions or _has_phrase(title_full, phrase):
            continue
        if _has_phrase(near_words, phrase):
            return None
    if plan.wants_remix and not any(_has_phrase(base_words, p) for p in REMIX_WORDS):
        return None
    if plan.wants_live and not any(_has_phrase(near_words, p) for p in LIVE_WORDS):
        return None

    allowed = set(title_full) | {w for g in groups for w in g} | STOPWORDS | NOISE_WORDS
    # Palabras con dígitos (pistas, años, 16bit, 44.1kHz) nunca cuentan como extra.
    extras = [w for w in base_words if not any(c.isdigit() for c in w) and not _matches(w, allowed)]
    rerecording = any(
        _has_phrase(near_words, p) and not _has_phrase(title_full, p) for p in REREC_PHRASES
    )
    return _TextMatch(
        extra_words=len(extras),
        title_in_order=_in_order(_words(plan.core_title), full_words),
        is_rerecording=rerecording,
    )


@dataclass(frozen=True)
class _TextMatch:
    extra_words: int
    title_in_order: bool
    is_rerecording: bool = False


def _in_order(seq: list[str], words: list[str]) -> bool:
    """El título aparece como frase contigua (por prefijo) dentro del nombre."""
    n = len(seq)
    return any(
        all(words[i + j].startswith(seq[j]) for j in range(n)) for i in range(len(words) - n + 1)
    )


def _name_acceptable(match: _TextMatch, plan: SearchPlan, config: SelectorConfig) -> bool:
    if match.extra_words <= config.max_extra_words:
        return True
    # Modo permisivo: se aceptan nombres con mucho texto extra (álbum, ediciones, etc.) si el
    # título completo aparece en orden y no es de una sola palabra (con "Amor" o "TQM" cualquier
    # otra canción del mismo artista podría colarse).
    return (
        config.permissive_names
        and match.title_in_order
        and len(_content(_words(plan.core_title))) >= 2
    )


# --- Filtros técnicos -------------------------------------------------------------


def _metadata_ok(file: RemoteFile, config: SelectorConfig) -> bool:
    if file.bit_depth is not None and file.bit_depth not in VALID_BIT_DEPTHS:
        return False
    if file.sample_rate is not None and file.sample_rate < MIN_SAMPLE_RATE:
        return False
    return file.length is None or file.length >= config.min_length_sec


def _format_ok(file: RemoteFile, config: SelectorConfig, *, fallback: bool) -> bool:
    if file.is_locked or file.size > config.max_bytes:
        return False
    if not fallback:
        return file.extension == "flac" and file.size >= config.min_bytes
    if file.extension != "mp3" or file.size < config.mp3_min_bytes:
        return False
    if file.bit_rate is None:  # bitrate desconocido: solo en modo "lo que haya"
        return config.fallback_min_bitrate < 320
    return file.bit_rate >= config.fallback_min_bitrate


def _peer_ok(peer: PeerResponse, config: SelectorConfig) -> bool:
    if peer.queue_length < 0 or peer.upload_speed < 0:
        return False
    return config.max_queue_length is None or peer.queue_length <= config.max_queue_length


def _collect(
    responses: Iterable[PeerResponse], track: Track, plan: SearchPlan, config: SelectorConfig,
    *, fallback: bool,
) -> list[Candidate]:
    groups = _artist_groups(track)
    out: list[Candidate] = []
    for peer in responses:
        if not _peer_ok(peer, config):
            continue
        for file in peer.files:
            if not _format_ok(file, config, fallback=fallback) or not _metadata_ok(file, config):
                continue
            match = _text_check(file, track, plan, groups)
            if match is None or not _name_acceptable(match, plan, config):
                continue
            out.append(Candidate(
                username=peer.username,
                file=file,
                has_free_upload_slot=peer.has_free_upload_slot,
                queue_length=peer.queue_length,
                upload_speed=peer.upload_speed,
                extra_words=match.extra_words,
                is_rerecording=match.is_rerecording,
                fallback_used=fallback,
            ))
    return out


def select_candidates(
    responses: Iterable[PeerResponse], track: Track, plan: SearchPlan, config: SelectorConfig
) -> tuple[Candidate, ...]:
    """Candidatos válidos ordenados del mejor al peor; () si no hay ninguno aceptable."""
    responses = tuple(responses)
    found = _collect(responses, track, plan, config, fallback=False)
    if not found and not config.strict_flac:
        found = _collect(responses, track, plan, config, fallback=True)
    return tuple(sorted(found, key=Candidate.sort_key))


def select_lossy(
    responses: Iterable[PeerResponse], track: Track, plan: SearchPlan, config: SelectorConfig
) -> tuple[Candidate, ...]:
    """Último recurso: MP3 de la canción correcta, del mayor bitrate al menor."""
    found = _collect(tuple(responses), track, plan, config, fallback=True)
    return tuple(sorted(found, key=Candidate.sort_key))
