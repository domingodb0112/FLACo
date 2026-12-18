"""Ventana de escritorio de FLACo (por ahora, interfaz con datos simulados).

Uso:  python app/flaco.py
      python app/flaco.py --autoprueba resultado.txt   (abre, comprueba la interfaz y se cierra)
"""

from __future__ import annotations

import sys
from pathlib import Path

import webview

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
UI = BASE / "ui" / "index.html"

CHECK_JS = """(() => {
  document.querySelector('#u').value = 'prueba'; document.querySelector('#p').value = 'x';
  document.querySelector('#wiz form').requestSubmit(); document.querySelector('#start').click();
  return document.title + '|' + document.querySelectorAll('#songs .item').length;
})()"""


def main(argv: list[str]) -> int:
    window = webview.create_window("FLACo", str(UI), width=1120, height=800, min_size=(760, 560))
    if len(argv) != 2 or argv[0] != "--autoprueba":
        webview.start()
        return 0
    results: list[str] = []

    def check() -> None:
        try:
            if window.events.loaded.wait(30):
                results.append(str(window.evaluate_js(CHECK_JS)))
            else:
                results.append("la interfaz no cargó en 30 s")
        except Exception as exc:
            results.append(repr(exc))
        finally:
            window.destroy()

    webview.start(check)
    ok = results == ["FLACo|5"]
    Path(argv[1]).write_text(f"{'OK' if ok else 'FALLA'} {results}", encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
