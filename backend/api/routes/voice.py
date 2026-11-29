import base64
from typing import Any, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form
from sqlalchemy.orm import Session

from api import deps
from core.config import settings
from db.models.user import User
from db.models.product import Product
from schemas.voice import (
    VoiceProcessRequest,
    VoiceProcessResponse,
    VoiceStatusResponse,
)
from services.speech import get_speech_service
from services.voice_parser import extract_items_from_transcript
from services.inventory_matcher import match_items_to_inventory

router = APIRouter()

SUPPORTED_LANGUAGES = [
    {"code": "en-IN", "name": "English (India)", "nativeName": "English"},
    {"code": "hi-IN", "name": "Hindi", "nativeName": "हिन्दी"},
    {"code": "te-IN", "name": "Telugu", "nativeName": "తెలుగు"},
    {"code": "ta-IN", "name": "Tamil", "nativeName": "தமிழ்"},
    {"code": "kn-IN", "name": "Kannada", "nativeName": "ಕನ್ನಡ"},
    {"code": "ml-IN", "name": "Malayalam", "nativeName": "മലയാളം"},
    {"code": "mr-IN", "name": "Marathi", "nativeName": "मराठी"},
    {"code": "bn-IN", "name": "Bengali", "nativeName": "বাংলা"},
    {"code": "gu-IN", "name": "Gujarati", "nativeName": "ગુજરાતી"},
    {"code": "pa-IN", "name": "Punjabi", "nativeName": "ਪੰਜਾਬੀ"},
    {"code": "or-IN", "name": "Odia", "nativeName": "ଓଡ଼ିଆ"},
    {"code": "as-IN", "name": "Assamese", "nativeName": "অসমীয়া"},
]

def resolve_catalog_products(
    db: Session,
    current_user: User,
) -> List[Any]:
    """
    Resolves product catalog strictly from the authenticated user's accessible shop.
    Rejects users without an accessible shop profile and never accepts client-injected pricing catalogs.
    """
    user_shop = deps.get_user_accessible_shop(db, current_user)
    if not user_shop:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User must create a shop profile before using Voice-to-Bill.",
        )
    return db.query(Product).filter(
        Product.shop_id == user_shop.id,
        Product.is_active.is_(True)
    ).all()


_ALLOWED_AUDIO_MIME_TYPES = {
    "audio/webm",
    "audio/wav",
    "audio/wave",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/mp4",
    "audio/aac",
    "audio/flac",
    "video/webm",
}


def _validate_audio_mime(content_type: Optional[str]) -> str:
    base_mime = (content_type or "audio/webm").split(";", 1)[0].strip().lower()
    if base_mime not in _ALLOWED_AUDIO_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported audio media type: '{base_mime}'.",
        )
    return base_mime


