"""Pruebas de la sesión de la app, sin red ni slskd real."""

import socket
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

from src import session as mod
from src.session import Account, AccountStore, LoginError, Session, free_port, validate
from src.slskd_client import ServerStatus, SlskdConnectionError


class FakeProcess:
    def __init__(self, output: list[str], *, alive: bool = True) -> None:
        self.output, self.alive, self.stopped = output, alive, False
        self.done = threading.Event()

    def lines(self) -> Iterable[str]:
        yield from self.output
        self.done.wait(5)

    def running(self) -> bool:
        return self.alive

    def stop(self) -> None:
        self.alive, self.stopped = False, True
        self.done.set()


class FakeClient:
    def __init__(self, answers: list[bool | None]) -> None:
        self.answers, self.closed = answers, False

    def application(self) -> ServerStatus:
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer is None:
            raise SlskdConnectionError("arrancando")
        return ServerStatus(is_logged_in=answer, state="x")

    def close(self) -> None:
        self.closed = True


class Rig:
    def __init__(self, tmp: Path, *, output: list[str] | None = None, answers: list[bool | None] | None = None,
                 alive: bool = True, others: tuple[str, ...] = ()) -> None:
        self.envs: list[dict[str, str]] = []
        self.processes: list[FakeProcess] = []
        self.client = FakeClient(answers or [None, False, True])
        self.store = AccountStore(tmp, protect=lambda s: s[::-1].encode(), unprotect=lambda b: b.decode()[::-1])
        exe = tmp / "slskd.exe"
        exe.write_bytes(b"")
        self.now = 0.0

        def launch(_exe: Path, _data: Path, env: Mapping[str, str]) -> FakeProcess:
            self.envs.append(dict(env))
            self.processes.append(FakeProcess(list(output or []), alive=alive))
            return self.processes[-1]

        def clock() -> float:
            self.now += 1
            return self.now

        self.session = Session(exe=exe, data_dir=tmp, store=self.store, process_factory=launch,
                               client_factory=lambda _u, _k: self.client, other_clients=lambda: others,
                               monotonic=clock, poll_interval=0.001)


def test_login_correcto_guarda_la_cuenta(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    assert rig.session.login(" ana ", "clave secreta", remember=True) == "ana"
    assert rig.store.load() == Account("ana", "clave secreta")
    assert rig.session.status() == mod.Status(True, "ana", None)
    env = rig.envs[0]
    assert (env["SLSKD_SLSK_USERNAME"], env["SLSKD_SLSK_PASSWORD"]) == ("ana", "clave secreta")
    assert env["SLSKD_HTTP_IP_ADDRESS"] == "127.0.0.1"
    assert "SLSKD_SHARED_DIR" not in env


def test_la_clave_no_queda_en_texto_plano(tmp_path: Path) -> None:
    Rig(tmp_path).session.login("ana", "clave secreta", remember=True)
    assert all(b"clave secreta" not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    assert "secreta" not in repr(Account("ana", "secreta"))


def test_clave_incorrecta_no_se_guarda_y_apaga_slskd(tmp_path: Path) -> None:
    rig = Rig(tmp_path, output=["Disconnected from the Soulseek server: invalid username or password\n"],
              answers=[False])
    with pytest.raises(LoginError, match="incorrectos"):
        rig.session.login("ana", "mala", remember=True)
    assert rig.store.load() is None
    assert rig.processes[0].stopped
    assert rig.client.closed


def test_sin_internet(tmp_path: Path) -> None:
    rig = Rig(tmp_path, answers=[False])
    with pytest.raises(LoginError, match="internet"):
        rig.session.login("ana", "x", remember=True)
    assert rig.session.status().connected is False


def test_slskd_se_cierra(tmp_path: Path) -> None:
    with pytest.raises(LoginError, match="slskd se cerró"):
        Rig(tmp_path, alive=False).session.login("ana", "x", remember=True)


def test_otro_cliente_abierto(tmp_path: Path) -> None:
    rig = Rig(tmp_path, others=("SoulseekQt.exe",))
    with pytest.raises(LoginError, match="Cierra SoulseekQt y"):
        rig.session.login("ana", "x", remember=True)
    assert rig.processes == []


def test_falta_slskd(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    (tmp_path / "slskd.exe").unlink()
    with pytest.raises(LoginError, match="slskd"):
        rig.session.login("ana", "x", remember=True)


@pytest.mark.parametrize(("user", "password"), [("", "x"), ("a", ""), ("ñandú", "x"), ("a" * 31, "x"), ("a", "x\0")])
def test_datos_invalidos(user: str, password: str) -> None:
    with pytest.raises(LoginError):
        validate(user, password)


def test_sesion_abierta_en_otro_programa(tmp_path: Path) -> None:
    rig = Rig(tmp_path, answers=[True])
    rig.session.login("ana", "x", remember=True)
    rig.session._problem = mod.MSG_OTHER_LOGIN
    assert rig.session.status() == mod.Status(False, "ana", mod.MSG_OTHER_LOGIN)


def test_cuenta_guardada_y_salir(tmp_path: Path) -> None:
    rig = Rig(tmp_path, answers=[True])
    assert rig.session.login_saved() is None
    rig.session.login("ana", "x", remember=True)
    rig.session.stop()
    assert rig.session.login_saved() == "ana"
    rig.session.logout()
    assert rig.store.load() is None
    assert all(p.stopped for p in rig.processes)


def test_sin_confiar_no_guarda_y_borra_la_anterior(tmp_path: Path) -> None:
    rig = Rig(tmp_path, answers=[True])
    rig.store.save(Account("vieja", "x"))
    rig.session.login("ana", "x", remember=False)
    assert rig.store.load() is None
    rig.session.restart()  # cambiar de carpeta no debe guardar la cuenta
    assert rig.store.load() is None
    assert rig.session.status().connected


def test_fallo_de_red_conserva_la_cuenta_guardada(tmp_path: Path) -> None:
    rig = Rig(tmp_path, answers=[False])
    rig.store.save(Account("ana", "x"))
    with pytest.raises(LoginError, match="internet"):
        rig.session.login_saved()
    assert rig.store.load() == Account("ana", "x")


def test_compartir_se_aplica_al_reiniciar(tmp_path: Path) -> None:
    rig = Rig(tmp_path, answers=[True])
    rig.session.restart()
    assert rig.envs == []
    rig.session.login("ana", "x", remember=True)
    rig.store.set_folder("compartir", tmp_path)
    rig.session.restart()
    assert rig.envs[1]["SLSKD_SHARED_DIR"] == str(tmp_path)
    rig.store.set_folder("compartir", None)
    assert rig.store.folder("compartir") is None


def test_cuenta_danada_se_ignora(tmp_path: Path) -> None:
    (tmp_path / "cuenta.json").write_text('{"usuario": "ana", "clave": "%%%"}', encoding="utf-8")
    assert AccountStore(tmp_path).load() is None


def test_dpapi_ida_y_vuelta(tmp_path: Path) -> None:
    store = AccountStore(tmp_path)
    store.save(Account("ana", "contraseña #1"))
    assert store.load() == Account("ana", "contraseña #1")
    assert "contraseña" not in (tmp_path / "cuenta.json").read_text(encoding="utf-8")


def test_puerto_ocupado_usa_otro() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert free_port(busy) != busy
