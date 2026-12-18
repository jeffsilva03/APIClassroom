import io
import json
import time
from unittest.mock import AsyncMock

import jwt
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

from classroom_app.app import create_app
from classroom_app.config import Settings
from classroom_app.courses import Courses
from classroom_app.documents import Documents
from classroom_app.errors import ServiceError
from classroom_app.google import GoogleClient, budget, google_error
from classroom_app.materials import Materials, attachments
from classroom_app.pdf_worker import extract
from classroom_app.security import TokenVerifier


@pytest.fixture(autouse=True)
def reset_budget():
    marker = budget.set(None)
    yield
    budget.reset(marker)


@pytest.fixture
def settings():
    return Settings(public_url="http://testserver", issuer="https://issuer.example/", owner_sub="owner")


@pytest.fixture
def google():
    return AsyncMock()


@pytest.mark.parametrize("archived,expected", [(False, ["1", "course-demo"]), (True, ["1", "2", "course-demo"])])
async def test_active_filter_pagination_dedup(settings, google, archived, expected):
    google.get.side_effect = [
        {"courses": [{"id": "1", "name": "Nuvem", "courseState": "ACTIVE"}, {"id": "2", "name": "Antiga", "courseState": "ARCHIVED"}], "nextPageToken": "next"},
        {"courses": [{"id": "course-demo", "name": "Projeto Integrador - Turma Exemplo", "courseState": "ACTIVE"}, {"id": "1", "name": "Nuvem", "courseState": "ACTIVE"}]},
    ]
    result = await Courses(google, settings).all(archived)
    assert [i["id"] for i in result] == expected
    assert google.get.call_args_list[1].args[1]["pageToken"] == "next"
    assert google.get.call_args_list[0].args[1]["courseStates"] == (["ACTIVE", "ARCHIVED"] if archived else "ACTIVE")


@pytest.mark.parametrize("query", ["automacao", "AUTOMAÇÃO", "Projeto Integrador", "Extensao", "Turma Exemplo"])
async def test_shared_aliases(settings, google, query):
    google.get.return_value = {"courses": [{"id": "course-demo", "name": "Projeto Integrador - Turma Exemplo", "courseState": "ACTIVE"}]}
    result = await Courses(google, settings).search(query)
    assert len(result["disciplinas"]) == 1
    assert not result["ambigua"]


async def test_ambiguity(settings, google):
    google.get.return_value = {"courses": [{"id": str(n), "name": f"Backend {n}", "courseState": "ACTIVE"} for n in (1, 2)]}
    assert (await Courses(google, settings).search("back"))["ambigua"]


def test_attachment_types_and_missing_data():
    assert attachments({}) == []
    assert len(attachments({"materials": [{"link": {"url": "https://example.com"}}, {"driveFile": {"driveFile": {"id": "abc", "title": "notes.pdf"}}}, {"youtubeVideo": {"id": "x"}}, {"form": {"formUrl": "https://example.com"}}]})) == 4


async def test_file_binding_checks_all_pages(settings, google):
    courses = AsyncMock()
    courses.detail.return_value = {"id": "1"}
    m = Materials(google, courses)
    google.get.side_effect = [{"nextPageToken": "next"}, {"courseWorkMaterial": [{"id": "m", "materials": [{"driveFile": {"driveFile": {"id": "file"}}}]}]}]
    course, linked, material = await m.linked_file("1", "file")
    assert linked["id"] == "file"
    assert google.get.call_args_list[1].args[1]["pageToken"] == "next"


async def test_arbitrary_drive_id_rejected_before_download(settings, google):
    courses = AsyncMock()
    google.get.return_value = {}
    documents = Documents(google, Materials(google, courses), settings)
    with pytest.raises(ServiceError, match="Arquivo não encontrado"):
        await documents.read("1", "arbitrary")
    google.download.assert_not_called()


@pytest.mark.parametrize("mime,size,can_download,code", [("image/png", 10, True, "tipo_invalido"), ("application/pdf", 30 * 1024 * 1024, True, "pdf_grande"), ("application/pdf", 10, False, "download_proibido")])
async def test_pdf_preflight(settings, google, mime, size, can_download, code):
    materials = AsyncMock()
    materials.linked_file.return_value = ({}, {}, {})
    google.get.return_value = {"mimeType": mime, "size": str(size), "capabilities": {"canDownload": can_download}}
    with pytest.raises(ServiceError) as err:
        await Documents(google, materials, settings).read("1", "file")
    assert err.value.code == code
    google.download.assert_not_called()


async def test_pdf_page_limit(settings, google):
    with pytest.raises(ServiceError) as err:
        await Documents(google, AsyncMock(), settings).read("1", "file", 1, 6)
    assert err.value.code == "paginas_invalidas"


