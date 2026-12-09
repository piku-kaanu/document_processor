import json
from uuid import uuid4

import httpx

from app.extraction.base import Variable
from app.extraction.http import HttpExtractionClient
from app.extraction.mock import MockExtractionClient, value_for
from app.services.processing import backoff_seconds
from app.services.variables import parse_variables
from app.storage.local import LocalStorage


def test_mock_values_are_stable_and_follow_names(tmp_path):
    storage = LocalStorage(tmp_path)
    storage.put_bytes("doc", b"contract")
    client = MockExtractionClient(storage)
    document_id = uuid4()
    variables = [
        Variable("effective_date"),
        Variable("monthly_rent"),
        Variable("governing_law"),
        Variable("termination_clause"),
        Variable("notice_period"),
        Variable("custom_field"),
    ]
    first = client.extract(document_id=document_id, storage_key="doc", variables=variables, timeout_s=1)
    second = client.extract(document_id=document_id, storage_key="doc", variables=variables, timeout_s=1)
    assert [(item.name, item.value) for item in first] == [(item.name, item.value) for item in second]
    by_name = {item.name: item.value for item in first}
    assert by_name["effective_date"][4] == "-"
    assert "." in by_name["monthly_rent"]
    assert by_name["governing_law"]
    assert "terminate" in by_name["termination_clause"].lower() or "agreement" in by_name["termination_clause"].lower()
    assert by_name["notice_period"].endswith("days")
    assert by_name["custom_field"] == value_for(document_id, "custom_field")
    assert by_name["custom_field"].startswith("mock_")


def test_http_client_posts_the_variable_snapshot():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"findings": [{"name": "effective_date", "value": "2024-01-02"}]},
        )

    client = HttpExtractionClient("http://extractor.test/extract", transport=httpx.MockTransport(handler))
    values = client.extract(
        document_id=uuid4(),
        storage_key="batches/1/2",
        variables=[Variable("effective_date", "When it starts")],
        timeout_s=1,
    )
    assert values[0].value == "2024-01-02"
    assert seen["body"]["variables"] == [{"name": "effective_date", "description": "When it starts"}]


def test_variable_rules():
    name, variables = parse_variables(
        '{"name":" Rent ","variables":["effective_date", {"name":"monthly_rent","description":"Amount"}]}'
    )
    assert name == "Rent"
    assert [item.name for item in variables] == ["effective_date", "monthly_rent"]
    import pytest
    from app.core.errors import AppError

    with pytest.raises(AppError) as invalid:
        parse_variables('{"variables":["EffectiveDate"]}')
    assert invalid.value.error_code == "variables_invalid"


def test_backoff_grows_and_stays_bounded():
    first = backoff_seconds(1)
    second = backoff_seconds(2)
    assert 5 <= first <= 6
    assert 10 <= second <= 12
    assert backoff_seconds(10) <= 72
