"""Genera slskd/data/slskd.yml a partir de .env (las credenciales viven solo en .env).

Uso:  .venv\\Scripts\\python tools\\make_slskd_config.py
"""

from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
OUT = ROOT / "slskd" / "data" / "slskd.yml"
REQUIRED = ("SLSKD_API_KEY", "SLSK_USERNAME", "SLSK_PASSWORD")


def read_env(path: Path) -> dict[str, str]:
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


def ensure_web_password(env: dict[str, str]) -> str:
    """Contraseña de la interfaz web local; se genera una vez y se guarda en .env."""
    if env.get("SLSKD_WEB_PASSWORD"):
        return env["SLSKD_WEB_PASSWORD"]
    pw = secrets.token_urlsafe(18)
    with ENV.open("a", encoding="utf-8") as fh:
        fh.write(f"SLSKD_WEB_USERNAME=admin\nSLSKD_WEB_PASSWORD={pw}\n")
    env["SLSKD_WEB_USERNAME"] = "admin"
    return pw


def q(value: str) -> str:
    """Cadena YAML entre comillas dobles (JSON es YAML válido); protege '#', ':' etc."""
    return json.dumps(value, ensure_ascii=False)


def main() -> int:
    if not ENV.is_file():
        print(f"Falta {ENV}. Copia .env.example a .env y complétalo.", file=sys.stderr)
        return 1
    env = read_env(ENV)
    missing = [k for k in REQUIRED if not env.get(k)]
    if missing:
        print(f"Faltan variables en .env: {', '.join(missing)}", file=sys.stderr)
        return 1
    web_pw = ensure_web_password(env)
    downloads = (ROOT / env.get("DOWNLOADS_DIR", "./downloads")).resolve()
    incomplete = (ROOT / "slskd" / "data" / "incomplete").resolve()
    downloads.mkdir(parents=True, exist_ok=True)
    incomplete.mkdir(parents=True, exist_ok=True)
    share_raw = env.get("SLSKD_SHARE_DIR", "").strip()
    share = Path(share_raw) if share_raw else None
    if share is not None and not share.is_dir():
        print(f"SLSKD_SHARE_DIR no existe o no es carpeta: {share}", file=sys.stderr)
        return 1
    shares_yml = f"  directories:\n    - {q(str(share))}\n" if share else "  directories: []\n"

    yml = f"""# GENERADO por tools/make_slskd_config.py a partir de .env. No editar a mano; no subir a Git.
flags:
  no_version_check: true
directories:
  downloads: {q(str(downloads))}
  incomplete: {q(str(incomplete))}
shares:
{shares_yml}transfers:
  upload:
    slots: 5
  download:
    slots: 10
    destination:
      exists: rename
web:
  port: 5030
  ip_address: 127.0.0.1
  https:
    disabled: true
  authentication:
    username: {q(env.get("SLSKD_WEB_USERNAME", "admin"))}
    password: {q(web_pw)}
    api_keys:
      descargador:
        key: {q(env["SLSKD_API_KEY"])}
        role: readwrite
        cidr: 127.0.0.1/32,::1/128
soulseek:
  username: {q(env["SLSK_USERNAME"])}
  password: {q(env["SLSK_PASSWORD"])}
  description: "slskd"
  listen_port: 50300
"""
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(yml, encoding="utf-8")
    print(f"Configuración escrita en {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
