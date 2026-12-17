from contextvars import ContextVar

REQUEST_ID_VAR: ContextVar[str] = ContextVar("request_id", default="-")
