from __future__ import annotations

from dataclasses import dataclass

from PIL import Image

from config import Ocr


@dataclass(frozen=True)
class OcrLine:
    text: str
    confidence: float
    left: int
    top: int
    right: int
    bottom: int

    @property
    def center_x(self) -> float:
        return (self.left + self.right) / 2

    @property
    def center_y(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass(frozen=True)
class OcrResult:
    text: str
    confidence: float
    backend: str
    available: bool
    lines: tuple[OcrLine, ...] = ()


class OcrEngine:
    """Optional local OCR with an explicit multimodal fallback."""

    def __init__(self, settings: Ocr) -> None:
        self.settings = settings
        self._engine = None

    def _rapidocr(self):
        if self._engine is None:
            try:
                from rapidocr import RapidOCR
            except ImportError as error:
                if self.settings.backend == "rapidocr":
                    raise RuntimeError(
                        "RapidOCR is required. Run: pip install -r requirements-ocr.txt"
                    ) from error
                return None
            self._engine = RapidOCR()
        return self._engine

    def extract(self, image: Image.Image) -> OcrResult:
        backend = self.settings.backend.casefold()
        if backend not in {"auto", "rapidocr", "multimodal"}:
            raise ValueError("ocr.backend must be auto, rapidocr, or multimodal")
        if backend == "multimodal":
            return OcrResult("", 0.0, "multimodal", False, ())
        engine = self._rapidocr()
        if engine is None:
            return OcrResult("", 0.0, "multimodal", False, ())
        import numpy as np

        output = engine(np.asarray(image.convert("RGB")))
        if output is None:
            return OcrResult("", 0.0, "rapidocr", True, ())
        if hasattr(output, "boxes") and hasattr(output, "txts") and hasattr(output, "scores"):
            boxes = output.boxes if output.boxes is not None else ()
            texts = output.txts if output.txts is not None else ()
            output_scores = output.scores if output.scores is not None else ()
            records = zip(boxes, texts, output_scores)
        elif isinstance(output, tuple) and output:
            legacy = output[0] or []
            records = ((item[0], item[1], item[2]) for item in legacy if len(item) >= 3)
        else:
            records = ()
        accepted: list[OcrLine] = []
        scores: list[float] = []
        for raw_box, raw_text, raw_score in records:
            text, score = str(raw_text).strip(), float(raw_score)
            if text and score >= self.settings.minimum_confidence:
                points = np.asarray(raw_box, dtype=float).reshape(-1, 2)
                accepted.append(OcrLine(text, score, int(points[:, 0].min()), int(points[:, 1].min()), int(points[:, 0].max()), int(points[:, 1].max())))
                scores.append(score)
        accepted.sort(key=lambda line: (line.top, line.left))
        joined = "\n".join(line.text for line in accepted)[: self.settings.max_chars]
        confidence = sum(scores) / len(scores) if scores else 0.0
        return OcrResult(joined, confidence, "rapidocr", True, tuple(accepted))

    def extract_region(
        self,
        image: Image.Image,
        area: tuple[float, float, float, float],
        scale: float = 2.0,
    ) -> OcrResult:
        """Run local OCR on an enlarged normalized region and remap boxes."""
        if scale < 1.0:
            raise ValueError("OCR region scale must be at least 1.0")
        width, height = image.size
        left, top, right, bottom = area
        x1, y1 = int(left * width), int(top * height)
        x2, y2 = int(right * width), int(bottom * height)
        crop = image.crop((x1, y1, x2, y2))
        if scale != 1.0:
            crop = crop.resize((max(1, int(crop.width * scale)), max(1, int(crop.height * scale))))
        result = self.extract(crop)
        remapped = tuple(
            OcrLine(
                line.text,
                line.confidence,
                x1 + int(line.left / scale),
                y1 + int(line.top / scale),
                x1 + int(line.right / scale),
                y1 + int(line.bottom / scale),
            )
            for line in result.lines
        )
        joined = "\n".join(line.text for line in remapped)[: self.settings.max_chars]
        return OcrResult(joined, result.confidence, result.backend, result.available, remapped)
