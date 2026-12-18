"""Pruebas de slskd_client contra el contrato HTTP /api/v0 (PLAN_DE_PRUEBAS.md §4.4)."""

import json
import logging
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from src.models import RemoteFile
from src.slskd_client import (
    SlskdAuthError,
    SlskdClient,
    SlskdConnectionError,
    SlskdEnqueueError,
    SlskdError,
    SlskdNotFoundError,
    SlskdProtocolError,
    SlskdTimeoutError,
    TransferState,
)

API_KEY = "api-key-secreta-que-no-debe-filtrarse-123"
FIXTURE = Path(__file__).parent / "fixtures" / "search_responses.json"
Handler = Callable[[httpx.Request], httpx.Response]


def client(handler: Handler, *, sleeps: list[float] | None = None, max_retries: int = 3) -> SlskdClient:
    record = sleeps if sleeps is not None else []
    return SlskdClient(
        "http://slskd.test",
        API_KEY,
        transport=httpx.MockTransport(handler),
        max_retries=max_retries,
        sleep=record.append,
    )


def json_response(status: int, body: object) -> httpx.Response:
    return httpx.Response(status, json=body)


# --- Happy path -----------------------------------------------------------------


def test_tc_api_001_iniciar_busqueda() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = json.loads(req.content)
        return json_response(200, {"id": body["id"], "searchText": body["searchText"], "state": "InProgress",
                                   "isComplete": False, "responseCount": 0, "fileCount": 0})

    search_id = client(handler).start_search("Fuerza Regida TQM")
    req = seen[0]
    assert req.method == "POST"
    assert req.url.path == "/api/v0/searches"
    assert req.headers["X-API-Key"] == API_KEY
    assert json.loads(req.content)["searchText"] == "Fuerza Regida TQM"
    assert search_id == json.loads(req.content)["id"]
    assert len(search_id) == 36


def test_tc_api_002_respuestas_desde_fixture_real() -> None:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    peers = client(lambda req: json_response(200, raw)).search_responses("abc")
    assert len(peers) == 7
    p1 = peers[0]
    assert p1.username == "peer1"
    assert p1.has_free_upload_slot is True
    f = p1.files[0]
    assert isinstance(f, RemoteFile)
    assert f.extension == "flac"  # en el JSON real "extension" viene vacío
    assert f.bit_depth == 16
    assert f.sample_rate == 44100
    assert f.length == 158
    mp3 = peers[4].files[0]
    assert mp3.extension == "mp3"
    assert mp3.bit_rate == 320


def test_tc_api_002_locked_files_se_marcan_bloqueados() -> None:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    peers = client(lambda req: json_response(200, raw)).search_responses("abc")
    locked = peers[6]
    assert [f.is_locked for f in locked.files] == [True]


def test_tc_api_002b_estado_de_busqueda() -> None:
    body = {"id": "abc", "state": "Completed, TimedOut", "isComplete": True, "responseCount": 52,
            "fileCount": 124, "searchText": "x"}
    status = client(lambda req: json_response(200, body)).search_status("abc")
    assert status.is_complete is True
    assert status.response_count == 52


def test_tc_api_003_borrar_busqueda() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(204)

    client(handler).delete_search("abc")
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == "/api/v0/searches/abc"


@pytest.mark.parametrize(
    "response",
    [httpx.Response(201), json_response(201, {"enqueued": [{"filename": "x"}], "failed": []})],
)
def test_tc_api_004_encolar_con_o_sin_body(response: httpx.Response) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return response

    file = RemoteFile("@@s\\A\\01 - X.flac", 25_000_000)
    client(handler).enqueue_download("peer 1", file)
    assert seen[0].method == "POST"
    assert seen[0].url.raw_path == b"/api/v0/transfers/downloads/peer%201"
    assert json.loads(seen[0].content) == [{"filename": "@@s\\A\\01 - X.flac", "size": 25_000_000}]


def test_tc_api_004c_encolar_no_reintenta_error_500() -> None:
    """Visto en vivo: slskd tarda ~10 s y responde 500 cuando el peer no contesta; reintentar no sirve."""
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500)

    with pytest.raises(SlskdError, match="500"):
        client(handler, sleeps=sleeps).enqueue_download("u", RemoteFile("x.flac", 1))
    assert len(calls) == 1
    assert sleeps == []


def test_tc_api_004b_encolado_rechazado() -> None:
    body = {"enqueued": [], "failed": [{"filename": "x", "message": "rejected"}]}
    with pytest.raises(SlskdEnqueueError):
        client(lambda req: json_response(201, body)).enqueue_download("u", RemoteFile("x", 1))


def _downloads_body(states: list[str]) -> dict[str, object]:
    return {
        "username": "u",
        "directories": [{
            "directory": "@@s\\A",
            "fileCount": len(states),
            "files": [
                {"id": f"id{i}", "username": "u", "filename": f"@@s\\A\\{i}.flac", "size": 100,
                 "state": st, "bytesTransferred": 50, "percentComplete": 50.0}
                for i, st in enumerate(states)
            ],
        }],
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Requested", TransferState.REQUESTED),
        ("Initializing", TransferState.INITIALIZING),
        ("Queued, Remotely", TransferState.QUEUED),
        ("Queued, Locally", TransferState.QUEUED),
        ("InProgress", TransferState.IN_PROGRESS),
        ("Completed, Succeeded", TransferState.SUCCEEDED),
        ("Completed, Errored", TransferState.ERRORED),
        ("Completed, Rejected", TransferState.REJECTED),
        ("Completed, TimedOut", TransferState.TIMED_OUT),
        ("Completed, Cancelled", TransferState.CANCELLED),
        ("Completed, Failed", TransferState.FAILED),
        ("Algo, Nuevo", TransferState.UNKNOWN),
    ],
)
def test_tc_api_005_mapeo_de_estados(raw: str, expected: TransferState) -> None:
    transfers = client(lambda req: json_response(200, _downloads_body([raw]))).user_downloads("u")
    assert transfers[0].state is expected
    assert transfers[0].raw_state == raw
    assert transfers[0].filename == "@@s\\A\\0.flac"


