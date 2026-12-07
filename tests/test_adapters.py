# tests/test_adapters.py
"""Контракты VLM streaming, PDF image-only/большого листа, Excel injection и конфигурации."""

import json
from io import BytesIO

import httpx
import pymupdf
import pytest
from openpyxl import load_workbook

from app.application.ports import PreparedPage
from app.core.settings import Settings
from app.domain.errors import ServiceError
from app.domain.invoices.models import FinancialReview, InvoicePage
from app.domain.models import Export, SpecificationItem
from app.infrastructure.excel import build_excel
from app.infrastructure.invoices.vlm import InvoiceVlmClient
from app.infrastructure.vlm import SharedVlmClient


@pytest.mark.parametrize(
    ("finish", "expected"),
    [("stop", None), ("length", "vlm_truncated"), (None, "vlm_stream_incomplete")],
)
async def test_vlm_wire_contract(finish, expected):
    """Настоящий HTTP adapter отправляет image messages/schema и проверяет finish_reason."""
    requests = []

    def handle(request):
        """Заменяет только HTTP server; проверяет production payload и SSE decoder."""
        requests.append(request)
        stream = (
            "data: "
            + json.dumps(
                {"choices": [{"delta": {"content": '{"rows":[]}'}, "finish_reason": finish}]}
            )
            + "\n\ndata: [DONE]\n\n"
        )
        return httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    model = SharedVlmClient(Settings(_env_file=None), http)

    async def read():
        """Собирает поток клиента независимо от extraction use-case."""
        return "".join(
            [
                part
                async for part in model.stream(
                    PreparedPage("text", [], [b"png"], []), "task", {"pdf_page": 1}
                )
            ]
        )

    if expected:
        with pytest.raises(ServiceError) as error:
            await read()
        assert error.value.code == expected
    else:
        assert await read() == '{"rows":[]}'
    payload = json.loads(requests[0].content)
    assert payload["model"] == "shared-vlm" and payload["response_format"]["type"] == "json_schema"
    assert payload["messages"][1]["content"][1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )
    assert "authorization" not in requests[0].headers
    row_schema = payload["response_format"]["json_schema"]["schema"]["$defs"]["Row"]
    assert (
        payload["response_format"]["json_schema"]["schema"]["properties"]["warnings"]["items"][
            "maxLength"
        ]
        == 600
    )
    assert {"brand", "article", "note"} <= set(row_schema["required"])
    assert all(
        row_schema["properties"][key]["type"] == "string" for key in ("brand", "article", "note")
    )
    await model.close()


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "vlm_contract_unsupported"),
        (422, "vlm_contract_unsupported"),
        (429, "vlm_unavailable"),
        (503, "vlm_unavailable"),
        (401, "vlm_rejected"),
    ],
)
async def test_vlm_http_errors(status, code):
    """HTTP отказы не превращаются в успешный пустой JSON или текстовый fallback."""
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status)))
    model = SharedVlmClient(Settings(_env_file=None), http)
    with pytest.raises(ServiceError) as error:
        async for _ in model.stream(PreparedPage("", [], [b"png"], []), "task", {}):
            pass
    assert error.value.code == code
    await model.close()