async def _read_bounded_audio(file: UploadFile, max_bytes: int) -> bytes:
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Audio upload exceeds {max_bytes // (1024 * 1024)} MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)

@router.get("/status", response_model=VoiceStatusResponse)
def get_voice_status() -> Any:
    """
    Returns the current status, provider mode (mock or sarvam),
    and whether external Speech-to-Text credentials are configured.
    """
    mode = (settings.VOICE_MODE or "mock").strip().lower()
    has_sarvam = bool(settings.SARVAM_API_KEY and settings.SARVAM_API_KEY.strip())
    is_mock = mode != "sarvam" or not has_sarvam

    return VoiceStatusResponse(
        voice_mode=mode,
        provider="mock" if is_mock else "sarvam",
        is_mock=is_mock,
        sarvam_configured=has_sarvam,
        supported_languages=SUPPORTED_LANGUAGES,
    )

@router.post("/process", response_model=VoiceProcessResponse)
async def process_voice_bill(
    request: VoiceProcessRequest,
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """
    End-to-End Voice-to-Bill Pipeline (authenticated shop members only):
    1. Speech-to-Text via configured provider (MockSpeechService or SarvamSpeechService).
    2. Natural Language Extraction of items and quantities.
    3. Inventory Matching against the user's live Shelfora shop catalog.
    4. Categorization into matched, ambiguous, and unmatched items with pricing & stock checks.
    """
    catalog = resolve_catalog_products(db, current_user=current_user)
    speech_service = get_speech_service()

    # Decode audio if provided as base64
    audio_bytes: Optional[bytes] = None
    if request.audio_base64:
        try:
            # Handle data:audio/...;base64, prefix if present
            raw_b64 = request.audio_base64
            if "," in raw_b64:
                raw_b64 = raw_b64.split(",", 1)[1]
            # Fast pre-check before decoding large strings
            if len(raw_b64) > ((settings.MAX_VOICE_AUDIO_BYTES * 4) // 3) + 64:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"Audio upload exceeds {settings.MAX_VOICE_AUDIO_BYTES // (1024 * 1024)} MB limit.",
                )
            audio_bytes = base64.b64decode(raw_b64)
            if len(audio_bytes) > settings.MAX_VOICE_AUDIO_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"Audio upload exceeds {settings.MAX_VOICE_AUDIO_BYTES // (1024 * 1024)} MB limit.",
                )
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid base64 audio data: {str(e)}"
            )

    try:
        # Step 1: Transcribe speech or simulated text
        stt_result = await speech_service.transcribe(
            audio_data=audio_bytes,
            language_code=request.language_code or "en-IN",
            simulation_text=request.simulation_text,
            content_type=request.audio_content_type,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Speech-to-Text processing failed: {str(e)}"
        )

    # Step 2: Parse transcript into structured items using shop catalog
    transcript_text = stt_result.transcript or ""
    extracted_items = extract_items_from_transcript(
        transcript_text,
        catalog=catalog,
        stt_confidence=request.stt_confidence,
        speech_alternatives=request.speech_alternatives,
    )

    matched, ambiguous, unmatched, subtotal, tax, total = match_items_to_inventory(
        extracted_items=extracted_items,
        catalog=catalog,
    )

    from services.inventory_matcher import build_structured_voice_items
    structured = build_structured_voice_items(extracted_items, matched, ambiguous, unmatched)

    return VoiceProcessResponse(
        transcript=transcript_text,
        detected_language=stt_result.detected_language,
        provider=stt_result.provider,
        is_mock=stt_result.is_mock,
        matched_items=matched,
        ambiguous_items=ambiguous,
        unmatched_items=unmatched,
        subtotal=subtotal,
        tax=tax,
        total=total,
        items=structured,
    )

@router.post("/upload-audio", response_model=VoiceProcessResponse)
async def process_voice_audio_upload(
    file: Optional[UploadFile] = File(None),
    simulation_text: Optional[str] = Form(None),
    language_code: Optional[str] = Form("en-IN"),
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """
    Multipart form-data endpoint allowing direct browser audio recording upload (authenticated shop members only).
    """
    catalog = resolve_catalog_products(db, current_user=current_user)
    audio_bytes = None
    content_type = "audio/webm"
    if file:
        content_type = _validate_audio_mime(file.content_type)
        audio_bytes = await _read_bounded_audio(file, settings.MAX_VOICE_AUDIO_BYTES)

    speech_service = get_speech_service()
    stt_result = await speech_service.transcribe(
        audio_data=audio_bytes,
        language_code=language_code,
        simulation_text=simulation_text,
        content_type=content_type,
    )

    transcript_text = stt_result.transcript or ""
    extracted_items = extract_items_from_transcript(transcript_text, catalog=catalog)
    matched, ambiguous, unmatched, subtotal, tax, total = match_items_to_inventory(
        extracted_items=extracted_items,
        catalog=catalog,
    )

    from services.inventory_matcher import build_structured_voice_items
    structured = build_structured_voice_items(extracted_items, matched, ambiguous, unmatched)

    return VoiceProcessResponse(
        transcript=transcript_text,
        detected_language=stt_result.detected_language,
        provider=stt_result.provider,
        is_mock=stt_result.is_mock,
        matched_items=matched,
        ambiguous_items=ambiguous,
        unmatched_items=unmatched,
        subtotal=subtotal,
        tax=tax,
        total=total,
        items=structured,
    )
