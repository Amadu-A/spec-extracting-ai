# tests/test_operations.py
"""Проверки операторских smoke-команд с явно заменённым внешним транспортом."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import operations
from app.core.settings import Settings
from app.infrastructure.invoices.vlm import InvoiceVlmClient
from app.infrastructure.vlm import SharedVlmClient


@pytest.fixture
def broker_root():
    """Предоставляет только диагностический порт, без реального брокера или секретов."""
    queue = SimpleNamespace(declaration_result=SimpleNamespace(consumer_count=1))
    return SimpleNamespace(
        settings=Settings(_env_file=None),
        broker=SimpleNamespace(
            ping=AsyncMock(return_value=True),
            channel=SimpleNamespace(declare_queue=AsyncMock(return_value=queue)),
            close=AsyncMock(),
        ),
        model=SimpleNamespace(close=AsyncMock()),
    )


@pytest.mark.parametrize("bad_review", [False, True])
async def test_preflight_vision_checks_every_schema(bad_review, monkeypatch, capsys, broker_root):
    """Развёртывание требует валидных ответов обоих профилей и финансового уточнения."""
    calls = []
    outputs = {
        "PageExtraction": {
            "rows": [],
            "group_context": [],
            "warnings": [],
            "completeness": "complete",
        },
        "InvoicePage": {"role": "irrelevant", "documents": [], "completeness": "complete"},
        "FinancialReview": {"rows": [], "line_columns": []},
    }
    if bad_review:
        outputs["FinancialReview"]["rows"] = [{"row_number": 1, "quantity": "private-scan-text"}]

    def handle(request):
        """Подменяет сервер, но проводит smoke через production vision/SSE адаптеры."""
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "shared-vlm"}]})
        data = json.loads(request.content)
        title = data["response_format"]["json_schema"]["schema"]["title"]
        assert data["messages"][1]["content"][1]["image_url"]["url"].startswith(
            "data:image/png;base64,"
        )
        calls.append(title)
        chunk = {
            "choices": [{"delta": {"content": json.dumps(outputs[title])}, "finish_reason": "stop"}]
        }
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        broker_root.model = SharedVlmClient(broker_root.settings, http)
        broker_root.invoice_processor = SimpleNamespace(
            model=InvoiceVlmClient(broker_root.settings, http)
        )
        broker_root.repository = SimpleNamespace(ping=AsyncMock(return_value=True))
        monkeypatch.setattr(operations, "build_container", lambda: broker_root)
        monkeypatch.setattr(operations, "configure_logging", lambda level: None)
        assert await operations.preflight(True) == int(bad_review)
    assert calls == ["PageExtraction", "InvoicePage", "FinancialReview"]
    output = capsys.readouterr()
    assert "Vision/schema PageExtraction: OK" in output.out
    assert "Vision/schema InvoicePage: OK" in output.out
    if bad_review:
        assert "Vision/schema FinancialReview: invalid_model_json" in output.err
        assert "private-scan-text" not in output.err
        assert "Vision + streaming + JSON schema: OK" not in output.out
    else:
        assert "Vision/schema FinancialReview: OK" in output.out
        assert "Vision + streaming + JSON schema: OK" in output.out


async def test_broker_check_requires_actual_consumer(broker_root, capsys):
    """Использует passive declare рабочей очереди, не читая и не публикуя сообщения."""
    assert await operations.broker_check(True, broker_root) == 0
    broker_root.broker.channel.declare_queue.assert_awaited_once_with(
        "specification.extractions", passive=True
    )
    assert "consumers=1" in capsys.readouterr().out
    broker_root.broker.close.assert_awaited_once()
    broker_root.model.close.assert_awaited_once()


async def test_broker_check_fails_without_worker(broker_root, monkeypatch, capsys):
    """Отклоняет очередь без подписанного consumer после конечного ожидания."""
    broker_root.broker.channel.declare_queue.return_value.declaration_result.consumer_count = 0
    clock = iter([0, 100])
    monkeypatch.setattr(operations, "monotonic", lambda: next(clock))
    assert await operations.broker_check(True, broker_root) == 1
    assert "worker" in capsys.readouterr().err


async def test_broker_check_waits_for_worker_start(broker_root, monkeypatch):
    """Не объявляет отказ, если worker подписывается после первого passive declare."""
    channel = broker_root.broker.channel
    ready = channel.declare_queue.return_value
    empty = SimpleNamespace(declaration_result=SimpleNamespace(consumer_count=0))
    channel.declare_queue.side_effect = [empty, ready]
    sleeper = AsyncMock()
    monkeypatch.setattr(operations.asyncio, "sleep", sleeper)
    assert await operations.broker_check(True, broker_root) == 0
    sleeper.assert_awaited_once_with(0.5)


@pytest.mark.parametrize("failed_ping", [True, False])
async def test_broker_error_does_not_disclose_credentials(broker_root, failed_ping, capsys):
    """Соединение/канал не выводят значения из исключения, содержащего тестовый пароль."""
    if failed_ping:
        broker_root.broker.ping.return_value = False
    else:
        broker_root.broker.channel.declare_queue.side_effect = RuntimeError(
            "amqp://u:private-credential@host"
        )
    assert await operations.broker_check(True, broker_root) == 1
    assert "private-credential" not in str(capsys.readouterr())
    broker_root.broker.close.assert_awaited_once()


@pytest.mark.parametrize("operation", ["config", "broker-check"])
def test_cli_invalid_settings_never_print_input(operation, monkeypatch, capsys):
    """Публичные команды скрывают Pydantic input_value при ошибке настройки."""
    monkeypatch.setattr("sys.argv", ["app.operations", operation])

    def invalid_settings():
        """Создаёт настоящий ValidationError с секретным тестовым входом."""
        return Settings(_env_file=None, api_keys="private-credential")

    monkeypatch.setattr(operations, "Settings", invalid_settings)
    assert operations.main() == 2
    assert "private-credential" not in str(capsys.readouterr())


def test_cli_missing_secret_is_redacted(monkeypatch, capsys):
    """Короткий пароль останавливает config безопасным сообщением."""
    settings = Settings(_env_file=None, database_password="short")
    monkeypatch.setattr("sys.argv", ["app.operations", "config"])
    monkeypatch.setattr(operations, "Settings", lambda: settings)
    assert operations.main() == 2
    assert "short" not in str(capsys.readouterr())


async def test_broker_cleanup_and_initialization_errors_are_redacted(
    broker_root, monkeypatch, capsys
):
    """Не выпускает секретные тексты ошибок конструктора и закрытия зависимостей."""
    broker_root.broker.close.side_effect = RuntimeError("private-credential")
    assert await operations.broker_check(True, broker_root) == 0

    def failed_build():
        """Имитирует ошибку до открытия соединения."""
        raise ValueError("private-credential")

    monkeypatch.setattr(operations, "build_container", failed_build)
    assert await operations.broker_check(True) == 1
    assert "private-credential" not in str(capsys.readouterr())
