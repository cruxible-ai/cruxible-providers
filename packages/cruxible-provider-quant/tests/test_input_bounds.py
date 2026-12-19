"""Adapter validation runs independently of the pending schema-3 registration."""

from __future__ import annotations

from typing import Any

import pytest
from cruxible_provider_quant.linkage import MAX_UNBLOCKED_RECORDS
from cruxible_provider_quant.refusals import INVALID_PARAMETER

from .conftest import call_entrypoint
from .fixtures import FIXTURES


def _payload(name: str) -> dict[str, Any]:
    return dict(next(f.payload for f in FIXTURES if f.fixture_id == name))


def _invalid(operation: str, payload: dict[str, Any]) -> None:
    result = call_entrypoint(operation, payload)
    assert result.refusal is not None and result.refusal.code == INVALID_PARAMETER
    assert result.output is None


@pytest.mark.parametrize("field", ["", "bad name", "2name", "x.y", "name\n", "a" * 65, "âge"])
@pytest.mark.parametrize("location", ["unique_id_field", "blocking_fields", "comparison", "record"])
def test_linkage_requires_simple_column_names(field: str, location: str) -> None:
    payload = _payload("quant-linkage-strong-blocking")
    if location == "unique_id_field":
        payload[location] = field
    elif location == "blocking_fields":
        payload[location] = [field]
    elif location == "comparison":
        payload["comparisons"] = [{**payload["comparisons"][0], "field": field}]
    else:
        payload["records"] = [{**payload["records"][0], field: "value"}]
    _invalid("match.record", payload)


@pytest.mark.parametrize("blocking", ["surname", [False], ["surname", None], 42])
def test_invalid_blocking_never_falls_back_to_a_cross_product(blocking: Any) -> None:
    payload = _payload("quant-linkage-strong-blocking")
    payload["blocking_fields"] = blocking
    _invalid("match.record", payload)


def test_large_linkage_requires_blocking() -> None:
    payload = _payload("quant-linkage-strong-blocking")
    payload.pop("blocking_fields")
    payload["records"] = [
        {**payload["records"][0], "unique_id": str(i)} for i in range(MAX_UNBLOCKED_RECORDS + 1)
    ]
    _invalid("match.record", payload)


@pytest.mark.parametrize("fields", [["surname"], []])
def test_splink_uses_a_private_in_memory_connection(
    fields: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import splink

    api = splink.DuckDBAPI
    settings = []

    def registered(connection: Any) -> Any:
        settings.append(
            connection.execute("SELECT current_setting('enable_external_access')").fetchone()
        )
        return api(connection=connection)

    monkeypatch.setattr(splink, "DuckDBAPI", registered)
    payload = _payload("quant-linkage-strong-blocking")
    payload["records"] = payload["records"][:4]
    payload["blocking_fields"] = fields
    payload["threshold_match_probability"] = 0.0
    result = call_entrypoint("match.record", payload)
    assert settings == [(False,)]
    assert result.output is not None and result.output["review_required"]
    assert result.output["candidate_pair_count"] == (1 if fields else 6)
