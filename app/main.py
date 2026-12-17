"""REST layer: JSON in, JSON out. Knows nothing about XML."""
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, Path, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .config import Settings
from .models import Customer, CustomerCreate
from .soap import SoapClient, SoapError, SoapFault, SoapTimeout, SoapTransportError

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


def create_app(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # One pooled HTTP client for the life of the service.
        async with httpx.AsyncClient(timeout=settings.timeout_seconds, transport=transport) as http:
            app.state.soap = SoapClient(http, settings.soap_url, settings.soap_namespace)
            yield

    app = FastAPI(title="SOAP-to-REST Adapter", version="1.0.0", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                       allow_methods=["GET", "POST"], allow_headers=["Content-Type"])

    @app.exception_handler(SoapError)
    async def soap_error(_: Request, exc: SoapError):
        log.warning("SOAP call failed: %s", exc)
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
            return Customer(id=data["CustomerId"], name=data["Name"],
                            email=data["Email"], status=data["Status"])
        except (KeyError, ValidationError) as exc:
            raise SoapTransportError("Backend reply is missing fields") from exc

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/customers/{customer_id}", response_model=Customer)
    async def get_customer(customer_id: str = Path(pattern=r"^[A-Za-z0-9-]{1,32}$"),
                           soap: SoapClient = Depends(get_soap)):
        return to_customer(await soap.call("GetCustomer", {"CustomerId": customer_id}))

    @app.post("/customers", response_model=Customer, status_code=201)
    async def create_customer(body: CustomerCreate, soap: SoapClient = Depends(get_soap)):
        return to_customer(await soap.call("CreateCustomer", {"Name": body.name, "Email": body.email}))

    return app


app = create_app()
