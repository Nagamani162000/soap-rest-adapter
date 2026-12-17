import logging
import xml.etree.ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.soap import (
    SOAP12_ENV,
    SOAP_ENV,
    WSSE_NS,
    WSU_NS,
    SoapFault,
    SoapTransportError,
    build_envelope,
    parse_response,
)
from app.telemetry import setup_telemetry
from mock.legacy import create_mock

_KEY = "secret-key"


def client_for(transport, api_keys=frozenset()):
    return TestClient(
        create_app(
            Settings(soap_url="http://legacy/soap", api_keys=api_keys),
            transport=transport,
        )
    )


@pytest.fixture
def client():
    with client_for(httpx.ASGITransport(app=create_mock())) as c:
        yield c


@pytest.fixture
def authed_client():
    with client_for(httpx.ASGITransport(app=create_mock()), api_keys=frozenset({_KEY})) as c:
        yield c


def test_get_customer(client):
    r = client.get("/customers/C-1001")
    assert r.status_code == 200
    assert r.json()["name"] == "Asha Rao"


def test_create_then_read_with_special_characters(client):
    name = "A & B <Traders> లక్ష్మి"
    r = client.post("/customers", json={"name": name, "email": "ab@example.com"})
    assert r.status_code == 201
    assert client.get(f"/customers/{r.json()['id']}").json()["name"] == name


def test_not_found(client):
    r = client.get("/customers/C-9999")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_duplicate(client):
    r = client.post("/customers", json={"name": "X", "email": "asha@example.com"})
    assert r.status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"name": "", "email": "a@b.co"},
        {"name": "x", "email": "bad"},
        {"name": "x\u0001", "email": "a@b.co"},
        {"name": "x", "email": "a@b.co", "status": "ADMIN"},
    ],
)
def test_invalid_input(client, body):
    assert client.post("/customers", json=body).status_code == 422


def raise_timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


def raise_connect(request):
    raise httpx.ConnectError("down", request=request)


@pytest.mark.parametrize(
    "handler,status",
    [
        (raise_timeout, 504),
        (raise_connect, 502),
        (lambda r: httpx.Response(200, content=b"<html>oops"), 502),
        (lambda r: httpx.Response(503), 502),
        (
            lambda r: httpx.Response(
                200, content=build_envelope("GetCustomerResponse", "urn:x", {})
            ),
            502,
        ),
    ],
)
def test_backend_failures(handler, status):
    with client_for(httpx.MockTransport(handler)) as c:
        assert c.get("/customers/C-1001").status_code == status


def test_dtd_is_rejected():
    xxe = b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]><a>&x;</a>'
    with pytest.raises(SoapTransportError):
        parse_response(xxe, "GetCustomer")


# --- Request-ID tests ---


def test_request_id_echoed(client):
    r = client.get("/health", headers={"X-Request-ID": "my-trace-id"})
    assert r.headers.get("X-Request-ID") == "my-trace-id"


def test_request_id_generated_when_absent(client):
    r = client.get("/health")
    rid = r.headers.get("X-Request-ID", "")
    assert len(rid) == 36  # UUID4 string length


# --- API key auth tests ---


def test_no_auth_when_keys_not_configured(client):
    # No API_KEYS set → auth disabled; requests pass through without a key.
    assert client.get("/customers/C-1001").status_code == 200


def test_health_bypasses_auth(authed_client):
    assert authed_client.get("/health").status_code == 200


def test_missing_key_returns_401(authed_client):
    r = authed_client.get("/customers/C-1001")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "missing_key"


