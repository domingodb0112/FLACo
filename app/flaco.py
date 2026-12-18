"""Ventana de escritorio de FLACo.

Uso:  python app/flaco.py
      python app/flaco.py --autoprueba resultado.txt   (comprueba interfaz y slskd sin conectarse)
"""

from __future__ import annotations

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

from src.downloads import DownloadManager, read_list  # noqa: E402
from src.session import AccountStore, LoginError, Session, valid_username  # noqa: E402
from src.slskd_client import SlskdClient, SlskdConnectionError, SlskdError  # noqa: E402

UI = (Path(getattr(sys, "_MEIPASS", HERE)) if FROZEN else HERE) / "ui" / "index.html"
SLSKD = ROOT / "slskd" / "slskd.exe"
DATA = Path(os.environ["LOCALAPPDATA"]) / "FLACo"

CHECK_JS = """(() => {
  document.querySelector('#u').value = 'prueba'; document.querySelector('#p').value = 'x';
  document.querySelector('#wiz form').requestSubmit(); document.querySelector('#start').click();
  return document.title + '|' + document.querySelectorAll('#songs .item').length;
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

    def inicio(self) -> dict[str, object]:
        account = self._store.load()
        return {"usuario": account.username if account else None, "amigos": list(self._store.friends()),
                **self._folders()}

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

    def agregar(self, texto: str, nombre: str, mp3: bool, amigo: str) -> dict[str, object]:
        return self._count(lambda: self._manager.add_list(texto, nombre, best_effort=mp3 is True, friend=amigo))

    def cambios(self, desde: int) -> dict[str, object]:
        return self._manager.changes(desde)

    def pausar(self, si: bool) -> None:
        self._manager.pause(si is True)

    def pausar_cancion(self, cancion: str, si: bool) -> None:
        self._manager.pause_item(cancion, si is True)

    # --- Cierre ---

    def cerrar(self) -> None:
        self._may_close = True
        threading.Timer(0.3, self._destroy).start()  # deja que la página reciba la respuesta

    def _destroy(self) -> None:
        if self._window is not None:
            self._window.destroy()

    def _on_closing(self) -> bool:
        """Corre en el hilo de la ventana: decide sin esperar a la red ni a la página."""
        if self._may_close or (self._session.endpoint() is None and not self._manager.unfinished()):
            return True
        if self._asked_at is not None and time.monotonic() - self._asked_at > 5:
            return True  # la página no contestó: nunca dejar una ventana imposible de cerrar
        if self._asked_at is None:
            self._asked_at = time.monotonic()
            threading.Thread(target=self._ask, daemon=True).start()
        return False

    def _ask(self) -> None:
        try:
            downloads, uploads = self._manager.unfinished(), len(self.subidas())
            if downloads or uploads:
                assert self._window is not None
                self._window.evaluate_js(f"askClose({downloads},{uploads})")
                self._asked_at = None
                return
        except Exception:
            logging.getLogger("flaco").exception("no se pudo preguntar antes de cerrar")
        self.cerrar()

    def reintentar(self) -> None:
        self._manager.retry()

    def abrir_carpeta(self) -> None:
        folder = self._output()
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    # --- Amigos ---

    def ver_amigo(self, usuario: str) -> dict[str, object]:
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
            groups = self._manager.browse(name)
            if not groups:
                raise LoginError(f"{name} está conectado, pero no comparte música todavía.")
            return {"usuario": name, "carpetas": groups}
        return self._friendly(look)

    def bajar_amigo(self, usuario: str, carpetas: list[str]) -> dict[str, object]:
        return self._count(lambda: self._manager.add_folders(usuario, carpetas))

    def agregar_amigo(self, usuario: str) -> dict[str, object]:
        def add() -> dict[str, object]:
            return self._friends((*self._store.friends(), valid_username(usuario)))
        return self._friendly(add)

    def quitar_amigo(self, usuario: str) -> dict[str, object]:
        return self._friendly(lambda: self._friends(f for f in self._store.friends() if f != usuario))

    def subidas(self) -> list[dict[str, object]]:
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
        self._session.apply_friends()
        return {"amigos": list(self._store.friends())}

    def _client(self) -> SlskdClient | None:
        return work_client(self._session)

    def _count(self, action: Callable[[], int]) -> dict[str, object]:
        return self._friendly(lambda: {"nuevas": action()})

    def _friendly(self, action: Callable[[], dict[str, object]]) -> dict[str, object]:
        try:
            return {"ok": True, **action()}
        except LoginError as exc:
            return {"ok": False, "error": str(exc)}
        except SlskdError as exc:
            logging.getLogger("flaco").warning("%s", exc)
            return {"ok": False, "error": "No se pudo leer la carpeta de tu amigo. Puede que su módem bloquee la "
                                          "conexión; inténtenlo de nuevo en un momento."}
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
    ok = results == ["FLACo|5", "audio OK", "slskd 0.26.2"]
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
    try:
        webview.start()
    finally:
        manager.close()
        session.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
