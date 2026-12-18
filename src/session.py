"""Sesión de Soulseek de la app: enciende slskd, inicia sesión y guarda la cuenta cifrada.

La contraseña solo existe en memoria y en las variables de entorno de slskd; en disco se guarda
cifrada con DPAPI, si el usuario confía en la PC y el inicio de sesión fue correcto.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from src import winsec
from src.slskd_client import ServerStatus, SlskdAuthError, SlskdClient, SlskdError

log = logging.getLogger(__name__)

LOGIN_TIMEOUT = 60.0
DEFAULT_LISTEN_PORT = 50300
_CREATE_NO_WINDOW = 0x08000000
_OTHER_CLIENTS = ("soulseek", "nicotine", "slskd")
_BAD_LOGIN = "invalid username or password"
_OTHER_LOGIN = "another client logged in"

MSG_BAD_LOGIN = "Usuario o contraseña incorrectos. Si es una cuenta nueva, ese usuario ya está ocupado."
MSG_OTHER_LOGIN = "Tu cuenta se abrió en otro programa. Ciérralo y vuelve a entrar."
MSG_OTHER_CLIENT = "Cierra {name} y vuelve a intentarlo: Soulseek solo permite una sesión por cuenta."
MSG_TIMEOUT = "No se pudo conectar con Soulseek. Revisa tu internet e inténtalo de nuevo."
MSG_CRASH = "slskd se cerró al iniciar. Reinstala FLACo o revisa si tu antivirus lo bloqueó."
MSG_OFFLINE = "Se perdió la conexión. Reintentando."


class LoginError(Exception):
    """No se pudo iniciar sesión; el mensaje se muestra tal cual en la app."""


class StatusClient(Protocol):
    def application(self) -> ServerStatus: ...
    def close(self) -> None: ...


class ServerProcess(Protocol):
    def lines(self) -> Iterable[str]: ...
    def running(self) -> bool: ...
    def stop(self) -> None: ...


@dataclass(frozen=True)
class Account:
    username: str
    password: str

    def __repr__(self) -> str:
        return f"Account(username={self.username!r}, password='***')"


@dataclass(frozen=True)
class Status:
    connected: bool
    username: str | None
    message: str | None


class SlskdProcess:
    def __init__(self, exe: Path, data_dir: Path, env: Mapping[str, str]) -> None:
        self._proc = subprocess.Popen(
            [str(exe), "--app-dir", str(data_dir)], env=dict(env), cwd=data_dir,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", creationflags=_CREATE_NO_WINDOW,
        )
        try:
            self._job = winsec.kill_with_parent(int(self._proc._handle))  # type: ignore[attr-defined]
        except OSError:
            self._proc.kill()
            raise

    def lines(self) -> Iterable[str]:
        assert self._proc.stdout is not None
        return self._proc.stdout

    def running(self) -> bool:
        return self._proc.poll() is None

    def stop(self) -> None:
        if self._job:
            self._proc.kill()
            self._proc.wait(10)
            winsec.close_handle(self._job)
            self._job = 0


def running_clients() -> tuple[str, ...]:
    """Programas abiertos que usarían la misma sesión de Soulseek."""
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace",
                         creationflags=_CREATE_NO_WINDOW, timeout=20, check=False).stdout
    names = {line.split('","')[0].strip('"') for line in out.splitlines() if line.startswith('"')}
    return tuple(sorted(n for n in names if n.casefold().startswith(_OTHER_CLIENTS)))


def free_port(preferred: int = 0, host: str = "127.0.0.1") -> int:
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind((host, port))
            except OSError:
                continue
            return int(s.getsockname()[1])
    raise OSError("no hay puertos libres")


def valid_username(username: str) -> str:
    name = username.strip()
    if not name or len(name) > 30 or not name.isascii() or not name.isprintable():
        raise LoginError("El usuario admite hasta 30 letras, números o símbolos, sin acentos ni ñ.")
    return name


def validate(username: str, password: str) -> Account:
    if not username.strip() or not password:
        raise LoginError("Escribe tu usuario y tu contraseña.")
    name = valid_username(username)
    if "\0" in password:
        raise LoginError("La contraseña tiene un carácter no válido.")
    return Account(name, password)


class AccountStore:
    """Cuenta (cifrada) y carpetas elegidas, en la carpeta de datos de la app."""

    def __init__(self, data_dir: Path, *, protect: Callable[[str], bytes] = winsec.protect,
                 unprotect: Callable[[bytes], str] = winsec.unprotect) -> None:
        self._path = data_dir / "cuenta.json"
        self._folders = data_dir / "carpetas.json"
        self._friends = data_dir / "amigos.json"
        self._protect, self._unprotect = protect, unprotect

    @staticmethod
    def _read(path: Path) -> dict[str, str]:
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in raw.items() if isinstance(v, str)} if isinstance(raw, dict) else {}

    @staticmethod
    def _write(path: Path, data: Mapping[str, str]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def load(self) -> Account | None:
        raw = self._read(self._path)
        try:
            return Account(raw["usuario"], self._unprotect(base64.b64decode(raw["clave"])))
        except (KeyError, ValueError, OSError):  # sin cuenta, dañada o copiada de otra PC
            return None

    def save(self, account: Account) -> None:
        key = base64.b64encode(self._protect(account.password)).decode("ascii")
        self._write(self._path, {"usuario": account.username, "clave": key})

    def forget(self) -> None:
        self._path.unlink(missing_ok=True)

    def friends(self) -> tuple[str, ...]:
        return tuple(f for f in self._read(self._friends).get("amigos", "").split("\n") if f)

    def set_friends(self, friends: Iterable[str]) -> None:
        self._write(self._friends, {"amigos": "\n".join(dict.fromkeys(friends))})

    def folder(self, name: str) -> Path | None:
        value = self._read(self._folders).get(name)
        return Path(value) if value else None

    def set_folder(self, name: str, path: Path | None) -> None:
        data = self._read(self._folders)
        data.pop(name, None)
        if path is not None:
            data[name] = str(path)
        self._write(self._folders, data)


def upload_rules(friends: tuple[str, ...]) -> str:
    """slskd.yml (sin datos secretos): quien no comparte nada cae en 'leechers', con 30 archivos al
    día; los amigos van en un grupo propio, con prioridad y sin esos límites."""
    if not friends:
        return "# Generado por FLACo. Agrega amigos desde la app.\n"
    limit = "files: 1000000, megabytes: 100000000"
    members = "".join(f"          - {json.dumps(f)}\n" for f in friends)
    return f"""# Generado por FLACo; se reescribe al cambiar la lista de amigos.