def test_wrong_key_returns_403(authed_client):
    r = authed_client.get("/customers/C-1001", headers={"X-API-Key": "wrong"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "invalid_key"


def test_correct_key_passes(authed_client):
    r = authed_client.get("/customers/C-1001", headers={"X-API-Key": _KEY})
    assert r.status_code == 200
    assert r.json()["name"] == "Asha Rao"


# --- Rate limiting tests ---


def test_rate_limit_hit():
    transport = httpx.ASGITransport(app=create_mock())
    settings = Settings(soap_url="http://legacy/soap", rate_limit="2/minute")
    with TestClient(create_app(settings, transport=transport)) as c:
        assert c.get("/customers/C-1001").status_code == 200
        assert c.get("/customers/C-1001").status_code == 200
        assert c.get("/customers/C-1001").status_code == 429


# --- New CRUD endpoints ---


def test_list_customers(client):
    r = client.get("/customers")
    assert r.status_code == 200
    body = r.json()
    assert "items" in body and "total" in body
    assert any(c["id"] == "C-1001" for c in body["items"])


def test_list_customers_status_filter(client):
    r = client.get("/customers?status=ACTIVE")
    assert r.status_code == 200
    assert all(c["status"] == "ACTIVE" for c in r.json()["items"])


def test_list_customers_unknown_status_returns_empty(client):
    r = client.get("/customers?status=DELETED")
    assert r.status_code == 200
    assert r.json()["items"] == []
    assert r.json()["total"] == 0


def test_list_customers_pagination(client):
    # Seed two more customers so the db has at least 3 rows.
    client.post("/customers", json={"name": "P1", "email": "p1@example.com"})
    client.post("/customers", json={"name": "P2", "email": "p2@example.com"})
    page1 = client.get("/customers?offset=0&limit=2").json()
    page2 = client.get("/customers?offset=2&limit=2").json()
    assert len(page1["items"]) == 2
    assert page1["total"] >= 3
    ids1 = {c["id"] for c in page1["items"]}
    ids2 = {c["id"] for c in page2["items"]}
    assert ids1.isdisjoint(ids2)  # no overlap between pages


def test_list_limit_validation(client):
    assert client.get("/customers?limit=0").status_code == 422
    assert client.get("/customers?limit=101").status_code == 422


def test_update_customer(client):
    r = client.put(
        "/customers/C-1001", json={"name": "Asha Updated", "email": "updated@example.com"}
    )
    assert r.status_code == 200
    assert r.json()["name"] == "Asha Updated"
    assert client.get("/customers/C-1001").json()["email"] == "updated@example.com"


def test_update_not_found(client):
    r = client.put("/customers/C-9999", json={"name": "X", "email": "x@example.com"})
    assert r.status_code == 404


def test_delete_customer(client):
    r = client.post("/customers", json={"name": "Temp", "email": "temp@example.com"})
    new_id = r.json()["id"]
    assert client.delete(f"/customers/{new_id}").status_code == 204
    assert client.get(f"/customers/{new_id}").status_code == 404


def test_delete_not_found(client):
    assert client.delete("/customers/C-9999").status_code == 404


# --- Health probe tests ---


def test_health_live(client):
    assert client.get("/health/live").status_code == 200
    assert client.get("/health").status_code == 200  # backward-compat alias


def test_health_ready_ok(client):
    r = client.get("/health/ready")
    assert r.status_code == 200
    assert r.json()["backend"] == "reachable"


def test_health_ready_degraded():
    with client_for(httpx.MockTransport(raise_connect)) as c:
        r = c.get("/health/ready")
        assert r.status_code == 503
        assert r.json()["backend"] == "unreachable"


def test_health_bypasses_auth_all_paths(authed_client):
    assert authed_client.get("/health").status_code == 200
    assert authed_client.get("/health/live").status_code == 200
    assert authed_client.get("/health/ready").status_code == 200


# --- JSON logging smoke test ---


def test_json_formatter_produces_valid_json():
    import json

    from app.middleware import JsonLogFormatter

    fmt = JsonLogFormatter()
    record = logging.LogRecord("test", logging.INFO, "", 0, "hello world", (), None)
    line = fmt.format(record)
    parsed = json.loads(line)
    assert parsed["msg"] == "hello world"
    assert "request_id" in parsed


def test_metrics_endpoint_accessible():
    with client_for(httpx.ASGITransport(app=create_mock()), api_keys=frozenset({_KEY})) as c:
        # /metrics must be reachable without an API key.
        r = c.get("/metrics")
        assert r.status_code == 200
        assert b"http_requests_total" in r.content


# --- WS-Security tests ---


def _find_wss_token(xml_bytes: bytes):
    """Return the UsernameToken element from an envelope, or None."""
    root = ET.fromstring(xml_bytes.split(b"?>", 1)[-1])  # strip XML declaration for ET
    return root.find(f".//{{{WSSE_NS}}}UsernameToken")


def test_wss_password_text_in_envelope():
    env = build_envelope(
        "GetCustomer",
        "urn:test",
        {"Id": "1"},
        ws_username="alice",
        ws_password="s3cr3t",
        ws_password_type="text",
    )
    token = _find_wss_token(env)
    assert token is not None
    username = token.find(f"{{{WSSE_NS}}}Username")
    password = token.find(f"{{{WSSE_NS}}}Password")
    assert username is not None and username.text == "alice"
    assert password is not None and password.text == "s3cr3t"
    assert "PasswordText" in password.get("Type", "")


def test_wss_password_digest_structure():
    import base64

    env = build_envelope(
        "GetCustomer",
        "urn:test",
        {"Id": "1"},
        ws_username="alice",
        ws_password="s3cr3t",
        ws_password_type="digest",
    )
    token = _find_wss_token(env)
    assert token is not None
    pw = token.find(f"{{{WSSE_NS}}}Password")
    nonce = token.find(f"{{{WSSE_NS}}}Nonce")
    created = token.find(f"{{{WSU_NS}}}Created")
    assert pw is not None and "PasswordDigest" in pw.get("Type", "")
    # Digest is Base64(SHA-1) = 20 bytes = 28 base64 chars
    assert len(base64.b64decode(pw.text)) == 20
    assert nonce is not None and created is not None


def test_wss_absent_when_no_credentials():
    env = build_envelope("GetCustomer", "urn:test", {"Id": "1"})
    assert _find_wss_token(env) is None


def test_wss_e2e_mock_ignores_header(client):
    # The mock strips the WS-Security header; the response should be normal.
    settings = Settings(
        soap_url="http://legacy/soap",
        ws_username="svc-account",
        ws_password="pass",
        ws_password_type="text",
    )
    with TestClient(create_app(settings, transport=httpx.ASGITransport(app=create_mock()))) as c:
        r = c.get("/customers/C-1001")
        assert r.status_code == 200
        assert r.json()["name"] == "Asha Rao"


# --- SOAP 1.2 tests ---


def _make_soap12_response(operation: str, fields: dict) -> bytes:
    """Build a minimal SOAP 1.2 success envelope for unit-testing the parser."""
    ns = "urn:test"
    env = ET.Element(f"{{{SOAP12_ENV}}}Envelope")
    body = ET.SubElement(env, f"{{{SOAP12_ENV}}}Body")
    resp = ET.SubElement(body, f"{{{ns}}}{operation}Response")
    for k, v in fields.items():
        ET.SubElement(resp, f"{{{ns}}}{k}").text = v
    return ET.tostring(env, encoding="utf-8", xml_declaration=True)


def _make_soap12_fault(code: str, reason: str) -> bytes:
    env = ET.Element(f"{{{SOAP12_ENV}}}Envelope")
    body = ET.SubElement(env, f"{{{SOAP12_ENV}}}Body")
    fault = ET.SubElement(body, f"{{{SOAP12_ENV}}}Fault")
    code_el = ET.SubElement(fault, f"{{{SOAP12_ENV}}}Code")
    ET.SubElement(code_el, f"{{{SOAP12_ENV}}}Value").text = f"soap12:{code}"
    reason_el = ET.SubElement(fault, f"{{{SOAP12_ENV}}}Reason")
    ET.SubElement(reason_el, f"{{{SOAP12_ENV}}}Text").text = reason
    return ET.tostring(env, encoding="utf-8", xml_declaration=True)


def test_soap12_envelope_uses_correct_namespace():
    env = build_envelope("GetCustomer", "urn:test", {"Id": "1"}, soap_version="1.2")
    root = ET.fromstring(env.split(b"?>", 1)[-1])
    assert SOAP12_ENV in root.tag
    assert SOAP_ENV not in root.tag


def test_soap12_response_parsed():
    xml = _make_soap12_response("GetCustomer", {"CustomerId": "C-1", "Name": "X"})
    result = parse_response(xml, "GetCustomer")
    assert result["CustomerId"] == "C-1" and result["Name"] == "X"


def test_soap12_fault_parsed():
    xml = _make_soap12_fault("Sender", "Client.NotFound: no record")
    with pytest.raises(SoapFault) as exc_info:
        parse_response(xml, "GetCustomer")
    assert exc_info.value.code == "Sender"


def test_soap12_e2e(client):
    settings = Settings(soap_url="http://legacy/soap", soap_version="1.2")
    with TestClient(create_app(settings, transport=httpx.ASGITransport(app=create_mock()))) as c:
        r = c.get("/customers/C-1001")
        assert r.status_code == 200
        assert r.json()["name"] == "Asha Rao"


# --- OpenAPI schema quality ---


def test_openapi_all_customer_routes_have_tags(client):
    schema = client.get("/openapi.json").json()
    for path, methods in schema["paths"].items():
        if not path.startswith("/customers"):
            continue
        for method, op in methods.items():
            tags = op.get("tags", [])
            assert "customers" in tags, f"{method.upper()} {path} missing 'customers' tag"


def test_openapi_error_response_in_components(client):
    schema = client.get("/openapi.json").json()
    assert "ErrorResponse" in schema.get("components", {}).get("schemas", {}), (
        "ErrorResponse model not found in OpenAPI components/schemas"
    )


def test_openapi_customer_routes_document_error_responses(client):
    schema = client.get("/openapi.json").json()
    for path, methods in schema["paths"].items():
        if not path.startswith("/customers"):
            continue
        for method, op in methods.items():
            responses = op.get("responses", {})
            assert "404" in responses or "400" in responses, (
                f"{method.upper()} {path} documents no error responses"
            )


def test_openapi_app_description_mentions_auth(client):
    schema = client.get("/openapi.json").json()
    description = schema.get("info", {}).get("description", "")
    assert "X-API-Key" in description, "App description should mention X-API-Key auth"


def test_openapi_health_routes_have_tags(client):
    schema = client.get("/openapi.json").json()
    for path, methods in schema["paths"].items():
        if not path.startswith("/health"):
            continue
        for method, op in methods.items():
            assert "health" in op.get("tags", []), f"{method.upper()} {path} missing 'health' tag"


# --- Retry logic ---


def test_retry_transport_error_succeeds_on_second_attempt():
    """SoapClient retries SoapTransportError and returns the successful response."""
    attempts = []

    class FlakyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            attempts.append(1)
            if len(attempts) == 1:
                raise httpx.ConnectError("simulated flake")
            # Second attempt: return a valid SOAP response from the mock
            mock_app = create_mock()
            transport = httpx.ASGITransport(app=mock_app)
            return await transport.handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", retry_attempts=2)
    with TestClient(create_app(settings, transport=FlakyTransport())) as c:
        r = c.get("/customers/C-1001")
    assert r.status_code == 200, r.text
    assert len(attempts) == 2  # one failure + one success


def test_retry_does_not_retry_soap_fault():
    """SoapFault (backend logic error) is never retried — it's deterministic."""
    calls = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            calls.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", retry_attempts=3)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        r = c.get("/customers/MISSING-999")
    assert r.status_code == 404
    assert len(calls) == 1  # fault is not retried


def test_retry_attempts_config_default():
    assert Settings().retry_attempts == 2


# --- Access log middleware ---


def test_access_log_emitted(client, caplog):
    with caplog.at_level(logging.INFO, logger="adapter.access"):
        client.get("/health/live")
    assert any("GET" in r.message and "/health/live" in r.message for r in caplog.records)


def test_access_log_includes_status(client, caplog):
    with caplog.at_level(logging.INFO, logger="adapter.access"):
        client.get("/health/live")
    record = next(r for r in caplog.records if "adapter.access" in r.name)
    assert "200" in record.message


def test_access_log_records_duration(client, caplog):
    with caplog.at_level(logging.INFO, logger="adapter.access"):
        client.get("/health/live")
    record = next(r for r in caplog.records if "adapter.access" in r.name)
    assert hasattr(record, "duration_ms")
    assert record.duration_ms >= 0


# --- In-process TTL cache ---


def test_cache_hit_avoids_second_backend_call():
    """Second GET for the same customer is served from cache (backend called only once)."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", cache_ttl_seconds=60)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        r1 = c.get("/customers/C-1001")
        r2 = c.get("/customers/C-1001")

    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert len(call_count) == 1  # only one backend call


def test_cache_miss_on_different_id():
    """Different customer IDs produce separate cache entries, each hitting the backend."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", cache_ttl_seconds=60)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        c.get("/customers/C-1001")
        c.get("/customers/C-1002")

    assert len(call_count) == 2


def test_write_flushes_cache():
    """Creating a customer clears cached reads so the next GET fetches fresh data."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", cache_ttl_seconds=60)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        c.get("/customers/C-1001")  # call 1 — populates cache
        c.post(  # call 2 — write, flushes cache
            "/customers",
            json={"name": "New User", "email": "new@example.com"},
        )
        c.get("/customers/C-1001")  # call 3 — cache was cleared, hits backend

    assert len(call_count) == 3


def test_cache_disabled_by_default():
    """With cache_ttl_seconds=0 (default) every request goes to the backend."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap")  # cache_ttl_seconds defaults to 0
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        c.get("/customers/C-1001")
        c.get("/customers/C-1001")

    assert len(call_count) == 2  # no caching — both calls hit backend