def test_blank_scanned_and_out_of_range():
    writer = PdfWriter()
    for _ in range(7):
        writer.add_blank_page(width=100, height=100)
    stream = io.BytesIO()
    writer.write(stream)
    result = extract(stream.getvalue(), 1, 5, 0)
    assert result["total_paginas"] == 7
    assert result["continuacao"] == {"pagina_inicio": 6, "offset": 0}
    assert all(p["sem_texto_extraivel"] for p in result["paginas"])
    with pytest.raises(ValueError, match="pagina_inexistente"):
        extract(stream.getvalue(), 8, 9, 0)


def test_long_page_continuation_does_not_drop_text():
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 10 Tf 10 700 Td (" + b"ABCD" * 6000 + b") Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    first = extract(output.getvalue(), 1, 1, 0)
    assert len(first["paginas"][0]["texto"]) == 18000
    assert first["continuacao"] == {"pagina_inicio": 1, "offset": 18000}
    second = extract(output.getvalue(), 1, 1, 18000)
    assert first["paginas"][0]["texto"] + second["paginas"][0]["texto"] == "ABCD" * 6000
    assert second["continuacao"] is None


async def test_corrupt_pdf_is_sanitized(settings, google):
    materials = AsyncMock()
    materials.linked_file.return_value = ({}, {}, {})
    google.get.return_value = {"mimeType": "application/pdf", "size": "8"}
    google.download.return_value = b"not a pdf"
    with pytest.raises(ServiceError) as error:
        await Documents(google, materials, settings).read("1", "file")
    assert error.value.code == "pdf_invalido"


@pytest.mark.parametrize("status,code", [(401, "google_reautorizar"), (403, "google_sem_permissao"), (404, "nao_encontrado"), (429, "quota_google"), (503, "google_indisponivel")])
def test_sanitized_google_errors(status, code):
    assert google_error(status).code == code


async def test_missing_credentials(settings):
    with pytest.raises(ServiceError) as err:
        await GoogleClient(settings).token("classroom")
    assert err.value.status == 503


def test_private_endpoints_require_auth(settings, google):
    with TestClient(create_app(settings, google)) as client:
        for path in ("/mcp", "/disciplinas", "/integracao", "/disciplinas/1/arquivos/file/texto"):
            r = client.post(path, json={}) if path == "/mcp" else client.get(path)
            assert r.status_code == 401
            assert "resource_metadata" in r.headers["www-authenticate"]
        assert client.get("/health").status_code == 200
        assert client.get("/.well-known/oauth-protected-resource").json()["resource"] == "http://testserver/mcp"
    google.get.assert_not_called()


@pytest.fixture
def signed(settings):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "test"}
    verifier = TokenVerifier(settings)
    verifier.keys = [jwk]
    verifier.cached_at = time.monotonic()
    def make(**updates):
        claims = {"sub": "owner", "aud": settings.resource, "iss": settings.issuer, "iat": int(time.time()), "exp": int(time.time()) + 300, "scope": "classroom:read"} | updates
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})
    return verifier, make


@pytest.mark.parametrize("updates,code", [({"exp": 1}, "token_invalido"), ({"sub": "other"}, "identidade_nao_autorizada"), ({"aud": "google-drive"}, "token_invalido"), ({"iss": "https://other/"}, "token_invalido"), ({"scope": ""}, "escopo_insuficiente")])
async def test_tokens(settings, signed, updates, code):
    verifier, make = signed
    with pytest.raises(ServiceError) as err:
        await verifier.verify(make(**updates))
    assert err.value.code == code


async def test_owner_uses_exact_auth0_identity_even_when_emails_match(settings, signed):
    verifier, make = signed
    settings.owner_sub = "google-oauth2|google-owner"
    profile = {"email": "owner@example.com", "email_verified": True}
    with pytest.raises(ServiceError) as error:
        await verifier.verify(make(sub="auth0|database-owner", **profile))
    assert error.value.code == "identidade_nao_autorizada"
    assert (await verifier.verify(make(sub=settings.owner_sub, **profile)))["sub"] == settings.owner_sub


def test_rate_limit_and_origin(settings, google, signed):
    verifier, make = signed
    google.get.return_value = {}
    with TestClient(create_app(settings, google, verifier)) as client:
        headers = {"Authorization": "Bearer " + make()}
        assert client.get("/disciplinas", headers=headers | {"Origin": "https://evil.example"}).status_code == 403
        for _ in range(60):
            assert client.get("/disciplinas", headers=headers).status_code == 200
        assert client.get("/disciplinas", headers=headers).status_code == 429