transfers:
  groups:
    user_defined:
      amigos:
        upload:
          priority: 1
          strategy: roundrobin
          slots: 10
          limits:
            queued: {{{limit}}}
            daily: {{{limit}, failures: 1000000}}
            weekly: {{{limit}, failures: 1000000}}
        members:
{members}"""


ProcessFactory = Callable[[Path, Path, Mapping[str, str]], ServerProcess]
ClientFactory = Callable[[str, str], StatusClient]


def _client(url: str, key: str) -> StatusClient:
    return SlskdClient(url, key, timeout=5.0, max_retries=0)


class Session:
    def __init__(self, *, exe: Path, data_dir: Path, store: AccountStore,
                 process_factory: ProcessFactory = SlskdProcess, client_factory: ClientFactory = _client,
                 other_clients: Callable[[], tuple[str, ...]] = running_clients,
                 monotonic: Callable[[], float] = time.monotonic, poll_interval: float = 0.5) -> None:
        self._exe, self._data_dir, self._store = exe, data_dir, store
        self._process_factory, self._client_factory = process_factory, client_factory
        self._other_clients, self._monotonic, self._poll = other_clients, monotonic, poll_interval
        self._lock = threading.RLock()
        self._process: ServerProcess | None = None
        self._api: StatusClient | None = None
        self._account: Account | None = None
        self._remember = False
        self._endpoint: tuple[str, str] | None = None
        self._problem: str | None = None
        self._signal = threading.Event()

    def login(self, username: str, password: str, *, remember: bool) -> str:
        """Conecta y devuelve el usuario; LoginError si no se pudo.

        Al funcionar, guarda la cuenta si ``remember``; si no, borra la que hubiera guardada.
        """
        account = validate(username, password)
        with self._lock:
            self._start(account)
            try:
                self._wait_login()
            except LoginError:
                self.stop()
                raise
            self._account = account
            self._remember = remember
            if remember:
                self._store.save(account)
            else:
                self._store.forget()
            return account.username

    def login_saved(self) -> str | None:
        account = self._store.load()
        return self.login(account.username, account.password, remember=True) if account else None

    def restart(self) -> None:
        """Aplica cambios de carpetas; no hace nada si no hay sesión."""
        with self._lock:
            if self._account:
                self.login(self._account.username, self._account.password, remember=self._remember)

    def logout(self) -> None:
        with self._lock:
            self.stop()
            self._store.forget()

    def stop(self) -> None:
        with self._lock:
            process, api = self._process, self._api
            self._process = self._api = self._account = None
            if api is not None:
                api.close()
            if process is not None:
                process.stop()

    def endpoint(self) -> tuple[str, str] | None:
        """(url, clave) de slskd si hay sesión iniciada; no espera a un inicio de sesión en curso."""
        return self._endpoint if self._account is not None else None

    def apply_friends(self) -> None:
        """slskd vigila su configuración: el cambio se aplica sin cortar las transferencias."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        (self._data_dir / "slskd.yml").write_text(upload_rules(self._store.friends()), encoding="utf-8")

    def status(self) -> Status:
        with self._lock:
            if self._account is None or self._api is None or self._process is None:
                return Status(False, None, None)
            name = self._account.username
            if not self._process.running():
                return Status(False, name, MSG_CRASH)
            if self._problem:
                return Status(False, name, self._problem)
            try:
                ok = self._api.application().is_logged_in
            except SlskdError:
                ok = False
            return Status(ok, name, None if ok else MSG_OFFLINE)

    def _environment(self, account: Account, port: int, key: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SLSKD_")}
        downloads, incomplete = self._data_dir / "descargas", self._data_dir / "incompletas"
        for d in (downloads, incomplete):
            d.mkdir(parents=True, exist_ok=True)
        env.update({
            "SLSKD_NO_VERSION_CHECK": "true", "SLSKD_NO_LOGO": "true",
            "SLSKD_HTTP_PORT": str(port), "SLSKD_HTTP_IP_ADDRESS": "127.0.0.1", "SLSKD_NO_HTTPS": "true",
            "SLSKD_USERNAME": "flaco", "SLSKD_PASSWORD": secrets.token_urlsafe(32), "SLSKD_API_KEY": key,
            "SLSKD_DOWNLOADS_DIR": str(downloads), "SLSKD_INCOMPLETE_DIR": str(incomplete),
            "SLSKD_SLSK_USERNAME": account.username, "SLSKD_SLSK_PASSWORD": account.password,
            "SLSKD_SLSK_DESCRIPTION": "FLACo",
            "SLSKD_SLSK_LISTEN_PORT": str(free_port(DEFAULT_LISTEN_PORT, "0.0.0.0")),
        })
        share = self._store.folder("compartir")
        if share is not None and share.is_dir():
            env["SLSKD_SHARED_DIR"] = str(share)
        return env

    def _start(self, account: Account) -> None:
        self.stop()
        if not self._exe.is_file():
            raise LoginError(MSG_CRASH)
        others = self._other_clients()
        if others:
            raise LoginError(MSG_OTHER_CLIENT.format(name=others[0].removesuffix(".exe")))
        self.apply_friends()
        port, key = free_port(), secrets.token_urlsafe(32)
        self._problem, self._signal = None, threading.Event()
        try:
            self._process = self._process_factory(self._exe, self._data_dir, self._environment(account, port, key))
        except OSError as exc:
            log.error("slskd no arrancó: %s", exc)
            raise LoginError(MSG_CRASH) from exc
        self._endpoint = (f"http://127.0.0.1:{port}", key)
        self._api = self._client_factory(*self._endpoint)
        threading.Thread(target=self._read, args=(self._process, self._signal), daemon=True).start()

    def _read(self, process: ServerProcess, signal: threading.Event) -> None:
        """Vacía la salida de slskd (si no, se bloquearía) y detecta los rechazos de sesión."""
        for line in process.lines():
            low = line.casefold()
            message = MSG_BAD_LOGIN if _BAD_LOGIN in low else MSG_OTHER_LOGIN if _OTHER_LOGIN in low else None
            if message and process is self._process:
                self._problem = message
                signal.set()
        signal.set()

    def _wait_login(self) -> None:
        assert self._process is not None and self._api is not None
        deadline = self._monotonic() + LOGIN_TIMEOUT
        while self._monotonic() < deadline:
            if self._problem:
                raise LoginError(self._problem)
            if not self._process.running():
                raise LoginError(MSG_CRASH)
            try:
                if self._api.application().is_logged_in:
                    return
            except SlskdAuthError as exc:
                raise LoginError(MSG_CRASH) from exc
            except SlskdError:
                pass  # todavía está arrancando
            self._signal.wait(self._poll)
        raise LoginError(MSG_TIMEOUT)
