"""The document plane's engine seams, and their real implementations.

Two seams, two heavy engines, two extras:

``MarkdownEngine`` — Docling, behind the ``docling`` extra. Docling drags a
tensor stack; nothing in the default lane imports it.

``OcrEngine`` — PaddleOCR, behind the ``paddleocr`` extra. PaddleOCR rather than
Surya, and licensing decides it before quality does: PaddleOCR is Apache-2.0,
which an Apache-2.0 distribution can name as an optional dependency without
qualification, while Surya is GPL-3.0-or-later with a separate commercial grant
whose terms depend on the adopter's revenue. Putting a licence question between
an adopter and a provider they are about to bind is a cost with no upside at this
stage. PaddleOCR also publishes CPU wheels for every platform the launch marker
environments name, which Surya's torch dependency does not make simple.

Both real engines import inside the method and turn a missing import into the
operations' declared ``engine_unavailable`` refusal rather than letting an
ImportError cross the process boundary as an error. An environment that lacks
the engine its implementation declared is not a failed answer; only this adapter
can see it, so the refusal is the operation's own (runtime codes are the
runtime machinery's to produce).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

from cruxible_provider_runtime.errors import decline

from .documents import ENGINE_UNAVAILABLE, PROVIDER_DECLINED, document_suffix
from .recordings import MAX_DOCUMENT_BYTES

__all__ = [
    "DoclingMarkdownEngine",
    "MarkdownEngine",
    "MarkdownResult",
    "OcrEngine",
    "OcrPage",
    "OcrResult",
    "PaddleOcrEngine",
    "PlainTextEngine",
]


@dataclass(frozen=True)
class MarkdownResult:
    engine: str
    markdown: str
    page_count: int
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OcrPage:
    page: int
    text: str
    line_count: int
    mean_confidence: float | None


@dataclass(frozen=True)
class OcrResult:
    engine: str
    pages: tuple[OcrPage, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n".join(page.text for page in self.pages)


class MarkdownEngine(Protocol):
    name: str

    def convert(self, data: bytes, *, filename: str, media_type: str) -> MarkdownResult: ...


class OcrEngine(Protocol):
    name: str

    def read(self, data: bytes, *, filename: str, language: str) -> OcrResult: ...


class PlainTextEngine:
    """The engine-free path, and a real conversion rather than a stub.

    An already-linear document — text, Markdown, CSV — needs no layout analysis
    to become Markdown, so requiring a tensor stack for one would be an
    absurdity. CSV becomes a table because a CSV *is* a table and flattening it
    into lines would destroy the only structure it has.

    This is also what gives the plane a success path that runs in the default
    conformance lane end to end, through a real child process, with no engine
    installed anywhere.
    """

    name = "plain-text"

    def convert(self, data: bytes, *, filename: str, media_type: str) -> MarkdownResult:
        text = data.decode("utf-8", "replace")
        if filename.lower().endswith((".csv", ".tsv")) or media_type.startswith("text/csv"):
            markdown = _csv_to_markdown(
                text, delimiter="\t" if filename.lower().endswith(".tsv") else ","
            )
        else:
            markdown = text.strip() + "\n" if text.strip() else ""
        return MarkdownResult(
            engine=self.name,
            markdown=markdown,
            page_count=1,
            metadata={"converted_as": "already-linear text"},
        )


MAX_CSV_ROWS = 10_000
MAX_CSV_COLUMNS = 256
MAX_CSV_CELLS = 250_000
MAX_CSV_ROW_CHARS = 128 * 1024


def _csv_to_markdown(text: str, *, delimiter: str) -> str:
    import csv
    import io

    # csv.reader constructs a list for a whole record before returning it.
    # Limit that allocation even for a long row made of empty cells.
    record_size = 0

    def lines() -> Iterator[str]:
        nonlocal record_size
        source = io.StringIO(text, newline="")
        while line := source.readline(MAX_CSV_ROW_CHARS + 1):
            record_size += len(line)
            if record_size > MAX_CSV_ROW_CHARS:
                raise decline(PROVIDER_DECLINED, "CSV record exceeds the size limit")
            yield line

    rows: list[list[str]] = []
    width = 0
    try:
        for row in csv.reader(lines(), delimiter=delimiter):
            record_size = 0
            if not row:
                continue
            width = max(width, len(row))
            # The Markdown table is rectangular, even for ragged input.
            if (
                width > MAX_CSV_COLUMNS
                or len(rows) >= MAX_CSV_ROWS
                or (len(rows) + 1) * width > MAX_CSV_CELLS
            ):
                raise decline(PROVIDER_DECLINED, "CSV table exceeds the dimension limits")
            rows.append(row)
    except csv.Error as exc:
        raise decline(PROVIDER_DECLINED, "invalid CSV record") from exc
    if not rows:
        return ""

    def render(row: list[str]) -> str:
        cells = [
            cell.replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\n", "<br>")
            for cell in row
        ]
        return "| " + " | ".join(cells + [""] * (width - len(row))) + " |"

    output = [render(rows[0]), render(["---"] * width)]
    output.extend(render(row) for row in rows[1:])
    return "\n".join(output) + "\n"


MAX_DOCUMENT_PAGES = 256


class DoclingMarkdownEngine:
    """Document conversion with Docling. Requires the ``docling`` extra."""

    name = "docling"

    def convert(self, data: bytes, *, filename: str, media_type: str) -> MarkdownResult:
        del media_type
        try:
            from docling.datamodel.base_models import DocumentStream, InputFormat
            from docling.datamodel.pipeline_options import PdfPipelineOptions
            from docling.datamodel.settings import settings
            from docling.document_converter import (
                DocumentConverter,
                ImageFormatOption,
                PdfFormatOption,
            )
            from docling.exceptions import ConversionError
        except ImportError as exc:
            raise decline(
                ENGINE_UNAVAILABLE,
                "this implementation declares the 'docling' extra and the materialized "
                "environment does not carry it",
                required_extra="docling",
                engine=self.name,
            ) from exc

        # The bytes are converted in memory. Writing a caller's document to a
        # temporary file would put it on a disk nobody asked about, and the
        # provider environment is not a security boundary.
        stream = DocumentStream(name=filename, stream=BytesIO(data))
        # Use the operator's model directory or the docling-tools download
        # location. A missing local model must not trigger a first-use download.
        models = (
            Path(settings.artifacts_path)
            if settings.artifacts_path
            else Path(settings.cache_dir) / "models"
        )
        options = PdfPipelineOptions(
            enable_remote_services=False, allow_external_plugins=False, artifacts_path=models
        )
        converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=options),
                InputFormat.IMAGE: ImageFormatOption(pipeline_options=options),
            }
        )
        try:
            result = converter.convert(
                stream, max_file_size=MAX_DOCUMENT_BYTES, max_num_pages=MAX_DOCUMENT_PAGES
            )
        except ConversionError as exc:
            raise decline(PROVIDER_DECLINED, "Docling could not convert this document") from exc
        except (FileNotFoundError, RuntimeError) as exc:
            if not isinstance(exc, FileNotFoundError) and models.is_dir():
                raise
            raise decline(
                ENGINE_UNAVAILABLE,
                "Docling needs local models",
                required_extra="docling",
                engine=self.name,
            ) from exc
        document = result.document
        pages = getattr(document, "pages", None)
        return MarkdownResult(
            engine=self.name,
            markdown=document.export_to_markdown(),
            # Docling returns an empty page map for unpaginated HTML.
            page_count=len(pages) if pages else 1,
            metadata={"status": str(getattr(result, "status", ""))},
        )


# PaddleOCR 3.7's language codes, kept here so replay and the engine agree
# even in the base environment where PaddleOCR is absent.
_OCR_LANGUAGES = frozenset(
    """abq ady af ang ar ava az ba bal be bg bgc bh bho bs bua ca ch che chinese_cht cs cv cy
    da dar de el en es et eu fa fi fr french ga german gl gom hi hr hu id inh is it japan ka
    kaa kbd kk korean ku kv ky la lb lbe lez lt lv mah mai mhr mi mk mn mo mr ms mt ne new nl
    no oc os pi pl ps pt qu rm ro rs_cyrillic rs_latin ru sa sah sck sd sk sl sq sv sw ta tab
    te tg th tl tr tt tyv udm ug uk ur uz vi xal""".split()  # noqa: SIM905
)
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_SIDE = 16_384


def ocr_language(value: object) -> str:
    if not isinstance(value, str) or value not in _OCR_LANGUAGES:
        raise decline(PROVIDER_DECLINED, "unsupported OCR language")
    return value


def _check_image(data: bytes) -> None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError as exc:
        raise decline(
            ENGINE_UNAVAILABLE, "OCR needs Pillow", required_extra="paddleocr", engine="paddleocr"
        ) from exc

    try:
        # Pillow reads the header lazily. Apply its configured threshold as a
        # hard limit without changing the process-wide setting.
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            pixels = width * height
            if (
                min(width, height) <= 0
                or max(width, height) > MAX_IMAGE_SIDE
                or pixels > MAX_IMAGE_PIXELS
                or (Image.MAX_IMAGE_PIXELS is not None and pixels > Image.MAX_IMAGE_PIXELS)
                or getattr(image, "n_frames", 1) != 1
            ):
                raise decline(PROVIDER_DECLINED, "OCR requires one image within the size limits")
            image.verify()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        ValueError,
    ) as exc:
        raise decline(PROVIDER_DECLINED, "invalid or oversized OCR image") from exc


class PaddleOcrEngine:
    """Text recovery with PaddleOCR. Requires the ``paddleocr`` extra.

    The orientation and unwarping sub-models are off. They cost a model download
    and a per-page pass each, and the inputs this implementation is recorded and
    tested against are the ones where they change nothing: a clean, deskewed,
    single-orientation page.
    """

    name = "paddleocr"

    def __init__(self, *, language: str = "en") -> None:
        self._language = ocr_language(language)
        self._engine: Any | None = None

    def _engine_for(self, language: str) -> Any:
        if self._engine is not None:  # pragma: no cover - engine lane only
            return self._engine
        try:
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise decline(
                ENGINE_UNAVAILABLE,
                "this implementation declares the 'paddleocr' extra and the materialized "
                "environment does not carry it",
                required_extra="paddleocr",
                engine=self.name,
            ) from exc
        self._engine = PaddleOCR(
            lang=language,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )
        return self._engine

    def read(self, data: bytes, *, filename: str, language: str) -> OcrResult:
        import tempfile

        language = ocr_language(language or self._language)
        _check_image(data)
        engine = self._engine_for(language)
        with tempfile.TemporaryDirectory() as directory:
            # The name is this module's; only the extension comes from the run
            # input, and only after `document_suffix` has established that what
            # it was given is an extension. PaddleOCR dispatches on the
            # extension, which is the whole of what the caller's filename is
            # worth here.
            target = Path(directory) / f"page{document_suffix(filename)}"
            target.write_bytes(data)
            # `.ocr()` is deprecated in PaddleOCR 3.x and forwards to predict()
            # with an incompatible keyword; predict() is the supported call.
            results = engine.predict(str(target))

        pages: list[OcrPage] = []
        for index, page in enumerate(results, start=1):
            texts = list(page.get("rec_texts") or [])
            scores = [float(score) for score in (page.get("rec_scores") or [])]
            pages.append(
                OcrPage(
                    page=index,
                    text="\n".join(texts),
                    line_count=len(texts),
                    mean_confidence=(sum(scores) / len(scores)) if scores else None,
                )
            )
        return OcrResult(engine=self.name, pages=tuple(pages), metadata={"language": language})
