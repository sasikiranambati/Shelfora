import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from fastapi.responses import FileResponse
from fastapi.concurrency import run_in_threadpool

from api import deps
from core.config import settings
from core.memory_diagnostics import heavy_ocr_slot, release_memory
from db.models.user import User
from db.models.shop import Shop
from db.models.shop_member import ShopMember, ShopRole
from schemas.invoice import (
    InvoiceExtractResponse,
    InvoiceConfirmRequest,
    InvoiceConfirmResponse,
)
from services import invoice as invoice_service
from services.forecasting import invalidate_forecast_cache
from services.grocery_ocr.excel.storage_manager import WorkbookStorageManager
from services.ocr import OcrUnavailableError
from services.grocery_ocr.exceptions import GroceryOCRError

router = APIRouter()
logger = logging.getLogger(__name__)
_INVOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


async def _read_bounded_upload(file: UploadFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Uploaded invoice file exceeds {max_bytes // (1024 * 1024)} MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def get_user_shop_or_raise(db: Session, user: User):
    shop = deps.get_user_accessible_shop(db, user)
    if not shop:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User must create a shop profile before scanning invoices.",
        )
    return shop

@router.post("/extract", response_model=InvoiceExtractResponse)
async def extract_invoice(
    *,
    db: Session = Depends(deps.get_db),
    file: UploadFile = File(...),
    auth_context: tuple[Shop, ShopMember] = Depends(
        deps.require_roles([ShopRole.OWNER.value, ShopRole.MANAGER.value])
    ),
) -> Any:
    """
    Extract line items, quantities, prices, and supplier metadata from an uploaded invoice (PDF, image or text).
    Reconstructs the table from OCR/PDF word positions, validates quantity × rate against the line amount,
    matches inventory and reports the external MRP lookup status per line. Stock is not changed here.
    Restricted to Owner and Manager roles.
    """
    user_shop, _ = auth_context
    content = await _read_bounded_upload(file, settings.MAX_INVOICE_UPLOAD_BYTES)

    def _run_extract():
        try:
            with heavy_ocr_slot(busy_detail="Another invoice scan is currently in progress. Please try again in a moment."):
                return invoice_service.extract_invoice_from_bytes(
                    file_bytes=content,
                    filename=file.filename or "invoice.pdf",
                    db=db,
                    shop_id=user_shop.id,
                )
        finally:
            release_memory(collect=True)

    try:
        return await run_in_threadpool(_run_extract)
    except HTTPException:
        raise
    except OcrUnavailableError as oe:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"OCR engine unavailable: {oe}",
        )
    except (ValueError, GroceryOCRError) as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except Exception as e:
        logger.exception("Invoice extraction failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to extract invoice: {type(e).__name__}",
        )

@router.post("/confirm", response_model=InvoiceConfirmResponse, status_code=status.HTTP_201_CREATED)
def confirm_invoice(
    *,
    db: Session = Depends(deps.get_db),
    confirm_in: InvoiceConfirmRequest,
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """
    Confirm reviewed invoice items in one transaction: restocks existing products, creates new ones,
    stores verified MRPs with their source and logs the purchase. The same supplier invoice number
    cannot be confirmed twice.
    """
    user_shop = get_user_shop_or_raise(db, current_user)
    try:
        result = invoice_service.confirm_and_update_stock(
            db=db,
            shop_id=user_shop.id,
            confirm_in=confirm_in,
            current_user_id=current_user.id,
        )
        invalidate_forecast_cache(user_shop.id)
        return result
    except invoice_service.InvoicePermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except invoice_service.InvoiceConflictError as ce:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(ce))
    except IntegrityError as ie:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invoice or supplier identity conflict caused by a concurrent transaction. Stock was not changed.",
        )
    except (ValueError, GroceryOCRError) as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except Exception as e:
        logger.exception("Invoice confirmation failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to confirm invoice stock update: {type(e).__name__}",
        )


@router.get("/{invoice_id}/excel")
def download_invoice_excel(
    invoice_id: str,
    auth_context: tuple[Shop, ShopMember] = Depends(
        deps.require_roles([ShopRole.OWNER.value, ShopRole.MANAGER.value])
    ),
) -> Any:
    """
    Download the genuine .xlsx workbook generated during invoice extraction.
    Contains: Raw Invoice, Grocery Items, Review Required, and OCR Audit worksheets.
    Enforces Owner/Manager role and shop ownership verification (prevents IDOR).
    """
    user_shop, _ = auth_context
    if not _INVOICE_ID_RE.fullmatch(invoice_id or ""):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invoice identifier.",
        )
    safe_inv = re.sub(r"[^\w\-]", "_", invoice_id)
    search_dirs = []
    env_invoice_dir = (os.environ.get("INVOICE_UPLOAD_DIR") or "").strip()
    if env_invoice_dir:
        search_dirs.append(Path(env_invoice_dir))
    search_dirs.extend([
        Path("backend/uploads/invoices"),
        Path("uploads/invoices"),
        Path(tempfile.gettempdir()) / "shoppulse_invoices",
        Path("storage/invoices"),
    ])
    candidates: list[Path] = []
    for s_dir in search_dirs:
        if s_dir.exists():
            candidates.extend(s_dir.glob(f"invoice_audit_{safe_inv}_*.xlsx"))
            exact = s_dir / f"{safe_inv}.xlsx"
            if exact.exists():
                candidates.append(exact)

    path: Optional[Path] = None
    if candidates:
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        path = candidates[0]

    if not path or not path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Excel workbook for invoice '{invoice_id}' not found.",
        )
    owner_shop_id = WorkbookStorageManager.get_workbook_shop_id(str(path))
    if not owner_shop_id or owner_shop_id != str(user_shop.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to download this invoice workbook.",
        )
    return FileResponse(
        path=str(path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"invoice_{invoice_id}.xlsx",
    )
