"""Exercise input limits without a heavy engine or a materialized provider."""

from __future__ import annotations

import base64

import pytest
from cruxible_provider_docs import engines, recordings
from cruxible_provider_docs.documents import resolve_source
from cruxible_provider_docs.engines import PlainTextEngine
from cruxible_provider_runtime.errors import Declined


def test_inline_document_checks_the_final_quartet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recordings, "MAX_DOCUMENT_BYTES", 4)
    assert recordings.inline_document("YWJjZA==") == b"abcd"
    with pytest.raises(ValueError, match="too large"):
        recordings.inline_document("YWJjZGU=")


def test_inline_document_checks_size_before_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recordings, "MAX_DOCUMENT_BYTES", 3)
    monkeypatch.setattr(
        base64, "b64decode", lambda *a, **kw: pytest.fail("decoded oversized input")
    )
    source = {"kind": "inline", "filename": "a.csv", "content_base64": "YWJjZA=="}
    with pytest.raises(Declined) as error:
        resolve_source({"source": source}, operation="doc.to_markdown")
    assert error.value.code == "provider_declined"


def _table(content: str, filename: str = "input.csv") -> str:
    return PlainTextEngine().convert(content.encode(), filename=filename, media_type="").markdown


@pytest.mark.parametrize(
    ("limit", "value", "content"),
    [
        ("MAX_CSV_ROWS", 2, "a\nb\nc\n"),
        ("MAX_CSV_COLUMNS", 2, "a,b,c"),
        # Four observed cells need six padded cells.
        ("MAX_CSV_CELLS", 5, "a\nb,c,d"),
        ("MAX_CSV_ROW_CHARS", 5, '"a\nb\nc"'),
        ("MAX_CSV_ROW_CHARS", 5, ",,,,,,"),
    ],
)
def test_csv_limits(monkeypatch: pytest.MonkeyPatch, limit: str, value: int, content: str) -> None:
    monkeypatch.setattr(engines, limit, value)
    with pytest.raises(Declined) as error:
        _table(content)
    assert error.value.code == "provider_declined"


def test_csv_escapes_cells_and_pads_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engines, "MAX_CSV_CELLS", 4)
    assert _table('a|b,c\r\n"x\r\ny"\r\n') == "| a\\|b | c |\n| --- | --- |\n| x<br>y |  |\n"
    assert _table("a\tb", "file.TSV") == "| a | b |\n| --- | --- |\n"
    assert _table("\n") == ""
