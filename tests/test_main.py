"""Pruebas del punto de entrada (sin red: cliente simulado)."""

from pathlib import Path

import pytest

from src.config import Settings
from src.main import EXIT_CONFIG, EXIT_OK, EXIT_SLSKD, ClientFactory, main
from src.orchestrator import SlskdApi
from tests.test_orchestrator import FakeClock, FakeSlskd


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("SLSKD_API_KEY", "LIBRARY_DIR", "SLSKD_SHARE_DIR", "OUTPUT_DIR", "DOWNLOADS_DIR", "STATE_DIR"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / ".env").write_text("SLSKD_API_KEY=clave-de-prueba-1234567890\n", encoding="utf-8")
    (tmp_path / "lista.txt").write_text(
        "1. Un Puño de Tierra — Antonio Aguilar  [VPB]   <- YA LA TIENES (Viejito/x.flac)\n"
        "2. Un Puño de Tierra — Antonio Aguilar\n"
        "3. Sin artista\n",
        encoding="utf-8",
    )
    return tmp_path


def make_factory(fake: FakeSlskd) -> ClientFactory:
    def build(settings: Settings) -> SlskdApi:
        return fake

    return build


def test_corrida_sin_busquedas_y_reporte(root: Path) -> None:
    fake = FakeSlskd(downloads=root / "downloads", clock=FakeClock())
    code = main([str(root / "lista.txt")], client_factory=make_factory(fake), root=root)
    assert code == EXIT_OK
    assert fake.queries == []
    assert (root / "state" / "progress.json").is_file()
    assert (root / "state" / "missing_flac.txt").is_file()
    log = (root / "state" / "descarga.log").read_text(encoding="utf-8")
    assert "1 duplicadas omitidas" in log
    assert "Línea ignorada" in log
    assert "clave-de-prueba" not in log


def test_config_invalida(root: Path) -> None:
    (root / ".env").write_text("SLSKD_URL=http://x\n", encoding="utf-8")
    assert main([str(root / "lista.txt")], root=root) == EXIT_CONFIG


def test_lista_inexistente(root: Path) -> None:
    fake = FakeSlskd(downloads=root / "downloads", clock=FakeClock())
    assert main([str(root / "no.txt")], client_factory=make_factory(fake), root=root) == EXIT_CONFIG


def test_sesion_caida_devuelve_codigo_slskd(root: Path) -> None:
    (root / "lista.txt").write_text("1. COQUETA — Fuerza Regida\n", encoding="utf-8")
    fake = FakeSlskd(downloads=root / "downloads", clock=FakeClock(), logged_in=False)
    assert main([str(root / "lista.txt")], client_factory=make_factory(fake), root=root) == EXIT_SLSKD


def test_biblioteca_local(root: Path) -> None:
    lib = root / "lib"
    lib.mkdir()
    with (lib / "Fuerza Regida - COQUETA.flac").open("wb") as fh:
        fh.truncate(20_000_000)
    (root / ".env").write_text(f"SLSKD_API_KEY=clave-de-prueba-1234567890\nLIBRARY_DIR={lib}\n", encoding="utf-8")
    (root / "lista.txt").write_text("1. COQUETA — Fuerza Regida\n", encoding="utf-8")
    fake = FakeSlskd(downloads=root / "downloads", clock=FakeClock())
    assert main([str(root / "lista.txt")], client_factory=make_factory(fake), root=root) == EXIT_OK
    assert fake.queries == []