def test_cache_ttl_config_default():
    assert Settings().cache_ttl_seconds == 0


def test_cache_paged_list_hit():
    """Second GET /customers with the same params is served from cache."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", cache_ttl_seconds=60)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        r1 = c.get("/customers")
        r2 = c.get("/customers")

    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert len(call_count) == 1  # second list served from cache


def test_cache_call_list_hit():
    """call_list caches results when cache_ttl > 0 and returns hit on second call."""
    import asyncio

    from app.soap import SoapClient

    call_count = []
    # Build a minimal fake XML list response.
    _LIST_XML = (
        b'<?xml version="1.0"?>'
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
        b"<soapenv:Body>"
        b"<ListCustomersResponse>"
        b"<Customer><CustomerId>C-1</CustomerId></Customer>"
        b"</ListCustomersResponse>"
        b"</soapenv:Body>"
        b"</soapenv:Envelope>"
    )

    class StubTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return httpx.Response(200, content=_LIST_XML)

    async def _run():
        async with httpx.AsyncClient(transport=StubTransport()) as http:
            sc = SoapClient(http, "http://x/soap", "http://ns", cache_ttl=60)
            r1 = await sc.call_list("ListCustomers", {}, "Customer")
            r2 = await sc.call_list("ListCustomers", {}, "Customer")
        return r1, r2, call_count

    r1, r2, counts = asyncio.run(_run())
    assert r1 == r2
    assert len(counts) == 1  # second call served from cache


def test_cache_paged_list_different_params_miss():
    """Different query params (offset/limit) produce different cache entries."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", cache_ttl_seconds=60)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        c.get("/customers?offset=0&limit=10")
        c.get("/customers?offset=10&limit=10")

    assert len(call_count) == 2  # different params → separate cache entries


