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


def test_trace_details_are_local_and_teacher_only(tmp_path, monkeypatch):
    from dataclasses import replace
    from app.core import tracing
    from app.api.v1.endpoints import traces

    config = replace(tracing.settings, data_dir=tmp_path)
    monkeypatch.setattr(tracing, "settings", config)
    monkeypatch.setattr(traces, "settings", config)
    with tracing.tracer.start_as_current_span("测试详情") as span:
        tracing.capture_details(input={"question": "原问题"}, output={"answer": "测试回答"})
        trace_id = format(span.get_span_context().trace_id, "032x")
    tracing.provider.force_flush()
    from datetime import datetime, timezone
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    client = TestClient(app, follow_redirects=False)
    assert client.get("/api/v1/traces?date=" + date).status_code == 401
    client.post("/login", data={"account": "student", "password": "123"})
    assert client.get("/api/v1/traces/" + trace_id + "?date=" + date).status_code == 403
    client.post("/login", data={"account": "teacher", "password": "123"})
    response = client.get("/api/v1/traces/" + trace_id + "?date=" + date)
    assert response.status_code == 200
    item = response.json()[0]
    assert item["details"]["input"]["question"] == "原问题"
    assert "input" not in item["attributes"]
    assert client.get("/api/v1/traces?date=../../secret").status_code == 422
    client.close()
