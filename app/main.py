"""REST layer: JSON in, JSON out. Knows nothing about XML."""

import logging
import logging.config
import os
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Path, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator
from pydantic import ValidationError
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.middleware.gzip import GZipMiddleware

from . import __version__
from .config import Settings
from .middleware import (
    AccessLogMiddleware,
    ApiKeyMiddleware,
    BodySizeLimitMiddleware,
    JsonLogFormatter,
    RequestIdLogFilter,
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
)
from .models import Customer, CustomerCreate, CustomerPage, CustomerUpdate, ErrorResponse
from .soap import (
    SoapCircuitOpenError,
    SoapClient,
    SoapError,
    SoapFault,
    SoapTimeout,
    SoapTransportError,
)
from .telemetry import setup_telemetry

_LOG_FORMAT = os.getenv("LOG_FORMAT", "text")
_formatter: dict = (
    {"()": JsonLogFormatter}
    if _LOG_FORMAT == "json"
    else {"format": "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"}
)
logging.config.dictConfig(
    {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {"request_id": {"()": RequestIdLogFilter}},
        "formatters": {"default": _formatter},
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "default",
                "filters": ["request_id"],
            }
        },
        "root": {"level": "INFO", "handlers": ["console"]},
    }
)
log = logging.getLogger("adapter")

# Backend fault code -> (HTTP status, public error code, public message).
# Raw fault text is logged, not returned: legacy faults often leak internals.
FAULTS = {
    "Client.NotFound": (404, "not_found", "Customer not found"),
    "Client.Duplicate": (409, "duplicate", "Customer already exists"),
    "Client.Validation": (400, "rejected", "Backend rejected the request"),
}


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _rate_key(request: Request) -> str:
    # Rate-limit per API key when auth is on; fall back to client IP.
    return request.headers.get("X-API-Key") or get_remote_address(request)


