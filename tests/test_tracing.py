from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core.tracing import provider, tracer, traced
from app.main import app


def test_http_trace_propagation_and_thread_parent():
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    parent = "00-12345678901234567890123456789012-1234567890123456-01"
    client = TestClient(app, follow_redirects=False)
    response = client.get("/api/v1/health", headers={"traceparent": parent})
    client.close()
    assert response.headers["x-trace-id"] == "12345678901234567890123456789012"

    @traced("测试子任务")
    def child():
        return trace.get_current_span().get_span_context().trace_id

    with tracer.start_as_current_span("测试父任务") as root:
        with ThreadPoolExecutor() as executor:
            result = executor.submit(copy_context().run, child).result()
        assert result == root.get_span_context().trace_id
    spans = exporter.get_finished_spans()
    nested = next(span for span in spans if span.name == "测试子任务")
    assert nested.parent.span_id == root.get_span_context().span_id
    http = next(span for span in spans if span.attributes.get("http.request.method") == "GET")
    assert http.parent.span_id == int("1234567890123456", 16)
