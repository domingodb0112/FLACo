"""Carga de configuración desde .env (PLAN_DE_PRUEBAS.md TC-INF-007)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

MIN_SAFE_SEARCH_INTERVAL = 10.0  # por debajo de esto Soulseek puede banear temporalmente por flood


class ConfigError(Exception):
    """Configuración faltante o inválida; se detecta antes de cualquier llamada a slskd."""


@dataclass(frozen=True)
class Settings:
    slskd_url: str
    api_key: str
    downloads_dir: Path
    state_dir: Path
    library_dir: Path | None
    min_search_interval_sec: float
    output_dir: Path

    def __repr__(self) -> str:  # nunca mostrar la API key en logs/tracebacks
        return (
            f"Settings(slskd_url={self.slskd_url!r}, api_key='***', downloads_dir={self.downloads_dir!r}, "
            f"output_dir={self.output_dir!r}, "
            f"state_dir={self.state_dir!r}, library_dir={self.library_dir!r}, "
            f"min_search_interval_sec={self.min_search_interval_sec})"
        )


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _path(root: Path, raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (root / p).resolve()


def load_settings(env: Mapping[str, str], root: Path) -> Settings:
    missing = [k for k in ("SLSKD_API_KEY",) if not env.get(k, "").strip()]
    if missing:
        raise ConfigError(f"Faltan variables obligatorias en .env: {', '.join(missing)}")
    try:
        interval = float(env.get("MIN_SEARCH_INTERVAL_SEC", "15"))
    except ValueError as exc:
        raise ConfigError("MIN_SEARCH_INTERVAL_SEC debe ser un número") from exc
    if interval < MIN_SAFE_SEARCH_INTERVAL:
        raise ConfigError(
            f"MIN_SEARCH_INTERVAL_SEC={interval:g} es demasiado bajo; mínimo {MIN_SAFE_SEARCH_INTERVAL:g} s "
            "para no ser baneado por flood"
        )
    library_raw = env.get("LIBRARY_DIR", "").strip() or env.get("SLSKD_SHARE_DIR", "").strip()
    library = _path(root, library_raw) if library_raw else None
    if library is not None and not library.is_dir():
        raise ConfigError(f"LIBRARY_DIR no existe: {library}")
    return Settings(
        slskd_url=env.get("SLSKD_URL", "").strip() or "http://127.0.0.1:5030",
        api_key=env["SLSKD_API_KEY"].strip(),
        downloads_dir=_path(root, env.get("DOWNLOADS_DIR", "./downloads")),
        state_dir=_path(root, env.get("STATE_DIR", "./state")),
        library_dir=library,
        min_search_interval_sec=interval,
        output_dir=_path(root, env.get("OUTPUT_DIR", "./musica")),
    )
