from dataclasses import replace
from io import BytesIO
from unittest.mock import Mock

import pytest
from docx import Document
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from app.api.v1.endpoints import prep
from app.core import database
from app.main import app
from app.services import document_service
from app.services import prep_workflow
from app.services import prep_worker

API = "/api/v1/prep"
SCOPE = {"subject": "english", "grade": "初三", "unit_start": 5, "unit_end": 5}
SOURCE = {"text": "Fill in: It ___ made here.", "filename": "unit5.md",
          "heading": "被动语态", "unit": "第5单元", "chunk_index": 0}
MODEL_DRAFT = {"title": "被动语态", "focus": "基本结构", "difficulty": "时态判断",
               "exercises": [{"question": SOURCE["text"], "answer": "is",
                              "explanation": "一般现在时被动语态", "source": 1}]}


@pytest.fixture
def client_factory(tmp_path, monkeypatch):
    settings = replace(database.settings, data_dir=tmp_path, database_url="")
    monkeypatch.setattr(database, "settings", settings)
    monkeypatch.setattr(document_service, "settings", settings)
    document_service.initialize_database()
    monkeypatch.setattr(prep, "retrieve", Mock(return_value=[SOURCE]))
    monkeypatch.setattr(prep, "chat_json", Mock(
        side_effect=lambda _, payload: MODEL_DRAFT if "scope" in payload else {"issues": []}
    ))

    clients = []

    def login(role):
        client = TestClient(app, follow_redirects=False)
        clients.append(client)
        response = client.post("/login", data={"account": role, "password": "123"})
        assert response.status_code == 303
        return client

    yield login

    for client in clients:
        client.close()


def generate(client, scope=SCOPE):
    response = client.post(f"{API}/generate", json=scope)
    assert response.status_code == 200, response.text
    draft_id = response.json()["id"]
    return draft_id, f"{API}/drafts/{draft_id}"


def test_auto_saved_draft_can_be_reopened_rejected_and_regenerated(client_factory):
    teacher = client_factory("teacher")
    first_id, first_url = generate(teacher)
    checkpoint_path = database.settings.data_dir / "prep-checkpoints.sqlite"
    config = {"configurable": {"thread_id": first_id}}
    with SqliteSaver.from_conn_string(str(checkpoint_path)) as saver:
        pending = prep_workflow._workflow.compile(checkpointer=saver).get_state(config)
    assert pending.interrupts[0].value == {"draft_id": first_id, "status": "pending_review"}

    # A new session represents returning to the draft list after closing the page.
    returning_teacher = client_factory("teacher")
    assert first_id in {draft["id"] for draft in returning_teacher.get(f"{API}/drafts").json()}
    first = returning_teacher.get(first_url).json()
    assert first["reviewed_at"] is None and first["rejected_at"] is None
    assert returning_teacher.get(f"{first_url}/export?version=student&format=md").status_code == 409

    rejection = returning_teacher.post(f"{first_url}/reject")
    assert rejection.status_code == 200
    with SqliteSaver.from_conn_string(str(checkpoint_path)) as saver:
        completed = prep_workflow._workflow.compile(checkpointer=saver).get_state(config)
    assert completed.values["decision"] == "reject" and not completed.next
    assert returning_teacher.get(first_url).json()["rejected_at"] == rejection.json()["rejected_at"]
    assert returning_teacher.post(f"{first_url}/review").status_code == 409
    assert returning_teacher.get(f"{first_url}/export?version=teacher&format=docx").status_code == 409

    second_id, second_url = generate(returning_teacher, {key: first[key] for key in SCOPE})
    assert second_id != first_id
    audit = teacher.get(f"{API}/audit", params={"draft_id": first_id})
    assert audit.status_code == 200
    entries = audit.json()
    assert entries and {entry["draft_id"] for entry in entries} == {first_id}
    assert "reject_teaching_draft" in {entry["tool"] for entry in entries}
    assert returning_teacher.get(second_url).json()["reviewed_at"] is None
    review = returning_teacher.post(f"{second_url}/review")
    assert review.status_code == 200
    assert teacher.get(second_url).json()["reviewed_at"] == review.json()["reviewed_at"]

    student_file = teacher.get(f"{second_url}/export?version=student&format=md")
    assert student_file.status_code == 200
    assert SOURCE["text"] in student_file.text
    assert "参考答案" not in student_file.text and "答案：" not in student_file.text
    word_file = teacher.get(f"{second_url}/export?version=teacher&format=docx")
    assert word_file.status_code == 200
    content = Document(BytesIO(word_file.content)).tables[0].cell(5, 0).text
    assert SOURCE["text"] in content and "答案：is" in content and SOURCE["filename"] in content


