# tests/test_recovery.py
"""Сбои, повторная доставка, checkpoint, fencing и TTL проверяются на реальном репозитории."""

import asyncio
import json
import logging
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

from app.core.observability import JsonFormatter
from app.domain.errors import LeaseLost, ServiceError
from app.domain.invoices.models import FinancialReview, InvoicePage
from app.domain.models import JobState, utcnow
from app.infrastructure.invoices.vlm import InvoiceVlmClient
from app.infrastructure.vlm import SharedVlmClient
from tests.conftest import uploaded
from tests.invoice_helpers import synthetic_page
from tests.test_invoices import BASE, HEADERS


async def test_concurrent_delivery_processes_once(root, pdf_bytes):
    """Два delivery одного job не вызывают две параллельные модели."""
    doc = await uploaded(root, pdf_bytes)
    job = await root.extractions.start("api:alpha", doc.id, "1", "P")
    await asyncio.gather(root.processor.execute(job.id), root.processor.execute(job.id))
    assert len(root.model.calls) == 1
    assert (await root.repository.get(job.id)).state == JobState.COMPLETED


async def test_restart_resumes_after_committed_page(root, pdf_bytes):
    """Перезапуск сохраняет готовый первый лист, повторяет незавершённый второй."""
    doc = await uploaded(root, pdf_bytes)
    job = await root.extractions.start("api:alpha", doc.id, "1-3", "P")
    root.model.delay = 0.1
    task = asyncio.create_task(root.processor.execute(job.id))
    for _ in range(400):
        current = await root.repository.get(job.id)
        if current.current_pdf_page == 2:
            break
        await asyncio.sleep(0.02)
    assert current.pages[0].state == "completed"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    def expire(current):
        """Имитирует истечение lease остановленного процесса, не меняя checkpoint."""
        current.lease_until = utcnow() - timedelta(seconds=1)

    await root.repository.edit(job.id, expire)
    root.model.delay = 0
    await root.processor.execute(job.id)
    result = await root.repository.get(job.id)
    assert result.state == JobState.COMPLETED and len(result.export().items) == 3
    assert sum(c["context"]["pdf_page"] == 1 for c in root.model.calls) == 1


async def test_stale_worker_is_fenced(root, pdf_bytes):
    """Изменившийся lease запрещает старому процессу публиковать raw/validated данные."""
    doc = await uploaded(root, pdf_bytes)
    job = await root.extractions.start("api:alpha", doc.id, "1", "P")

    def claim(current):
        """Воспроизводит перехват задания другим worker."""
        current.state, current.lease_token = JobState.RUNNING, "new-worker"

    await root.repository.edit(job.id, claim)
    with pytest.raises(LeaseLost):
        await root.processor._edit(job.id, "old-worker", lambda current: current.emit("wrong"))
    events = await root.repository.events(job.id, 0, 100)
    assert all(event.type != "wrong" for event in events)


async def test_retry_invalid_json_recovers_without_items_from_bad_attempt(root, pdf_bytes):
    """Невалидная попытка не создаёт позиций; повтор сохраняет единственный набор."""
    root.settings.vlm_attempts = 2
    root.model.responses = ["{invalid"]
    doc = await uploaded(root, pdf_bytes)
    job = await root.extractions.start("api:alpha", doc.id, "1", "P")
    await root.processor.execute(job.id)
    current = await root.repository.get(job.id)
    assert current.state == JobState.COMPLETED and len(current.export().items) == 1
    assert current.pages[0].attempts == 2
    events = await root.repository.events(job.id, 0, 100)
    assert sum(event.type == "item_validated" for event in events) == 1
    assert any(event.type == "retry_scheduled" for event in events)


@pytest.mark.parametrize("rejected_schema", ["PageExtraction", "InvoicePage", "FinancialReview"])
async def test_sse_incompatible_schema_fails_job_without_retry(
    rejected_schema, invoice_root, invoice_client, pdf_bytes, caplog
):
    """Отказ XGrammar обрывает ровно ту попытку, которую отвергло ядро модели."""
    root = invoice_root
    root.settings.vlm_attempts = 3
    requests = []
    page = synthetic_page()
    item = page.documents[0].rows[0].item
    item.row_kind = "final_payment"
    item.quantity = item.units = None

    def handle(request):
        """Оставляет HTTP 200 и вкладывает постоянный отказ в SSE, как shared-vlm."""
        schema = json.loads(request.content)["response_format"]["json_schema"]["schema"]["title"]
        requests.append(schema)
        if schema == rejected_schema:
            data = {
                "error": {"type": "BadRequestError", "code": 400, "message": "raw-private-marker"}
            }
        else:
            data = {
                "choices": [{"delta": {"content": page.model_dump_json()}, "finish_reason": "stop"}]
            }
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")

    if rejected_schema == "PageExtraction":
        doc = await uploaded(root, pdf_bytes)
        identifier = (await root.extractions.start("api:alpha", doc.id, "1", "P")).id
        job_url = f"/api/v1/extractions/{identifier}"
    else:
        response = await invoice_client.post(
            BASE, headers=HEADERS, files={"files": ("qa.pdf", pdf_bytes, "application/pdf")}
        )
        identifier = response.json()["job_id"]
        job_url = f"{BASE}/{identifier}"

    transport = httpx.MockTransport(handle)
    async with httpx.AsyncClient(transport=transport) as http:
        root.processor.model = SharedVlmClient(root.settings, http)
        root.invoice_processor.model = InvoiceVlmClient(root.settings, http)
        with caplog.at_level(logging.INFO):
            assert await root.jobs.execute(identifier, 0)

    expected = (
        ["InvoicePage", "FinancialReview"]
        if rejected_schema == "FinancialReview"
        else [rejected_schema]
    )
    assert requests == expected
    job = await root.repository.get(identifier)
    assert job.pages[0].attempts == 1 and job.pages[0].state == "failed"
    events = await root.repository.events(identifier, 0, 200)
    assert events[-1].type == "job_failed" and not any(e.type == "retry_scheduled" for e in events)
    status = (await invoice_client.get(job_url, headers=HEADERS)).json()
    assert (status["status"], status["error_code"], status["processed_pages"]) == (
        "failed",
        "vlm_contract_unsupported",
        0,
    )
    assert (await invoice_client.get(job_url + "/result.json", headers=HEADERS)).status_code == 409

    records = [json.loads(JsonFormatter().format(record)) for record in caplog.records]
    rejection = next(r for r in records if r["event"] == "vlm_request_failed")
    assert rejection["schema_name"] == rejected_schema and rejection["upstream_status"] == 400
    assert rejection["error_type"] == "BadRequestError"
    finished = [r for r in records if r["event"] == "job_finished"]
    assert len(finished) == 1 and finished[0]["job_id"] == identifier
    assert (finished[0]["status"], finished[0]["error_code"]) == ("failed", status["error_code"])
    assert "raw-private-marker" not in json.dumps(records)


