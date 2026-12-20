"""Verify the adapter's configuration without installing the optional tensor stack."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cruxible_provider_docs.engines import MAX_DOCUMENT_PAGES, DoclingMarkdownEngine
from cruxible_provider_docs.recordings import MAX_DOCUMENT_BYTES
from cruxible_provider_runtime.errors import Declined


class _ConversionError(RuntimeError):
    pass


@pytest.fixture
def converter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    converter = Mock()
    converter.return_value.convert.return_value.document = SimpleNamespace(
        pages=[1], export_to_markdown=lambda: "hello"
    )
    modules = {
        "docling.datamodel.base_models": SimpleNamespace(
            DocumentStream=SimpleNamespace, InputFormat=SimpleNamespace(PDF="pdf", IMAGE="image")
        ),
        "docling.datamodel.pipeline_options": SimpleNamespace(PdfPipelineOptions=SimpleNamespace),
        "docling.datamodel.settings": SimpleNamespace(
            settings=SimpleNamespace(cache_dir=tmp_path, artifacts_path=None)
        ),
        "docling.document_converter": SimpleNamespace(
            DocumentConverter=converter,
            PdfFormatOption=SimpleNamespace,
            ImageFormatOption=SimpleNamespace,
        ),
        "docling.exceptions": SimpleNamespace(ConversionError=_ConversionError),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return converter


def test_docling_limits_and_local_models(converter: Mock, tmp_path: Path) -> None:
    result = DoclingMarkdownEngine().convert(
        b"bytes", filename="file.pdf", media_type="application/pdf"
    )
    assert result.markdown == "hello"
    assert converter.return_value.convert.call_args.kwargs == {
        "max_file_size": MAX_DOCUMENT_BYTES,
        "max_num_pages": MAX_DOCUMENT_PAGES,
    }
    formats = converter.call_args.kwargs["format_options"]
    for key in ("pdf", "image"):
        options = formats[key].pipeline_options
        assert not options.enable_remote_services
        assert not options.allow_external_plugins
        assert options.artifacts_path == tmp_path / "models"


def test_unpaginated_html_counts_as_one_document_page(converter: Mock) -> None:
    converter.return_value.convert.return_value.document.pages = {}
    result = DoclingMarkdownEngine().convert(b"hello", filename="file.html", media_type="text/html")
    assert result.page_count == 1


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (_ConversionError("too many pages"), "provider_declined"),
        (RuntimeError("no models"), "engine_unavailable"),
    ],
)
def test_docling_reports_typed_refusals(converter: Mock, error: Exception, code: str) -> None:
    converter.return_value.convert.side_effect = error
    with pytest.raises(Declined) as caught:
        DoclingMarkdownEngine().convert(b"bytes", filename="file.pdf", media_type="application/pdf")
    assert caught.value.code == code


@pytest.mark.parametrize("missing_directory", [True, False])
def test_docling_missing_local_artifacts_are_typed_even_with_string_paths(
    converter: Mock, tmp_path: Path, missing_directory: bool
) -> None:
    models = tmp_path / "weights" if missing_directory else tmp_path
    sys.modules["docling.datamodel.settings"].settings.artifacts_path = str(models)
    converter.return_value.convert.side_effect = (
        RuntimeError("no models") if missing_directory else FileNotFoundError("missing weight")
    )
    with pytest.raises(Declined) as caught:
        DoclingMarkdownEngine().convert(b"bytes", filename="file.pdf", media_type="application/pdf")
    assert caught.value.code == "engine_unavailable"
    assert (
        converter.call_args.kwargs["format_options"]["pdf"].pipeline_options.artifacts_path
        == models
    )


def test_unrelated_runtime_error_with_present_models_is_not_hidden(
    converter: Mock, tmp_path: Path
) -> None:
    sys.modules["docling.datamodel.settings"].settings.artifacts_path = str(tmp_path)
    converter.return_value.convert.side_effect = RuntimeError("conversion bug")
    with pytest.raises(RuntimeError, match="conversion bug"):
        DoclingMarkdownEngine().convert(b"bytes", filename="file.pdf", media_type="application/pdf")
