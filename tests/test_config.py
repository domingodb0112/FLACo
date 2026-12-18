"""Pruebas de config (PLAN_DE_PRUEBAS.md TC-INF-007 y seguridad de secretos)."""

from pathlib import Path

import pytest

from src.config import ConfigError, load_settings, read_env_file

SECRET = "clave-super-secreta-123456"


def test_read_env_file_con_comillas_y_comentarios(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        '# comentario\nSLSK_PASSWORD="Maria#1"\nA=1\n\nB = dos \nSIN_IGUAL\n', encoding="utf-8"
    )
    assert read_env_file(env) == {"SLSK_PASSWORD": "Maria#1", "A": "1", "B": "dos"}


def test_carga_valores_y_rutas_relativas(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    s = load_settings(
        {"SLSKD_API_KEY": SECRET, "DOWNLOADS_DIR": "./dl", "SLSKD_SHARE_DIR": str(tmp_path / "lib")},
        tmp_path,
    )
    assert s.slskd_url == "http://127.0.0.1:5030"
    assert s.downloads_dir == (tmp_path / "dl").resolve()
    assert s.library_dir == tmp_path / "lib"
    assert s.min_search_interval_sec == 15.0


def test_library_dir_tiene_prioridad(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    s = load_settings(
        {"SLSKD_API_KEY": SECRET, "LIBRARY_DIR": str(tmp_path / "a"), "SLSKD_SHARE_DIR": str(tmp_path / "b")},
        tmp_path,
    )
    assert s.library_dir == tmp_path / "a"


def test_tc_inf_007_falta_api_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="SLSKD_API_KEY"):
        load_settings({"SLSKD_URL": "http://x"}, tmp_path)


@pytest.mark.parametrize("value", ["5", "abc"])
def test_intervalo_inseguro_o_invalido(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="MIN_SEARCH_INTERVAL_SEC"):
        load_settings({"SLSKD_API_KEY": SECRET, "MIN_SEARCH_INTERVAL_SEC": value}, tmp_path)


def test_library_dir_inexistente(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="LIBRARY_DIR"):
        load_settings({"SLSKD_API_KEY": SECRET, "LIBRARY_DIR": str(tmp_path / "nope")}, tmp_path)


def test_repr_no_expone_api_key(tmp_path: Path) -> None:
    s = load_settings({"SLSKD_API_KEY": SECRET}, tmp_path)
    assert SECRET not in repr(s)
    assert SECRET not in str(s)