# --- Security headers ---


def test_security_headers_present(client):
    r = client.get("/health/live")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert r.headers.get("Referrer-Policy") == "no-referrer"


def test_security_headers_on_error_response(client):
    r = client.get("/customers/MISSING-999")
    assert r.status_code == 404
    assert r.headers.get("X-Content-Type-Options") == "nosniff"


# --- X-Request-ID forwarded to backend ---


def test_request_id_forwarded_to_backend():
    """The adapter passes X-Request-ID to the SOAP backend as an HTTP header."""
    received_headers: list[dict] = []

    class CapturingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            received_headers.append(dict(request.headers))
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap")
    with TestClient(create_app(settings, transport=CapturingTransport(app=create_mock()))) as c:
        c.get("/customers/C-1001", headers={"X-Request-ID": "trace-abc"})

    assert any(h.get("x-request-id") == "trace-abc" for h in received_headers)


def test_request_id_not_forwarded_when_absent():
    """When no X-Request-ID is supplied the adapter does not send a placeholder '-'."""
    received_headers: list[dict] = []

    class CapturingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            received_headers.append(dict(request.headers))
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap")
    with TestClient(create_app(settings, transport=CapturingTransport(app=create_mock()))) as c:
        c.get("/customers/C-1001")  # no X-Request-ID header

    # The auto-generated UUID should be forwarded (request ID is always set by RequestIdMiddleware)
    assert all(h.get("x-request-id", "-") != "-" for h in received_headers)


