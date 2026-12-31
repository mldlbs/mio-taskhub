"""OpenTelemetry configuration for mio-taskhub."""
import logging

from opentelemetry import trace
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.metrics import set_meter_provider
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider

logger = logging.getLogger("mio_taskhub.observability.otel")

# Global tracer provider
class _OtelState:
    tracer_provider: TracerProvider | None = None
    meter_provider: MeterProvider | None = None


_otel_state = _OtelState()


def init_otel(service_name: str = "mio-taskhub", service_version: str = "0.9.1") -> None:
    """Initialize OpenTelemetry tracing and metrics."""
    # Resource identification
    resource = Resource.create({
        SERVICE_NAME: service_name,
        SERVICE_VERSION: service_version,
    })

    # Tracer provider
    _otel_state.tracer_provider = TracerProvider(resource=resource)
    trace.set_tracer_provider(_otel_state.tracer_provider)

    # Prometheus metrics reader
    prometheus_reader = PrometheusMetricReader()
    _otel_state.meter_provider = MeterProvider(resource=resource, metric_readers=[prometheus_reader])
    set_meter_provider(_otel_state.meter_provider)

    logger.info("OpenTelemetry initialized: service=%s version=%s", service_name, service_version)


def instrument_app(app) -> None:
    """Instrument FastAPI app with OpenTelemetry."""
    FastAPIInstrumentor.instrument_app(app)
    logger.info("FastAPI instrumented")


def instrument_sqlalchemy(engine) -> None:
    """Instrument SQLAlchemy engine."""
    SQLAlchemyInstrumentor().instrument(engine=engine)
    logger.info("SQLAlchemy instrumented")


def instrument_httpx() -> None:
    """Instrument httpx client."""
    HTTPXClientInstrumentor().instrument()
    logger.info("httpx instrumented")


def get_tracer(name: str = "mio_taskhub"):
    """Get a tracer instance."""
    return trace.get_tracer_provider().get_tracer(name)


def get_meter(name: str = "mio_taskhub"):
    """Get a meter instance."""
    meter_provider = _otel_state.meter_provider
    return meter_provider.get_meter(name) if meter_provider else None


def shutdown_otel() -> None:
    """Shutdown OpenTelemetry providers."""
    if _otel_state.tracer_provider:
        _otel_state.tracer_provider.shutdown()
    if _otel_state.meter_provider:
        _otel_state.meter_provider.shutdown()
    logger.info("OpenTelemetry shutdown complete")
