"""Cliente HTTP para la API REST de slskd /api/v0 (PLAN_DE_PRUEBAS.md §4.4).

Contrato observado en vivo (slskd 0.26.2):
  * POST /searches -> 200 con el objeto búsqueda; el id lo genera el cliente.
  * GET /searches/{id} -> isComplete=true y state "Completed, TimedOut" es el fin NORMAL.
  * GET /searches/{id}/responses -> lista de peers; "extension" puede venir vacío y los
    archivos bloqueados llegan aparte en "lockedFiles".
  * GET /transfers/downloads/{user} -> 404 si no hay transferencias con ese usuario.

Errores: 401/403 no se reintentan; conexión, timeouts y 5xx se reintentan con backoff
exponencial acotado. Ningún mensaje de error incluye la API key ni el cuerpo de la respuesta.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import cast
from urllib.parse import quote

import httpx

from src.models import PeerResponse, RemoteFile

log = logging.getLogger(__name__)

JsonObj = dict[str, object]


class SlskdError(Exception):
    """Error genérico de slskd."""


class SlskdAuthError(SlskdError):
    """API key inválida (401/403)."""


class SlskdConnectionError(SlskdError):
    """slskd apagado o inalcanzable."""


class SlskdTimeoutError(SlskdError):
    """slskd no respondió a tiempo."""


class SlskdNotFoundError(SlskdError):
    """El recurso (búsqueda, transferencia) no existe."""


class SlskdProtocolError(SlskdError):
    """Respuesta con JSON inválido o con una estructura inesperada."""


class SlskdEnqueueError(SlskdError):
    """slskd rechazó encolar la descarga."""


class TransferState(StrEnum):
    REQUESTED = "REQUESTED"
    INITIALIZING = "INITIALIZING"
    QUEUED = "QUEUED"
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    ERRORED = "ERRORED"
    REJECTED = "REJECTED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset({TransferState.SUCCEEDED, TransferState.ERRORED, TransferState.REJECTED,
                       TransferState.TIMED_OUT, TransferState.CANCELLED, TransferState.FAILED})

_STATE_MAP: dict[str, TransferState] = {
    "requested": TransferState.REQUESTED,
    "initializing": TransferState.INITIALIZING,
    "queued": TransferState.QUEUED,
    "inprogress": TransferState.IN_PROGRESS,
    "succeeded": TransferState.SUCCEEDED,
    "errored": TransferState.ERRORED,
    "rejected": TransferState.REJECTED,
    "timedout": TransferState.TIMED_OUT,
    "cancelled": TransferState.CANCELLED,
    "failed": TransferState.FAILED,
}


def map_transfer_state(raw: str) -> TransferState:
    """'Completed, Succeeded' -> SUCCEEDED; 'Queued, Remotely' -> QUEUED; desconocido -> UNKNOWN."""
    parts = [p.strip().casefold() for p in raw.split(",") if p.strip()]
    for part in reversed(parts):  # el detalle va al final ("Completed, Rejected")
        if part in _STATE_MAP:
            return _STATE_MAP[part]
    return TransferState.UNKNOWN


@dataclass(frozen=True)
class ServerStatus:
    is_logged_in: bool
    state: str


@dataclass(frozen=True)
class SearchStatus:
    id: str
    state: str
    is_complete: bool
    response_count: int
    file_count: int


@dataclass(frozen=True)
class Transfer:
    id: str
    username: str
    filename: str
    state: TransferState
    raw_state: str
    size: int
    bytes_transferred: int
    error: str = ""


# --- Validación de JSON -----------------------------------------------------------


def _obj(value: object, what: str) -> JsonObj:
    if not isinstance(value, dict):
        raise SlskdProtocolError(f"{what}: se esperaba un objeto JSON")
    return cast(JsonObj, value)


def _list(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise SlskdProtocolError(f"{what}: se esperaba una lista JSON")
    return cast(list[object], value)


def _str(obj: JsonObj, key: str, what: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise SlskdProtocolError(f"{what}: campo {key!r} inválido")
    return value


def _int(obj: JsonObj, key: str, what: str, default: int | None = None) -> int:
    value = obj.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SlskdProtocolError(f"{what}: campo {key!r} inválido")
    return value


def _bool(obj: JsonObj, key: str, what: str) -> bool:
    value = obj.get(key)
    if not isinstance(value, bool):
        raise SlskdProtocolError(f"{what}: campo {key!r} inválido")
    return value


def _opt_int(obj: JsonObj, key: str) -> int | None:
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SlskdProtocolError(f"campo {key!r} inválido")
    return value


def _parse_file(raw: object, *, locked: bool) -> RemoteFile | None:
    """Un archivo corrupto de un peer se omite (y se registra) sin romper el resto."""
    try:
        obj = _obj(raw, "archivo")
        return RemoteFile(
            filename=_str(obj, "filename", "archivo"),
            size=_int(obj, "size", "archivo"),
            bit_depth=_opt_int(obj, "bitDepth"),
            sample_rate=_opt_int(obj, "sampleRate"),
            length=_opt_int(obj, "length"),
            bit_rate=_opt_int(obj, "bitRate"),
            is_locked=locked or obj.get("isLocked") is True,
        )
    except SlskdProtocolError as exc:
        log.debug("Archivo omitido por datos inválidos: %s", exc)
        return None


def _parse_peer(raw: object) -> PeerResponse:
    obj = _obj(raw, "respuesta de peer")
    files: list[RemoteFile] = []
    for key, locked in (("files", False), ("lockedFiles", True)):
        for item in _list(obj.get(key, []), f"peer.{key}"):
            parsed = _parse_file(item, locked=locked)
            if parsed is not None:
                files.append(parsed)
    return PeerResponse(
        username=_str(obj, "username", "peer"),
        has_free_upload_slot=_bool(obj, "hasFreeUploadSlot", "peer"),
        queue_length=_int(obj, "queueLength", "peer", 0),
        upload_speed=_int(obj, "uploadSpeed", "peer", 0),
        files=tuple(files),
    )


def _parse_transfers(raw_user: object) -> tuple[Transfer, ...]:
    out: list[Transfer] = []
    for d in _list(_obj(raw_user, "transferencias").get("directories", []), "transferencias.directories"):
        for raw in _list(_obj(d, "directorio").get("files", []), "directorio.files"):
            f = _obj(raw, "transferencia")
            raw_state = _str(f, "state", "transferencia")
            error = f.get("exception")
            out.append(Transfer(
                id=_str(f, "id", "transferencia"),
                username=_str(f, "username", "transferencia"),
                filename=_str(f, "filename", "transferencia"),
                state=map_transfer_state(raw_state),
                raw_state=raw_state,
                size=_int(f, "size", "transferencia", 0),
                bytes_transferred=_int(f, "bytesTransferred", "transferencia", 0),
                error=error if isinstance(error, str) else "",
            ))
    return tuple(out)


# --- Cliente ----------------------------------------------------------------------


class SlskdClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        sleep: Callable[[float], None] | None = None,
    ) -> None:


        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v0",
            headers={"X-API-Key": api_key},
            timeout=timeout,
            transport=transport,
        )
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._sleep = sleep or time.sleep

    def __repr__(self) -> str:
        return f"SlskdClient(base_url={str(self._http.base_url)!r})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SlskdClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, *, json_body: object = None,
                 params: dict[str, str] | None = None, retry_server_errors: bool = True,
                 timeout: float | None = None) -> httpx.Response:
        what = f"{method} {path}"
        attempt = 0
        while True:
            try:
                resp = self._http.request(method, path, json=json_body, params=params,
                                          timeout=self._http.timeout if timeout is None else timeout)
            except httpx.TimeoutException as exc:
                error: SlskdError = SlskdTimeoutError(f"{what}: slskd no respondió a tiempo")
                cause: Exception = exc
            except httpx.TransportError as exc:
                error = SlskdConnectionError(f"{what}: no se pudo conectar con slskd ¿está encendido?")
                cause = exc
            else:
                if resp.status_code in (401, 403):
                    raise SlskdAuthError(f"{what}: API key rechazada (HTTP {resp.status_code})")
                if resp.status_code == 404:
                    raise SlskdNotFoundError(f"{what}: no encontrado (HTTP 404)")
                if resp.status_code < 400:
                    return resp
                if resp.status_code < 500:
                    raise SlskdError(f"{what}: petición rechazada (HTTP {resp.status_code})")
                error = SlskdError(f"{what}: error del servidor (HTTP {resp.status_code})")
                cause = RuntimeError(f"HTTP {resp.status_code}")
                if not retry_server_errors:
                    raise error from cause
            if attempt >= self._max_retries:
                raise error from cause
            delay = self._backoff_base * (2**attempt)
            log.warning("%s; reintento %d/%d en %.1fs", error, attempt + 1, self._max_retries, delay)
            self._sleep(delay)
            attempt += 1

    @staticmethod
    def _json(resp: httpx.Response, what: str) -> object:
        try:
            return cast(object, resp.json())
        except ValueError as exc:
            raise SlskdProtocolError(f"{what}: JSON inválido o truncado") from exc

    # --- Endpoints ---

    def application(self) -> ServerStatus:
        data = _obj(self._json(self._request("GET", "/application"), "application"), "application")
        server = _obj(data.get("server"), "application.server")
        return ServerStatus(
            is_logged_in=_bool(server, "isLoggedIn", "server"),
            state=_str(server, "state", "server"),
        )

    def start_search(self, text: str) -> str:
        search_id = str(uuid.uuid4())
        resp = self._request("POST", "/searches", json_body={"id": search_id, "searchText": text})
        data = _obj(self._json(resp, "searches"), "búsqueda")
        returned = _str(data, "id", "búsqueda")
        if returned != search_id:
            raise SlskdProtocolError("La búsqueda devuelta no coincide con la solicitada")
        return search_id

    def search_status(self, search_id: str) -> SearchStatus:
        path = f"/searches/{quote(search_id, safe='')}"
        data = _obj(self._json(self._request("GET", path), "búsqueda"), "búsqueda")
        return SearchStatus(
            id=_str(data, "id", "búsqueda"),
            state=_str(data, "state", "búsqueda"),
            is_complete=_bool(data, "isComplete", "búsqueda"),
            response_count=_int(data, "responseCount", "búsqueda"),
            file_count=_int(data, "fileCount", "búsqueda"),
        )

    def search_responses(self, search_id: str) -> tuple[PeerResponse, ...]:
        path = f"/searches/{quote(search_id, safe='')}/responses"
        raw = _list(self._json(self._request("GET", path), "respuestas"), "respuestas")
        return tuple(_parse_peer(p) for p in raw)

    def delete_search(self, search_id: str) -> None:
        self._request("DELETE", f"/searches/{quote(search_id, safe='')}")

    def enqueue_download(self, username: str, file: RemoteFile) -> None:
        path = f"/transfers/downloads/{quote(username, safe='')}"
        # Un 500 al encolar significa que el peer no contestó (slskd tarda ~10 s); reintentar solo
        # pierde tiempo, mejor pasar al siguiente peer.
        resp = self._request("POST", path, json_body=[{"filename": file.filename, "size": file.size}],
                             retry_server_errors=False)
        if not resp.content.strip():
            return
        data = self._json(resp, "encolar")
        if isinstance(data, dict):
            failed = cast(JsonObj, data).get("failed")
            if isinstance(failed, list) and failed:
                raise SlskdEnqueueError(f"slskd rechazó encolar la descarga de {username}")

    def user_downloads(self, username: str) -> tuple[Transfer, ...]:
        path = f"/transfers/downloads/{quote(username, safe='')}"
        try:
            resp = self._request("GET", path)
        except SlskdNotFoundError:
            return ()
        return _parse_transfers(self._json(resp, "descargas"))

    def uploads(self) -> tuple[Transfer, ...]:
        """Lo que otros usuarios están bajando de ti."""
        users = _list(self._json(self._request("GET", "/transfers/uploads"), "subidas"), "subidas")
        return tuple(t for u in users for t in _parse_transfers(u))

    def send_message(self, username: str, text: str) -> None:
        self._request("POST", f"/conversations/{quote(username, safe='')}", json_body=text)

    def take_messages(self, prefix: str) -> tuple[tuple[str, str], ...]:
        """Mensajes privados nuevos que empiezan con ``prefix``, marcándolos como leídos.

        Los demás mensajes del usuario no se tocan. Los que llegaron estando desconectado se
        descartan: son de intentos viejos.
        """
        out: list[tuple[str, str]] = []
        for raw in _list(self._json(self._request("GET", "/conversations"), "mensajes"), "mensajes"):
            chat = _obj(raw, "conversación")
            if chat.get("hasUnAcknowledgedMessages") is not True:
                continue
            user = _str(chat, "username", "conversación")
            path = f"/conversations/{quote(user, safe='')}"
            detail = _obj(self._json(self._request("GET", path), "conversación"), "conversación")
            for item in _list(detail.get("messages") or [], "conversación.messages"):
                m = _obj(item, "mensaje")
                text = m.get("message")
                if not isinstance(text, str) or not text.startswith(prefix) or m.get("isAcknowledged") is True:
                    continue
                if str(m.get("direction", "In")).casefold() not in ("in", "0"):
                    continue
                self._request("PUT", f"{path}/{_int(m, 'id', 'mensaje')}")
                if m.get("wasReplayed") is not True:
                    out.append((user, text))
        return tuple(out)

    def is_online(self, username: str) -> bool:
        path = f"/users/{quote(username, safe='')}/status"
        try:
            data = _obj(self._json(self._request("GET", path), "estado"), "estado")
        except SlskdNotFoundError:
            return False
        return str(data.get("presence", "")).casefold() in ("online", "away")

    def browse(self, username: str) -> tuple[RemoteFile, ...]:
        """Todos los archivos que comparte un usuario, con su ruta completa."""
        path = f"/users/{quote(username, safe='')}/browse"
        data = _obj(self._json(self._request("GET", path, retry_server_errors=False, timeout=120.0), "carpetas"),
                    "carpetas")
        out: list[RemoteFile] = []
        for raw in _list(data.get("directories", []), "carpetas.directories"):
            folder = _obj(raw, "carpeta")
            name = _str(folder, "name", "carpeta")
            for item in _list(folder.get("files", []), "carpeta.files"):
                f = _parse_file(item, locked=False)
                if f is not None:
                    out.append(replace(f, filename=f"{name}\\{f.basename}"))
        return tuple(out)

    def cancel_download(self, username: str, transfer_id: str) -> None:
        path = f"/transfers/downloads/{quote(username, safe='')}/{quote(transfer_id, safe='')}"
        self._request("DELETE", path, params={"remove": "true"})
