import json
import re

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

SECRET_RE = re.compile(r"(Bearer\s+)?(sk-[A-Za-z0-9_\-]{8,}|tok[-_][A-Za-z0-9_\-]{6,})")

_tracer = None


def setup(endpoint: str, service_name: str = "support-agent"):
    global _tracer
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")))
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("support_agent")
    return provider


def tracer():
    global _tracer
    if _tracer is None:
        _tracer = trace.get_tracer("support_agent")
    return _tracer


def redact(value):
    """Removes things that look like credentials before they reach traces or snapshots."""
    if isinstance(value, str):
        return SECRET_RE.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if k.lower() in {"authorization", "token", "api_key"} else redact(v)) for k, v in value.items()}
    return value


def attr_json(obj, limit: int = 8000) -> str:
    s = json.dumps(redact(obj), ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "...[truncated]"


def current_trace_id() -> str:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.trace_id else None
