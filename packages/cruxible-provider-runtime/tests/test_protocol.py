"""The invocation protocol envelope: versioning and the additive region."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

import pytest
from cruxible_provider_runtime.errors import RefusalCode, RefusalError
from cruxible_provider_runtime.protocol import (
    PROTOCOL_VERSION,
    Budgets,
    ProtocolVersion,
    ResultEnvelope,
    RunContext,
    SecretChannelSpec,
    parse_result_envelope,
    parse_run_context,
)

BUDGETS = Budgets(wall_clock_seconds=5.0, output_bytes=1024)


def _context(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "protocol_version": PROTOCOL_VERSION.render(),
        "run_id": "run-1",
        "operation": "test.op",
        "operation_signature_digest": "sha256:" + "1" * 64,
        "build_digest": "sha256:" + "3" * 64,
        "implementation_digest": "sha256:" + "2" * 64,
        "entrypoint": "pkg.mod:Object",
        "input": {"text": "x"},
        "budgets": {"wall_clock_seconds": 5.0, "output_bytes": 1024},
    }
    document.update(overrides)
    return document


@pytest.mark.parametrize("parse", [parse_run_context, parse_result_envelope])
def test_json_nesting_limit_is_a_protocol_refusal(
    parse: Callable[[bytes], object], monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_deep(raw: str) -> object:
        raise RecursionError

    monkeypatch.setattr(json, "loads", too_deep)
    with pytest.raises(RefusalError) as caught:
        parse(b"{}")
    assert caught.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION


def test_round_trip() -> None:
    context = parse_run_context(json.dumps(_context()).encode())
    assert context.run_id == "run-1"
    assert context.operation == "test.op"
    assert context.operation_signature_digest == "sha256:" + "1" * 64
    assert context.build_digest == "sha256:" + "3" * 64
    assert context.additive == {}


V1_CONTEXT: dict[str, object] = {
    "protocol_version": "1.0",
    "run_id": "run-1",
    "interface_id": "test.slot",
    "interface_digest": "sha256:" + "1" * 64,
    "implementation_digest": "sha256:" + "2" * 64,
    "entrypoint": "pkg.mod:Object",
    "input": {"text": "x"},
    "input_bucket": "size=small",
    "budgets": {"wall_clock_seconds": 5.0, "output_bytes": 1024},
}


def test_a_protocol_1_context_is_refused_as_a_version_mismatch() -> None:
    """Not as a pile of unknown fields: the version is the fault."""

    with pytest.raises(RefusalError) as exc:
        parse_run_context(json.dumps(V1_CONTEXT).encode())
    assert exc.value.code is RefusalCode.UNSUPPORTED_PROTOCOL
    assert exc.value.refusal.detail == {"supported_major": 2, "requested": "1.0"}


def test_a_protocol_1_context_cannot_be_constructed_either() -> None:
    with pytest.raises(RefusalError) as exc:
        RunContext.model_validate(_context(protocol_version="1.0"))
    assert exc.value.code is RefusalCode.UNSUPPORTED_PROTOCOL


def test_a_future_minor_is_read() -> None:
    assert parse_run_context(json.dumps(_context(protocol_version="2.7")).encode()).run_id


@pytest.mark.parametrize("field", ["interface_id", "interface_digest", "input_bucket"])
def test_a_protocol_1_field_at_protocol_2_is_unknown(field: str) -> None:
    with pytest.raises(RefusalError) as exc:
        parse_run_context(json.dumps(_context(**{field: V1_CONTEXT[field]})).encode())
    assert exc.value.code is RefusalCode.UNKNOWN_RUN_CONTEXT_FIELD
    assert exc.value.refusal.detail["fields"] == [field]


@pytest.mark.parametrize("field", ["operation", "operation_signature_digest", "build_digest"])
def test_a_protocol_2_context_names_its_operation_and_build(field: str) -> None:
    document = _context()
    del document[field]
    with pytest.raises(RefusalError) as exc:
        parse_run_context(json.dumps(document).encode())
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("operation", "Not An Operation"),
        ("operation_signature_digest", "md5:abc"),
        ("build_digest", "sha256:short"),
    ],
)
def test_operation_and_digests_are_validated(field: str, value: str) -> None:
    with pytest.raises(RefusalError) as exc:
        parse_run_context(json.dumps(_context(**{field: value})).encode())
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION


def test_a_protocol_1_result_envelope_is_refused() -> None:
    with pytest.raises(RefusalError) as exc:
        parse_result_envelope(
            b'{"protocol_version":"1.0","run_id":"r","status":"ok","output":{"x":1}}'
        )
    assert exc.value.code is RefusalCode.UNSUPPORTED_PROTOCOL


def test_an_operation_refusal_code_rides_the_envelope() -> None:
    envelope = parse_result_envelope(
        b'{"protocol_version":"2.0","run_id":"r","status":"refused",'
        b'"refusal":{"code":"invalid_parameter","message":"no"}}'
    )
    assert envelope.refusal is not None
    assert envelope.refusal.code == "invalid_parameter"
    assert not envelope.refusal.is_runtime


def test_a_refusal_code_must_be_a_canonical_identifier() -> None:
    with pytest.raises(RefusalError) as exc:
        parse_result_envelope(
            b'{"protocol_version":"2.0","run_id":"r","status":"refused",'
            b'"refusal":{"code":"Not A Code","message":"no"}}'
        )
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION


def test_unknown_top_level_field_refuses() -> None:
    with pytest.raises(RefusalError) as exc:
        parse_run_context(json.dumps(_context(surprise="value")).encode())
    assert exc.value.code is RefusalCode.UNKNOWN_RUN_CONTEXT_FIELD
    assert exc.value.refusal.detail["fields"] == ["surprise"]


def test_unknown_field_inside_the_additive_region_is_carried_not_refused() -> None:
    context = parse_run_context(json.dumps(_context(additive={"a_future_minor_field": 1})).encode())
    assert context.additive == {"a_future_minor_field": 1}


def test_malformed_version_refuses() -> None:
    with pytest.raises(RefusalError) as exc:
        parse_run_context(json.dumps(_context(protocol_version="one")).encode())
    assert exc.value.code is RefusalCode.UNSUPPORTED_PROTOCOL


def test_non_json_refuses() -> None:
    with pytest.raises(RefusalError) as exc:
        parse_run_context(b"\xff\xfe not json")
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION


def test_protocol_version_parsing() -> None:
    assert ProtocolVersion.parse("2.7") == ProtocolVersion(major=2, minor=7)
    assert PROTOCOL_VERSION.render() == "2.0"


def test_secret_channel_may_not_reuse_a_standard_stream() -> None:
    with pytest.raises(ValueError, match="standard stream"):
        SecretChannelSpec(fd=1)


def test_result_envelope_status_consistency() -> None:
    with pytest.raises(ValueError, match="ok result must carry output"):
        ResultEnvelope(protocol_version="2.0", run_id="r", status="ok")
    with pytest.raises(ValueError, match="refused result must carry a refusal"):
        ResultEnvelope(protocol_version="2.0", run_id="r", status="refused")
    with pytest.raises(ValueError, match="error result must carry an error"):
        ResultEnvelope(protocol_version="2.0", run_id="r", status="error")


def test_only_ok_carries_output() -> None:
    with pytest.raises(ValueError, match="only an ok result"):
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="error",
            output={"leaked": True},
            error={"kind": "X", "message": "y"},  # type: ignore[arg-type]
        )


def test_incomplete_captures_is_omitted_when_empty() -> None:
    """An ok result with no incomplete captures round-trips byte-exactly."""

    envelope = ResultEnvelope(protocol_version="2.0", run_id="r", status="ok", output={"x": 1})
    assert envelope.incomplete_captures == []
    assert "incomplete_captures" not in json.loads(envelope.model_dump_json())


def test_incomplete_captures_round_trips_on_an_ok_result() -> None:
    envelope = ResultEnvelope(
        protocol_version="2.0",
        run_id="r",
        status="ok",
        output={"captures": []},
        incomplete_captures=["captures"],
    )
    document = json.loads(envelope.model_dump_json())
    assert document["incomplete_captures"] == ["captures"]
    assert ResultEnvelope.model_validate(document).incomplete_captures == ["captures"]


def test_only_ok_may_name_incomplete_captures() -> None:
    with pytest.raises(ValueError, match="only an ok result may name incomplete captures"):
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="refused",
            refusal={"code": "too_long", "message": "y"},  # type: ignore[arg-type]
            incomplete_captures=["captures"],
        )


def test_malformed_envelope_refuses() -> None:
    with pytest.raises(RefusalError) as exc:
        parse_result_envelope(b'{"protocol_version": "2.0"}')
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION


def test_run_context_is_frozen() -> None:
    context = RunContext.model_validate(_context())
    with pytest.raises(ValueError, match="frozen"):
        context.run_id = "other"  # type: ignore[misc]


NON_STRING_REQUEST_KEYS = [
    pytest.param(1, "int", id="integer-key"),
    pytest.param(float("nan"), "float", id="nan-key"),
    pytest.param(None, "NoneType", id="none-key"),
    pytest.param(True, "bool", id="boolean-key"),
]


@pytest.mark.parametrize(("key", "type_name"), NON_STRING_REQUEST_KEYS)
def test_a_non_string_key_nested_in_the_request_payload_is_a_typed_refusal(
    key: object, type_name: str
) -> None:
    """Mapping keys follow the string rule even when bool is valid as a JSON value."""

    document = _context(input={"outer": [{key: "value"}]})
    with pytest.raises(RefusalError) as exc:
        RunContext.model_validate(document)
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert exc.value.refusal.detail["where"] == "provider run context"
    assert exc.value.refusal.detail["paths"] == [f"input.outer[0].<key[0]> ({type_name})"]


@pytest.mark.parametrize("field", ["input", "coordinates", "additive"])
def test_every_open_run_context_region_enforces_string_mapping_keys(field: str) -> None:
    document = _context(**{field: {"outer": {1: "value"}}})
    with pytest.raises(RefusalError) as exc:
        RunContext.model_validate(document)
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert exc.value.refusal.detail["paths"] == [f"{field}.outer.<key[0]> (int)"]


def test_an_executor_side_refusal_renders_in_the_provider_result_shape() -> None:
    """So a caller reads one envelope shape regardless of who refused."""

    from cruxible_provider_runtime.errors import RefusalCode as _Code
    from cruxible_provider_runtime.errors import RefusalError
    from cruxible_provider_runtime.execute import refusal_envelope

    envelope = refusal_envelope(
        "run-9", RefusalError(_Code.BUDGET_WALL_CLOCK, "took too long", seconds=31)
    )
    assert envelope.status == "refused"
    assert envelope.run_id == "run-9"
    assert envelope.refusal is not None
    assert envelope.refusal.code == _Code.BUDGET_WALL_CLOCK
    assert envelope.refusal.is_runtime
    assert envelope.refusal.detail["seconds"] == 31
    assert envelope.output is None
    assert envelope.protocol_version == PROTOCOL_VERSION.render()


# --------------------------------------------------------------------------
# nothing non-finite leaves as a success
# --------------------------------------------------------------------------

NON_FINITE = [
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
]


@pytest.mark.parametrize("value", NON_FINITE)
def test_a_non_finite_output_cannot_be_built(value: float) -> None:
    """The check is at the envelope, so a provider cannot construct one either."""

    with pytest.raises(RefusalError) as exc:
        ResultEnvelope(protocol_version="2.0", run_id="r", status="ok", output={"statistic": value})
    assert exc.value.code is RefusalCode.NON_FINITE_OUTPUT
    assert exc.value.refusal.detail["paths"] == ["statistic"]


def test_the_non_finite_walk_is_recursive() -> None:
    """The shallow version of this check is the one that passes.

    A NaN is almost never at the top of an output. It is the upper bound of the
    third interval in a list of forecasts, which is where this one finds it.
    """

    with pytest.raises(RefusalError) as exc:
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="ok",
            output={"forecast": [{"interval": [1.0, 2.0]}, {"interval": [3.0, float("nan")]}]},
        )
    assert exc.value.refusal.detail["paths"] == ["forecast[1].interval[1]"]


def test_non_finite_trace_metrics_refuse() -> None:
    with pytest.raises(RefusalError) as exc:
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="ok",
            output={"fine": 1.0},
            trace={"metrics": {"p_value": float("nan")}},  # type: ignore[arg-type]
        )
    assert exc.value.code is RefusalCode.NON_FINITE_OUTPUT
    assert exc.value.refusal.detail["where"] == "provider trace metrics"


def test_a_non_finite_json_literal_refuses_on_the_executor_side() -> None:
    """json.loads accepts the NaN literal; canonical JSON has no spelling for it."""

    with pytest.raises(RefusalError) as exc:
        parse_result_envelope(
            b'{"protocol_version":"2.0","run_id":"r","status":"ok","output":{"x":NaN}}'
        )
    assert exc.value.code is RefusalCode.NON_FINITE_OUTPUT


def test_finite_numbers_are_untouched() -> None:
    """The detector must not have become one that fires on everything."""

    envelope = ResultEnvelope(
        protocol_version="2.0",
        run_id="r",
        status="ok",
        output={"a": 0.0, "b": -1.5, "c": [1, 2, 3], "d": True, "e": None, "f": "nan"},
    )
    assert envelope.status == "ok"


UNCARRIABLE = [
    pytest.param({float("nan"), 1.0}, "set", id="set-hides-a-nan-as-null"),
    pytest.param(Decimal("NaN"), "Decimal", id="decimal-nan-reads-as-a-string"),
    pytest.param(Decimal("1.5"), "Decimal", id="decimal-finite-is-still-not-json"),
    pytest.param(datetime(2026, 8, 20), "datetime", id="datetime"),
]


@pytest.mark.parametrize(("value", "type_name"), UNCARRIABLE)
def test_a_value_canonical_json_cannot_encode_refuses(value: object, type_name: str) -> None:
    """Closed over the JSON types, because every open reading loses something.

    A set holding a NaN serialises to ``null`` and the NaN is simply gone. A
    ``Decimal('NaN')`` serialises to the string ``"NaN"`` and reads as data. Both
    slipped through a walk that only knew how to look for floats.
    """

    with pytest.raises(RefusalError) as exc:
        ResultEnvelope(protocol_version="2.0", run_id="r", status="ok", output={"statistic": value})
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert exc.value.refusal.detail["paths"] == [f"statistic ({type_name})"]


NON_STRING_KEY_ENVELOPES = [
    pytest.param(
        {"protocol_version": "2.0", "run_id": "r", "status": "ok", "output": {float("nan"): 1}},
        "output.<key[0]> (float)",
        id="nan-key",
    ),
    pytest.param(
        {
            "protocol_version": "2.0",
            "run_id": "r",
            "status": "ok",
            "output": {"fine": 1},
            "trace": {"events": [{None: "value"}]},
        },
        "trace.events[0].<key[0]> (NoneType)",
        id="none-key",
    ),
    pytest.param(
        {
            "protocol_version": "2.0",
            "run_id": "r",
            "status": "refused",
            "refusal": {
                "code": "provider_declined",
                "message": "no",
                "detail": {1: "value"},
            },
        },
        "refusal.detail.<key[0]> (int)",
        id="integer-key",
    ),
    pytest.param(
        {
            "protocol_version": "2.0",
            "run_id": "r",
            "status": "ok",
            "output": {"outer": [{"inner": {2: "value"}}]},
        },
        "output.outer[0].inner.<key[0]> (int)",
        id="nested-key",
    ),
]


@pytest.mark.parametrize(("document", "path"), NON_STRING_KEY_ENVELOPES)
def test_a_non_string_mapping_key_is_a_typed_refusal(
    document: dict[object, object], path: str
) -> None:
    """Pydantic must not turn an invalid key into an untyped validation error."""

    with pytest.raises(RefusalError) as exc:
        ResultEnvelope.model_validate(document)
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert exc.value.refusal.detail["where"] == "provider result envelope"
    assert exc.value.refusal.detail["paths"] == [path]


def test_a_numpy_scalar_refuses_here_rather_than_raising_from_the_serialiser() -> None:
    """The failure mode this closes is one with no refusal attached at all.

    ``numpy.float32`` is not a Python float, so the finiteness walk never looked
    at it and pydantic raised a serialisation error later — past every typed
    path this module owns, and reported as a crash. ``float64`` *is* a float
    subclass and keeps going through the finiteness check, which is why it is
    asserted alongside.
    """

    numpy = pytest.importorskip("numpy")

    with pytest.raises(RefusalError) as exc:
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="ok",
            output={"statistic": numpy.float32(1.5)},
        )
    assert exc.value.code is RefusalCode.PROVIDER_PROTOCOL_VIOLATION

    with pytest.raises(RefusalError) as inner:
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="ok",
            output={"statistic": numpy.float64("nan")},
        )
    assert inner.value.code is RefusalCode.NON_FINITE_OUTPUT


def test_a_non_finite_number_is_reported_before_an_unsupported_type() -> None:
    """The more actionable fault wins when a payload carries both."""

    with pytest.raises(RefusalError) as exc:
        ResultEnvelope(
            protocol_version="2.0",
            run_id="r",
            status="ok",
            output={"statistic": float("nan"), "when": datetime(2026, 8, 20)},
        )
    assert exc.value.code is RefusalCode.NON_FINITE_OUTPUT
