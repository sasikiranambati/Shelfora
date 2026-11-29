"""
PDF processing interface and base implementation.
Extracts digital text streams or rasterizes vector/scanned PDF pages for OCR recognition.
Preserves page ordering and extracts word-level bounding boxes for digital documents.
"""

from abc import ABC, abstractmethod
import io
import os
import re
import zlib
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from core.memory_diagnostics import log_memory_stage, release_memory
from services.grocery_ocr.config import GroceryOCRConfig, default_config
from services.grocery_ocr.exceptions import PDFProcessingError
from services.grocery_ocr.logger import get_logger
from services.grocery_ocr.schemas.ocr import (
    BoundingBox,
    OCRDocumentResult,
    OCRLine,
    OCRPageResult,
    OCRWord,
)
from services.grocery_ocr.processors.text_line_reconstructor import (
    TextLineReconstructor,
    build_ocr_document_from_raw_text,
)

logger = get_logger("processors.pdf_processor")


class PDFProcessResult(BaseModel):
    """Result of processing a PDF invoice document."""
    page_count: int = Field(default=1, ge=1, description="Total number of pages in the PDF")
    is_digital: bool = Field(default=False, description="True if text could be extracted digitally without OCR")
    pages_rasterized: List[bytes] = Field(
        default_factory=list,
        description="High-resolution PNG renders for each page (empty when purely digital)"
    )
    digital_document: Optional[OCRDocumentResult] = Field(
        None,
        description="Structured digital OCR document with word coordinates if digital"
    )
    metadata: Dict[str, Any] = Field(default_factory=dict, description="PDF metadata, producer, page dimensions")


class IPDFProcessor(ABC):
    """Abstract interface for PDF document processing and page rasterization."""

    @abstractmethod
    def process(self, content: bytes) -> PDFProcessResult:
        """
        Processes a PDF invoice, extracting text streams if digital or rasterizing pages if scanned.

        Args:
            content: Raw PDF bytes.

        Returns:
            PDFProcessResult containing page count and rasterized images or digital text.

        Raises:
            PDFProcessingError: If the PDF is encrypted, corrupted, or cannot be parsed.
        """
        pass

    @abstractmethod
    def rasterize_pages(self, content: bytes, dpi: int = 300) -> List[bytes]:
        """
        Renders PDF pages into lossless PNG byte streams at the given DPI.
        """
        pass

    @abstractmethod
    def extract_digital_text(self, content: bytes) -> Optional[OCRDocumentResult]:
        """
        Attempts to extract digital words and bounding coordinates directly from PDF text objects.
        Returns None if the document is scanned or contains fewer than 10 words.
        """
        pass


