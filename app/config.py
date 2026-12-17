import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    soap_url: str = field(
        default_factory=lambda: os.getenv("SOAP_URL", "http://localhost:8001/soap")
    )
    soap_namespace: str = field(
        default_factory=lambda: os.getenv("SOAP_NAMESPACE", "http://example.com/legacy/customer")
    )
    timeout_seconds: float = field(default_factory=lambda: float(os.getenv("SOAP_TIMEOUT", "10")))
    cors_origins: tuple = field(
        default_factory=lambda: tuple(
            o.strip()
            for o in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
            if o.strip()
        )
    )
    api_keys: frozenset = field(
        default_factory=lambda: frozenset(
            k.strip() for k in os.getenv("API_KEYS", "").split(",") if k.strip()
        )
    )
    rate_limit: str = field(default_factory=lambda: os.getenv("RATE_LIMIT", "60/minute"))
    log_format: str = field(
        default_factory=lambda: os.getenv("LOG_FORMAT", "text")
    )  # "text" or "json"
    soap_version: str = field(
        default_factory=lambda: os.getenv("SOAP_VERSION", "1.1")
    )  # "1.1" or "1.2"
    ws_username: str = field(default_factory=lambda: os.getenv("WS_USERNAME", ""))
    ws_password: str = field(default_factory=lambda: os.getenv("WS_PASSWORD", ""))
    ws_password_type: str = field(
        default_factory=lambda: os.getenv("WS_PASSWORD_TYPE", "digest")
    )  # "digest" or "text"
    retry_attempts: int = field(
        default_factory=lambda: int(os.getenv("RETRY_ATTEMPTS", "2"))
    )  # total attempts per SOAP call (1 = no retry)
    cache_ttl_seconds: int = field(
        default_factory=lambda: int(os.getenv("CACHE_TTL_SECONDS", "0"))
    )  # 0 = disabled; set >0 to cache read responses in memory
    cache_max_size: int = field(
        default_factory=lambda: int(os.getenv("CACHE_MAX_SIZE", "1000"))
    )  # max cached entries; oldest evicted when full
    max_body_bytes: int = field(
        default_factory=lambda: int(os.getenv("MAX_BODY_BYTES", "1048576"))
    )  # 1 MiB default; requests exceeding this return 413
    http_max_connections: int = field(
        default_factory=lambda: int(os.getenv("HTTP_MAX_CONNECTIONS", "100"))
    )  # max total connections in the httpx pool
    http_max_keepalive: int = field(
        default_factory=lambda: int(os.getenv("HTTP_MAX_KEEPALIVE", "20"))
    )  # max idle keep-alive connections
    cb_failure_threshold: int = field(
        default_factory=lambda: int(os.getenv("CB_FAILURE_THRESHOLD", "5"))
    )  # consecutive transport errors before circuit opens (0 = disabled)
    cb_recovery_timeout: float = field(
        default_factory=lambda: float(os.getenv("CB_RECOVERY_TIMEOUT", "60"))
    )  # seconds to wait before allowing a probe request through an open circuit
