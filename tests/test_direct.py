"""Conexión directa: señales, puente local, mensajes y cola."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from src.direct import Assembler, Bridge, Signal, shared_files, split_signal
from src.downloads import CatalogNeeded
from src.slskd_client import SlskdClient
from tests.test_downloads import SIZE, Rig, remote


def test_senal_en_partes_y_desordenada() -> None:
    data = "Ab+/" * 200
    parts = split_signal("0123456789abcdef", "o", data)
    assert len(parts) == 3
    assert max(map(len, parts)) < 340
    a = Assembler()
    assert a.add("ana", parts[2]) is None
    assert a.add("leo", parts[1]) is None  # otro usuario no completa la señal de ana
    assert a.add("ana", parts[0]) is None
    assert a.add("ana", parts[1]) == Signal("ana", "0123456789abcdef", "o", data)


@pytest.mark.parametrize("text", ["FLACo1 hola", "FLACo1 0123456789abcdef o 3/2 abc",
                                  "FLACo1 0123456789abcdef x 1/1 abc",
                                  "FLACo1 0123456789abcdef o 1/1 <script>"])
def test_senales_invalidas_se_ignoran(text: str) -> None:
    assert Assembler().add("ana", text) is None


def test_senal_imposible() -> None:
    for data in ("", "a" * 10_000, "con espacios"):
        with pytest.raises(ValueError, match="señal"):
            split_signal("0123456789abcdef", "o", data)


def test_puente_solo_entrega_lo_compartido(tmp_path: Path) -> None:
    share = tmp_path / "500"
    (share / "Salsa").mkdir(parents=True)
    (share / "Salsa" / "a.flac").write_bytes(b"0123456789")
    (share / "notas.txt").write_text("privado")
    (tmp_path / "fuera.flac").write_bytes(b"x")
    files = shared_files(share, ("flac",))
    assert {k: v[1] for k, v in files.items()} == {"500\\Salsa\\a.flac": 10}
    got: list[tuple[str, int, bytes]] = []

    def write(item: str, offset: int, data: bytes) -> bool:
        got.append((item, offset, data))
        return item == "ok"

    bridge = Bridge(find=lambda n: files[n][0] if n in files else None, write=write)
    try:
        def get(name: str, start: str = "0", base: str = bridge.url) -> httpx.Response:
            return httpx.get(f"{base}/s", params={"p": name, "f": start, "u": "ana"})

        assert get("500\\Salsa\\a.flac").content == b"0123456789"
        assert get("500\\Salsa\\a.flac", "7").content == b"789"
        assert get("500\\Salsa\\a.flac", "11").status_code == 416
        for name in ("500\\notas.txt", "500\\..\\fuera.flac", str(tmp_path / "fuera.flac"), ""):
            assert get(name).status_code == 404
        assert get("500\\Salsa\\a.flac", base=bridge.url[:-3] + "zzz").status_code == 404
        assert httpx.post(f"{bridge.url}/r", params={"i": "ok", "f": 5}, content=b"abc").status_code == 200
        assert httpx.post(f"{bridge.url}/r", params={"i": "no", "f": 5}, content=b"abc").status_code == 409
        assert httpx.post(f"{bridge.url}/r", params={"i": "ok"}, content=b"abc").status_code == 404
        assert got == [("ok", 5, b"abc"), ("no", 5, b"abc")]
        assert bridge.sending() == []
    finally:
        bridge.close()


def test_mensajes_solo_toma_los_de_flaco() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api/v0")
        if req.method == "GET" and path == "/conversations":
            return httpx.Response(200, json=[{"username": "ana", "hasUnAcknowledgedMessages": True},
                                             {"username": "leo", "hasUnAcknowledgedMessages": False}])
        if req.method == "GET":
            base = {"username": "ana", "direction": "In", "isAcknowledged": False, "wasReplayed": False}
            return httpx.Response(200, json={"username": "ana", "messages": [
                {**base, "id": 1, "message": "hola, ¿cómo estás?"}, {**base, "id": 2, "message": "FLACo1 uno"},
                {**base, "id": 3, "message": "FLACo1 viejo", "wasReplayed": True},
                {**base, "id": 4, "message": "FLACo1 mío", "direction": "Out"},
                {**base, "id": 5, "message": "FLACo1 leído", "isAcknowledged": True}]})
        seen.append(f"{req.method} {path} {req.content.decode()}")
        return httpx.Response(200)

    client = SlskdClient("http://x", "k", transport=httpx.MockTransport(handler))
    assert client.take_messages("FLACo1") == (("ana", "FLACo1 uno"),)
    client.send_message("ana b", 'di "x"')
    assert seen == ["PUT /conversations/ana/2 ", "PUT /conversations/ana/3 ",
                    'POST /conversations/ana b ' + json.dumps('di "x"')]


def body(n: int) -> bytes:
    return b"fLaC" + b"x" * (n - 4)


def test_descarga_directa_con_corte_pausa_y_reapertura(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [])
    m = rig.manager
    m.set_catalog("compa", [("500\\Salsa\\Ana - Uno.flac", 100), ("500\\Rock\\Leo - Dos.flac", 50), ("500\\x.exe", 9)])
    assert [g["n"] for g in m.browse("compa")] == ["Rock", "Salsa"]
    assert m.add_folders("compa", ["Salsa"]) == 1
    assert m.direct_waiting() == ["compa"]
    item = m.direct_next("compa")
    assert item is not None
    key, data = str(item["id"]), body(100)
    assert item["from"] == 0
    assert m.direct_next("compa") is None
    assert m.direct_write(key, 0, data[:40])
    assert not m.direct_write(key, 10, b"zz")  # bloque fuera de orden
    assert not m.direct_write(key, 40, b"z" * 61)  # más de lo anunciado
    m.direct_end(key, "enlace")
    assert rig.states() == {"Uno": "wait"}

    item = m.direct_next("compa")
    assert item is not None
    assert item["from"] == 40
    assert m.direct_write(key, 40, data[40:60])
    m.pause(True)
    assert not m.direct_write(key, 60, data[60:])
    m.direct_end(key, "")
    assert m.direct_next("compa") is None
    assert m.direct_waiting() == []
    m.close()

    m = rig.manager = rig.make()
    m.pause(False)
    assert m.is_direct("compa")
    with pytest.raises(CatalogNeeded):
        m.add_list("Dos - Leo", "x", best_effort=True, friend="compa")
    item = m.direct_next("compa")
    assert item is not None
    assert item["from"] == 60
    assert m.direct_write(key, 60, data[60:])
    m.direct_end(key, "")
    assert rig.states() == {"Uno": "flac"}
    assert (rig.out / "compa" / "Salsa" / "Ana - Uno.flac").read_bytes() == data


def test_directa_danada_se_reintenta_y_falla(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [])
    rig.manager.set_catalog("compa", [("500\\A\\Ana - Uno.flac", 10), ("500\\B\\x.flac", 5)])
    rig.manager.add_folders("compa", ["A"])
    for _ in range(3):
        item = rig.manager.direct_next("compa")
        assert item is not None
        assert item["from"] == 0
        assert rig.manager.direct_write(str(item["id"]), 0, b"no es flac")
        rig.manager.direct_end(str(item["id"]), "")
    assert rig.states() == {"Uno": "fail"}
    assert rig.manager.direct_next("compa") is None


def test_la_cola_normal_no_toca_a_los_directos(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [remote("A\\Ana - Uno.flac"), remote("B\\x.flac")])
    rig.manager.set_catalog("compa", [(f.filename, SIZE) for f in rig.api.files])
    rig.manager.add_folders("compa", ["A"])
    assert rig.manager._friend_once() == 1.0
    assert rig.api.requested == []


def test_cancelar_una_directa_borra_lo_parcial(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [])
    m = rig.manager
    m.set_catalog("compa", [("500\\A\\Ana - Uno.flac", 100), ("500\\B\\x.flac", 5)])
    m.add_folders("compa", ["A"])
    item = m.direct_next("compa")
    assert item is not None
    key = str(item["id"])
    assert m.direct_write(key, 0, body(100)[:40])
    assert len(list((tmp_path / "estado" / "partes").iterdir())) == 1
    m.cancel_item(key)
    assert not m.direct_write(key, 40, body(100)[40:])
    m.direct_end(key, "")
    assert rig.states() == {"Uno": "cancel"}
    assert list((tmp_path / "estado" / "partes").iterdir()) == []
    assert m.direct_waiting() == []
