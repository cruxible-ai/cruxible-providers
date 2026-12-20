"""Adapter validation runs independently of the pending schema-3 registration."""

from __future__ import annotations

from typing import Any

import pytest
from cruxible_provider_quant.linkage import MAX_UNBLOCKED_RECORDS, _bounded_blocks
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


@pytest.mark.parametrize("groups", [1, 2])
def test_blocking_limits_pair_count_across_groups(groups: int) -> None:
    payload = _payload("quant-linkage-weak-blocking")
    payload["records"] = [
        {**payload["records"][0], "unique_id": str(i), "surname": f"family{i % groups}"}
        for i in range(257 if groups == 1 else 400)
    ]
    _invalid("match.record", payload)


@pytest.mark.parametrize("value", [1, ["a"], {"name": "a"}])
def test_large_blocks_need_consistently_typed_scalar_keys(value: object) -> None:
    payload = _payload("quant-linkage-strong-blocking")
    payload["records"] = [
        {**payload["records"][0], "unique_id": str(i), "surname": str(i) if i else value}
        for i in range(MAX_UNBLOCKED_RECORDS + 1)
    ]
    _invalid("match.record", payload)


def test_nullable_integers_are_checked_before_dataframe_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_provider_quant.linkage import RecordLinkage

    monkeypatch.setattr(RecordLinkage, "_link", lambda *args: pytest.fail("started the join"))
    payload = _payload("quant-linkage-strong-blocking")
    template = payload["records"][0]
    payload["blocking_fields"] = ["block"]
    payload["records"] = [
        {**template, "unique_id": str(i), "block": None if i == 0 else (1 << 62) + i}
        for i in range(513)
    ]
    _invalid("match.record", payload)


@pytest.mark.parametrize(
    "value", [True, False, float("nan"), float("inf"), -float("inf"), 2**53 + 1, -(2**53 + 1)]
)
@pytest.mark.parametrize("count", [2, MAX_UNBLOCKED_RECORDS + 1])
def test_blocking_keys_must_survive_numeric_conversion(value: object, count: int) -> None:
    records = [{"block": None}] * (count - 1) + [{"block": value}]
    assert not _bounded_blocks(records, ["block"])


@pytest.mark.parametrize("sign", [1, -1])
def test_exact_nullable_integer_boundary_preserves_groups(sign: int) -> None:
    payload = _payload("quant-linkage-strong-blocking")
    template = payload["records"][0]
    keys = [None, sign * 2**53, *(sign * (2**53 - i) for i in range(MAX_UNBLOCKED_RECORDS))]
    payload["blocking_fields"] = ["block"]
    payload["records"] = [
        {**template, "unique_id": str(i), "block": key} for i, key in enumerate(keys)
    ]
    payload["threshold_match_probability"] = 0.0
    result = call_entrypoint("match.record", payload)
    assert result.output is not None
    assert result.output["candidate_pair_count"] == 1


def test_selective_blocking_allows_more_records() -> None:
    payload = _payload("quant-linkage-strong-blocking")
    payload["records"] = [
        {**payload["records"][0], "unique_id": str(i), "surname": f"family{i // 2}"}
        for i in range(MAX_UNBLOCKED_RECORDS + 2)
    ]
    payload["threshold_match_probability"] = 0.0
    result = call_entrypoint("match.record", payload)
    assert result.output is not None
    assert result.output["candidate_pair_count"] == len(payload["records"]) // 2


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


@pytest.mark.parametrize("rows", ["abc", [1, 2], [[1, 2]], [{"x": 1}, None]])
def test_reduce_requires_row_objects(rows: Any) -> None:
    _invalid("calc.reduce", {**_payload("quant-reduce-small"), "rows": rows})


def test_reduce_accepts_the_fixture_rows() -> None:
    result = call_entrypoint("calc.reduce", _payload("quant-reduce-small"))
    assert result.status == "ok", result


def test_calibration_limits_generated_and_explicit_bins() -> None:
    from cruxible_provider_quant.calibrate import MAX_BIN_COUNT

    payload = _payload("quant-calibrate-balanced")
    _invalid("calc.calibrate", {**payload, "bin_count": MAX_BIN_COUNT + 1})
    _invalid("calc.calibrate", {**payload, "bin_edges": list(range(MAX_BIN_COUNT + 2))})
    result = call_entrypoint("calc.calibrate", {**payload, "bin_count": MAX_BIN_COUNT})
    assert result.output is not None
    assert len(result.output["reliability_bins"]) == MAX_BIN_COUNT


@pytest.mark.parametrize(
    "operation,fixture",
    [("ts.forecast", "quant-forecast-short-counts"), ("ts.anomaly", "quant-anomaly-counts")],
)
def test_season_limit_precedes_fitting_and_sample_length_checks(
    operation: str, fixture: str
) -> None:
    from cruxible_provider_quant.refusals import INSUFFICIENT_SERIES_LENGTH
    from cruxible_provider_quant.series import MAX_SEASON_LENGTH

    payload = _payload(fixture)
    for period in (MAX_SEASON_LENGTH + 1, [MAX_SEASON_LENGTH + 1]):
        _invalid(operation, {**payload, "season_length": period})
    result = call_entrypoint(operation, {**payload, "season_length": MAX_SEASON_LENGTH})
    assert result.refusal is not None and result.refusal.code == INSUFFICIENT_SERIES_LENGTH
