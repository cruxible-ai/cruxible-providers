"""Every rule this plane declines under has a raise site and a named test.

The plane's operations declare their own refusals, drawn from one closed set
(``refusals.QUANT_DECLINES``): a rule nobody raises is a rule that has drifted
away from the code, and the fail-closed paths are exactly the ones nobody takes
by accident.

The last test in this file is the enforcement. It is static — a code counts as
exercised when a test above names it — which is weaker than tracing raises at
runtime and stronger than nothing, and it fails in the useful direction: adding
a code to the plane's subset without a test breaks the build.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from cruxible_provider_quant.refusals import (
    DECLARED_FAMILY_MISMATCH,
    DEGENERATE_SCALE,
    INSUFFICIENT_SERIES_LENGTH,
    INVALID_PARAMETER,
    MALFORMED_MODEL_REF,
    MISMATCHED_LENGTHS,
    NON_FINITE_INPUT,
    NON_FINITE_RESULT,
    QUANT_DECLINES,
    UNDECLARED_MATCH_PARAMETERS,
    UNKNOWN_COLUMN,
    UNKNOWN_METHOD,
    UNKNOWN_TEST_NAME,
    UNSUPPORTED_AGGREGATION,
    decline,
)
from cruxible_provider_runtime.errors import RefusalCode

from .conftest import call_entrypoint, run_in_process
from .fixtures import FIXTURES


def _declined(operation: str, payload: dict[str, Any]) -> str:
    """The rule a run declined under, read off the refusal's own code.

    ``run_in_process`` refuses a code the operation does not declare, so a code
    returned here is also one the registration declares for ``operation``.
    """

    result = run_in_process(operation, payload)
    assert result.status == "refused", result.output
    assert result.refusal is not None
    assert result.refusal.code in QUANT_DECLINES
    return result.refusal.code


def _fixture(fixture_id: str) -> dict[str, Any]:
    return dict(next(f for f in FIXTURES if f.fixture_id == fixture_id).payload)


# --------------------------------------------------------------------------
# series and sample shape
# --------------------------------------------------------------------------


def test_a_series_too_short_for_its_declared_period_refuses() -> None:
    """A well-formed series, too short for the period it declares.

    STL at period 24 needs 48 observations and this one has 40. The seasonal
    period is a modelling parameter the input Contract cannot relate to the
    series length, so the implementation is the only thing positioned to
    refuse, and it does so by name.
    """

    payload = _fixture("quant-anomaly-counts")
    payload["series"] = payload["series"][:40]
    payload["season_length"] = 24
    assert _declined("ts.anomaly", payload) == INSUFFICIENT_SERIES_LENGTH


def test_a_forecast_series_too_short_for_its_period_refuses() -> None:
    payload = _fixture("quant-forecast-short-counts")
    payload["series"] = payload["series"][:30]
    payload["season_length"] = 24
    assert _declined("ts.forecast", payload) == INSUFFICIENT_SERIES_LENGTH


def test_a_non_finite_observation_refuses() -> None:
    payload = _fixture("quant-anomaly-unbounded")
    series = [dict(record) for record in payload["series"]]
    series[5]["value"] = float("inf")
    payload["series"] = series
    assert _declined("ts.anomaly", payload) == NON_FINITE_INPUT


def test_a_constant_residual_scale_refuses_rather_than_dividing_by_zero() -> None:
    """A perfectly flat series has no dispersion to score a residual against."""

    payload = _fixture("quant-anomaly-counts")
    payload["series"] = [
        {"timestamp": record["timestamp"], "value": 7.0} for record in payload["series"]
    ]
    assert _declined("ts.anomaly", payload) == DEGENERATE_SCALE


def test_a_paired_test_with_unequal_groups_refuses() -> None:
    payload = _fixture("quant-stat-location-paired")
    payload["samples"] = {
        "after": payload["samples"]["after"],
        "before": payload["samples"]["before"][:30],
    }
    assert _declined("stat.test", payload) == MISMATCHED_LENGTHS


# --------------------------------------------------------------------------
# declared method
# --------------------------------------------------------------------------


def test_an_unknown_anomaly_method_refuses() -> None:
    payload = _fixture("quant-anomaly-counts")
    payload["method"] = "isolation_forest"
    assert _declined("ts.anomaly", payload) == UNKNOWN_METHOD


def test_an_unknown_forecast_model_refuses() -> None:
    payload = _fixture("quant-forecast-short-counts")
    payload["model"] = "prophet"
    assert _declined("ts.forecast", payload) == UNKNOWN_METHOD


def test_an_unknown_rank_mode_refuses() -> None:
    payload = _fixture("quant-rank-small")
    payload["mode"] = "learned_to_rank"
    assert _declined("score.rank", payload) == UNKNOWN_METHOD


def test_an_unknown_test_name_is_never_substituted() -> None:
    """The whole no-auto-selection position, in one assertion."""

    payload = _fixture("quant-stat-location-independent")
    payload["test"] = "the_obviously_right_one"
    assert _declined("stat.test", payload) == UNKNOWN_TEST_NAME


def test_a_declared_family_that_does_not_match_the_test_refuses() -> None:
    payload = _fixture("quant-stat-location-independent")
    payload["test_family"] = "variance"
    assert _declined("stat.test", payload) == DECLARED_FAMILY_MISMATCH


def test_an_unsupported_aggregation_refuses() -> None:
    payload = _fixture("quant-reduce-small")
    payload["aggregations"] = [{"column": "amount", "function": "kurtosis"}]
    assert _declined("calc.reduce", payload) == UNSUPPORTED_AGGREGATION


def test_an_unsupported_window_function_refuses() -> None:
    payload = _fixture("quant-reduce-small")
    payload.pop("group_by")
    payload.pop("aggregations")
    payload["window"] = {
        "column": "amount",
        "order_by": "amount",
        "function": "median",
        "size": 3,
    }
    assert _declined("calc.reduce", payload) == UNSUPPORTED_AGGREGATION


# --------------------------------------------------------------------------
# referenced data
# --------------------------------------------------------------------------


def test_an_aggregation_on_a_missing_column_refuses() -> None:
    payload = _fixture("quant-reduce-small")
    payload["aggregations"] = [{"column": "not_a_column", "function": "sum"}]
    assert _declined("calc.reduce", payload) == UNKNOWN_COLUMN


def test_a_weight_naming_a_signal_no_item_carries_refuses() -> None:
    payload = _fixture("quant-rank-small")
    payload["weights"] = {**payload["weights"], "reachability": 1.0}
    assert _declined("score.rank", payload) == UNKNOWN_COLUMN


def test_a_comparison_on_a_field_the_records_lack_refuses() -> None:
    payload = _fixture("quant-linkage-strong-blocking")
    payload["comparisons"] = [{"field": "postcode", "m_probability": 0.9, "u_probability": 0.01}]
    assert _declined("match.record", payload) == UNKNOWN_COLUMN


# --------------------------------------------------------------------------
# the pinned-model boundary
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pin", [None, "sha256:" + "a" * 64])
def test_pinned_models_are_refused_without_opening_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str | None
) -> None:
    path = tmp_path / "model"
    path.write_bytes(b"inert fixture")

    def unexpected_read(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == path:
            pytest.fail("ranking tried to open an input path")
        return original_open(self, *args, **kwargs)

    original_open = Path.open
    monkeypatch.setattr(Path, "open", unexpected_read)
    payload = _fixture("quant-rank-small")
    payload.update(
        mode="pinned_model",
        model_ref={
            "kind": "pickled_sklearn",
            "path": str(path),
            "sha256": pin,
            "feature_order": ["severity", "exposure", "age_days"],
            "score_kind": "decision_function",
        },
    )
    result = call_entrypoint("score.rank", payload)
    assert result.refusal is not None and result.refusal.code == MALFORMED_MODEL_REF
    assert result.refusal.detail == {}
    assert str(path) not in repr(result)


def test_weighted_ranking_remains_available() -> None:
    result = call_entrypoint("score.rank", _fixture("quant-rank-small"))
    assert result.output is not None
    assert result.output["score_kind"] == "weighted_sum"
    assert result.output["ranking"][0]["rank"] == 1


# --------------------------------------------------------------------------
# linkage parameters
# --------------------------------------------------------------------------


def test_linkage_without_a_declared_prior_refuses() -> None:
    """splink would supply a default prior and warn. A warning is not a decision."""

    payload = _fixture("quant-linkage-strong-blocking")
    payload.pop("prior_match_probability")
    assert _declined("match.record", payload) == UNDECLARED_MATCH_PARAMETERS


def test_linkage_without_declared_m_and_u_refuses() -> None:
    payload = _fixture("quant-linkage-strong-blocking")
    payload["comparisons"] = [{"field": "surname", "m_probability": 0.9}]
    assert _declined("match.record", payload) == UNDECLARED_MATCH_PARAMETERS


# --------------------------------------------------------------------------
# parameter ranges
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("operation", "mutation"),
    [
        pytest.param("ts.anomaly", {"threshold_modified_z": -1.0}, id="negative-threshold"),
        pytest.param("ts.anomaly", {"season_length": 1}, id="degenerate-period"),
    ],
)
def test_an_out_of_range_anomaly_parameter_refuses(
    operation: str, mutation: dict[str, Any]
) -> None:
    payload = {**_fixture("quant-anomaly-counts"), **mutation}
    assert _declined(operation, payload) == INVALID_PARAMETER


def test_an_alpha_outside_the_unit_interval_refuses() -> None:
    payload = _fixture("quant-stat-location-independent")
    payload["alpha"] = 5.0
    assert _declined("stat.test", payload) == INVALID_PARAMETER


def test_a_probability_outside_the_unit_interval_refuses() -> None:
    payload = _fixture("quant-calibrate-balanced")
    records = [dict(record) for record in payload["predictions"]]
    records[3]["prediction"] = 1.4
    payload["predictions"] = records
    assert _declined("calc.calibrate", payload) == INVALID_PARAMETER


def test_a_non_finite_prediction_refuses() -> None:
    payload = _fixture("quant-calibrate-balanced")
    records = [dict(record) for record in payload["predictions"]]
    records[2]["prediction"] = float("nan")
    payload["predictions"] = records
    assert _declined("calc.calibrate", payload) == NON_FINITE_INPUT


def test_a_forecast_horizon_outside_the_cap_refuses() -> None:
    payload = _fixture("quant-forecast-medium-continuous")
    payload["horizon"] = 100_000
    assert _declined("ts.forecast", payload) == INVALID_PARAMETER


def test_a_non_finite_signal_refuses() -> None:
    payload = _fixture("quant-rank-small")
    items = [dict(item) for item in payload["items"]]
    items[0] = {**items[0], "signals": {**items[0]["signals"], "severity": float("inf")}}
    payload["items"] = items
    assert _declined("score.rank", payload) == NON_FINITE_INPUT


def test_a_non_finite_sample_observation_refuses() -> None:
    payload = _fixture("quant-stat-location-independent")
    samples = {key: list(values) for key, values in payload["samples"].items()}
    samples["a"][0] = float("nan")
    payload["samples"] = samples
    assert _declined("stat.test", payload) == NON_FINITE_INPUT


def test_two_constant_samples_decline_rather_than_reporting_a_nan_conclusion() -> None:
    """The input is impeccable; the question is the one with no answer.

    Every observation is finite, both groups are the right length, and the test
    name and family agree. SciPy still returns a NaN statistic and a NaN p-value,
    because a t test over two zero-variance samples is undefined -- and reported
    as ``status=ok`` that reaches the evidence path as ``reject_null=False``, a
    statistical conclusion nobody drew.
    """

    payload = _fixture("quant-stat-location-independent")
    payload["samples"] = {"a": [4.0] * 12, "b": [4.0] * 12}
    assert _declined("stat.test", payload) == NON_FINITE_RESULT


def test_an_unanswerable_question_declines_rather_than_erroring() -> None:
    """A decline, not an error: the implementation did exactly what it was asked."""

    payload = _fixture("quant-stat-location-independent")
    payload["samples"] = {"a": [1.0] * 8, "b": [1.0] * 8}
    result = run_in_process("stat.test", payload)
    assert result.status == "refused"
    assert result.error is None


def test_bin_edges_that_leave_part_of_the_probability_domain_uncovered_refuse() -> None:
    """A 0.1 must never be reported as though it had been seen inside [0.2, 0.8].

    The binning clips anything outside the declared edges into the nearest bin,
    so uncovered edges do not drop the prediction -- they relabel it, which is
    worse.
    """

    payload = _fixture("quant-calibrate-balanced")
    payload["bin_edges"] = [0.2, 0.5, 0.8]
    assert _declined("calc.calibrate", payload) == INVALID_PARAMETER


def test_non_finite_bin_edges_refuse() -> None:
    payload = _fixture("quant-calibrate-balanced")
    payload["bin_edges"] = [0.0, 0.5, float("inf")]
    assert _declined("calc.calibrate", payload) == NON_FINITE_INPUT


# --------------------------------------------------------------------------
# the standing check
# --------------------------------------------------------------------------


def test_every_rule_this_plane_declines_under_is_asserted_by_a_named_test() -> None:
    source = Path(__file__).read_text(encoding="utf-8")
    body = source.split("# the standing check")[0]
    unexercised = sorted(code for code in QUANT_DECLINES if f"== {code.upper()}" not in body)
    assert not unexercised, (
        "these decline rules are not asserted by any test above: "
        f"{unexercised}. Either exercise the path or remove the rule."
    )


def test_the_plane_cannot_decline_under_a_rule_that_is_not_its_own() -> None:
    """The runtime's codes are the runtime's, and a provider may not speak for it.

    A provider reporting ``cache_integrity`` would be making a judgement it is
    not positioned to make, and a track record would count it against the wrong
    thing. Neither may it decline under a code no operation here declares.
    """

    with pytest.raises(ValueError, match="is not a rule this plane declines under"):
        decline(RefusalCode.CACHE_INTEGRITY, "not this plane's to report")
    with pytest.raises(ValueError, match="is not a rule this plane declines under"):
        decline("provider_declined", "not a rule any operation here declares")
