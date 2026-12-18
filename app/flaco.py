"""Ventana de escritorio de FLACo.

Uso:  python app/flaco.py
      python app/flaco.py --autoprueba resultado.txt   (comprueba interfaz y slskd sin conectarse)
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

import webview

FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(__file__).resolve().parent
ROOT = Path(sys.executable).parent if FROZEN else HERE.parent
if not FROZEN:
    sys.path.insert(0, str(ROOT))

from src.direct import PREFIX, Assembler, Bridge, shared_files, split_signal  # noqa: E402
from src.downloads import AUDIO, DownloadManager, read_list  # noqa: E402
from src.session import AccountStore, LoginError, Session, valid_username  # noqa: E402
from src.slskd_client import SlskdClient, SlskdConnectionError, SlskdError  # noqa: E402
from src.youtube import LinkError, look_up  # noqa: E402

UI = (Path(getattr(sys, "_MEIPASS", HERE)) if FROZEN else HERE) / "ui" / "index.html"
SLSKD = ROOT / "slskd" / "slskd.exe"
DATA = Path(os.environ["LOCALAPPDATA"]) / "FLACo"

CHECK_JS = """(() => {
  document.querySelector('#u').value = 'prueba'; document.querySelector('#p').value = 'x';
  document.querySelector('#wiz form').requestSubmit(); document.querySelector('#start').click();
  return document.title + '|' + document.querySelectorAll('#songs .item').length + '|' + typeof direct.catalog;
})()"""


def output_folder(store: AccountStore) -> Path:
    return store.folder("descargas") or Path.home() / "Music" / "FLACo"


def work_client(session: Session) -> SlskdClient | None:
    endpoint = session.endpoint()
    return SlskdClient(*endpoint, timeout=30.0) if endpoint else None


class Api:
    """Funciones que la interfaz puede llamar. Los atributos van con _ para que no se expongan."""

    def __init__(self, session: Session, store: AccountStore, manager: DownloadManager) -> None:
        self._session, self._store, self._manager = session, store, manager
        self._window: webview.Window | None = None
        self._may_close = False
        self._asked_at: float | None = None
        self._shared: dict[str, tuple[Path, int]] = {}
        self._assembler = Assembler()
        self._strangers: set[str] = set()
        self._stop = threading.Event()
        self._bridge = Bridge(find=lambda name: self._shared.get(name, (None, 0))[0], write=manager.direct_write)

    def inicio(self) -> dict[str, object]:
        account = self._store.load()
        return {"usuario": account.username if account else None, "amigos": list(self._store.friends()),
                "puente": self._bridge.url, **self._folders()}

    def entrar(self, usuario: str, clave: str, recordar: bool) -> dict[str, object]:
        return self._try(lambda: self._session.login(usuario, clave, remember=recordar is True))

    def entrar_guardada(self) -> dict[str, object]:
        return self._try(self._session.login_saved)

    def salir(self) -> None:
        self._session.logout()

    def estado(self) -> dict[str, object]:
        s = self._session.status()
        return {"conectado": s.connected, "usuario": s.username, "mensaje": s.message}

    def elegir_carpeta(self, cual: str) -> dict[str, object]:
        if cual not in ("descargas", "compartir") or self._window is None:
            return {"ok": False, "error": "Carpeta no válida", **self._folders()}
        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if not chosen:
            return {"ok": True, **self._folders()}
        self._store.set_folder(cual, Path(chosen[0]))
        return self._apply(cual)

    def dejar_de_compartir(self) -> dict[str, object]:
        self._store.set_folder("compartir", None)
        return self._apply("compartir")

    # --- Descargas ---

    def leer(self, texto: str) -> dict[str, object]:
        r = read_list(texto, "lista")
        first = [{"t": t.title, "a": ", ".join(t.artists)} for t in r.tracks[:6]]
        return {"total": len(r.tracks), "malas": len(r.warnings), "primeras": first}

    def leer_link(self, enlace: str) -> dict[str, object]:
        def read() -> dict[str, object]:
            found = look_up(enlace)
            return {"t": found.title, "a": found.artist}
        return self._friendly(read)

    def agregar(self, texto: str, nombre: str, mp3: bool, amigo: str) -> dict[str, object]:
        return self._count(lambda: self._manager.add_list(texto, nombre, best_effort=mp3 is True, friend=amigo), amigo)

    def cambios(self, desde: int) -> dict[str, object]:
        return self._manager.changes(desde)

    def pausar(self, si: bool) -> None:
        self._manager.pause(si is True)

    def pausar_cancion(self, cancion: str, si: bool) -> None:
        self._manager.pause_item(cancion, si is True)

    def cancelar_cancion(self, cancion: str) -> None:
        self._manager.cancel_item(cancion)

    def cancelar_todo(self) -> int:
        return self._manager.cancel_all()

    # --- Cierre ---

    def cerrar(self) -> None:
        self._may_close = True
        threading.Timer(0.3, self._destroy).start()  # deja que la página reciba la respuesta

    def _destroy(self) -> None:
        if self._window is not None:
            self._window.destroy()

    def _on_closing(self) -> bool:
        """Corre en el hilo de la ventana: decide sin esperar a la red ni a la página."""
        if self._may_close:
            return True
        if self._asked_at is not None and time.monotonic() - self._asked_at > 5:
            return True  # la página no contestó: nunca dejar una ventana imposible de cerrar
        if self._asked_at is None:
            self._asked_at = time.monotonic()
            threading.Thread(target=self._ask, daemon=True).start()
        return False

    def _ask(self) -> None:
        """Pregunta siempre y de inmediato; las subidas se consultan por red y se avisan después."""
        log = logging.getLogger("flaco")
        try:
            assert self._window is not None
            downloads = self._manager.unfinished()
            self._window.evaluate_js(f"askClose({downloads},0)")
            self._asked_at = None
        except Exception:
            log.exception("no se pudo preguntar antes de cerrar")
            self.cerrar()
            return
        try:
            uploads = len(self.subidas())
            if uploads:
                self._window.evaluate_js(f"closeInfo({downloads},{uploads})")
        except Exception:
            log.exception("no se pudo consultar quién está bajando música")

    def reintentar(self) -> None:
        self._manager.retry()

    def abrir_carpeta(self) -> None:
        folder = self._output()
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    # --- Amigos ---

    def ver_amigo(self, usuario: str, con_catalogo: bool = False) -> dict[str, object]:
        """con_catalogo: la página acaba de traer el catálogo por conexión directa."""
        def look() -> dict[str, object]:
            name = valid_username(usuario)
            client = self._client()
            if client is None:
                raise SlskdConnectionError("sin conexión")
            try:
                if not client.is_online(name):
                    raise LoginError(f"{name} no está conectado. Revisa que el usuario esté bien escrito "
                                     "y que tenga FLACo abierto.")
            finally:
                client.close()
            if self._manager.is_direct(name) and con_catalogo is not True:
                raise SlskdConnectionError("se usa la conexión directa")
            groups = self._manager.browse(name)
            if not groups:
                raise LoginError(f"{name} está conectado, pero no comparte música todavía.")
            return {"usuario": name, "carpetas": groups}
        return self._friendly(look, usuario.strip())

    def bajar_amigo(self, usuario: str, carpetas: list[str]) -> dict[str, object]:
        return self._count(lambda: self._manager.add_folders(usuario, carpetas), usuario)

    def agregar_amigo(self, usuario: str) -> dict[str, object]:
        def add() -> dict[str, object]:
            return self._friends((*self._store.friends(), valid_username(usuario)))
        return self._friendly(add)

    def quitar_amigo(self, usuario: str) -> dict[str, object]:
        return self._friendly(lambda: self._friends(f for f in self._store.friends() if f != usuario))

    # --- Conexión directa ---

    def directo_enviar(self, usuario: str, enlace: str, tipo: str, datos: str) -> dict[str, object]:
        def send() -> dict[str, object]:
            client = self._client()
            if client is None or usuario not in self._store.friends():
                raise LoginError("No hay conexión con Soulseek.")
            try:
                for text in split_signal(enlace, tipo, datos):
                    client.send_message(usuario, text)
            finally:
                client.close()
            return {}
        return self._friendly(send)

    def directo_indice(self, usuario: str) -> str:
        if usuario not in self._store.friends():
            return "[]"
        share = self._store.folder("compartir")
        self._shared = shared_files(share, AUDIO) if share is not None and share.is_dir() else {}
        return json.dumps([[name, size] for name, (_, size) in self._shared.items()], ensure_ascii=False)

    def directo_catalogo(self, usuario: str, texto: str) -> dict[str, object]:
        def save() -> dict[str, object]:
            rows = [(r[0], r[1]) for r in json.loads(texto)
                    if isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and type(r[1]) is int]
            self._manager.set_catalog(usuario, rows)
            return {}
        return self._friendly(save)

    def directo_siguiente(self, usuario: str) -> dict[str, object] | None:
        return self._manager.direct_next(usuario)

    def directo_fin(self, cancion: str, error: str) -> None:
        self._manager.direct_end(cancion, error)

    def _watch(self) -> None:
        """Lleva a la página las señales y los pendientes. Va en Python porque con la ventana
        minimizada los temporizadores de la página se frenan."""
        while not self._stop.wait(2.0):
            try:
                self._watch_once()
            except SlskdError as exc:
                logging.getLogger("flaco").info("mensajes: %s", exc)
            except Exception:
                if not self._stop.is_set():
                    logging.getLogger("flaco").exception("error en la conexión directa")

    def _watch_once(self) -> None:
        client = self._client()
        if client is None or self._window is None:
            return
        try:
            received = client.take_messages(PREFIX)
        finally:
            client.close()
        friends, signals = self._store.friends(), []
        for user, text in received:
            if user not in friends:
                if user not in self._strangers:
                    self._strangers.add(user)
                    self._window.evaluate_js(f"stranger({json.dumps(user)})")
                continue
            signal = self._assembler.add(user, text)
            if signal is not None:
                signals.append({"u": user, "i": signal.id, "k": signal.kind, "d": signal.data})
        if any(s["k"] == "o" for s in signals) and not self._shared:
            self.directo_indice(str(signals[0]["u"]))
        waiting = self._manager.direct_waiting()
        if signals or waiting:
            self._window.evaluate_js(f"direct.tick({json.dumps(signals)},{json.dumps(waiting)})")

    def _shutdown(self) -> None:
        self._stop.set()
        self._bridge.close()

    def subidas(self) -> list[dict[str, object]]:
        direct = [{"t": name, "a": user, "p": sent * 100 // size if size else 0}
                  for user, name, sent, size in self._bridge.sending()]
        return direct + self._soulseek_uploads()

    def _soulseek_uploads(self) -> list[dict[str, object]]:
        client = self._client()
        if client is None:
            return []
        try:
            active = [t for t in client.uploads() if not t.state.is_terminal]
        except SlskdError:
            return []
        finally:
            client.close()
        active.sort(key=lambda t: -t.bytes_transferred)
        return [{"t": t.filename.replace("/", "\\").rsplit("\\", 1)[-1], "a": t.username,
                 "p": t.bytes_transferred * 100 // t.size if t.size else 0} for t in active[:30]]

    def _friends(self, names: Iterable[str]) -> dict[str, object]:
        self._store.set_friends(names)
        self._strangers.clear()
        self._session.apply_friends()
        return {"amigos": list(self._store.friends())}

    def _client(self) -> SlskdClient | None:
        return work_client(self._session)

    def _count(self, action: Callable[[], int], friend: str = "") -> dict[str, object]:
        return self._friendly(lambda: {"nuevas": action()}, friend)

    def _friendly(self, action: Callable[[], dict[str, object]], friend: str = "") -> dict[str, object]:
        try:
            return {"ok": True, **action()}
        except (LoginError, LinkError) as exc:
            return {"ok": False, "error": str(exc)}
        except SlskdError as exc:
            logging.getLogger("flaco").warning("%s", exc)
            if friend and friend in self._store.friends():
                return {"ok": False, "directo": True, "error": ""}
            if friend:
                return {"ok": False, "error": "Sus módems bloquean la conexión normal. Para conectarse directo, "
                                              "agréguense los dos: tú pulsa Agregar amigo aquí, y que tu amigo haga "
                                              "lo mismo con tu usuario. Luego vuelve a intentarlo."}
            return {"ok": False, "error": "Se perdió la conexión con Soulseek. Inténtalo de nuevo en un momento."}
        except Exception:
            logging.getLogger("flaco").exception("error inesperado")
            return {"ok": False, "error": "Ocurrió un error inesperado. Inténtalo de nuevo."}

    def _output(self) -> Path:
        return output_folder(self._store)

    def _apply(self, which: str) -> dict[str, object]:
        result = self._try(self._session.restart) if which == "compartir" else {"ok": True}
        return {**result, **self._folders()}

    def _folders(self) -> dict[str, object]:
        share = self._store.folder("compartir")
        return {"descargas": str(self._output()), "compartir": str(share) if share else None}

    def _try(self, action: Callable[[], str | None]) -> dict[str, object]:
        try:
            return {"ok": True, "usuario": action()}
        except LoginError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            logging.getLogger("flaco").exception("error inesperado")
            return {"ok": False, "error": "Ocurrió un error inesperado. Cierra FLACo y vuelve a abrirlo."}


def audio_test(path: Path) -> str:
    """Comprueba que las librerías de audio vienen incluidas en la app instalada."""
    import numpy as np
    import soundfile as sf

    from src.audio_check import Verdict, check_flac
    noise = np.random.default_rng(1).normal(0, 0.1, 44100 * 30)
    sf.write(path, noise, 44100, format="FLAC")
    try:
        verdict = check_flac(path).verdict
    finally:
        path.unlink()
    return "audio OK" if verdict is Verdict.REAL else f"audio inesperado: {verdict}"


def self_test(out: Path) -> int:
    window = webview.create_window("FLACo", str(UI), width=1120, height=800)
    results: list[str] = []

    def check() -> None:
        try:
            if window.events.loaded.wait(30):
                results.append(str(window.evaluate_js(CHECK_JS)))
            else:
                results.append("la interfaz no cargó en 30 s")
            version = subprocess.run([str(SLSKD), "--version"], capture_output=True, text=True, timeout=30,
                                     creationflags=subprocess.CREATE_NO_WINDOW, check=False).stdout
            results.append(audio_test(out.with_suffix(".flac")))
            results.append("slskd 0.26.2" if "0.26.2" in version else f"slskd inesperado: {version!r}")
        except Exception as exc:
            results.append(repr(exc))
        finally:
            window.destroy()

    webview.start(check)
    ok = results == ["FLACo|5|function", "audio OK", "slskd 0.26.2"]
    out.write_text(f"{'OK' if ok else 'FALLA'} {results}", encoding="utf-8")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--autoprueba":
        return self_test(Path(argv[1]))
    DATA.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=DATA / "flaco.log", encoding="utf-8", level=logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    store = AccountStore(DATA)
    session = Session(exe=SLSKD, data_dir=DATA / "slskd", store=store)
    manager = DownloadManager(connect=lambda: work_client(session), output_dir=lambda: output_folder(store),
                              incoming=DATA / "slskd" / "descargas", state_dir=DATA / "cola")
    api = Api(session, store, manager)
    api._window = webview.create_window("FLACo", str(UI), js_api=api, width=1120, height=800, min_size=(760, 560))
    api._window.events.closing += api._on_closing
    manager.start()
    threading.Thread(target=api._watch, daemon=True).start()
    try:
        webview.start()
    finally:
        api._shutdown()
        manager.close()
        session.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