def test_tc_api_005b_estados_terminales() -> None:
    assert TransferState.SUCCEEDED.is_terminal
    assert TransferState.REJECTED.is_terminal
    assert not TransferState.QUEUED.is_terminal
    assert not TransferState.UNKNOWN.is_terminal


def test_tc_api_005c_usuario_sin_descargas_404_es_vacio() -> None:
    assert client(lambda req: httpx.Response(404)).user_downloads("u") == ()


def test_tc_api_006_cancelar_descarga() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(204)

    client(handler).cancel_download("u", "id0")
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == "/api/v0/transfers/downloads/u/id0"
    assert seen[0].url.params["remove"] == "true"


def test_application_estado_de_sesion() -> None:
    body = {"server": {"state": "Connected, LoggedIn", "isLoggedIn": True}, "version": {"current": "0.26.2"}}
    status = client(lambda req: json_response(200, body)).application()
    assert status.is_logged_in is True
    assert status.state == "Connected, LoggedIn"


# --- Failure injection ------------------------------------------------------------


@pytest.mark.parametrize("code", [401, 403])
def test_tc_api_007_auth_sin_reintentos(code: int) -> None:
    calls: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(code)

    with pytest.raises(SlskdAuthError):
        client(handler).application()
    assert len(calls) == 1


def test_tc_api_008_conexion_rechazada_reintentos_acotados() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("connection refused")

    with pytest.raises(SlskdConnectionError):
        client(handler, sleeps=sleeps, max_retries=3).application()
    assert len(calls) == 4  # 1 intento + 3 reintentos
    assert sleeps == [0.5, 1.0, 2.0]  # backoff exponencial, sin esperas reales


def test_tc_api_009_timeout() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(SlskdTimeoutError):
        client(handler, max_retries=2).search_status("abc")


def test_tc_api_010_error_transitorio_se_recupera() -> None:
    responses = [httpx.Response(503), json_response(200, {"server": {"state": "x", "isLoggedIn": True}})]
    sleeps: list[float] = []
    status = client(lambda req: responses.pop(0), sleeps=sleeps).application()
    assert status.is_logged_in is True
    assert sleeps == [0.5]


def test_tc_api_010b_error_500_persistente() -> None:
    with pytest.raises(SlskdError, match="500"):
        client(lambda req: httpx.Response(500), max_retries=1).application()


def test_tc_api_011_busqueda_no_encontrada() -> None:
    with pytest.raises(SlskdNotFoundError):
        client(lambda req: httpx.Response(404)).search_status("borrada")


def test_tc_api_011b_otro_4xx() -> None:
    with pytest.raises(SlskdError, match="400"):
        client(lambda req: httpx.Response(400)).start_search("x")


def test_tc_api_012_json_truncado() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{ "id": ', headers={"content-type": "application/json"})

    with pytest.raises(SlskdProtocolError):
        client(handler).search_status("abc")


@pytest.mark.parametrize(
    "body",
    [
        [],  # lista en vez de objeto
        {"id": "abc", "isComplete": "si", "responseCount": 0, "fileCount": 0, "state": "x"},
        {"id": "abc", "state": "x"},
    ],
)
def test_tc_api_013_tipos_incorrectos_en_estado(body: object) -> None:
    with pytest.raises(SlskdProtocolError):
        client(lambda req: json_response(200, body)).search_status("abc")


def test_tc_api_013b_archivo_corrupto_se_omite_sin_romper_el_peer() -> None:
    body = [{
        "username": "u", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 10,
        "files": [
            {"filename": "a.flac", "size": "not_an_int"},
            {"filename": "b.flac", "size": True},
            {"filename": "c.flac", "size": 30_000_000, "bitDepth": "16"},
            {"filename": "d.flac", "size": 30_000_000},
        ],
        "lockedFiles": [],
    }]
    peers = client(lambda req: json_response(200, body)).search_responses("abc")
    assert [f.filename for f in peers[0].files] == ["d.flac"]


@pytest.mark.parametrize(
    "body",
    [
        {"no": "lista"},
        [{"username": 5, "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 0, "files": []}],
        [{"username": "u", "hasFreeUploadSlot": "si", "queueLength": 0, "uploadSpeed": 0, "files": []}],
        [{"username": "u", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 0, "files": "x"}],
    ],
)
def test_tc_api_013c_estructura_de_peer_invalida(body: object) -> None:
    with pytest.raises(SlskdProtocolError):
        client(lambda req: json_response(200, body)).search_responses("abc")


def test_tc_api_013d_descargas_con_estructura_invalida() -> None:
    with pytest.raises(SlskdProtocolError):
        client(lambda req: json_response(200, {"directories": "x"})).user_downloads("u")


def test_tc_api_014_api_key_nunca_en_logs_ni_excepciones(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(SlskdError) as info:
        client(lambda req: httpx.Response(500, text=f"echo {API_KEY}"), max_retries=1).application()
    assert API_KEY not in str(info.value)
    assert API_KEY not in repr(info.value)
    assert API_KEY not in caplog.text
    assert API_KEY not in repr(client(lambda req: httpx.Response(204)))