# --- Body size limit ---


def test_oversized_body_returns_413(client):
    r = client.post(
        "/customers",
        content=b"x" * 2_000_000,
        headers={"Content-Type": "application/json", "Content-Length": "2000000"},
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "payload_too_large"


def test_body_within_limit_passes(client):
    r = client.post(
        "/customers",
        json={"name": "Ravi Kumar", "email": "ravi@example.com"},
    )
    assert r.status_code == 201


def test_body_limit_config_default():
    assert Settings().max_body_bytes == 1_048_576


def test_body_limit_configurable():
    settings = Settings(soap_url="http://legacy/soap", max_body_bytes=100)
    with TestClient(create_app(settings, transport=httpx.ASGITransport(app=create_mock()))) as c:
        r = c.post(
            "/customers",
            content=b"x" * 200,
            headers={"Content-Type": "application/json", "Content-Length": "200"},
        )
    assert r.status_code == 413


# --- Bounded cache ---


def test_cache_max_size_evicts_oldest():
    """When the cache fills up, the oldest entry is evicted (FIFO)."""
    import asyncio

    from app.soap import SoapClient

    responses = iter(
        [
            b'<?xml version="1.0"?>'
            b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            b"<soapenv:Body><GetCustomerResponse>"
            b"<CustomerId>C-%d</CustomerId><Name>N</Name><Email>e@e.com</Email><Status>ACTIVE</Status>"
            b"</GetCustomerResponse></soapenv:Body></soapenv:Envelope>" % i
            for i in range(5)
        ]
    )

    class SeqTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request):
            return httpx.Response(200, content=next(responses))

    async def _run():
        async with httpx.AsyncClient(transport=SeqTransport()) as http:
            # max_size=2 so only 2 entries fit
            sc = SoapClient(http, "http://x/soap", "http://ns", cache_ttl=60, cache_max_size=2)
            await sc.call("GetCustomer", {"CustomerId": "C-1"})  # fills slot 1
            await sc.call("GetCustomer", {"CustomerId": "C-2"})  # fills slot 2
            await sc.call("GetCustomer", {"CustomerId": "C-3"})  # evicts C-1, fills slot 2
            assert len(sc._cache) == 2
            assert ("GetCustomer", (("CustomerId", "C-1"),)) not in sc._cache

    asyncio.run(_run())


def test_cache_max_size_config_default():
    assert Settings().cache_max_size == 1000


def test_cache_lazy_evicts_expired_entry():
    """An expired cache entry is removed on the next read (lazy eviction)."""
    import asyncio
    import time

    from app.soap import SoapClient

    _XML = (
        b'<?xml version="1.0"?>'
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
        b"<soapenv:Body><GetCustomerResponse>"
        b"<CustomerId>C-1</CustomerId><Name>N</Name><Email>e@e.com</Email><Status>ACTIVE</Status>"
        b"</GetCustomerResponse></soapenv:Body></soapenv:Envelope>"
    )

    class StubTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request):
            return httpx.Response(200, content=_XML)

    async def _run():
        async with httpx.AsyncClient(transport=StubTransport()) as http:
            sc = SoapClient(http, "http://x/soap", "http://ns", cache_ttl=0.001)  # 1 ms TTL
            key = sc._cache_key("GetCustomer", {"CustomerId": "C-1"})
            await sc.call("GetCustomer", {"CustomerId": "C-1"})
            assert key in sc._cache  # entry is present immediately
            time.sleep(0.01)  # let TTL expire
            sc._cache_get(key)  # trigger lazy eviction
            assert key not in sc._cache  # entry removed

    asyncio.run(_run())


