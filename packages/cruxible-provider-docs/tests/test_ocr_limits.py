"""Keep OCR input validation independent of the optional model runtime."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from cruxible_provider_docs.engines import PaddleOcrEngine
from cruxible_provider_docs.ocr import PaddleOcrExtract
from cruxible_provider_docs.recordings import load_document
from cruxible_provider_runtime.errors import Declined


@pytest.mark.parametrize("language", ["", None, ["en"], "en/other", "unknown", "en\n"])
def test_language_checked_before_engine_selection(language: object) -> None:
    engine = Mock()
    context = SimpleNamespace(
        input={"source": {"kind": "packaged_fixture", "id": "scan-clean"}, "language": language}
    )
    result = PaddleOcrExtract(engine=engine)(context)
    assert result.status == "refused"
    assert result.refusal.code == "provider_declined"
    engine.read.assert_not_called()


@pytest.fixture
def pillow(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    image = MagicMock()
    image.MAX_IMAGE_PIXELS = None
    image.DecompressionBombError = RuntimeError
    image.DecompressionBombWarning = UserWarning
    decoded = image.open.return_value.__enter__.return_value
    decoded.size, decoded.n_frames = (100, 100), 1
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace(Image=image))
    return image


@pytest.mark.parametrize(
    ("size", "frames", "pillow_limit"),
    [
        ((100, 100), 1, 9_999),
        ((0, 100), 1, None),
        ((16_385, 1), 1, None),
        ((4001, 4000), 1, None),
        ((100, 100), 2, None),
    ],
)
def test_image_limits_precede_model_loading(
    pillow: MagicMock, size: tuple[int, int], frames: int, pillow_limit: int | None
) -> None:
    pillow.MAX_IMAGE_PIXELS = pillow_limit
    decoded = pillow.open.return_value.__enter__.return_value
    decoded.size, decoded.n_frames = size, frames
    with pytest.raises(Declined) as caught:
        PaddleOcrEngine().read(b"scan", filename="page.png", language="en")
    assert caught.value.code == "provider_declined"
    decoded.verify.assert_not_called()


def test_pillow_failure_is_a_refusal(pillow: MagicMock) -> None:
    pillow.open.side_effect = pillow.DecompressionBombError()
    with pytest.raises(Declined) as caught:
        PaddleOcrEngine().read(b"scan", filename="page.png", language="en")
    assert caught.value.code == "provider_declined"


def test_image_at_the_limit_reaches_prediction(
    pillow: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    paddle = Mock()
    paddle.return_value.predict.return_value = [{"rec_texts": ["abc"]}]
    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(PaddleOCR=paddle))
    pillow.MAX_IMAGE_PIXELS = 10_000
    result = PaddleOcrEngine().read(b"scan", filename="page.png", language="fr")
    assert paddle.call_args.kwargs["lang"] == "fr"
    assert result.text == "abc"
    pillow.open.return_value.__enter__.return_value.verify.assert_called_once()


@pytest.mark.engine
@pytest.mark.parametrize("recording_id", ["scan-clean", "scan-degraded"])
def test_real_pillow_accepts_shipped_pages(
    monkeypatch: pytest.MonkeyPatch, recording_id: str
) -> None:
    image = pytest.importorskip("PIL.Image")
    recording, data = load_document(recording_id)
    paddle = Mock()
    paddle.return_value.predict.return_value = [{"rec_texts": ["abc"]}]
    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(PaddleOCR=paddle))
    engine = PaddleOcrEngine()
    result = engine.read(data, filename=recording.document.filename, language="en")
    assert result.text == "abc"
    monkeypatch.setattr(image, "MAX_IMAGE_PIXELS", 1)
    with pytest.raises(Declined) as caught:
        engine.read(data, filename=recording.document.filename, language="en")
    assert caught.value.code == "provider_declined"
    paddle.return_value.predict.assert_called_once()