@pytest.mark.parametrize("value", [1.1, "9" * 25, "1.1234567890123", "1e3"])
def test_invoice_model_still_rejects_invalid_money(value):
    """Проекция wire schema не меняет разбор обоих видов ответа и ограничения Decimal."""
    page = synthetic_page()
    payload = page.model_dump(mode="json")
    payload["documents"][0]["rows"][0]["item"]["vat_amount"] = value
    with pytest.raises(ValidationError):
        InvoicePage.model_validate_json(json.dumps(payload))
    review = {"line_columns": ["vat_amount"], "rows": [{"row_number": 1, "vat_amount": value}]}
    with pytest.raises(ValidationError):
        FinancialReview.model_validate_json(json.dumps(review))


async def test_capacity_and_expiry_cleanup(root, pdf_bytes):
    """Backpressure и TTL не затрагивают чужие файлы и активные документы."""
    doc = await uploaded(root, pdf_bytes)
    root.settings.max_queued_jobs = 1
    job = await root.extractions.start("api:alpha", doc.id, "1", "P")
    with pytest.raises(ServiceError) as error:
        await root.extractions.start("api:alpha", doc.id, "2", "P")
    assert error.value.code == "queue_full"

    def expire(current):
        """Принудительно переводит срок хранения в прошлое для regression TTL."""
        current.expires_at = utcnow() - timedelta(seconds=1)

    await root.repository.edit(job.id, expire)
    with pytest.raises(ServiceError) as error:
        await root.extractions.owned(job.id, "api:alpha")
    assert error.value.code == "job_expired"
    doc.expires_at = utcnow() - timedelta(seconds=1)
    await root.repository.save_document(doc)
    removed = await root.repository.cleanup()
    assert removed == [doc.id] and await root.repository.get(job.id) is None
    await root.storage.delete(doc.id)
    assert not (root.settings.data_directory / doc.id).exists()


async def test_read_activity_cannot_overwrite_new_session_prompt(root):
    """Чтение сессии не меняет её фиксированный TTL и не перезаписывает свежий prompt."""
    token, session = await root.sessions.create()
    await root.repository.save_session(session)
    await root.sessions.prompt(session, value="Новые инструкции")
    await asyncio.gather(*[root.sessions.resolve(token) for _ in range(10)])
    current = await root.repository.session(session.token_hash)
    assert current.prompt == "Новые инструкции"


async def test_timeout_has_distinct_failed_code(root, pdf_bytes):
    """Полный timeout модели не теряется под общим internal_error."""
    root.model.responses = [TimeoutError()]
    doc = await uploaded(root, pdf_bytes)
    job = await root.extractions.start("api:alpha", doc.id, "1", "P")
    await root.processor.execute(job.id)
    current = await root.repository.get(job.id)
    assert current.state == JobState.FAILED and current.error_code == "vlm_timeout"


async def test_export_rejects_revision_changed_during_generation(root, pdf_bytes):
    """Скачивание не возвращает старую ревизию, если во время генерации начался page retry."""
    started, release = asyncio.Event(), asyncio.Event()

    class BlockingExporter:
        """Задерживает только сериализацию, не меняя проверку статуса и ревизии."""

        async def excel(self, result, warnings):
            """Позволяет тесту изменить ревизию до выдачи подготовленных bytes."""
            started.set()
            await release.wait()
            return b"workbook"

    root.exports.exporter = BlockingExporter()
    doc = await uploaded(root, pdf_bytes)
    job = await root.extractions.start("api:alpha", doc.id, "1", "P")
    await root.processor.execute(job.id)
    task = asyncio.create_task(root.exports.excel(job.id, "api:alpha"))
    await started.wait()
    await root.extractions.retry(job.id, "api:alpha", 1)
    release.set()
    with pytest.raises(ServiceError) as error:
        await task
    assert error.value.code == "result_changed"