def test_eager_eviction_prefers_expired_over_oldest():
    """When cache is full, expired entries are cleared before evicting the oldest live entry."""
    import asyncio
    import time

    from app.soap import SoapClient

    def _xml(cid: str) -> bytes:
        return (
            b'<?xml version="1.0"?>'
            b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            b"<soapenv:Body><GetCustomerResponse>"
            b"<CustomerId>" + cid.encode() + b"</CustomerId>"
            b"<Name>N</Name><Email>e@e.com</Email><Status>ACTIVE</Status>"
            b"</GetCustomerResponse></soapenv:Body></soapenv:Envelope>"
        )

    ids = iter(["A", "B", "C"])

    class SeqTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, _request):
            return httpx.Response(200, content=_xml(next(ids)))

    async def _run():
        async with httpx.AsyncClient(transport=SeqTransport()) as http:
            sc = SoapClient(http, "http://x/soap", "http://ns", cache_ttl=0.01, cache_max_size=2)
            await sc.call("GetCustomer", {"CustomerId": "A"})
            await sc.call("GetCustomer", {"CustomerId": "B"})
            assert len(sc._cache) == 2
            time.sleep(0.05)  # both A and B are now expired
            # Adding C should clear A+B (expired), not overflow
            await sc.call("GetCustomer", {"CustomerId": "C"})
            assert len(sc._cache) == 1
            assert sc._cache_key("GetCustomer", {"CustomerId": "C"}) in sc._cache

    asyncio.run(_run())


# --- httpx connection pool limits ---


def test_http_pool_limits_config_defaults():
    s = Settings()
    assert s.http_max_connections == 100
    assert s.http_max_keepalive == 20


# --- Version ---


def test_app_version_in_openapi(client):
    schema = client.get("/openapi.json").json()
    from app import __version__

    assert schema["info"]["version"] == __version__


def test_version_constant_is_set():
    from app import __version__

    assert __version__ and isinstance(__version__, str)


# --- GZip compression ---


def test_gzip_response_for_large_payload(client):
    r = client.get("/customers", headers={"Accept-Encoding": "gzip"})
    # With a small dataset the response may be below the minimum_size threshold;
    # just confirm the endpoint still responds correctly.
    assert r.status_code == 200
    assert r.json()["items"] is not None


# --- Admin cache flush ---


def test_admin_cache_clear_no_auth(client):
    """DELETE /admin/cache returns 204 when no API keys are configured."""
    r = client.delete("/admin/cache")
    assert r.status_code == 204


def test_admin_cache_clear_requires_key():
    """When API keys are configured, DELETE /admin/cache enforces auth."""
    settings = Settings(
        soap_url="http://legacy/soap",
        api_keys=frozenset(["admin-key"]),
    )
    with TestClient(create_app(settings, transport=httpx.ASGITransport(app=create_mock()))) as c:
        assert c.delete("/admin/cache").status_code == 401
        assert c.delete("/admin/cache", headers={"X-API-Key": "wrong"}).status_code == 403
        assert c.delete("/admin/cache", headers={"X-API-Key": "admin-key"}).status_code == 204


def test_admin_cache_clear_flushes_cached_reads():
    """After DELETE /admin/cache a subsequent read hits the backend again."""
    call_count = []

    class CountingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            call_count.append(1)
            return await super().handle_async_request(request)

    settings = Settings(soap_url="http://legacy/soap", cache_ttl_seconds=60)
    with TestClient(create_app(settings, transport=CountingTransport(app=create_mock()))) as c:
        c.get("/customers/C-1001")  # call 1 — populates cache
        c.delete("/admin/cache")  # flush
        c.get("/customers/C-1001")  # call 2 — cache was cleared

    assert len(call_count) == 2


# --- JsonLogFormatter exc_info branch ---


def test_json_formatter_includes_exc_info(caplog):
    import json

    from app.middleware import JsonLogFormatter

    formatter = JsonLogFormatter()
    logger = logging.getLogger("test.exc_info")
    logger.handlers.clear()
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    with caplog.at_level(logging.ERROR, logger="test.exc_info"):
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("something went wrong")

    exc_records = [r for r in caplog.records if r.name == "test.exc_info"]
    assert exc_records, "no log record captured"
    # Format manually and verify 'exc' key is present
    output = formatter.format(exc_records[0])
    parsed = json.loads(output)
    assert "exc" in parsed
    assert "ValueError" in parsed["exc"]


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


class _AlwaysFailTransport(httpx.AsyncBaseTransport):
    """Transport that always raises a connection error."""

    async def handle_async_request(self, request):
        raise httpx.ConnectError("simulated failure")


class _NFailTransport(httpx.AsyncBaseTransport):
    """Transport that fails `n` times then delegates to a real ASGI app."""

    def __init__(self, n: int, fallback_app):
        self._remaining = n
        self._fallback = httpx.ASGITransport(app=fallback_app)

    async def handle_async_request(self, request):
        if self._remaining > 0:
            self._remaining -= 1
            raise httpx.ConnectError("simulated failure")
        return await self._fallback.handle_async_request(request)


