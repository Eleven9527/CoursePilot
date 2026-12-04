"""请求、模型与后台任务的链路追踪。"""

import json
import logging
import os
from functools import wraps
from threading import Lock

from opentelemetry import trace
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import SpanKind, Status, StatusCode

from app.core.config import settings


class JsonSpanExporter(SpanExporter):
    """按天保存结构化片段，正文和凭证由埋点代码控制。"""

    def __init__(self):
        self.lock = Lock()

    def export(self, spans):
        from datetime import datetime, timezone
        try:
            folder = settings.data_dir / "traces"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl")
            with self.lock, path.open("a", encoding="utf-8") as output:
                for span in spans:
                    output.write(json.dumps({
                        "trace_id": format(span.context.trace_id, "032x"),
                        "span_id": format(span.context.span_id, "016x"),
                        "parent_span_id": format(span.parent.span_id, "016x") if span.parent else None,
                        "name": span.name,
                        "start_ns": span.start_time,
                        "duration_ms": (span.end_time - span.start_time) / 1_000_000,
                        "status": span.status.status_code.name,
                        "attributes": dict(span.attributes or {}),
                    }, ensure_ascii=False) + "\n")
            return SpanExportResult.SUCCESS
        except OSError:
            logging.getLogger(__name__).exception("链路文件写入失败")
            return SpanExportResult.FAILURE

    def shutdown(self):
        pass


provider = TracerProvider(resource=Resource.create({"service.name": "coursepilot"}))
provider.add_span_processor(BatchSpanProcessor(JsonSpanExporter()))
if os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=5)))
tracer = provider.get_tracer("coursepilot")
detail_lock = Lock()


def capture_details(**details) -> None:
    """将调试正文存到本地，外部追踪平台只接收关联标识。"""
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return
    try:
        folder = settings.data_dir / "traces" / "details" / format(context.trace_id, "032x")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (format(context.span_id, "016x") + ".json")
        with detail_lock:
            previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            previous.update(details)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(previous, ensure_ascii=False, default=str), encoding="utf-8")
            temporary.replace(path)
    except (OSError, ValueError):
        logging.getLogger(__name__).exception("链路详情写入失败")


def current_trace_id() -> str:
    """供业务日志关联当前链路。"""
    return format(trace.get_current_span().get_span_context().trace_id, "032x")


def trace_context() -> str:
    """将当前上下文保存到任务中，支持跨线程和进程恢复。"""
    carrier = {}
    inject(carrier)
    return json.dumps(carrier)


def traced(name):
    """记录函数耗时和异常类型，避免自动采集输入正文及异常中的敏感信息。"""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with tracer.start_as_current_span(name, record_exception=False,
                                              set_status_on_exception=False) as span:
                try:
                    result = function(*args, **kwargs)
                    if name in {"qa.route_and_search", "qa.answer"}:
                        capture_details(output=result)
                    return result
                except Exception as error:
                    capture_details(error={"type": type(error).__name__, "message": str(error)})
                    span.set_attribute("error.type", type(error).__name__)
                    span.set_status(Status(StatusCode.ERROR))
                    raise
        return wrapped
    return decorate


class TraceMiddleware:
    """为 HTTP 请求建立链路，并返回可用于查询的追踪标识。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {key.decode("latin1"): value.decode("latin1") for key, value in scope["headers"]}
        with tracer.start_as_current_span(
            "http.request", context=extract(headers), kind=SpanKind.SERVER,
            record_exception=False, set_status_on_exception=False,
        ) as span:
            span.set_attribute("http.request.method", scope["method"])
            trace_id = format(span.get_span_context().trace_id, "032x")

            async def traced_send(message):
                if message["type"] == "http.response.start":
                    span.set_attribute("http.response.status_code", message["status"])
                    if message["status"] >= 500:
                        span.set_status(Status(StatusCode.ERROR))
                    message = {**message, "headers": [
                        *message.get("headers", []), (b"x-trace-id", trace_id.encode()),
                    ]}
                await send(message)

            try:
                await self.app(scope, receive, traced_send)
            except Exception as error:
                span.set_attribute("error.type", type(error).__name__)
                span.set_status(Status(StatusCode.ERROR))
                raise
            finally:
                route = scope.get("route")
                if route:
                    span.set_attribute("http.route", route.path)
                    span.update_name(scope["method"] + " " + route.path)
