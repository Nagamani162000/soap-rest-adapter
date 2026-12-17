import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.soap import SoapTransportError, build_envelope, parse_response
from mock.legacy import create_mock


def client_for(transport):
    return TestClient(create_app(Settings(soap_url="http://legacy/soap"), transport=transport))


@pytest.fixture
def client():
    with client_for(httpx.ASGITransport(app=create_mock())) as c:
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


@pytest.mark.parametrize("body", [
    {"name": "", "email": "a@b.co"},
    {"name": "x", "email": "bad"},
    {"name": "x\u0001", "email": "a@b.co"},
    {"name": "x", "email": "a@b.co", "status": "ADMIN"},
])
def test_invalid_input(client, body):
    assert client.post("/customers", json=body).status_code == 422


def raise_timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


def raise_connect(request):
    raise httpx.ConnectError("down", request=request)


@pytest.mark.parametrize("handler,status", [
    (raise_timeout, 504),
    (raise_connect, 502),
    (lambda r: httpx.Response(200, content=b"<html>oops"), 502),
    (lambda r: httpx.Response(503), 502),
    (lambda r: httpx.Response(200, content=build_envelope("GetCustomerResponse", "urn:x", {})), 502),
])
def test_backend_failures(handler, status):
    with client_for(httpx.MockTransport(handler)) as c:
        assert c.get("/customers/C-1001").status_code == status


def test_dtd_is_rejected():
    xxe = b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]><a>&x;</a>'
    with pytest.raises(SoapTransportError):
        parse_response(xxe, "GetCustomer")