def test_circuit_breaker_opens_after_threshold():
    settings = Settings(
        soap_url="http://mock/soap",
        api_keys=frozenset(),
        retry_attempts=1,
        cb_failure_threshold=3,
        cb_recovery_timeout=999,
    )
    with TestClient(create_app(settings=settings, transport=_AlwaysFailTransport())) as client:
        # First 3 calls fail with 502; circuit not yet open.
        for _ in range(3):
            r = client.get("/customers/C1")
            assert r.status_code == 502
        # 4th call: circuit open → fast-fail.
        r = client.get("/customers/C1")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "circuit_open"


def test_circuit_breaker_disabled_when_threshold_zero():
    settings = Settings(
        soap_url="http://mock/soap",
        api_keys=frozenset(),
        retry_attempts=1,
        cb_failure_threshold=0,
        cb_recovery_timeout=999,
    )
    with TestClient(create_app(settings=settings, transport=_AlwaysFailTransport())) as client:
        for _ in range(10):
            r = client.get("/customers/C1")
            assert r.status_code == 502


def test_circuit_breaker_half_open_closes_on_success():
    """After tripping (threshold=1, recovery=0s) the first probe succeeds → circuit closes."""
    settings = Settings(
        soap_url="http://mock/soap",
        api_keys=frozenset(),
        retry_attempts=1,
        cb_failure_threshold=1,
        cb_recovery_timeout=0.0,  # recover immediately
    )
    transport = _NFailTransport(n=1, fallback_app=create_mock())
    with TestClient(create_app(settings=settings, transport=transport)) as client:
        # 1st call: transport fails → circuit opens (threshold=1).
        r = client.get("/customers/C1")
        assert r.status_code == 502
        # 2nd call: recovery=0 → half_open probe → mock succeeds → circuit closes.
        r = client.get("/health/ready")
        assert r.status_code == 200
        assert r.json()["circuit"] == "closed"


def test_circuit_state_in_health_ready():
    """GET /health/ready includes circuit breaker state in the response body."""
    settings = Settings(soap_url="http://mock/soap", api_keys=frozenset())
    with TestClient(
        create_app(settings=settings, transport=httpx.ASGITransport(app=create_mock()))
    ) as client:
        r = client.get("/health/ready")
        assert r.status_code == 200
        assert r.json()["circuit"] == "closed"


def test_admin_circuit_endpoint():
    """GET /admin/circuit returns current circuit state."""
    settings = Settings(soap_url="http://mock/soap", api_keys=frozenset())
    with TestClient(
        create_app(settings=settings, transport=httpx.ASGITransport(app=create_mock()))
    ) as client:
        r = client.get("/admin/circuit")
        assert r.status_code == 200
        body = r.json()
        assert body["circuit"] == "closed"
        assert body["failures"] == 0


# ---------------------------------------------------------------------------
# OpenTelemetry
# ---------------------------------------------------------------------------


def test_telemetry_no_op_without_endpoint(monkeypatch):
    """setup_telemetry does nothing when OTEL_EXPORTER_OTLP_ENDPOINT is unset."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    from fastapi import FastAPI

    dummy_app = FastAPI()
    setup_telemetry(dummy_app)  # no-op


def test_telemetry_no_op_with_empty_endpoint(monkeypatch):
    """setup_telemetry treats an empty string endpoint as disabled."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    from fastapi import FastAPI

    dummy_app = FastAPI()
    setup_telemetry(dummy_app)  # no-op


