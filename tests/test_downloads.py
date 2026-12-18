"""Cola de descargas de la app, con un Soulseek simulado que escribe archivos de verdad."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import pytest

from src.downloads import DownloadManager, friendly, read_list
from src.models import PeerResponse, RemoteFile
from src.orchestrator import OrchestratorConfig
from src.session import AccountStore, upload_rules
from src.slskd_client import SearchStatus, ServerStatus, SlskdError, Transfer, TransferState

SIZE = 20_000_000


def remote(name: str, size: int = SIZE) -> RemoteFile:
    return RemoteFile(filename=f"@@x\\500\\{name}", size=size)


class FakeSlskd:
    def __init__(self, incoming: Path, files: list[RemoteFile]) -> None:
        self.incoming, self.files = incoming, files
        self.online, self.polls_needed = True, 1
        self.outcomes: list[str] = []  # resultado de cada pedido; vacío = correcto
        self.transfers: list[Transfer] = []
        self.polls: dict[str, int] = {}
        self.requested: list[str] = []
        self.cancelled: list[str] = []
        self.refuse = False

    def close(self) -> None: ...

    def application(self) -> ServerStatus:
        return ServerStatus(True, "Connected, LoggedIn")

    def is_online(self, username: str) -> bool:
        return self.online

    def browse(self, username: str) -> tuple[RemoteFile, ...]:
        return tuple(self.files)

    def start_search(self, text: str) -> str:
        return "s"

    def search_status(self, search_id: str) -> SearchStatus:
        return SearchStatus("s", "Completed", True, 1, len(self.files))

    def search_responses(self, search_id: str) -> tuple[PeerResponse, ...]:
        return (PeerResponse("ana", True, 0, 1_000_000, tuple(self.files)),)

    def delete_search(self, search_id: str) -> None: ...

    def enqueue_download(self, username: str, file: RemoteFile) -> None:
        if self.refuse:
            raise SlskdError("HTTP 500")
        self.requested.append(file.filename)
        n = len(self.requested)
        self.transfers.append(Transfer(f"t{n}", username, file.filename, TransferState.IN_PROGRESS, "InProgress",
                                       file.size, 0))

    def user_downloads(self, username: str) -> tuple[Transfer, ...]:
        out = []
        for i, t in enumerate(self.transfers):
            if not t.state.is_terminal:
                self.polls[t.id] = self.polls.get(t.id, 0) + 1
                if self.polls[t.id] > self.polls_needed:
                    bad = self.outcomes.pop(0) if self.outcomes else ""
                    if bad:
                        t = Transfer(t.id, t.username, t.filename, TransferState.REJECTED, "Completed, Rejected",
                                     t.size, 0, bad)
                    else:
                        path = self.incoming / "carpeta" / t.filename.rsplit("\\", 1)[-1]
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with path.open("wb") as fh:
                            fh.write(b"fLaC")
                            fh.truncate(t.size)
                        t = Transfer(t.id, t.username, t.filename, TransferState.SUCCEEDED, "Completed, Succeeded",
                                     t.size, t.size)
                else:
                    t = Transfer(t.id, t.username, t.filename, t.state, t.raw_state, t.size, t.size // 2)
                self.transfers[i] = t
            out.append(t)
        return tuple(out)

    def cancel_download(self, username: str, transfer_id: str) -> None:
        self.cancelled.append(transfer_id)


FAST = OrchestratorConfig(min_search_interval_sec=0, search_poll_sec=0.001, transfer_poll_sec=0.001,
                          parallel_downloads=2, parallel_searches=2)


class Rig:
    def __init__(self, tmp: Path, files: list[RemoteFile]) -> None:
        self.tmp, self.out = tmp, tmp / "musica"
        self.api = FakeSlskd(tmp / "entrada", files)
        self.manager = self.make()

    def make(self) -> DownloadManager:
        return DownloadManager(connect=lambda: self.api, output_dir=lambda: self.out, incoming=self.tmp / "entrada",
                               state_dir=self.tmp / "estado", config=FAST, audio_checker=None, poll_sec=0.002)

    def states(self) -> dict[str, str]:
        rows = self.manager.changes(0)["canciones"]
        assert isinstance(rows, list)
        return {r["t"]: r["s"] for r in rows}

    def logs(self) -> str:
        return str(self.manager.changes(0)["canciones"])

    def run(self, until: Callable[[], bool]) -> None:
        self.manager.start()
        self.wait(until)
        self.manager.close()

    @staticmethod
    def wait(until: Callable[[], bool]) -> None:
        end = time.monotonic() + 10
        while not until():
            assert time.monotonic() < end, "no terminó a tiempo"
            time.sleep(0.005)

    def finished(self) -> bool:
        return all(s in ("flac", "mp3", "miss", "fail", "own") for s in self.states().values())

    def finished_or_cancelled(self) -> bool:
        return all(s in ("flac", "cancel") for s in self.states().values())


def test_carpetas_de_un_amigo(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Salsa\\Ana - Uno.flac"), remote("Salsa\\Vieja\\Ana - Dos.flac", SIZE + 1),
                         remote("Rock\\Leo - Tres.flac", SIZE + 2), remote("Rock\\portada.jpg")])
    assert [(g["n"], g["c"]) for g in rig.manager.browse("compa")] == [("Rock", 1), ("Salsa", 2)]
    assert rig.manager.add_folders("compa", ["Salsa"]) == 2
    rig.run(rig.finished)
    assert rig.states() == {"Uno": "flac", "Dos": "flac"}
    assert (rig.out / "compa" / "Salsa" / "Ana - Uno.flac").stat().st_size == SIZE
    assert (rig.out / "compa" / "Salsa" / "Vieja" / "Ana - Dos.flac").is_file()


def test_rutas_maliciosas_no_salen_de_la_carpeta(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [RemoteFile("a\\..\\..\\..\\fuera.flac", SIZE), RemoteFile("b\\C:\\x.flac", SIZE + 1)])
    rig.manager.add_folders("..", [str(g["n"]) for g in rig.manager.browse("..")])
    rig.run(rig.finished)
    assert all(s == "flac" for s in rig.states().values())
    assert len([p for p in rig.out.rglob("*.flac")]) == 2
    assert not (tmp_path / "fuera.flac").exists()


def test_lista_desde_un_amigo(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Salsa\\Héctor Lavoe - Emborráchame De Amor.flac")])
    text = "1) SALSA\n  1. Emborrachame de Amor — Héctor Lavoe\n  2. Otra Canción — Nadie\n"
    assert rig.manager.add_list(text, "prueba", best_effort=True, friend="compa") == 2
    rig.run(rig.finished)
    assert rig.states() == {"Emborrachame de Amor": "flac", "Otra Canción": "miss"}
    assert "no tiene esta canción" in rig.logs()
    assert (rig.out / "prueba" / "1) SALSA" / "Héctor Lavoe - Emborrachame de Amor.flac").is_file()


def test_lista_buscando_en_soulseek(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Fuerza Regida\\Fuerza Regida - TQM.flac")])
    rig.manager.add_list("TQM - Fuerza Regida\nNo Existe Zzz - Artista Qqq", "Mi lista", best_effort=True)
    rig.run(rig.finished)
    assert rig.states() == {"TQM": "flac", "No Existe Zzz": "miss"}
    for text in ("Buscando", "usuarios respondieron", "Elegido", "revisando calidad", "Guardada"):
        assert text in rig.logs()


def test_lo_que_ya_tienes_se_omite(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Salsa\\Ana - Uno.flac"), remote("Rock\\x.flac")])
    have = rig.out / "compa" / "Salsa" / "Ana - Uno.flac"
    have.parent.mkdir(parents=True)
    with have.open("wb") as fh:
        fh.truncate(SIZE)
    rig.manager.add_folders("compa", ["Salsa"])
    rig.run(rig.finished)
    assert rig.states() == {"Uno": "own"}
    assert rig.api.requested == []


def test_reintenta_y_explica_el_rechazo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("B\\x.flac")])
    rig.api.outcomes = ["Too many files"] * 3
    base = time.monotonic
    monkeypatch.setattr(rig.manager, "_monotonic", lambda: base() * 1000)  # no esperar los 5 s reales
    monkeypatch.setattr("src.downloads.LOST_SEC", 1e9)
    rig.manager.add_folders("compa", ["A"])
    rig.run(rig.finished)
    assert rig.states() == {"Uno": "fail"}
    assert "Tu amigo tiene que agregarte" in rig.logs()
    assert len(rig.api.requested) == 3
    assert rig.manager.retry() == 1
    assert rig.states() == {"Uno": "wait"}


def test_amigo_desconectado_espera(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("B\\x.flac")])
    rig.manager.add_folders("compa", ["A"])
    rig.api.online = False
    rig.run(lambda: "no está conectado" in rig.logs())
    assert rig.states() == {"Uno": "wait"}


def test_pausa_cancela_y_al_reabrir_continua(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("B\\x.flac")])
    rig.api.polls_needed = 10**9
    rig.manager.add_folders("compa", ["A"])
    rig.manager.start()
    rig.wait(lambda: rig.api.polls.get("t1", 0) > 2)
    rig.manager.pause(True)
    rig.wait(lambda: rig.states() == {"Uno": "wait"})
    assert rig.api.cancelled == ["t1"]
    rig.manager.close()
    rig.api.transfers.clear()
    rig.api.polls_needed = 1
    rig.manager = rig.make()
    assert rig.states() == {"Uno": "wait"}
    assert rig.manager.paused  # se cerró en pausa: espera a que el usuario continúe
    rig.manager.pause(False)
    rig.run(rig.finished)
    assert rig.states() == {"Uno": "flac"}


def test_pausa_detiene_las_busquedas(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Fuerza Regida\\Fuerza Regida - TQM.flac")])
    rig.api.polls_needed = 10**9
    rig.manager.add_list("TQM - Fuerza Regida", "Mi lista", best_effort=True)
    rig.manager.start()
    rig.wait(lambda: rig.states() == {"TQM": "get"})
    rig.manager.pause(True)
    rig.wait(lambda: rig.states() == {"TQM": "wait"})
    rig.api.polls_needed = 0
    rig.api.transfers.clear()
    rig.manager.pause(False)
    rig.wait(rig.finished)
    rig.manager.close()
    assert rig.states() == {"TQM": "flac"}


def ids(rig: Rig) -> dict[str, str]:
    rows = rig.manager.changes(0)["canciones"]
    assert isinstance(rows, list)
    return {r["t"]: r["id"] for r in rows}


def test_pausar_una_cancion_de_un_amigo(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("A\\Ana - Dos.flac", SIZE + 1), remote("B\\x.flac")])
    rig.api.polls_needed = 10**9
    rig.manager.add_folders("compa", ["A"])
    rig.manager.start()
    rig.wait(lambda: rig.states() == {"Uno": "get", "Dos": "get"})
    rig.manager.pause_item(ids(rig)["Uno"], True)
    rig.wait(lambda: rig.api.cancelled == ["t1"])
    assert rig.manager.unfinished() == 1
    rig.api.transfers = [t for t in rig.api.transfers if t.id != "t1"]
    rig.api.polls_needed = 1
    rig.wait(lambda: rig.states() == {"Uno": "paused", "Dos": "flac"})
    rig.manager.pause_item(ids(rig)["Uno"], False)
    rig.wait(rig.finished)
    rig.manager.close()
    assert rig.states() == {"Uno": "flac", "Dos": "flac"}


def test_pausar_una_cancion_buscada_no_detiene_las_demas(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Fuerza Regida\\Fuerza Regida - TQM.flac"),
                         remote("Shakira\\Shakira - Loba.flac", SIZE + 1)])
    rig.api.polls_needed = 10**9
    rig.manager.add_list("TQM - Fuerza Regida\nLoba - Shakira", "Mi lista", best_effort=True)
    rig.manager.start()
    rig.wait(lambda: rig.states() == {"TQM": "get", "Loba": "get"})
    rig.manager.pause_item(ids(rig)["TQM"], True)
    rig.wait(lambda: len(rig.api.cancelled) == 1)
    rig.api.transfers = [t for t in rig.api.transfers if t.id not in rig.api.cancelled]
    rig.api.polls_needed = 1
    rig.wait(lambda: rig.states() == {"TQM": "paused", "Loba": "flac"})
    rig.manager.pause_item(ids(rig)["TQM"], False)
    rig.wait(rig.finished)
    rig.manager.close()
    assert rig.states() == {"TQM": "flac", "Loba": "flac"}


def test_cancelar_una_cancion_de_un_amigo(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("A\\Ana - Dos.flac", SIZE + 1), remote("B\\x.flac")])
    rig.api.polls_needed = 10**9
    rig.manager.add_folders("compa", ["A"])
    rig.manager.start()
    rig.wait(lambda: rig.states() == {"Uno": "get", "Dos": "get"})
    rig.manager.cancel_item(ids(rig)["Uno"])
    rig.wait(lambda: rig.api.cancelled == ["t1"])
    rig.api.transfers = [t for t in rig.api.transfers if t.id != "t1"]
    rig.api.polls_needed = 1
    rig.wait(rig.finished_or_cancelled)
    assert rig.states() == {"Uno": "cancel", "Dos": "flac"}
    rig.manager.pause_item(ids(rig)["Uno"], False)  # botón Descargar de una cancelada
    rig.wait(rig.finished)
    rig.manager.close()
    assert rig.states() == {"Uno": "flac", "Dos": "flac"}


def test_cancelar_todo_lo_buscado(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("Fuerza Regida\\Fuerza Regida - TQM.flac")])
    rig.api.polls_needed = 10**9
    rig.manager.add_list("TQM - Fuerza Regida\nLoba - Shakira", "Mi lista", best_effort=True)
    rig.manager.pause_item(ids(rig)["Loba"], True)
    rig.manager.start()
    rig.wait(lambda: rig.states() == {"TQM": "get", "Loba": "paused"})
    assert rig.manager.cancel_all() == 2
    rig.wait(lambda: rig.api.cancelled == ["t1"])
    rig.manager.close()
    assert rig.states() == {"TQM": "cancel", "Loba": "cancel"}
    assert rig.manager.unfinished() == 0
    rig.manager = rig.make()  # al reabrir no vuelven solas
    assert rig.states() == {"TQM": "cancel", "Loba": "cancel"}
    assert rig.manager.retry() == 0
    assert rig.manager.add_list("TQM - Fuerza Regida", "Mi lista", best_effort=True) == 1
    assert rig.states() == {"TQM": "wait", "Loba": "cancel"}


def test_cancelar_todo_quita_la_pausa_y_respeta_lo_terminado(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("B\\x.flac")])
    rig.manager.add_folders("compa", ["A"])
    rig.run(rig.finished)
    rig.manager = rig.make()
    rig.manager.add_list("A - B", "x", best_effort=True)
    rig.manager.pause(True)
    assert rig.manager.cancel_all() == 1
    assert not rig.manager.paused
    assert rig.states() == {"Uno": "flac", "A": "cancel"}
    assert (rig.out / "compa" / "A" / "Ana - Uno.flac").is_file()


def test_la_pausa_se_recuerda_al_reabrir(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [])
    rig.manager.add_list("A - B\nC - D", "x", best_effort=True)
    assert rig.manager.unfinished() == 2
    rig.manager.pause_item(ids(rig)["A"], True)
    rig.manager.pause(True)
    rig.manager.close()
    again = rig.make()
    assert again.paused
    assert again.unfinished() == 0
    again.pause(False)
    assert again.unfinished() == 1
    assert not rig.make().paused


def test_cola_danada_no_impide_abrir(tmp_path: Path) -> None:
    (tmp_path / "estado").mkdir()
    (tmp_path / "estado" / "descargas.json").write_text("{", encoding="utf-8")
    assert Rig(tmp_path, []).states() == {}
    assert (tmp_path / "estado" / "descargas.danada").is_file()


def test_repetidas_y_cambios(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [])
    assert rig.manager.add_list("A - B\nA - B\nC - D", "x", best_effort=True) == 2
    assert rig.manager.add_list("A - B", "x", best_effort=True) == 0
    rev = rig.manager.changes(0)["rev"]
    assert isinstance(rev, int)
    assert rig.manager.changes(rev)["canciones"] == []


def test_leer_listas_en_varios_formatos() -> None:
    expected = [("Uno", ("Ana",)), ("Dos", ("Leo",))]
    for text in ("Uno - Ana\nDos — Leo", "1. Uno – Ana\n2. Dos — Leo", "TÍTULO - algo\n1. Uno — Ana\n2. Dos - Leo"):
        assert [(t.title, t.artists) for t in read_list(text, "x").tracks] == expected
    assert len(read_list("sin artista", "x").warnings) == 1


def test_mensajes_claros() -> None:
    assert friendly("transferencia terminó en Completed, Rejected") == "El usuario rechazó la descarga"
    assert friendly("transferencia terminó en Completed, TimedOut") == "El usuario dejó de responder"


def test_amigos_sin_limites(tmp_path: Path) -> None:
    store = AccountStore(tmp_path)
    assert "members" not in upload_rules(store.friends())
    store.set_friends(["ana", 'l"eo', "ana"])
    assert store.friends() == ("ana", 'l"eo')
    assert '- "l\\"eo"' in upload_rules(store.friends())