class BasePDFProcessor(IPDFProcessor):
    """
    Production implementation of PDF processing.
    Evaluates digital text streams first, falling back to 300 DPI page rasterization.
    """

    def __init__(self, config: Optional[GroceryOCRConfig] = None):
        self.config = config or default_config

    def process(self, content: bytes) -> PDFProcessResult:
        logger.debug("Processing PDF document (bytes=%d)", len(content))
        try:
            # Step 1: Evaluate direct digital text stream extraction
            digital_doc = self.extract_digital_text(content)
            if digital_doc and len(digital_doc.pages) > 0 and sum(len(p.words) for p in digital_doc.pages) >= 10:
                total_words = sum(len(p.words) for p in digital_doc.pages)
                logger.info("PDF has digital text layer (%d words across %d pages)",
                            total_words, digital_doc.total_pages)
                return PDFProcessResult(
                    page_count=digital_doc.total_pages,
                    is_digital=True,
                    pages_rasterized=[],
                    digital_document=digital_doc,
                    metadata={"extractor": "digital_pdf", "total_digital_words": total_words}
                )

            # Step 2: Rasterize scanned or non-searchable PDF for OCR
            logger.info("PDF is scanned or lacks searchable text; rasterizing pages at %d DPI", self.config.default_dpi)
            rasterized = self.rasterize_pages(content, dpi=self.config.default_dpi)
            if not rasterized:
                raise PDFProcessingError("Failed to rasterize any pages from the PDF document.")

            return PDFProcessResult(
                page_count=len(rasterized),
                is_digital=False,
                pages_rasterized=rasterized,
                digital_document=None,
                metadata={"extractor": "rasterized_pdf", "page_count": len(rasterized), "dpi": self.config.default_dpi}
            )
        except Exception as exc:
            logger.error("PDF processing failed: %s", exc)
            raise PDFProcessingError(f"Failed to parse PDF document: {exc}", details={"error": str(exc)})

    def rasterize_pages(self, content: bytes, dpi: int = 300) -> List[bytes]:
        """
        Rasterizes PDF pages to high-resolution PNG bytes using pypdfium2 with pdfplumber fallback.
        Preserves strict page sequence (1, 2, ... N) while closing native bitmaps immediately per page.
        """
        pages_bytes: List[bytes] = []
        try:
            max_pages = max(1, int(os.environ.get("OCR_MAX_PDF_PAGES", "20")))
        except (TypeError, ValueError):
            max_pages = 20

        # Primary engine: pypdfium2 (fast native rasterization)
        try:
            import pypdfium2 as pdfium
            doc = pdfium.PdfDocument(content)
            try:
                page_count = len(doc)
                if page_count > max_pages:
                    raise PDFProcessingError(
                        f"PDF has {page_count} pages, exceeding the maximum limit of {max_pages} pages."
                    )
                scale = dpi / 72.0
                for idx in range(page_count):
                    page = doc[idx]
                    bmp = None
                    pil_img = None
                    buf = io.BytesIO()
                    try:
                        bmp = page.render(scale=scale)
                        pil_img = bmp.to_pil()
                        pil_img.save(buf, format="PNG")
                        pages_bytes.append(buf.getvalue())
                    finally:
                        buf.close()
                        if pil_img is not None:
                            pil_img.close()
                        if bmp is not None:
                            bmp.close()
                        page.close()
                if pages_bytes:
                    logger.debug("pypdfium2 rasterized %d pages at %d DPI", len(pages_bytes), dpi)
                    log_memory_stage(logger, "after_pdf_rasterize", pages=len(pages_bytes), dpi=dpi)
                    return pages_bytes
            finally:
                doc.close()
                release_memory(collect=True)
        except PDFProcessingError:
            raise
        except Exception as p_exc:
            logger.warning("pypdfium2 rasterization encountered error: %s; falling back to pdfplumber", p_exc)

        # Fallback engine: pdfplumber
        try:
            import pdfplumber
            with pdfplumber.open(io.BytesIO(content)) as pdf:
                if len(pdf.pages) > max_pages:
                    raise PDFProcessingError(
                        f"PDF has {len(pdf.pages)} pages, exceeding the maximum limit of {max_pages} pages."
                    )
                for page in pdf.pages:
                    img = page.to_image(resolution=dpi)
                    buf = io.BytesIO()
                    try:
                        img.save(buf, format="PNG")
                        pages_bytes.append(buf.getvalue())
                    finally:
                        buf.close()
            if pages_bytes:
                log_memory_stage(logger, "after_pdfplumber_rasterize", pages=len(pages_bytes), dpi=dpi)
                return pages_bytes
        except PDFProcessingError:
            raise
        except Exception as pl_exc:
            logger.error("pdfplumber rasterization also failed: %s", pl_exc)

        # Scanned PDF embedded image fallback
        if not pages_bytes:
            jpegs = re.findall(b"(\xff\xd8\xff.*?\xff\xd9)", content, re.DOTALL)
            if jpegs:
                best_img = max(jpegs, key=len)
                if len(best_img) > 100:
                    pages_bytes.append(best_img)

        return pages_bytes

    def extract_digital_text(self, content: bytes) -> Optional[OCRDocumentResult]:
        """
        Extracts words, lines, and bounding boxes directly from digital PDF text streams.
        Returns None if document contains fewer than 10 words (i.e. scanned invoice).
        """
        try:
            import pdfplumber
            pages_result: List[OCRPageResult] = []
            full_text_parts: List[str] = []

            with pdfplumber.open(io.BytesIO(content)) as pdf:
                total_pages = len(pdf.pages)
                for page_idx, page in enumerate(pdf.pages, start=1):
                    raw_page_words = page.extract_words(
                        keep_blank_chars=False,
                        x_tolerance=3,
                        y_tolerance=3,
                    )
                    page_text = page.extract_text() or ""
                    full_text_parts.append(page_text)

                    ocr_words: List[OCRWord] = []
                    for w_idx, w in enumerate(raw_page_words):
                        # Extract exact coordinates (x0, top, x1, bottom)
                        x0 = float(w.get("x0", 0.0))
                        y0 = float(w.get("top", 0.0))
                        x1 = float(w.get("x1", 0.0))
                        y1 = float(w.get("bottom", 0.0))
                        text = str(w.get("text", "")).strip()
                        if not text:
                            continue

                        ocr_words.append(
                            OCRWord(
                                text=text,
                                bbox=BoundingBox(x0=x0, y0=y0, x1=x1, y1=y1),
                                confidence=100.0,  # 100% exact fidelity from digital text stream
                                word_index=w_idx,
                                reading_order=w_idx,
                                page_number=page_idx,
                            )
                        )

                    # Group words into lines based on vertical alignment
                    lines = self._group_words_into_lines(ocr_words)

                    pages_result.append(
                        OCRPageResult(
                            page_number=page_idx,
                            width=max(1, int(page.width)),
                            height=max(1, int(page.height)),
                            raw_text=page_text,
                            words=ocr_words,
                            lines=lines,
                            confidence=100.0,
                            processing_status="SUCCESS",
                            metadata={"is_digital": True, "word_count": len(ocr_words)}
                        )
                    )

            total_words = sum(len(p.words) for p in pages_result)
            if total_words >= 10:
                return OCRDocumentResult(
                    pages=pages_result,
                    total_pages=len(pages_result),
                    full_text="\n\n".join(full_text_parts),
                    average_confidence=100.0,
                    engine_name="digital_pdf_extractor",
                    engine_version="1.0.0",
                    preprocessing_metadata={"is_digital_stream": True},
                )
        except Exception as exc:
            logger.debug("Direct digital text extraction failed or not supported for this PDF: %s", exc)

        # Fallback for synthetic/simple stream PDFs
        stream_text = self._extract_raw_pdf_stream_text(content)
        if stream_text and len(stream_text.split()) >= 4:
            return self._build_document_from_raw_text(stream_text)

        return None

    def _extract_raw_pdf_stream_text(self, content: bytes) -> str:
        all_lines: List[str] = []
        candidate_streams = []
        for match in re.finditer(b"stream[\r\n]+(.*?)[\r\n]+endstream", content, re.DOTALL):
            # Only page content streams can carry text operators. Image XObjects (scanned or
            # photographed pages) hold pixel data that, once inflated, can contain byte
            # patterns such as "BT (..) Tj ET" by chance and must never be read as text.
            obj_start = content.rfind(b" obj", 0, match.start())
            stream_dict = content[obj_start:match.start()] if obj_start != -1 else b""
            if re.search(rb"/Subtype\s*/Image\b", stream_dict):
                continue
            s = match.group(1)
            for attempt in (lambda b: zlib.decompress(b), lambda b: zlib.decompress(b, -15), lambda b: b):
                try:
                    decoded = attempt(s)
                except Exception:
                    continue
                if self._looks_like_text_stream(decoded):
                    candidate_streams.append(decoded)
                break
        if not candidate_streams:
            candidate_streams.append(content)

        token_pattern = re.compile(
            r"\((.*?)\)\s*(?:Tj|'|\")|\[(.*?)\]\s*TJ|T\*|([-+]?\d*\.?\d+)\s+([-+]?\d*\.?\d+)\s+T[dD]", re.DOTALL
        )
        for raw_stream in candidate_streams:
            stream_text = raw_stream.decode("latin1", errors="ignore")
            for block in re.findall(r"BT(.*?)ET", stream_text, re.DOTALL):
                parts: List[str] = []
                for match in token_pattern.finditer(block):
                    if match.group(1) is not None:
                        txt = match.group(1).replace(r"\(", "(").replace(r"\)", ")").strip()
                        if txt:
                            parts.append(txt)
                    elif match.group(2) is not None:
                        combined = "".join(re.findall(r"\((.*?)\)", match.group(2))).strip()
                        if combined:
                            parts.append(combined)
                    elif match.group(0).startswith("T*") or (match.group(4) and abs(float(match.group(4))) > 0.001):
                        if parts:
                            all_lines.append("    ".join(parts))
                            parts = []
                if parts:
                    all_lines.append("    ".join(parts))
        return "\n".join(all_lines)

    @staticmethod
    def _looks_like_text_stream(data: bytes) -> bool:
        """Content streams are ASCII operators; binary (pixel, font) data is not."""
        if not data:
            return False
        sample = data[:65536]
        printable = sum(1 for b in sample if 32 <= b < 127 or b in (9, 10, 13))
        return printable / len(sample) >= 0.9

    def _build_document_from_raw_text(self, text: str) -> OCRDocumentResult:
        return build_ocr_document_from_raw_text(text, filename="stream.pdf", base_y=20.0, line_height=30.0)

    def _group_words_into_lines(self, words: List[OCRWord]) -> List[OCRLine]:
        """Groups words on a page into horizontal text lines using spatial reconstruction."""
        reconstructor = TextLineReconstructor()
        return reconstructor.reconstruct_lines(words)