def test_student_cannot_operate_on_known_draft(client_factory):
    teacher = client_factory("teacher")
    _, draft_url = generate(teacher)
    assert teacher.post(f"{draft_url}/review").status_code == 200

    student = client_factory("student")
    assert student.get(f"{API}/drafts").status_code == 403
    assert student.get(draft_url).status_code == 403
    assert student.post(f"{draft_url}/review").status_code == 403
    assert student.post(f"{draft_url}/reject").status_code == 403
    assert student.get(f"{draft_url}/export?version=teacher&format=docx").status_code == 403
    assert student.get(f"{API}/audit").status_code == 403

    audit = teacher.get(f"{API}/audit")
    assert audit.status_code == 200
    denied = {entry["tool"]: entry["reason"] for entry in audit.json()
              if entry["role"] == "student" and entry["subject"] == "english" and entry["outcome"] == "denied"}
    assert set(denied) == {"open_teaching_draft", "review_teaching_draft",
                           "reject_teaching_draft", "export_teaching_draft"}
    assert all(denied.values())


def test_content_review_retries_and_blocks_failed_draft(client_factory):
    teacher = client_factory("teacher")
    issue = "第 1 题的引用不支持答案"
    prep.chat_json.side_effect = [MODEL_DRAFT, {"issues": [issue]}, MODEL_DRAFT, {"issues": [issue]}]
    response = teacher.post(f"{API}/generate", json=SCOPE)
    assert response.status_code == 502
    assert issue in response.json()["detail"]
    assert prep.chat_json.call_args_list[2].args[1]["validation_errors"] == [issue]
    assert teacher.get(f"{API}/drafts").json() == []


def test_async_job_reuses_request_id_and_saves_one_draft(client_factory):
    teacher = client_factory("teacher")
    job_id = "a" * 32
    url = f"{API}/jobs"
    for _ in range(2):
        response = teacher.post(url, params={"request_id": job_id}, json=SCOPE)
        assert response.status_code == 202 and response.json()["id"] == job_id
    assert prep.chat_json.call_count == 0
    with database.connect() as connection:
        connection.execute("UPDATE prep_jobs SET status='running' WHERE id=?", (job_id,))
    prep_worker.recover_jobs()
    assert prep_worker.process_job()
    assert not prep_worker.process_job()
    assert teacher.get(f"{url}/{job_id}").json()["status"] == "succeeded"
    assert [draft["id"] for draft in teacher.get(f"{API}/drafts").json()] == [job_id]
    student = client_factory("student")
    assert student.get(f"{url}/{job_id}").status_code == 403


