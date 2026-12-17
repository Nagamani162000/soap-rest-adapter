import json
import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from .context import REQUEST_ID_VAR

_HEADER = "X-Request-ID"


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get(_HEADER) or str(uuid.uuid4())
        REQUEST_ID_VAR.set(rid)
        response: Response = await call_next(request)
        response.headers[_HEADER] = rid
        return response


class ApiKeyMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, api_keys: frozenset):
        super().__init__(app)
        self.api_keys = api_keys

    async def dispatch(self, request: Request, call_next):
        # Auth disabled in dev (no keys configured) or for the liveness probe.
        _OPEN = {"/health", "/health/live", "/health/ready", "/metrics"}
        if not self.api_keys or request.url.path in _OPEN:
            return await call_next(request)
        key = request.headers.get("X-API-Key", "")
        if not key:
            return Response(
                '{"error":{"code":"missing_key","message":"X-API-Key header required"}}',
                status_code=401,
                media_type="application/json",
            )
        if key not in self.api_keys:
            return Response(
                '{"error":{"code":"invalid_key","message":"Invalid API key"}}',
                status_code=403,
                media_type="application/json",
            )
        return await call_next(request)


_access_log = logging.getLogger("adapter.access")

_TOO_LARGE = (
    '{"error":{"code":"payload_too_large","message":"Request body exceeds the size limit"}}'
)


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject requests whose Content-Length header exceeds max_bytes with 413."""

    def __init__(self, app, max_bytes: int = 1_048_576) -> None:
        super().__init__(app)
        self.max_bytes = max_bytes

    async def dispatch(self, request: Request, call_next):
        cl = request.headers.get("content-length")
        if cl is not None and int(cl) > self.max_bytes:
            return Response(_TOO_LARGE, status_code=413, media_type="application/json")
        return await call_next(request)


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-XSS-Protection": "0",  # modern browsers ignore it; CSP is the right control
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add defensive HTTP security headers to every response."""

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Emit one structured access-log line per request: method, path, status, duration."""

    async def dispatch(self, request: Request, call_next):
        t0 = time.monotonic()
        response: Response = await call_next(request)
        duration_ms = round((time.monotonic() - t0) * 1000, 1)
        _access_log.info(
            "%s %s %d %.1fms",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response


class RequestIdLogFilter(logging.Filter):
    """Injects the current request ID into every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = REQUEST_ID_VAR.get()
        return True


class JsonLogFormatter(logging.Formatter):
    """Emit one JSON object per log line for structured log aggregators."""

    def format(self, record: logging.LogRecord) -> str:
        record.request_id = REQUEST_ID_VAR.get()
        payload = {
            "ts": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "request_id": record.request_id,  # type: ignore[attr-defined]
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload)
