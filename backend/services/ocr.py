import io
import os
import json
import logging
import subprocess
import tempfile
from pathlib import Path
from typing import Tuple, Dict, Any, Optional
from PIL import Image, ImageOps, UnidentifiedImageError

from core.memory_diagnostics import log_memory_stage

logger = logging.getLogger(__name__)

WORKER_PATH = Path(__file__).resolve().parent / "ocr_worker.mjs"
OCR_TIMEOUT_SECONDS = 90


def _node_max_old_space_mb() -> int:
    try:
        return max(96, int(os.environ.get("OCR_NODE_MAX_OLD_SPACE_MB", "192")))
    except (TypeError, ValueError):
        return 192


class OcrUnavailableError(RuntimeError):
    """The OCR engine could not run (Node missing, language data missing, crash).

    Distinct from ValueError, which means the uploaded file itself is invalid.
    """


def validate_and_preprocess_image(file_bytes: bytes) -> bytes:
    """
    Validates image bytes using Pillow, corrects EXIF orientation, converts to
    grayscale, stretches contrast and rescales to a size Tesseract reads well.
    """
    if not file_bytes:
        raise ValueError("Image file is empty.")

    img: Optional[Image.Image] = None
    try:
        with Image.open(io.BytesIO(file_bytes)) as opened:
            opened.load()
            img = opened.copy()
    except (UnidentifiedImageError, OSError) as e:
        raise ValueError(f"Invalid or unreadable image file: {str(e)}")

    try:
        # Smartphones often store portrait photos rotated with an EXIF orientation flag
        try:
            transposed = ImageOps.exif_transpose(img)
            if transposed is not None and transposed is not img:
                img.close()
                img = transposed
        except Exception as e:
            logger.debug(f"EXIF transpose skipped: {e}")

        # Flatten transparency onto white, then work in grayscale
        if img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            img.close()
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            try:
                composited = Image.alpha_composite(background, rgba)
            finally:
                rgba.close()
                background.close()
            img = composited
        if img.mode != "L":
            gray_img = img.convert("L")
            img.close()
            img = gray_img

        w, h = img.size
        max_dim = max(w, h)
        # Low-res images need upscaling for small text; huge ones are downscaled for latency
        if max_dim < 1600:
            scale = min(3.0, 2400.0 / max_dim)
            if scale > 1.0:
                resized = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
                img.close()
                img = resized
        elif max_dim > 3600:
            scale = 3000.0 / max_dim
            resized = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            img.close()
            img = resized

        # Plain min/max stretch only. Clipping histogram tails (autocontrast cutoff) or extra
        # contrast boosts damage glyph edges because text is well under 1% of an invoice's pixels.
        try:
            stretched = ImageOps.autocontrast(img, cutoff=0)
            if stretched is not None and stretched is not img:
                img.close()
                img = stretched
        except Exception as e:
            logger.warning(f"Could not apply contrast stretch: {e}")

        out_buf = io.BytesIO()
        try:
            img.save(out_buf, format="PNG")
            return out_buf.getvalue()
        finally:
            out_buf.close()
    finally:
        if img is not None:
            img.close()


def _worker_env() -> Dict[str, str]:
    env = os.environ.copy()
    # Node's built-in fetch ignores HTTPS_PROXY unless asked to honour it (Node >= 22.21).
    # Only relevant when language data has to be downloaded at runtime.
    if (env.get("HTTPS_PROXY") or env.get("https_proxy")) and "NODE_USE_ENV_PROXY" not in env:
        env["NODE_USE_ENV_PROXY"] = "1"
    return env


def _parse_worker_error(stderr: str) -> Tuple[Optional[str], str]:
    """The worker prints a JSON line {error, code} on failure; fall back to raw stderr."""
    for line in reversed((stderr or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                payload = json.loads(line)
                return payload.get("code"), str(payload.get("error") or "")
            except json.JSONDecodeError:
                continue
    return None, (stderr or "").strip()[-500:]


def run_ocr_on_preprocessed_png(
    png_bytes: bytes,
    psm_mode: str = "auto",
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Runs the Node tesseract.js worker on an already preprocessed PNG."""
    if not WORKER_PATH.exists():
        raise OcrUnavailableError(f"OCR worker script not found at {WORKER_PATH}")

    debug_dir_env = os.environ.get("OCR_DEBUG_DIR")
    debug_path = None
    ts = None
    if debug_dir_env:
        try:
            debug_path = Path(debug_dir_env)
            debug_path.mkdir(parents=True, exist_ok=True)
            import time
            ts = int(time.time() * 1000)
            (debug_path / f"preprocessed_{ts}.png").write_bytes(png_bytes)
        except Exception as e:
            logger.debug("Failed to write OCR debug image: %s", e)

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_file:
        tmp_path = tmp_file.name
        tmp_file.write(png_bytes)

    proc: Optional[subprocess.Popen[str]] = None
    try:
        cmd = ["node", f"--max-old-space-size={_node_max_old_space_mb()}", str(WORKER_PATH), tmp_path]
        if psm_mode:
            cmd.append(str(psm_mode))

        effective_timeout = (
            max(1.0, float(timeout_seconds)) if timeout_seconds is not None else OCR_TIMEOUT_SECONDS
        )
        log_memory_stage(logger, "before_ocr_worker", level=logging.DEBUG, input_bytes=len(png_bytes), psm=psm_mode)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_worker_env(),
            )
            stdout, stderr = proc.communicate(timeout=effective_timeout)
        except FileNotFoundError:
            raise OcrUnavailableError("Node.js is not installed or not on PATH; it is required for backend OCR.")
        except subprocess.TimeoutExpired:
            if proc is not None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            raise OcrUnavailableError(f"OCR engine timed out after {effective_timeout:g}s.")
        except BaseException:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            raise
        finally:
            if proc is not None:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

        log_memory_stage(logger, "after_ocr_worker", level=logging.DEBUG, returncode=proc.returncode)

        if proc.returncode != 0:
            code, message = _parse_worker_error(stderr)
            logger.error("OCR worker failed (%s): %s", code or "unknown", message)
            raise OcrUnavailableError(message or f"OCR engine exited with code {proc.returncode}")

        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as jde:
            logger.error("Failed to parse OCR worker output (%d bytes)", len(stdout or ""))
            raise OcrUnavailableError(f"Invalid output from OCR engine: {str(jde)}")

        if debug_path and ts is not None:
            try:
                (debug_path / f"ocr_result_{ts}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
            except Exception:
                pass

        return {
            "text": data.get("text", ""),
            "confidence": float(data.get("confidence") or 0.0),
            "lines": data.get("lines", []),
            "words": data.get("words", []),
            "psm": data.get("psm", psm_mode),
            "language_data": data.get("language_data"),
        }
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def extract_structured_ocr_from_image_bytes(file_bytes: bytes, psm_mode: str = "auto") -> Dict[str, Any]:
    """
    Extracts structured OCR data (full text, confidence, lines, and words with
    bounding boxes) from raw image bytes. Raises ValueError for unreadable images
    and OcrUnavailableError when the OCR engine itself cannot run.
    """
    preprocessed_bytes = validate_and_preprocess_image(file_bytes)
    return run_ocr_on_preprocessed_png(preprocessed_bytes, psm_mode)


def extract_text_from_image_bytes(file_bytes: bytes) -> Tuple[str, float]:
    """
    Extracts text and recognition confidence from raw image bytes.
    Backward-compatible wrapper around extract_structured_ocr_from_image_bytes.
    """
    ocr_data = extract_structured_ocr_from_image_bytes(file_bytes)
    return ocr_data["text"], ocr_data["confidence"]
