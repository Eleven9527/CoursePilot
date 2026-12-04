"""教师查看本地链路及调试正文的接口。"""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Path

from app.core.auth import require_teacher
from app.core.config import settings
from app.core.tracing import provider

router = APIRouter(prefix="/traces", dependencies=[Depends(require_teacher)])


@router.get("")
def list_traces(date: Annotated[str, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")]) -> list[dict]:
    provider.force_flush(timeout_millis=1000)
    path = settings.data_dir / "traces" / (date + ".jsonl")
    if not path.exists():
        return []
    spans = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            spans.append(json.loads(line))
        except ValueError:
            # 导出线程可能正在写最后一行，刷新后重试读取。
            continue
    return sorted(spans, key=lambda span: span["start_ns"], reverse=True)


@router.get("/{trace_id}")
def trace_details(
    trace_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")],
    date: Annotated[str, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")],
) -> list[dict]:
    spans = [span for span in list_traces(date) if span["trace_id"] == trace_id]
    if not spans:
        raise HTTPException(404, "该日期没有找到此链路")
    for span in spans:
        path = settings.data_dir / "traces" / "details" / trace_id / (span["span_id"] + ".json")
        span["details"] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return sorted(spans, key=lambda span: span["start_ns"])
