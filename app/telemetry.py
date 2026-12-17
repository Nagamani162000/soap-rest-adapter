"""Optional OpenTelemetry setup — activates only when OTEL_EXPORTER_OTLP_ENDPOINT is set."""

import logging
import os

_log = logging.getLogger(__name__)


def setup_telemetry(app) -> None:  # type: ignore[no-untyped-def]
    """Instrument *app* with OpenTelemetry tracing if the OTLP endpoint is configured.

    Gracefully does nothing when the endpoint env var is unset or the OTel
    packages are not installed, so the adapter ships a single image that works
    with or without a tracing back-end.
    """
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return

    try:
        from opentelemetry import trace  # pragma: no cover
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,  # pragma: no cover
        )
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor  # pragma: no cover
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor  # pragma: no cover
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource  # pragma: no cover
        from opentelemetry.sdk.trace import TracerProvider  # pragma: no cover
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # pragma: no cover
    except ImportError:
        _log.warning(
            "OTEL_EXPORTER_OTLP_ENDPOINT is set but opentelemetry packages are not installed; "
            "tracing disabled. Add opentelemetry-* to requirements.txt."
        )
        return

    service_name = os.getenv("OTEL_SERVICE_NAME", "soap-rest-adapter")  # pragma: no cover
    resource = Resource({SERVICE_NAME: service_name})  # pragma: no cover
    provider = TracerProvider(resource=resource)  # pragma: no cover
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
    )  # pragma: no cover
    trace.set_tracer_provider(provider)  # pragma: no cover

    FastAPIInstrumentor.instrument_app(app)  # pragma: no cover
    HTTPXClientInstrumentor().instrument()  # pragma: no cover

    _log.info(  # pragma: no cover
        "OpenTelemetry tracing enabled — service=%s endpoint=%s", service_name, endpoint
    )