@pytest.mark.parametrize(
    ("schema", "row_name", "context", "answer"),
    [
        (InvoicePage, "ExtractedItem", {}, '{"role":"irrelevant","completeness":"complete"}'),
        (
            FinancialReview,
            "FinancialRow",
            {"operation": "financial_review"},
            '{"line_columns":[],"rows":[]}',
        ),
    ],
)
async def test_invoice_wire_schema_preserves_decimal_pattern(schema, row_name, context, answer):
    """Обе модели отправляют совместимый regex для сумм и сохраняют строгую доменную схему."""
    requests = []

    def handle(request):
        """Сохраняет настоящий структурированный запрос для проверки его контракта."""
        requests.append(json.loads(request.content))
        data = {"choices": [{"delta": {"content": answer}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        model = InvoiceVlmClient(Settings(_env_file=None), http)
        parts = [
            part async for part in model.stream(PreparedPage("", [], [b"png"], []), "task", context)
        ]
    assert isinstance(schema.model_validate_json("".join(parts)), schema)
    request = requests[0]
    assert request["response_format"]["type"] == "json_schema"
    wire = request["response_format"]["json_schema"]["schema"]
    assert wire["title"] == schema.__name__ and wire["additionalProperties"] is False
    row = wire["$defs"][row_name]
    assert row["additionalProperties"] is False
    assert {"quantity", "vat_amount", "row_number"} <= set(row["required"])
    assert row["properties"]["row_number"]["minimum"] == 1
    for field in ("quantity", "unit_price_without_vat", "vat_rate", "vat_amount"):
        number, nullable = row["properties"][field]["anyOf"]
        assert number == {"type": "string", "pattern": r"^-?\d{1,24}(?:\.\d{1,12})?$"}
        assert nullable == {"type": "null"}
    assert row["properties"]["units"]["anyOf"][0]["maxLength"] == 1000
    original = schema.model_json_schema(mode="serialization")["$defs"][row_name]
    assert original["properties"]["quantity"]["anyOf"][0]["maxLength"] == 38


@pytest.mark.parametrize(
    ("upstream", "code"),
    [
        ({"type": "BadRequestError", "code": 400}, "vlm_contract_unsupported"),
        ({"type": "BadRequestError"}, "vlm_contract_unsupported"),
        ({"code": "422"}, "vlm_contract_unsupported"),
        ({"type": "RateLimitError"}, "vlm_unavailable"),
        ({"code": 503}, "vlm_unavailable"),
        ({"type": "unknown_provider_error"}, "vlm_stream_failed"),
    ],
)
async def test_vlm_errors_inside_http_200_sse(upstream, code, caplog):
    """Различает постоянные и временные отказы внутри SSE без вывода текста провайдера."""
    payload = {"error": {**upstream, "message": "redact-this-provider-input"}}
    sse = f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=sse))
    async with httpx.AsyncClient(transport=transport) as http:
        model = SharedVlmClient(Settings(_env_file=None), http)
        with pytest.raises(ServiceError) as error:
            async for _ in model.stream(PreparedPage("", [], [b"png"], []), "task", {}):
                pass
    assert error.value.code == code and "redact-this-provider-input" not in str(error.value)
    record = next(rec for rec in caplog.records if rec.message == "vlm_request_failed")
    assert (record.transport, record.http_status, record.error_code) == ("sse", 200, code)


async def test_large_page_and_image_only_pdf(root, tmp_path):
    """Ограничение pixels применяется до raster allocation; скан идёт в vision."""
    path = tmp_path / "image.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=3000, height=2000)
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
        pixmap.clear_with(255)
        page.insert_image(page.rect, stream=pixmap.tobytes("png"))
        document.save(path)
    result = await root.pdf.prepare(str(path), 1)
    assert len(result.images) == 3 and any(w.startswith("image_only") for w in result.warnings)
    for image in result.images:
        pixmap = pymupdf.Pixmap(image)
        assert pixmap.width * pixmap.height <= root.settings.max_image_pixels + 10000


def test_excel_formula_injection_does_not_change_value():
    """Строка =... сохраняется как текст, значение совпадает с JSON без добавленного апострофа."""
    export = Export(
        items=[
            SpecificationItem(
                Caption='=HYPERLINK("evil")',
                Units="шт",
                Quantity="001,50",
                UserComment1="P",
                Pages="1",
            )
        ]
    )
    sheet = load_workbook(BytesIO(build_excel(export, [])), data_only=False)["Лист_1"]
    assert sheet["C2"].value == export.items[0].Caption and sheet["C2"].data_type == "s"
    assert sheet["E2"].value == "001,50"


def test_layered_settings(tmp_path):
    """Новая non-secret настройка берётся из каталога; sparse .env меняет только секрет."""
    example, private = tmp_path / ".env.example", tmp_path / ".env"
    example.write_text("APP_PORT=8083\nRENDER_DPI=180\nDATABASE_PASSWORD=\n", encoding="utf8")
    private.write_text("DATABASE_PASSWORD=private-test-password\n", encoding="utf8")
    cfg = Settings(_env_file=(example, private))
    assert cfg.render_dpi == 180 and cfg.app_port == 8083
    assert cfg.database_password.get_secret_value() == "private-test-password"
