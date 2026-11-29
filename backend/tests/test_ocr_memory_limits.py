"""Regression tests for Render 512 MB OOM prevention, concurrency guarding, and memory cleanup."""

from __future__ import annotations

import importlib
import io
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import List

import cv2
import numpy as np
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from core.memory_diagnostics import (
    configure_heavy_job_limit,
    get_process_rss_mb,
    heavy_ocr_slot,
    log_memory_stage,
)
from main import create_app
from services import ocr as ocr_service
from services.document_prep import config as dp_config_mod
from services.document_prep.loader import load_image
from services.document_prep.pdf_builder import build_pdf_from_loader
from services.document_prep.session_store import SessionStore
from services.grocery_ocr.processors.pdf_processor import BasePDFProcessor


def _make_jpeg_bytes(width: int, height: int) -> bytes:
    arr = np.full((height, width, 3), 245, dtype=np.uint8)
    cv2.putText(arr, "INVOICE 100.50", (max(10, width // 10), max(60, height // 4)),
                cv2.FONT_HERSHEY_SIMPLEX, 1.5, (20, 20, 20), 3)
    buf = io.BytesIO()
    with Image.fromarray(arr) as im:
        im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_production_working_max_side_and_large_image_downscale(monkeypatch):
    try:
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.delenv("DOC_PREP_WORKING_MAX_SIDE", raising=False)
        monkeypatch.delenv("DOC_PREP_OUTPUT_MAX_SIDE", raising=False)
        importlib.reload(dp_config_mod)
        assert dp_config_mod.default_config.working_max_side == 2600
        assert dp_config_mod.default_config.output_max_side == 2600

        big_jpg = _make_jpeg_bytes(4200, 3100)
        loaded = load_image(big_jpg, "big-invoice.jpg", dp_config_mod.default_config)
        assert max(loaded.size) <= 2600
    finally:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        importlib.reload(dp_config_mod)


def test_build_pdf_from_loader_streams_one_page_at_a_time():
    loaded_order: List[int] = []

    def _loader(idx: int) -> np.ndarray:
        loaded_order.append(idx)
        img = np.full((300, 400, 3), 250, dtype=np.uint8)
        cv2.putText(img, f"Page {idx + 1}", (30, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (10, 10, 10), 2)
        return img

    pdf = build_pdf_from_loader(4, _loader, dpi=300, title="Streaming test")
    assert loaded_order == [0, 1, 2, 3]
    assert len(pdf.pages) == 4
    assert pdf.data.startswith(b"%PDF-1.4")


def test_heavy_ocr_slot_reentrant_same_thread_and_blocks_concurrent_thread_while_health_stays_fast():
    configure_heavy_job_limit(1)
    try:
        entered = threading.Event()
        release_first = threading.Event()
        second_status = {}

        def _first_worker():
            with heavy_ocr_slot(wait_seconds=2.0):
                # Reentrant acquire on same thread must not deadlock
                with heavy_ocr_slot(wait_seconds=0.05):
                    entered.set()
                    release_first.wait(timeout=3.0)

        def _second_worker():
            entered.wait(timeout=2.0)
            try:
                with heavy_ocr_slot(wait_seconds=0.05, busy_detail="Busy test"):
                    second_status["acquired"] = True
            except HTTPException as exc:
                second_status["status_code"] = exc.status_code
                second_status["detail"] = exc.detail

        t1 = threading.Thread(target=_first_worker)
        t2 = threading.Thread(target=_second_worker)
        t1.start()
        t2.start()

        # Non-OCR endpoint must respond immediately even while OCR slot is held
        entered.wait(timeout=2.0)
        client = TestClient(create_app())
        health_resp = client.get("/api/v1/health")
        assert health_resp.status_code == 200

        t2.join(timeout=3.0)
        release_first.set()
        t1.join(timeout=3.0)

        assert second_status.get("status_code") == 503
        assert second_status.get("detail") == "Busy test"
    finally:
        configure_heavy_job_limit()


def test_ocr_subprocess_killed_and_temp_file_cleaned_on_timeout(monkeypatch, tmp_path):
    events = {"killed": False, "waited": False, "cmd": None}
    created_tmp_paths: List[str] = []

    class _FakeStream:
        def close(self):
            pass

    class _FakeProc:
        def __init__(self, cmd, **kwargs):
            events["cmd"] = cmd
            self.stdout = _FakeStream()
            self.stderr = _FakeStream()
            self.returncode = None
            for arg in cmd:
                if isinstance(arg, str) and arg.endswith(".png"):
                    created_tmp_paths.append(arg)

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd=events["cmd"], timeout=timeout)

        def poll(self):
            return None

        def kill(self):
            events["killed"] = True

        def wait(self, timeout=None):
            events["waited"] = True
            self.returncode = -9
            return -9

    monkeypatch.setattr(ocr_service.subprocess, "Popen", _FakeProc)

    try:
        ocr_service.run_ocr_on_preprocessed_png(b"\x89PNG\r\n\x1a\nfakepng", timeout_seconds=1.5)
        assert False, "Expected OcrUnavailableError on timeout"
    except ocr_service.OcrUnavailableError as exc:
        assert "timed out" in str(exc)

    assert events["killed"] is True
    assert events["waited"] is True
    assert any(isinstance(a, str) and a.startswith("--max-old-space-size=") for a in events["cmd"])
    assert created_tmp_paths and not Path(created_tmp_paths[0]).exists()


def test_rehydrate_variant_files_deduplicates_concurrent_preview_requests(monkeypatch, tmp_path):
    from db.session import Base, SessionLocal, engine
    from db.models.document_prep_session import DocumentPrepPage

    Base.metadata.create_all(bind=engine)
    store = SessionStore(dp_config_mod.default_config, root=tmp_path)
    user_id = "user-rehydrate-test"
    jpg = _make_jpeg_bytes(400, 300)
    arr = np.full((300, 400, 3), 240, dtype=np.uint8)

    db = SessionLocal()
    try:
        manifest = store.create_session(user_id, db=db)
        sid = manifest["session_id"]
        entry = store.save_page(
            user_id,
            sid,
            jpg,
            "page1.jpg",
            "image/jpeg",
            {"original": arr, "corrected": arr, "enhanced": arr[:, :, 0]},
            "enhanced",
            {"steps": []},
            db=db,
        )
        pid = entry["page_id"]
        assert db.query(DocumentPrepPage).filter(DocumentPrepPage.id == pid).count() == 1
    finally:
        db.close()

    # Remove cached disk preview/variant files to simulate container restart
    pdir = store._page_dir(user_id, sid, pid)
    for f in pdir.glob("*.jpg"):
        f.unlink()
    for f in pdir.glob("*.png"):
        f.unlink()

    calls = {"count": 0}
    call_lock = threading.Lock()

    def _fake_prepare_page(data, filename, opts):
        with call_lock:
            calls["count"] += 1
        time.sleep(0.05)
        from services.document_prep.pipeline import PreparedPage
        return PreparedPage(
            variants={"original": arr, "corrected": arr, "enhanced": arr[:, :, 0]},
            recommended_variant="enhanced",
            metadata={"steps": []},
        )

    monkeypatch.setattr("services.document_prep.pipeline.prepare_page", _fake_prepare_page)

    results: List[bytes] = []
    errors: List[Exception] = []

    def _fetch_preview():
        thread_db = SessionLocal()
        try:
            results.append(store.preview_jpeg(user_id, sid, pid, "enhanced", "preview", db=thread_db))
        except Exception as exc:
            errors.append(exc)
        finally:
            thread_db.close()

    threads = [threading.Thread(target=_fetch_preview) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert len(results) == 4
    assert all(r.startswith(b"\xff\xd8") for r in results)
    assert calls["count"] == 1


def test_pdf_processor_closes_doc_and_enforces_page_limit(monkeypatch):
    monkeypatch.setenv("OCR_MAX_PDF_PAGES", "1")
    img = np.full((200, 300, 3), 255, dtype=np.uint8)
    pdf = build_pdf_from_loader(2, lambda _: img, dpi=300)
    processor = BasePDFProcessor()
    try:
        processor.rasterize_pages(pdf.data, dpi=300)
        assert False, "Expected PDFProcessingError when page count exceeds OCR_MAX_PDF_PAGES"
    except Exception as exc:
        assert "exceeding the maximum limit" in str(exc)


def test_memory_diagnostics_logs_rss_without_sensitive_content(caplog):
    rss = get_process_rss_mb()
    assert rss is None or rss > 0.0

    test_logger = logging.getLogger("test.memory.diag")
    with caplog.at_level(logging.INFO, logger="test.memory.diag"):
        log_memory_stage(test_logger, "unit_stage", pages=2, doc_bytes=1024)

    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "Memory stage [unit_stage]:" in msg
    assert "pages=2" in msg
    assert "doc_bytes=1024" in msg
