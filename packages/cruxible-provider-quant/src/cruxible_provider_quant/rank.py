"""Order candidates by a weighted sum of the declared signals.

A pure ranking operation cannot load a model from a path supplied by a run.
Legacy pinned-model requests decline without inspecting the reference. Ties
are broken by ascending id and reported in each candidate's tied_with list.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from cruxible_provider_runtime.provider_api import ProviderResult, ProviderRunContext

from .numeric import canonical_call
from .outputs import ok_if_finite
from .refusals import (
    INVALID_PARAMETER,
    MALFORMED_MODEL_REF,
    NON_FINITE_INPUT,
    UNKNOWN_COLUMN,
    UNKNOWN_METHOD,
    decline,
)

__all__ = ["MODES", "SCORE_KINDS", "TIE_BREAK", "Rank"]

MODES: tuple[str, ...] = ("weighted",)
SCORE_KINDS: tuple[str, ...] = ("weighted_sum",)
TIE_BREAK = "id_ascending"


class Rank:
    """Order candidates by a computed score, against a declared objective."""

    operations = ("score.rank",)

    @canonical_call
    def __call__(self, context: ProviderRunContext) -> ProviderResult:
        payload = context.input

        objective = payload.get("objective")
        if not isinstance(objective, str) or not objective.strip():
            return decline(
                INVALID_PARAMETER,
                "an ordering needs a declared objective; a rank means nothing without one",
            )

        items = self._items(payload)
        if isinstance(items, ProviderResult):
            return items

        mode = payload.get("mode")
        if mode == "weighted":
            scored = self._weighted(payload, items)
        elif mode == "pinned_model":
            return decline(
                MALFORMED_MODEL_REF,
                "file-backed models are unsupported; use weighted scoring",
            )
        else:
            return decline(
                UNKNOWN_METHOD,
                f"mode {mode!r} is not one this implementation performs",
                supported=list(MODES),
            )
        if isinstance(scored, ProviderResult):
            return scored
        score_kind, signals_used, scores, engine = scored

        ranking = self._ranking(items, scores)
        return ok_if_finite(
            {
                "mode": str(mode),
                "objective": objective,
                "score_kind": score_kind,
                "tie_break": TIE_BREAK,
                "signals_used": signals_used,
                "ranking": ranking,
                "engine": engine,
            },
            metrics={"candidates": float(len(items))},
        )

    # -- input -------------------------------------------------------------

    @staticmethod
    def _items(payload: Any) -> list[tuple[str, Mapping[str, Any]]] | ProviderResult:
        raw = payload.get("items")
        if not isinstance(raw, Sequence) or isinstance(raw, str | bytes) or not raw:
            return decline(INVALID_PARAMETER, "items must be a non-empty array")
        items: list[tuple[str, Mapping[str, Any]]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, Mapping):
                return decline(INVALID_PARAMETER, "each item must be an object")
            identifier = item.get("id")
            signals = item.get("signals")
            if not isinstance(identifier, str) or not identifier:
                return decline(INVALID_PARAMETER, "each item needs a string id")
            if identifier in seen:
                return decline(
                    INVALID_PARAMETER,
                    f"item id {identifier!r} appears twice; an ordering needs distinct items",
                    id=identifier,
                )
            if not isinstance(signals, Mapping) or not signals:
                return decline(INVALID_PARAMETER, "each item needs a non-empty signals object")
            seen.add(identifier)
            items.append((identifier, signals))
        return items

    # -- modes -------------------------------------------------------------

    def _weighted(
        self, payload: Any, items: list[tuple[str, Mapping[str, Any]]]
    ) -> tuple[str, list[str], list[float], dict[str, Any]] | ProviderResult:
        weights = payload.get("weights")
        if not isinstance(weights, Mapping) or not weights:
            return decline(
                INVALID_PARAMETER,
                "weighted mode needs a non-empty weights object",
            )
        names = sorted(str(name) for name in weights)
        coefficients: list[float] = []
        for name in names:
            weight = weights[name]
            if isinstance(weight, bool) or not isinstance(weight, int | float):
                return decline(INVALID_PARAMETER, f"weight for {name!r} is not a number")
            if not math.isfinite(float(weight)):
                return decline(NON_FINITE_INPUT, "every weight must be finite")
            coefficients.append(float(weight))

        scores: list[float] = []
        for identifier, signals in items:
            total = 0.0
            for name, coefficient in zip(names, coefficients, strict=True):
                if name not in signals:
                    return decline(
                        UNKNOWN_COLUMN,
                        f"item {identifier!r} carries no signal {name!r}, which the weights name",
                        id=identifier,
                        signal=name,
                    )
                value = signals[name]
                if isinstance(value, bool) or not isinstance(value, int | float):
                    return decline(
                        INVALID_PARAMETER,
                        f"signal {name!r} of item {identifier!r} is not a number",
                    )
                if not math.isfinite(float(value)):
                    return decline(NON_FINITE_INPUT, "every signal value must be finite")
                total += coefficient * float(value)
            scores.append(total)
        return "weighted_sum", names, scores, {"name": "weighted_sum", "signals": len(names)}

    # -- ordering ----------------------------------------------------------

    @staticmethod
    def _ranking(
        items: list[tuple[str, Mapping[str, Any]]], scores: list[float]
    ) -> list[dict[str, Any]]:
        pairs = [(identifier, score) for (identifier, _), score in zip(items, scores, strict=True)]
        ordered = sorted(pairs, key=lambda pair: (-pair[1], pair[0]))
        by_score: dict[float, list[str]] = {}
        for identifier, score in ordered:
            by_score.setdefault(score, []).append(identifier)
        return [
            {
                "rank": position,
                "id": identifier,
                "score": score,
                "tied_with": [other for other in by_score[score] if other != identifier],
            }
            for position, (identifier, score) in enumerate(ordered, start=1)
        ]
