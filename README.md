# SOAP-to-REST Adapter

FastAPI service that accepts JSON REST requests, calls a legacy SOAP 1.1 backend and returns JSON.

    Frontend --JSON--> app/main.py --> app/soap.py --SOAP/XML--> legacy backend

## Run locally

    python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
    pip install -r requirements-dev.txt
    uvicorn mock.legacy:app --port 8001     # terminal 1: mock legacy backend
    uvicorn app.main:app --port 8000        # terminal 2: adapter

Interactive API docs: http://localhost:8000/docs

    curl http://localhost:8000/customers/C-1001
    curl -X POST http://localhost:8000/customers -H "Content-Type: application/json" \
         -d '{"name":"Ravi","email":"ravi@example.com"}'

Tests: `python -m pytest`

## Endpoints

| REST | SOAP operation |
|---|---|
| GET /customers/{id} | GetCustomer |
| POST /customers | CreateCustomer |
| GET /health | none (liveness only, does not check the backend) |

## Errors

| Situation | HTTP |
|---|---|
| Invalid JSON input | 422 |
| Fault Client.Validation | 400 |
| Fault Client.NotFound | 404 |
| Fault Client.Duplicate | 409 |
| Other fault, unreachable backend, bad XML | 502 |
| Backend timeout | 504 |

## Configuration (environment variables)

`SOAP_URL`, `SOAP_NAMESPACE`, `SOAP_TIMEOUT` (seconds), `CORS_ORIGINS` (comma-separated).

## Connecting a real backend

The customer operations, element names and fault codes here are placeholders. From the real WSDL, update:
1. `SOAP_URL`, `SOAP_NAMESPACE` and the SOAPAction format in `app/soap.py`
2. Operation and field names in `app/main.py`, and `FAULTS`
3. Envelope details: SOAP 1.2, WS-Security headers, unqualified or nested elements (the parser reads flat responses only)

For a large or complex WSDL, consider the `zeep` library instead of building envelopes by hand.

## Before production

- Add authentication; there is none, so do not expose this publicly.
- Creates are not retried. After a 504 the record may still exist, so check before resubmitting.
- Add rate limiting, request IDs and metrics.
- The Dockerfile runs the adapter only; set `SOAP_URL` to reach the backend.
