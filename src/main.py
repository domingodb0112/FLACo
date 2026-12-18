"""Punto de entrada: python -m src.main lista1.txt [lista2.txt ...] [opciones]."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from src.audio_check import check_flac
from src.config import ConfigError, Settings, load_settings, read_env_file
from src.library import LOSSY_EXTENSIONS, LibraryIndex
from src.orchestrator import Orchestrator, OrchestratorConfig, SessionError, SlskdApi
from src.parser import PlaylistParseError, Track, parse_many
from src.query_builder import SearchPlan
from src.selector import SelectorConfig
from src.slskd_client import SlskdAuthError, SlskdClient, SlskdConnectionError
from src.state_store import StateCorruptedError, StateStore, TrackStatus

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("descarga")

ClientFactory = Callable[[Settings], SlskdApi]

EXIT_OK, EXIT_CONFIG, EXIT_SLSKD, EXIT_INTERRUPTED = 0, 2, 3, 130


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Descarga en FLAC desde Soulseek las canciones de tus listas .txt")
    p.add_argument("listas", nargs="+", type=Path, help="archivos .txt con las canciones")
    p.add_argument("--solo-flac", action="store_true",
                   help="no guardar MP3 ni FLAC inflados cuando no haya FLAC real (por defecto sí se guardan)")
    p.add_argument("--retry-missing", action="store_true", help="volver a buscar las que no se encontraron")
    p.add_argument("--limit", type=int, default=None, help="procesar como máximo N canciones")
    p.add_argument("--no-library", action="store_true", help="no revisar la biblioteca local antes de buscar")
    p.add_argument("--no-verify", action="store_true", help="no analizar el espectro de los FLAC descargados")
    p.add_argument("--paralelo", type=int, default=3, metavar="N",
                   help="descargas simultáneas (por defecto 3)")
    p.add_argument("--busquedas", type=int, default=2, metavar="N",
                   help="búsquedas activas a la vez (por defecto 2; cada inicio separado por el intervalo mínimo)")
    return p.parse_args(argv)


def _setup_logging(state_dir: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    file = logging.FileHandler(state_dir / "descarga.log", encoding="utf-8")
    file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [console, file]
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _default_client(settings: Settings) -> SlskdApi:
    return SlskdClient(settings.slskd_url, settings.api_key)


def main(argv: Sequence[str] | None = None, *, client_factory: ClientFactory = _default_client,
         root: Path = ROOT) -> int:
    args = _parse_args(argv)
    env_file = root / ".env"
    env = {**(read_env_file(env_file) if env_file.is_file() else {}), **os.environ}
    try:
        settings = load_settings(env, root)
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    for d in (settings.state_dir, settings.downloads_dir):
        d.mkdir(parents=True, exist_ok=True)
    _setup_logging(settings.state_dir)

    try:
        parsed = parse_many(args.listas)
        store = StateStore.open(settings.state_dir / "progress.json", clock=lambda: datetime.now(UTC))
    except (FileNotFoundError, PlaylistParseError, StateCorruptedError) as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    for w in parsed.warnings:
        log.warning("Línea ignorada %s:%d (%s): %s", Path(w.source_file).name, w.line_no, w.reason, w.line)
    log.info("%d canciones únicas (%d duplicadas omitidas)", len(parsed.tracks), parsed.duplicates_skipped)

    lookup = None
    if settings.library_dir is not None and not args.no_library:
        index = LibraryIndex.build(settings.library_dir)
        log.info("Biblioteca %s: %d FLAC indexados", settings.library_dir, len(index))
        lookup = index.find

    lossy_lookup = None
    if not args.no_library:
        roots = [r for r in (settings.library_dir, settings.output_dir) if r is not None and r.is_dir()]
        mp3_indexes = [LibraryIndex.build(r, extensions=LOSSY_EXTENSIONS) for r in roots]
        log.info("MP3 que ya tienes (solo se reemplazan por FLAC real): %d", sum(len(i) for i in mp3_indexes))

        def lossy_lookup(track: Track, plan: SearchPlan) -> Path | None:
            return next((p for i in mp3_indexes if (p := i.find_lossy(track, plan)) is not None), None)

    client = client_factory(settings)
    orch = Orchestrator(
        client=client,
        store=store,
        downloads_dir=settings.downloads_dir,
        output_dir=settings.output_dir,
        monotonic=time.monotonic,
        sleep=time.sleep,
        audio_checker=None if args.no_verify else check_flac,
        owned_lookup=lookup,
        lossy_lookup=lossy_lookup,
        config=OrchestratorConfig(
            min_search_interval_sec=settings.min_search_interval_sec,
            selector=SelectorConfig(strict_flac=True),
            best_effort=not args.solo_flac,
            parallel_downloads=max(1, args.paralelo),
            parallel_searches=max(1, args.busquedas),
        ),
    )
    code = EXIT_OK
    try:
        orch.run(parsed.tracks, retry_missing=args.retry_missing, limit=args.limit)
    except (SessionError, SlskdConnectionError, SlskdAuthError) as exc:
        log.error("Detenido: %s", exc)
        code = EXIT_SLSKD
    except KeyboardInterrupt:
        log.warning("Interrumpido. El avance quedó guardado; vuelve a ejecutar para continuar.")
        code = EXIT_INTERRUPTED
    finally:
        missing = settings.state_dir / "missing_flac.txt"
        store.write_missing_report(missing)
        low = settings.state_dir / "calidad_baja.txt"
        store.write_low_quality_report(low)
        close = getattr(client, "close", None)
        if callable(close):
            close()

    s = store.summary()
    log.info(
        "Resumen: %d descargadas, %d ya las tenías, %d sin FLAC, %d fallidas (se reintentan la próxima vez)",
        s[TrackStatus.DOWNLOADED], s[TrackStatus.ALREADY_OWNED], s[TrackStatus.MISSING_FLAC],
        s[TrackStatus.FAILED],
    )
    log.info("Calidad baja (MP3 o FLAC inflado, se mejoran con --retry-missing): %d -> %s",
             s[TrackStatus.LOW_QUALITY], low)
    log.info("Música: %s | Faltantes: %s", settings.output_dir, missing)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