@pytest.mark.parametrize("origin", [None, "http://testserver", "https://chatgpt.com", "https://chat.openai.com", "https://claude.ai"])
def test_mcp_wire_initialization_schemas_and_tool(settings, google, signed, origin):
    verifier, make = signed
    google.get.return_value = {"courses": [{"id": "1", "name": "Teste unitário", "courseState": "ACTIVE"}]}
    with TestClient(create_app(settings, google, verifier)) as client:
        headers = {"Authorization": "Bearer " + make(), "Accept": "application/json, text/event-stream"}
        if origin is not None:
            headers["Origin"] = origin
        def rpc(method, params):
            r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()["result"]
        initialized = rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "tests", "version": "1"}})
        assert initialized["serverInfo"]["name"] == "APIClassroom"
        headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
        notification = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
        assert notification.status_code == 202 and not notification.content
        tools = rpc("tools/list", {})["tools"]
        assert len(tools) == 17
        assert {"listar_disciplinas", "buscar_disciplina", "detalhar_disciplina", "listar_materiais", "buscar_materiais", "listar_arquivos", "ler_pdf", "pesquisar_documentos", "listar_avisos", "listar_atividades", "verificar_integracao", "detalhar_atividade", "buscar_atividades", "consultar_entregas", "inspecionar_anexo", "listar_conteudo_zip", "ler_arquivo_zip"} == {t["name"] for t in tools}
        assert all(t["annotations"]["readOnlyHint"] and t["inputSchema"]["type"] == "object" for t in tools)
        result = rpc("tools/call", {"name": "listar_disciplinas", "arguments": {}})
        assert result["structuredContent"]["disciplinas"][0]["id"] == "1"
        failure = rpc("tools/call", {"name": "ler_pdf", "arguments": {"disciplina_id": "1", "arquivo_id": "unrelated"}})
        assert failure["isError"] is True
        assert failure["structuredContent"]["erro"]["codigo"] == "arquivo_nao_vinculado"


@pytest.mark.parametrize("origin", ["https://evil.example", "https://chatgpt.com.evil.example", "https://chatgpt.com:444", "https://claude.ai.evil.example", "https://claude.ai:444", "null", ""])
def test_mcp_rejects_untrusted_origins(settings, google, signed, origin):
    verifier, make = signed
    with TestClient(create_app(settings, google, verifier)) as client:
        response = client.post("/mcp", json={}, headers={"Authorization": "Bearer " + make(), "Origin": origin})
        assert response.status_code == 403
        assert response.json()["erro"]["codigo"] == "origem_nao_permitida"
    google.get.assert_not_called()


def test_chatgpt_origin_does_not_authorize_or_bypass_host(settings, google, signed):
    verifier, make = signed
    with TestClient(create_app(settings, google, verifier)) as client:
        headers = {"Origin": "https://chatgpt.com", "Accept": "application/json, text/event-stream"}
        for token, status in [(None, 401), ("invalid", 401), (make(sub="other"), 403), (make(scope=""), 403), (make(exp=1), 401)]:
            auth = {"Authorization": "Bearer " + token} if token else {}
            assert client.post("/mcp", json={}, headers=headers | auth).status_code == status
        headers["Authorization"] = "Bearer " + make()
        assert client.post("/mcp", json={}, headers=headers | {"Host": "evil.example"}).status_code == 421
        assert client.post("/mcp", json={}, headers=headers | {"Host": "testserver.evil.example"}).status_code == 421
        assert client.post("/mcp", content="{}", headers=headers | {"Content-Type": "text/plain"}).status_code == 400
        assert client.post("/mcp", json={}, headers=headers | {"Accept": "text/plain"}).status_code == 406
    google.get.assert_not_called()


def test_mcp_diagnostics_never_records_sensitive_values(settings, google, signed, monkeypatch):
    verifier, make = signed
    settings.mcp_diagnostics = True
    records = []
    monkeypatch.setattr("classroom_app.diagnostics.logger.info", records.append)
    token = make()
    with TestClient(create_app(settings, google, verifier)) as client:
        headers = {"Authorization": "Bearer " + token, "Origin": "https://chatgpt.com", "Accept": "application/json, text/event-stream", "Cookie": "private-cookie-sentinel"}
        client.post("/mcp?private-query-sentinel", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"private": "private-body-sentinel"}}, headers=headers)
        client.post("/mcp", json={}, headers=headers | {"Origin": "https://private-origin-sentinel.example"})
        client.post("/mcp", json={})
    serialized = "".join(records)
    for secret in (token, "private-cookie-sentinel", "private-query-sentinel", "private-body-sentinel", "private-origin-sentinel"):
        assert secret not in serialized
    rows = [json.loads(r) for r in records]
    assert all(set(r) == {"method", "route", "status", "duration_ms", "reason"} for r in rows)
    assert "tools/list:auth_presente:origin_chatgpt" in rows[0]["reason"]
    assert rows[1]["status"] == 403 and rows[1]["reason"].startswith("origem_nao_permitida:")
    assert rows[2]["status"] == 401 and "auth_ausente:origin_ausente" in rows[2]["reason"]