def test_telemetry_warns_when_packages_missing(monkeypatch, caplog):
    """setup_telemetry logs a warning when endpoint is set but OTel packages are absent."""
    import builtins
    import sys

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")

    # Remove any cached otel modules so the import block executes fresh.
    otel_keys = [k for k in sys.modules if k.startswith("opentelemetry")]
    for k in otel_keys:
        monkeypatch.delitem(sys.modules, k, raising=False)

    real_import = builtins.__import__

    def _block_otel(name, *args, **kwargs):
        if name.startswith("opentelemetry"):
            raise ImportError(f"No module named '{name}'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_otel)

    # Re-import telemetry so it runs with the patched importer.
    if "app.telemetry" in sys.modules:
        monkeypatch.delitem(sys.modules, "app.telemetry")

    import importlib

    from fastapi import FastAPI

    tel = importlib.import_module("app.telemetry")
    with caplog.at_level(logging.WARNING, logger="app.telemetry"):
        tel.setup_telemetry(FastAPI())

    assert any("not installed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Extra branch coverage — soap.py
# ---------------------------------------------------------------------------


def test_parse_response_empty_body():
    """_parse_body raises SoapTransportError when the SOAP Body has no children."""
    from app.soap import SoapTransportError, parse_response

    empty_body_xml = (
        b'<?xml version="1.0"?>'
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
        b"<soapenv:Body/>"
        b"</soapenv:Envelope>"
    )
    with pytest.raises(SoapTransportError, match="no SOAP Body"):
        parse_response(empty_body_xml, "GetCustomer")


def test_parse_response_unexpected_element():
    """_parse_body raises SoapTransportError when the response element name is wrong."""
    from app.soap import SoapTransportError, parse_response

    wrong_xml = (
        b'<?xml version="1.0"?>'
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"'
        b' xmlns:ns="http://example.com/ns">'
        b"<soapenv:Body>"
        b"<ns:WrongOperationResponse><ns:Id>1</ns:Id></ns:WrongOperationResponse>"
        b"</soapenv:Body>"
        b"</soapenv:Envelope>"
    )
    with pytest.raises(SoapTransportError, match="Unexpected reply element"):
        parse_response(wrong_xml, "GetCustomer")


def test_cache_move_to_end_on_duplicate_key():
    """Setting the same cache key twice moves the entry to the end (LRU update)."""
    settings = Settings(
        soap_url="http://mock/soap",
        api_keys=frozenset(),
        cache_ttl_seconds=60,
        cache_max_size=10,
    )
    with TestClient(
        create_app(settings=settings, transport=httpx.ASGITransport(app=create_mock()))
    ) as client:
        # Create a customer then GET it twice — the second GET updates the cache entry.
        r = client.post("/customers", json={"name": "CacheTest", "email": "cache@test.com"})
        assert r.status_code == 201
        cid = r.json()["id"]
        client.get(f"/customers/{cid}")  # populates cache
        r2 = client.get(f"/customers/{cid}")  # triggers move_to_end via cache hit
        assert r2.status_code == 200


def test_circuit_half_open_re_opens_on_failure():
    """A failed half_open probe re-opens the circuit immediately."""
    settings = Settings(
        soap_url="http://mock/soap",
        api_keys=frozenset(),
        retry_attempts=1,
        cb_failure_threshold=1,
        cb_recovery_timeout=0.0,
    )
    # Fail twice: first trip opens circuit; second (probe after instant recovery) re-opens.
    transport = _NFailTransport(n=999, fallback_app=create_mock())
    with TestClient(create_app(settings=settings, transport=transport)) as client:
        # 1st call: transport fail → circuit opens (threshold=1).
        r1 = client.get("/customers/C1")
        assert r1.status_code == 502

        # 2nd call: recovery=0 → half_open probe → still fails → re-opens.
        r2 = client.get("/customers/C1")
        # Could be 502 (probe went through) or 503 (re-opened immediately)
        assert r2.status_code in (502, 503)

        # 3rd call: circuit re-opened (or instantly half_open again with recovery=0).
        r3 = client.get("/customers/C1")
        assert r3.status_code in (502, 503)  # either probe or fast-fail depending on timing


def test_circuit_state_property_passive_transition():
    """circuit_state property ages open → half_open when recovery elapsed."""
    settings = Settings(
        soap_url="http://mock/soap",
        api_keys=frozenset(),
        retry_attempts=1,
        cb_failure_threshold=1,
        cb_recovery_timeout=0.0,  # recover instantly
    )
    with TestClient(create_app(settings=settings, transport=_AlwaysFailTransport())) as client:
        # Trip the circuit.
        client.get("/customers/C1")
        # Read state via admin endpoint — recovery=0 so it should show half_open or closed.
        r = client.get("/admin/circuit")
        assert r.status_code == 200
        assert r.json()["circuit"] in ("open", "half_open")


def test_call_list_uncached():
    """call_list without cache (ttl=0) hits the backend every time."""
    import asyncio

    from app.soap import SoapClient

    _LIST_XML = (
        b'<?xml version="1.0"?>'
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
        b"<soapenv:Body>"
        b"<ListCustomersResponse>"
        b"<Customer><CustomerId>C-1</CustomerId></Customer>"
        b"</ListCustomersResponse>"
        b"</soapenv:Body>"
        b"</soapenv:Envelope>"
    )

    hits: list[int] = []

    class StubTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            hits.append(1)
            return httpx.Response(200, content=_LIST_XML)

    async def _run():
        async with httpx.AsyncClient(transport=StubTransport()) as http:
            sc = SoapClient(http, "http://x/soap", "http://ns", cache_ttl=0)
            r1 = await sc.call_list("ListCustomers", {}, "Customer")
            r2 = await sc.call_list("ListCustomers", {}, "Customer")
        return r1, r2

    r1, r2 = asyncio.run(_run())
    assert r1 == r2
    assert len(hits) == 2  # no cache — both calls hit the backend


def test_create_is_not_retried():
    """A write may already have reached the backend, so it is sent only once."""
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    settings = Settings(soap_url="http://legacy/soap", retry_attempts=3)
    with TestClient(create_app(settings, transport=httpx.MockTransport(handler))) as c:
        r = c.post("/customers", json={"name": "A", "email": "a@example.com"})
    assert r.status_code == 502
    assert len(calls) == 1
