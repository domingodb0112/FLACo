"""Conexión directa entre dos FLACo sin abrir puertos (la hace la interfaz con WebRTC).

Aquí está lo que la página no puede hacer sola: leer la carpeta compartida, guardar lo que llega y
pasar las señales de conexión por mensajes privados de Soulseek. Solo se atiende a los amigos, y
solo se entregan archivos de audio que estén dentro de la carpeta compartida.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)

PREFIX = "FLACo1"
_PART = 300  # caracteres por mensaje privado
_MAX_PARTS = 20
_MAX_BODY = 4_000_000
_BLOCK = 256 * 1024
_SIGNAL = re.compile(r"FLACo1 ([0-9a-f]{8,32}) ([oa]) (\d{1,2})/(\d{1,2}) ([A-Za-z0-9+/=]{1,400})")


class Mailbox(Protocol):
    def send_message(self, username: str, text: str) -> None: ...
    def take_messages(self, prefix: str) -> tuple[tuple[str, str], ...]: ...


@dataclass(frozen=True)
class Signal:
    username: str
    id: str
    kind: str  # o: oferta, a: respuesta
    data: str


def split_signal(link_id: str, kind: str, data: str) -> list[str]:
    parts = [data[i:i + _PART] for i in range(0, len(data), _PART)]
    if not parts or len(parts) > _MAX_PARTS:
        raise ValueError("señal vacía o demasiado larga")
    out = [f"{PREFIX} {link_id} {kind} {n}/{len(parts)} {p}" for n, p in enumerate(parts, start=1)]
    if not all(_SIGNAL.fullmatch(text) for text in out):
        raise ValueError("señal con formato inválido")
    return out


class Assembler:
    """Junta las señales que llegan en varios mensajes; ignora lo que no tenga el formato."""

    def __init__(self) -> None:
        self._pending: OrderedDict[tuple[str, str, str, int], dict[int, str]] = OrderedDict()

    def add(self, username: str, text: str) -> Signal | None:
        m = _SIGNAL.fullmatch(text)
        if m is None:
            return None
        link_id, kind, n, total, data = m[1], m[2], int(m[3]), int(m[4]), m[5]
        if not 1 <= n <= total <= _MAX_PARTS:
            return None
        key = (username, link_id, kind, total)
        parts = self._pending.setdefault(key, {})
        parts[n] = data
        if len(parts) < total:
            while len(self._pending) > 50:
                self._pending.popitem(last=False)
            return None
        del self._pending[key]
        return Signal(username, link_id, kind, "".join(parts[i] for i in range(1, total + 1)))


def shared_files(root: Path, extensions: Iterable[str]) -> dict[str, tuple[Path, int]]:
    """Nombre público -> (archivo, tamaño). Lo que no esté aquí no se puede pedir."""
    wanted = tuple(f".{e}" for e in extensions)
    out: dict[str, tuple[Path, int]] = {}
    for folder, _, names in os.walk(root):
        for name in names:
            if not name.casefold().endswith(wanted):
                continue
            path = Path(folder) / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            out["\\".join((root.name, *path.relative_to(root).parts))] = (path, size)
    return out


class Bridge:
    """Servidor en 127.0.0.1, con clave aleatoria, para mover los archivos entre disco y página."""

    def __init__(self, *, find: Callable[[str], Path | None], write: Callable[[str, int, bytes], bool]) -> None:
        self._find, self._write = find, write
        self._token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._sending: dict[int, tuple[str, str, int, int]] = {}
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 120

            def log_message(self, format: str, *args: object) -> None: ...

            def do_GET(self) -> None:
                bridge._send(self)

            def do_POST(self) -> None:
                bridge._receive(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/{self._token}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def sending(self) -> list[tuple[str, str, int, int]]:
        """(usuario, archivo, enviados, tamaño) de lo que se está mandando ahora."""
        with self._lock:
            return list(self._sending.values())

    def _query(self, h: BaseHTTPRequestHandler, action: str) -> dict[str, str] | None:
        parts = urlsplit(h.path)
        if not secrets.compare_digest(parts.path.encode(), f"/{self._token}/{action}".encode()):
            return None
        return {k: v[0] for k, v in parse_qs(parts.query).items()}

    @staticmethod
    def _head(h: BaseHTTPRequestHandler, status: int, length: int) -> None:
        h.send_response(status)
        h.send_header("Access-Control-Allow-Origin", "*")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(length))
        h.end_headers()

    def _send(self, h: BaseHTTPRequestHandler) -> None:
        q = self._query(h, "s")
        path = self._find(q.get("p", "")) if q is not None else None
        if q is None or path is None:
            self._head(h, 404, 0)
            return
        me = threading.get_ident()
        try:
            with path.open("rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                start = int(q.get("f", "0"))
                if not 0 <= start <= size:
                    self._head(h, 416, 0)
                    return
                fh.seek(start)
                self._head(h, 200, size - start)
                sent = start
                while block := fh.read(min(_BLOCK, size - sent)):
                    with self._lock:
                        self._sending[me] = (q.get("u", ""), path.name, sent, size)
                    h.wfile.write(block)
                    sent += len(block)
        except ValueError:
            self._head(h, 400, 0)
        except OSError as exc:  # el amigo pausó o se fue, o el disco falló: se corta la respuesta
            log.info("envío interrumpido: %s", type(exc).__name__)
            h.close_connection = True
        finally:
            with self._lock:
                self._sending.pop(me, None)

    def _receive(self, h: BaseHTTPRequestHandler) -> None:
        q = self._query(h, "r")
        try:
            length = int(h.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        # Se lee antes de responder: si se cierra con datos sin leer, Windows puede perder la respuesta.
        data = h.rfile.read(length) if 0 < length <= _MAX_BODY else b""
        try:
            offset = int(q.get("f", "")) if q is not None else 0
        except ValueError:
            q = None
        if q is None or not data:
            h.close_connection = True
            self._head(h, 404, 0)
            return
        ok = len(data) == length and self._write(q.get("i", ""), offset, data)
        self._head(h, 200 if ok else 409, 0)