def test_activity_mcp_calls_with_owner_and_structured_results(settings, google, signed):
    verifier, make = signed
    task = {"id": "a", "courseId": "1", "state": "PUBLISHED", "title": "Docker", "description": "Descrição integral", "workType": "SHORT_ANSWER_QUESTION"}
    async def get(path, params=None, **kwargs):
        if path == "courses":
            return {"courses": [{"id": "1", "name": "DevOps", "courseState": "ACTIVE"}]}
        if path.endswith("studentSubmissions"):
            assert params["userId"] == "me"
            return {"studentSubmissions": [{"id": "s", "courseId": "1", "courseWorkId": "a", "state": "TURNED_IN"}]}
        if path.endswith("courseWork/a"):
            return task
        if path.endswith("courseWork"):
            return {"courseWork": [task]}
        return {}
    google.get.side_effect = get
    with TestClient(create_app(settings, google, verifier)) as client:
        headers = {"Authorization": "Bearer " + make(), "Origin": "https://chatgpt.com", "Accept": "application/json, text/event-stream"}
        for name, args, key in [("listar_atividades", {"disciplina_id": "1"}, "itens"), ("detalhar_atividade", {"disciplina_id": "1", "atividade_id": "a"}, "atividade"), ("buscar_atividades", {"consulta": "docker", "prazo": "sem_prazo"}, "resultados"), ("consultar_entregas", {"disciplina_id": "1"}, "entregas")]:
            response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, headers=headers)
            assert response.status_code == 200
            result = response.json()["result"]
            assert not result.get("isError") and result["structuredContent"][key]


def test_diagnostic_capability_comes_from_endpoint_not_json(settings, google, signed):
    verifier, make = signed
    settings.classroom_credentials = json.dumps({"scopes": ["https://www.googleapis.com/auth/classroom.coursework.me.readonly"]})
    google.scopes = lambda: []
    allowed = False
    async def get(path, params=None, **kwargs):
        if path == "courses":
            return {"courses": [{"id": "1"}]}
        if "courseWork" in path and not allowed:
            raise ServiceError("escopo_google_insuficiente", "Faltou escopo", 403)
        return {}
    google.get.side_effect = get
    with TestClient(create_app(settings, google, verifier)) as client:
        headers = {"Authorization": "Bearer " + make()}
        assert client.get("/integracao", headers=headers).json()["atividades"] == "capacidade_nao_autorizada"
        allowed = True
        assert client.get("/integracao", headers=headers).json()["atividades"] == "autorizadas"


async def test_google_retries_only_transient_errors(settings, monkeypatch):
    original = httpx.AsyncClient
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(503 if len(calls) < 3 else 200, json={"courses": []})
    monkeypatch.setattr("classroom_app.google.httpx.AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    google = GoogleClient(settings)
    google.token = AsyncMock(return_value="unit-test-token")
    assert await google.get("courses") == {"courses": []}
    assert len(calls) == 3


@pytest.mark.parametrize("mode", ["permission", "network"])
async def test_google_failures_do_not_appear_as_empty_results(settings, monkeypatch, mode):
    original = httpx.AsyncClient
    calls = []
    def handler(request):
        calls.append(request)
        if mode == "network":
            raise httpx.ConnectError("private-sentinel", request=request)
        return httpx.Response(403, json={"error": {"message": "private-sentinel"}})
    monkeypatch.setattr("classroom_app.google.httpx.AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    google = GoogleClient(settings)
    google.token = AsyncMock(return_value="unit-test-token")
    with pytest.raises(ServiceError) as error:
        await google.get("courses")
    assert len(calls) == (1 if mode == "permission" else 3)
    assert "private-sentinel" not in json.dumps(error.value.payload())


async def test_download_stops_at_byte_limit(settings, monkeypatch):
    original = httpx.AsyncClient
    monkeypatch.setattr("classroom_app.google.httpx.AsyncClient", lambda **kw: original(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"12345678")), **kw))
    settings.max_pdf_bytes = 4
    google = GoogleClient(settings)
    google.token = AsyncMock(return_value="unit-test-token")
    with pytest.raises(ServiceError) as error:
        await google.download("file")
    assert error.value.code == "pdf_grande"