def test_async_job_reports_review_failure(client_factory):
    teacher = client_factory("teacher")
    prep.chat_json.side_effect = [MODEL_DRAFT, {"issues": ["unsupported"]}] * 2
    job_id = "b" * 32
    assert teacher.post(f"{API}/jobs", params={"request_id": job_id}, json=SCOPE).status_code == 202
    assert prep_worker.process_job()
    job = teacher.get(f"{API}/jobs/{job_id}").json()
    assert (job["status"], job["stage"]) == ("failed", "review")
    assert "unsupported" in job["error"]
    assert teacher.get(f"{API}/drafts").json() == []
    returning_teacher = client_factory("teacher")
    assert returning_teacher.get(f"{API}/jobs").json()[0]["id"] == job_id
    student = client_factory("student")
    assert student.get(f"{API}/jobs").status_code == 403
    retry = f"{API}/jobs/{job_id}/retry"
    assert student.post(retry).status_code == 403
    response = returning_teacher.post(retry)
    assert response.status_code == 202
    assert response.json()["id"] == job_id and response.json()["error"] is None
    assert response.json()["previous_error"] == job["error"]
    assert response.json()["previous_error_stage"] == "review"
    assert returning_teacher.post(retry).status_code == 409
    prep.chat_json.side_effect = [MODEL_DRAFT, {"issues": []}]
    assert prep_worker.process_job()
    completed = returning_teacher.get(f"{API}/jobs").json()[0]
    assert completed["status"] == "succeeded"
    assert completed["previous_error"] == job["error"]
    assert [draft["id"] for draft in teacher.get(f"{API}/drafts").json()] == [job_id]


def test_cancelled_job_is_not_claimed(client_factory):
    teacher = client_factory("teacher")
    student = client_factory("student")
    job_id = "c" * 32
    assert teacher.post(f"{API}/jobs", params={"request_id": job_id}, json=SCOPE).status_code == 202
    url = f"{API}/jobs/{job_id}"
    assert student.post(f"{url}/cancel").status_code == 403
    for _ in range(2):
        response = teacher.post(f"{url}/cancel")
        assert response.status_code == 200 and response.json()["status"] == "cancelled"
    assert not prep_worker.process_job()
    assert teacher.get(url).json()["status"] == "cancelled"
    prep.chat_json.assert_not_called()


def test_cancel_running_job_during_review(client_factory):
    teacher = client_factory("teacher")
    job_id = "d" * 32
    assert teacher.post(f"{API}/jobs", params={"request_id": job_id}, json=SCOPE).status_code == 202
    url = f"{API}/jobs/{job_id}"

    def review_then_cancel(_, payload):
        if "scope" in payload:
            return MODEL_DRAFT
        assert teacher.get(url).json()["stage"] == "review"
        assert teacher.post(f"{url}/cancel").status_code == 200
        return {"issues": []}

    prep.chat_json.side_effect = review_then_cancel
    assert prep_worker.process_job()
    assert teacher.get(url).json()["status"] == "cancelled"
    assert teacher.get(f"{API}/drafts").json() == []
    assert prep.chat_json.call_count == 2

def test_human_feedback_reaches_worker_and_model(client_factory):
    teacher = client_factory("teacher")
    draft_id, url = generate(teacher)
    assert teacher.post(url + "/reject").status_code == 200
    payload = {**SCOPE, "human_feedback": "换成基础题", "original_draft_id": draft_id}
    job_url = API + "/jobs?request_id=" + "a" * 32
    assert teacher.post(job_url, json=payload).status_code == 202
    assert teacher.post(job_url, json={**payload, "human_feedback": "其他反馈"}).status_code == 409
    assert client_factory("student").post(
        API + "/jobs?request_id=" + "b" * 32, json=payload,
    ).status_code == 403
    assert prep_worker.process_job()
    calls = [call.args[1] for call in prep.chat_json.call_args_list if "scope" in call.args[1]]
    assert calls[-1]["human_feedback"] == "换成基础题"
    assert MODEL_DRAFT["title"] in calls[-1]["original_draft"]
    draft = teacher.get(API + "/drafts/" + "a" * 32).json()
    assert draft["reviewed_at"] is None
    assert draft["rejected_at"] is None

