"""Ventana de escritorio de FLACo. El inicio de sesión es real; las descargas aún son de ejemplo.

Uso:  python app/flaco.py
      python app/flaco.py --autoprueba resultado.txt   (comprueba interfaz y slskd sin conectarse)
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import webview

FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(__file__).resolve().parent
ROOT = Path(sys.executable).parent if FROZEN else HERE.parent
if not FROZEN:
    sys.path.insert(0, str(ROOT))

from src.session import AccountStore, LoginError, Session  # noqa: E402

UI = (Path(getattr(sys, "_MEIPASS", HERE)) if FROZEN else HERE) / "ui" / "index.html"
SLSKD = ROOT / "slskd" / "slskd.exe"
DATA = Path(os.environ["LOCALAPPDATA"]) / "FLACo"

CHECK_JS = """(() => {
  document.querySelector('#u').value = 'prueba'; document.querySelector('#p').value = 'x';
  document.querySelector('#wiz form').requestSubmit(); document.querySelector('#start').click();
  return document.title + '|' + document.querySelectorAll('#songs .item').length;
})()"""


class Api:
    """Funciones que la interfaz puede llamar. Los atributos van con _ para que no se expongan."""

    def __init__(self, session: Session, store: AccountStore) -> None:
        self._session, self._store = session, store
        self._window: webview.Window | None = None

    def inicio(self) -> dict[str, object]:
        account = self._store.load()
        return {"usuario": account.username if account else None, **self._folders()}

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

    def _apply(self, which: str) -> dict[str, object]:
        result = self._try(self._session.restart) if which == "compartir" else {"ok": True}
        return {**result, **self._folders()}

    def _folders(self) -> dict[str, object]:
        downloads = self._store.folder("descargas") or Path.home() / "Music" / "FLACo"
        share = self._store.folder("compartir")
        return {"descargas": str(downloads), "compartir": str(share) if share else None}

    def _try(self, action: Callable[[], str | None]) -> dict[str, object]:
        try:
            return {"ok": True, "usuario": action()}
        except LoginError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            logging.getLogger("flaco").exception("error inesperado")
            return {"ok": False, "error": "Ocurrió un error inesperado. Cierra FLACo y vuelve a abrirlo."}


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
            results.append("slskd 0.26.2" if "0.26.2" in version else f"slskd inesperado: {version!r}")
        except Exception as exc:
            results.append(repr(exc))
        finally:
            window.destroy()

    webview.start(check)
    ok = results == ["FLACo|5", "slskd 0.26.2"]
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
    api = Api(session, store)
    api._window = webview.create_window("FLACo", str(UI), js_api=api, width=1120, height=800, min_size=(760, 560))
    try:
        webview.start()
    finally:
        session.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
