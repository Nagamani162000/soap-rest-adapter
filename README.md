# SOAP-to-REST Adapter

A production-grade FastAPI microservice that accepts JSON REST requests, translates them into SOAP 1.1/1.2 envelopes for a legacy backend, and returns JSON.

```
Client --JSON--> app/main.py --> app/soap.py --SOAP/XML--> legacy backend
```

![CI](https://github.com/YOUR_ORG/soap-rest-adapter/actions/workflows/ci.yml/badge.svg)

---

## Quick start

```bash
# 1. Create venv and install
python -m venv .venv && .venv\Scripts\activate   # Windows
# source .venv/bin/activate                       # macOS/Linux
pip install -r requirements-dev.txt

# 2. Start the mock legacy backend (terminal 1)
uvicorn mock.legacy:create_mock --factory --port 8001

# 3. Start the adapter (terminal 2)
uvicorn app.main:app --port 8000 --reload
```

Or with Docker Compose (both services, one command):

```bash
docker compose up --build
```

Interactive docs: http://localhost:8000/docs

```bash
curl http://localhost:8000/customers/C-1001
curl -X POST http://localhost:8000/customers \
     -H "Content-Type: application/json" \
     -d '{"name":"Ravi Kumar","email":"ravi@example.com"}'
```

---

## Makefile targets

| Target | What it does |
|---|---|
| `make install` | `pip install -r requirements.txt` |
| `make install-dev` | Install all deps including dev/test tools |
| `make lint` | `ruff check .` |
| `make format` | `ruff format .` |
| `make test` | `pytest tests/ -q` |
| `make test-cov` | pytest with HTML + terminal coverage report |
| `make security` | `pip-audit -r requirements.txt` |
| `make mock` | Start mock SOAP backend on port 8001 |
| `make dev` | Start adapter on port 8000 with hot reload |
| `make docker-up` | `docker compose up --build -d` |
| `make docker-down` | `docker compose down` |

---

## Endpoints

| REST | SOAP operation | Notes |
|---|---|---|
| `GET /customers` | `ListCustomers` | `?status=ACTIVE`, `?offset=0`, `?limit=20` (1–100); returns `{items, total, offset, limit}` |
| `GET /customers/{id}` | `GetCustomer` | |
| `POST /customers` | `CreateCustomer` | 201 Created |
| `PUT /customers/{id}` | `UpdateCustomer` | Replaces name + email |
| `DELETE /customers/{id}` | `DeleteCustomer` | 204 No Content |
| `GET /health` | — | Liveness probe (alias for `/health/live`) |
| `GET /health/live` | — | Always 200 OK |
| `GET /health/ready` | `Ping` | 200 OK when backend reachable; 503 when not |
| `GET /metrics` | — | Prometheus text format; no auth required |
| `GET /docs` | — | OpenAPI / Swagger UI |
| `GET /openapi.json` | — | OpenAPI 3.1 schema |

---

## Error responses

All 4xx/5xx responses follow the same envelope:

```json
{"error": {"code": "not_found", "message": "Customer not found"}}
```

| Situation | HTTP | `code` |
|---|---|---|
| Invalid JSON / field validation | 422 | (FastAPI default) |
| Backend fault: `Client.Validation` | 400 | `rejected` |
| Backend fault: `Client.NotFound` | 404 | `not_found` |
| Backend fault: `Client.Duplicate` | 409 | `duplicate` |
| Other fault or bad XML from backend | 502 | `backend_fault` |
| Backend unreachable | 502 | `backend_unavailable` |
| Backend timed out | 504 | `backend_timeout` |
| Missing API key | 401 | `missing_key` |
| Wrong API key | 403 | `invalid_key` |
| Rate limit exceeded | 429 | (slowapi default) |

---

## Authentication

Set `API_KEYS` to a comma-separated list of accepted keys. When set, every request (except `/health*` and `/metrics`) must include an `X-API-Key` header.

```
API_KEYS=key-abc,key-xyz
```

Leave `API_KEYS` empty to disable authentication (development only).

---

## Request tracing

Every response carries an `X-Request-ID` header. Supply your own value to correlate it end-to-end through adapter logs and the legacy backend:

```bash
curl -H "X-Request-ID: my-trace-123" http://localhost:8000/customers/C-1001
```

The request ID is forwarded to the SOAP backend as an `X-Request-ID` HTTP header and appears in every log line for that request.

---

## Configuration

Copy `.env.example` to `.env` and edit. All settings are read from environment variables.

| Variable | Default | Purpose |
|---|---|---|
| `SOAP_URL` | `http://localhost:8001/soap` | Legacy backend SOAP endpoint |
| `SOAP_NAMESPACE` | `http://example.com/legacy/customer` | XML namespace for envelope body elements |
| `SOAP_VERSION` | `1.1` | `1.2` switches envelope namespace and Content-Type |
| `SOAP_TIMEOUT` | `10` | Backend request timeout in seconds |
| `WS_USERNAME` | _(empty — disabled)_ | WS-Security UsernameToken username |
| `WS_PASSWORD` | _(empty)_ | WS-Security password |
| `WS_PASSWORD_TYPE` | `digest` | `digest` (PasswordDigest) or `text` (PasswordText — TLS required) |
| `RETRY_ATTEMPTS` | `2` | Total SOAP call attempts (1 = no retry); retries reads only, on transport errors |
| `CACHE_TTL_SECONDS` | `0` | In-memory response cache TTL in seconds; `0` disables caching |
| `API_KEYS` | _(empty — auth off)_ | Comma-separated valid API keys |
| `RATE_LIMIT` | `60/minute` | Per-key (or per-IP) limit; slowapi syntax, e.g. `100/minute` |
| `CORS_ORIGINS` | `http://localhost:3000` | Comma-separated allowed browser origins |
| `LOG_FORMAT` | `text` | `json` emits structured JSON for log aggregators |

---

## WS-Security

Many enterprise SOAP services require WS-Security authentication. Set these variables and the adapter adds a `<wsse:Security>` header to every outbound envelope:

```
WS_USERNAME=svc-account
WS_PASSWORD=secret
WS_PASSWORD_TYPE=digest    # default; safer
```

`PasswordDigest` computes `Base64(SHA-1(nonce + created + password))` per WS-UsernameToken-Profile 1.0. Use `PasswordText` only over a mutually-authenticated TLS connection.

---

## SOAP 1.2

```
SOAP_VERSION=1.2
```

Sends `application/soap+xml` with the action embedded in Content-Type (no separate `SOAPAction` header). The response parser handles both SOAP 1.1 and 1.2 envelopes and both fault formats.

---

## Resilience

**Retry** — on transport failures (network unreachable, bad HTTP status) the adapter retries up to `RETRY_ATTEMPTS - 1` extra times with exponential backoff (100 ms base, 2 s cap). SOAP faults and timeouts are not retried. Writes (create, update, delete) are never retried, to avoid applying them twice.

**Response cache** — set `CACHE_TTL_SECONDS > 0` to cache read responses in memory. Write operations (`Create*`, `Update*`, `Delete*`) automatically flush the cache. Useful for read-heavy workloads against a slow backend; note that all adapter instances maintain independent caches.

---

## Observability

**Structured logging** — set `LOG_FORMAT=json`:

```json
{"ts": "2026-12-16 15:00:00,000", "level": "INFO", "logger": "adapter.access",
 "request_id": "abc-123", "msg": "GET /customers/C-1001 200 4.3ms",
 "method": "GET", "path": "/customers/C-1001", "status": 200, "duration_ms": 4.3}
```

**Access log** — `adapter.access` logger emits one line per request with method, path, status, and duration.

**Prometheus metrics** — scraped at `GET /metrics` (no auth):

| Metric | Labels |
|---|---|
| `http_requests_total` | `method`, `handler`, `status_code` |
| `http_request_duration_seconds` | `method`, `handler` |

---

## Kubernetes deployment

```bash
# Apply all manifests
kubectl apply -f k8s/

# Create the secret for sensitive env vars
kubectl create secret generic soap-adapter-secrets \
  --from-literal=API_KEYS=key-abc,key-xyz \
  --from-literal=WS_USERNAME=svc-account \
  --from-literal=WS_PASSWORD=secret
```

The `k8s/` directory contains:

| File | Purpose |
|---|---|
| `configmap.yaml` | Non-secret settings |
| `deployment.yaml` | 2 replicas, liveness + readiness probes, resource limits, security context |
| `service.yaml` | ClusterIP on port 80 |
| `hpa.yaml` | Scales 2→10 on CPU 70% / memory 80% |

---

## Adapting to a real backend

The customer operations, element names, and fault codes here are illustrative. From the real WSDL:

1. Set `SOAP_URL`, `SOAP_NAMESPACE` and (if needed) `SOAP_VERSION`
2. Update operation and field names in `app/main.py` and the `FAULTS` dict
3. Adjust the `Customer` Pydantic model to match the response fields
4. For deeply nested responses, use the `zeep` library instead of building envelopes by hand

---

## Development

**Tests** (64 tests, 99% coverage):

```bash
make test-cov
```

**Pre-commit hooks** (ruff + file hygiene):

```bash
pip install pre-commit
pre-commit install
```

**CI jobs** (run in parallel on every push):

| Job | What it checks |
|---|---|
| `lint` | `ruff check` + `ruff format --check` |
| `test` | pytest with `--cov-fail-under=95` |
| `security` | `pip-audit -r requirements.txt` |
| `docker` | `docker build` + `/health/live` smoke test |