def test_twenty_questions_feedback_validates_count_and_preserves_failed_attempt(client_factory):
    teacher = client_factory("teacher")
    draft_id, _ = generate(teacher)
    short = {**MODEL_DRAFT}
    full = {**MODEL_DRAFT, "exercises": [
        {**MODEL_DRAFT["exercises"][0], "question": f"Exercise {number}: It ___ made here."}
        for number in range(1, 21)
    ]}
    prep.chat_json.reset_mock()
    prep.chat_json.side_effect = [short, full, {"issues": []}]
    payload = {**SCOPE, "human_feedback": "题目数量太少了，我想要20题", "original_draft_id": draft_id}
    assert teacher.post(API + "/jobs?request_id=" + "c" * 32, json=payload).status_code == 202
    assert prep_worker.process_job()
    calls = prep.chat_json.call_args_list
    assert calls[0].args[1]["requested_count"] == 20
    assert calls[1].args[1]["previous_attempt"] == short
    assert "需要 20 道题" in calls[1].args[1]["validation_errors"][0]
    draft = teacher.get(API + "/drafts/" + "c" * 32).json()
    assert draft["student"].count("### 第 ") == 20
    assert draft["reviewed_at"] is None


def test_content_review_feedback_includes_previous_attempt(client_factory):
    teacher = client_factory("teacher")
    prep.chat_json.reset_mock()
    prep.chat_json.side_effect = [
        MODEL_DRAFT, {"issues": ["第1题缺少选项"]}, MODEL_DRAFT, {"issues": []},
    ]
    generate(teacher)
    revised_input = prep.chat_json.call_args_list[2].args[1]
    assert revised_input["previous_attempt"] == MODEL_DRAFT
    assert revised_input["validation_errors"] == ["第1题缺少选项"]


def test_teacher_tools_bind_scope_and_enforce_permissions(client_factory):
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.services.prep_tools import create_prep_tools

    teacher = client_factory("teacher")
    draft_id, _ = generate(teacher)
    request = Request({"type": "http", "session": {"account": "teacher"}})
    tools = {item.name: item for item in create_prep_tools(
        request, prep.LessonScope(**SCOPE), request_id="d" * 32,
    )}
    assert len(tools) == 4
    assert tools["open_teaching_draft"].invoke({"resource_id": draft_id})["id"] == draft_id
    assert tools["list_teaching_drafts"].invoke({})["drafts"][0]["id"] == draft_id
    queue = tools["queue_teaching_handout"]
    assert set(queue.args) == {"human_feedback", "original_draft_id"}
    assert queue.invoke({})["id"] == "d" * 32
    assert queue.invoke({})["id"] == "d" * 32
    assert tools["get_teaching_job"].invoke({"resource_id": "d" * 32})["status"] == "queued"
    other_id, _ = generate(teacher, {**SCOPE, "unit_start": 6, "unit_end": 6})
    with pytest.raises(HTTPException) as denied:
        tools["open_teaching_draft"].invoke({"resource_id": other_id})
    assert denied.value.status_code == 403
    request.session["account"] = "student"
    for name, tool in tools.items():
        args = {"resource_id": draft_id} if name in ("open_teaching_draft", "get_teaching_job") else {}
        with pytest.raises(HTTPException) as denied:
            tool.invoke(args)
        assert denied.value.status_code == 403


def test_background_job_keeps_submission_trace(client_factory):
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from app.core.tracing import provider

    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    teacher = client_factory("teacher")
    parent = "00-abcdef0123456789abcdef0123456789-1234567890123456-01"
    response = teacher.post(
        API + "/jobs?request_id=" + "e" * 32, json=SCOPE,
        headers={"traceparent": parent},
    )
    assert response.status_code == 202
    assert prep_worker.process_job()
    worker = next(span for span in exporter.get_finished_spans() if span.name == "prep.worker")
    assert format(worker.context.trace_id, "032x") == response.headers["x-trace-id"]
    assert worker.attributes["job.id"] == "e" * 32
    assert any(span.name == "prep.save" and span.context.trace_id == worker.context.trace_id
               for span in exporter.get_finished_spans())
