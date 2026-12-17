import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    soap_url: str = field(default_factory=lambda: os.getenv("SOAP_URL", "http://localhost:8001/soap"))
    soap_namespace: str = field(default_factory=lambda: os.getenv("SOAP_NAMESPACE", "http://example.com/legacy/customer"))
    timeout_seconds: float = field(default_factory=lambda: float(os.getenv("SOAP_TIMEOUT", "10")))
    cors_origins: tuple = field(default_factory=lambda: tuple(
        o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",") if o.strip()))