def create_app(
    settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or Settings()

    limiter = Limiter(key_func=_rate_key)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # One pooled HTTP client for the life of the service.
        limits = httpx.Limits(
            max_connections=settings.http_max_connections,
            max_keepalive_connections=settings.http_max_keepalive,
        )
        async with httpx.AsyncClient(
            timeout=settings.timeout_seconds,
            limits=limits,
            transport=transport,
        ) as http:
            app.state.soap = SoapClient(
                http,
                settings.soap_url,
                settings.soap_namespace,
                soap_version=settings.soap_version,
                ws_username=settings.ws_username,
                ws_password=settings.ws_password,
                ws_password_type=settings.ws_password_type,
                max_attempts=settings.retry_attempts,
                cache_ttl=float(settings.cache_ttl_seconds),
                cache_max_size=settings.cache_max_size,
                cb_failure_threshold=settings.cb_failure_threshold,
                cb_recovery_timeout=settings.cb_recovery_timeout,
            )
            yield

    _tags = [
        {
            "name": "customers",
            "description": "CRUD operations on customer records. All writes are forwarded to the legacy SOAP backend.",
        },
        {
            "name": "health",
            "description": "Liveness and readiness probes. The readiness probe performs a live `Ping` call to the backend.",
        },
        {
            "name": "admin",
            "description": "Operational endpoints. Require a valid `X-API-Key` header.",
        },
    ]

    app = FastAPI(
        title="SOAP-to-REST Adapter",
        version=__version__,
        description=(
            "Translates JSON REST requests into SOAP 1.1/1.2 envelopes for a legacy backend "
            "and returns plain JSON.\n\n"
            "**Authentication** — pass your API key in the `X-API-Key` header. "
            "Health and metrics endpoints are exempt.\n\n"
            "**Request tracing** — every response carries an `X-Request-ID` header. "
            "Supply your own in the request to correlate logs end-to-end.\n\n"
            "**Error shape** — all 4xx/5xx responses follow the `ErrorResponse` schema: "
            '`{"error": {"code": "...", "message": "..."}}`.'
        ),
        openapi_tags=_tags,
        lifespan=lifespan,
    )
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
    # Middleware applied last-added first:
    # GZip → CORS → BodyLimit → Security → ApiKey → RequestId → AccessLog → route.
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(ApiKeyMiddleware, api_keys=settings.api_keys)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-API-Key"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=512)

    Instrumentator(excluded_handlers=["/metrics"]).instrument(app).expose(app)
    setup_telemetry(app)

    @app.exception_handler(SoapError)
    async def soap_error(_: Request, exc: SoapError):
        log.warning("SOAP call failed: %s", exc)
        if isinstance(exc, SoapCircuitOpenError):
            return error(
                503, "circuit_open", "Service temporarily unavailable — circuit breaker is open"
            )
        if isinstance(exc, SoapFault):
            code = exc.code.split(":")[-1]  # drop the namespace prefix
            return error(*FAULTS.get(code, (502, "backend_fault", "Backend reported an error")))
        if isinstance(exc, SoapTimeout):
            return error(504, "backend_timeout", "Backend did not respond in time")
        return error(502, "backend_unavailable", "Backend is unavailable or sent an invalid reply")

    def get_soap(request: Request) -> SoapClient:
        return request.app.state.soap

    def to_customer(data: dict) -> Customer:
        try:
            return Customer(
                id=data["CustomerId"], name=data["Name"], email=data["Email"], status=data["Status"]
            )
        except (KeyError, ValidationError) as exc:
            raise SoapTransportError("Backend reply is missing fields") from exc

    # --- Health ---

    _err: dict[int | str, dict[str, Any]] = {
        400: {"model": ErrorResponse, "description": "Validation error"},
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        404: {"model": ErrorResponse, "description": "Customer not found"},
        409: {"model": ErrorResponse, "description": "Duplicate customer"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        502: {"model": ErrorResponse, "description": "Backend fault or unreachable"},
        504: {"model": ErrorResponse, "description": "Backend timed out"},
    }

    # --- Admin ---

    @app.get(
        "/admin/circuit",
        tags=["admin"],
        summary="Circuit breaker status",
        description=(
            "Returns the current circuit breaker state: `closed` (healthy), "
            "`open` (backend failing, fast-failing requests), or "
            "`half_open` (probing after recovery timeout). "
            "Requires a valid `X-API-Key` header."
        ),
        responses={
            401: {"model": ErrorResponse, "description": "Missing API key"},
            403: {"model": ErrorResponse, "description": "Invalid API key"},
        },
    )
    async def admin_circuit_status(soap: SoapClient = Depends(get_soap)):
        return {"circuit": soap.circuit_state, "failures": soap._cb_failures}

    @app.delete(
        "/admin/cache",
        status_code=204,
        tags=["admin"],
        summary="Flush response cache",
        description=(
            "Clear the in-process SOAP response cache immediately. "
            "Useful when the backend has been updated and you need fresh data "
            "without waiting for TTL expiry or restarting the pod. "
            "Requires a valid `X-API-Key` header."
        ),
        responses={
            401: {"model": ErrorResponse, "description": "Missing API key"},
            403: {"model": ErrorResponse, "description": "Invalid API key"},
        },
    )
    async def admin_cache_clear(soap: SoapClient = Depends(get_soap)):
        soap.cache_clear()

    # --- Health ---

    @app.get("/health", tags=["health"], summary="Liveness probe")
    @app.get("/health/live", tags=["health"], summary="Liveness probe (alias)")
    async def health_live():
        return {"status": "ok"}

    @app.get(
        "/health/ready",
        tags=["health"],
        summary="Readiness probe",
        description="Performs a live `Ping` SOAP call. Returns 503 if the backend is unreachable.",
        responses={503: {"description": "Backend unreachable"}},
    )
    async def health_ready(soap: SoapClient = Depends(get_soap)):
        try:
            await soap.call("Ping", {})
            return {"status": "ok", "backend": "reachable", "circuit": soap.circuit_state}
        except SoapError as exc:
            log.warning("Readiness probe failed: %s", exc)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "degraded",
                    "backend": "unreachable",
                    "circuit": soap.circuit_state,
                },
            )

    # --- Customers ---

    @app.get(
        "/customers",
        response_model=CustomerPage,
        tags=["customers"],
        summary="List customers",
        description="Returns a paginated list of customers. Filter by `status` (e.g. `ACTIVE`).",
        responses=_err,
    )
    @limiter.limit(settings.rate_limit)
    async def list_customers(
        request: Request,
        status: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=1, le=100),
        soap: SoapClient = Depends(get_soap),
    ):
        params: dict = {"Offset": str(offset), "Limit": str(limit)}
        if status:
            params["Status"] = status
        rows, meta = await soap.call_paged("ListCustomers", params, "Customer")
        total = int(meta.get("Total", len(rows)))
        return CustomerPage(
            items=[to_customer(r) for r in rows], total=total, offset=offset, limit=limit
        )

    @app.get(
        "/customers/{customer_id}",
        response_model=Customer,
        tags=["customers"],
        summary="Get customer",
        description="Fetch a single customer by their backend-assigned ID.",
        responses=_err,
    )
    @limiter.limit(settings.rate_limit)
    async def get_customer(
        request: Request,
        customer_id: str = Path(pattern=r"^[A-Za-z0-9-]{1,32}$"),
        soap: SoapClient = Depends(get_soap),
    ):
        return to_customer(await soap.call("GetCustomer", {"CustomerId": customer_id}))

    @app.post(
        "/customers",
        response_model=Customer,
        status_code=201,
        tags=["customers"],
        summary="Create customer",
        description="Create a new customer record. Returns 409 if the email is already registered.",
        responses=_err,
    )
    @limiter.limit(settings.rate_limit)
    async def create_customer(
        request: Request, body: CustomerCreate, soap: SoapClient = Depends(get_soap)
    ):
        return to_customer(
            await soap.call("CreateCustomer", {"Name": body.name, "Email": body.email})
        )

    @app.put(
        "/customers/{customer_id}",
        response_model=Customer,
        tags=["customers"],
        summary="Update customer",
        description="Replace all editable fields of an existing customer.",
        responses=_err,
    )
    @limiter.limit(settings.rate_limit)
    async def update_customer(
        request: Request,
        body: CustomerUpdate,
        customer_id: str = Path(pattern=r"^[A-Za-z0-9-]{1,32}$"),
        soap: SoapClient = Depends(get_soap),
    ):
        return to_customer(
            await soap.call(
                "UpdateCustomer",
                {"CustomerId": customer_id, "Name": body.name, "Email": body.email},
            )
        )

    @app.delete(
        "/customers/{customer_id}",
        status_code=204,
        tags=["customers"],
        summary="Delete customer",
        description="Permanently remove a customer record from the backend.",
        responses=_err,
    )
    @limiter.limit(settings.rate_limit)
    async def delete_customer(
        request: Request,
        customer_id: str = Path(pattern=r"^[A-Za-z0-9-]{1,32}$"),
        soap: SoapClient = Depends(get_soap),
    ):
        await soap.call("DeleteCustomer", {"CustomerId": customer_id})

    return app


app = create_app()
