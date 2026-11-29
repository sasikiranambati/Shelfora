"""
Per-user capture storage for multi-page invoice preparation.

Combines fast local disk artifacts (for image previews/OpenCV processing) with optional
PostgreSQL/SQLAlchemy session and original-photo persistence so sessions survive backend
restarts, container spin-downs, and multi-instance routing without losing uploaded pages.

Security
* Every path is built from server-generated 32-hex identifiers only; identifiers from
  requests are validated against that pattern and the resolved path must stay inside the
  storage root, so path traversal is impossible.
* Sessions are scoped to the owner's user id; another user's session id simply does not
  exist for the caller.
* Uploaded file names are never used as paths (display only).
* Sessions expire (TTL) and are removed by a sweep that runs on every session creation.

Durability
* Uploaded bytes are stored unchanged ("original.bin" + DB record) and never modified.
* Manifests are written atomically (temp file + os.replace) under a per-session lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import cv2
import numpy as np
from sqlalchemy.orm import Session

from core.memory_diagnostics import heavy_ocr_slot, log_memory_stage, release_memory
from db.models.document_prep_session import DocumentPrepPage, DocumentPrepSession
from services.document_prep.config import DocumentPrepConfig, default_config

_ID = re.compile(r"^[0-9a-f]{32}$")
VARIANT_NAMES = ("original", "corrected", "enhanced", "binarized")
ROTATIONS = (0, 90, 180, 270)
PREVIEW_MAX_SIDE = 1400
THUMB_MAX_SIDE = 360


class SessionNotFound(LookupError):
    pass


class SessionLimitError(ValueError):
    pass


def new_id() -> str:
    return uuid.uuid4().hex


def check_id(value: str, kind: str = "id") -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise SessionNotFound(f"Unknown {kind}.")
    return value


def owner_key(user_id: Any) -> str:
    """Directory/DB key for a user: hex of their UUID (never user-controlled text)."""
    try:
        return uuid.UUID(str(user_id)).hex
    except (ValueError, TypeError, AttributeError):
        return hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:32]


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _resize_max(img: np.ndarray, max_side: int) -> np.ndarray:
    h, w = img.shape[:2]
    if max(h, w) <= max_side:
        return img
    s = max_side / float(max(h, w))
    return cv2.resize(img, (max(1, int(w * s)), max(1, int(h * s))), interpolation=cv2.INTER_AREA)


def rotate_cw(img: np.ndarray, degrees: int) -> np.ndarray:
    k = (int(degrees) // 90) % 4
    if k == 0:
        return img
    return cv2.rotate(img, {1: cv2.ROTATE_90_CLOCKWISE, 2: cv2.ROTATE_180, 3: cv2.ROTATE_90_COUNTERCLOCKWISE}[k])


def _encode_and_write_variants(pdir: Path, variants: Dict[str, np.ndarray]) -> None:
    """Write lossless PNG variants plus preview/thumbnail JPEGs to ``pdir`` atomically."""
    for name in VARIANT_NAMES:
        for suffix in (".png", ".preview.jpg", ".thumb.jpg"):
            stale = pdir / f"{name}{suffix}"
            if name not in variants and stale.exists():
                stale.unlink()
    for name, img in variants.items():
        if name not in VARIANT_NAMES:
            continue
        ok, enc = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 1])
        if not ok:
            raise ValueError("Could not store processed page.")
        _write_atomic(pdir / f"{name}.png", enc.tobytes())
        del enc
        prev = _resize_max(img, PREVIEW_MAX_SIDE)
        ok_p, enc_p = cv2.imencode(".jpg", prev, [cv2.IMWRITE_JPEG_QUALITY, 88])
        del prev
        if ok_p:
            _write_atomic(pdir / f"{name}.preview.jpg", enc_p.tobytes())
        del enc_p
        thumb = _resize_max(img, THUMB_MAX_SIDE)
        ok_t, enc_t = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 80])
        del thumb
        if ok_t:
            _write_atomic(pdir / f"{name}.thumb.jpg", enc_t.tobytes())
        del enc_t


class SessionStore:
    def __init__(self, config: DocumentPrepConfig = default_config, root: Optional[Path] = None):
        self.config = config
        self.root = Path(root or config.storage_dir).resolve()
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ---- paths & locks -------------------------------------------------------------------
    def _safe(self, *parts: str) -> Path:
        p = self.root.joinpath(*parts).resolve()
        if p != self.root and self.root not in p.parents:
            raise SessionNotFound("Invalid path.")
        return p

    def _session_dir(self, user_id: Any, session_id: str) -> Path:
        return self._safe(owner_key(user_id), check_id(session_id, "session"))

    def _page_dir(self, user_id: Any, session_id: str, page_id: str) -> Path:
        return self._safe(owner_key(user_id), check_id(session_id, "session"), "pages", check_id(page_id, "page"))

    @contextmanager
    def _lock(self, session_id: str) -> Iterator[None]:
        with self._locks_guard:
            lock = self._locks.setdefault(session_id, threading.Lock())
        with lock:
            yield

    # ---- manifest + DB sync --------------------------------------------------------------
    def _is_expired(self, updated_at: float) -> bool:
        return time.time() - float(updated_at or 0) > self.config.session_ttl_seconds

    def _delete_db_session(self, db: Session, okey: str, session_id: str) -> None:
        row = (
            db.query(DocumentPrepSession)
            .filter(DocumentPrepSession.id == session_id, DocumentPrepSession.owner_key == okey)
            .first()
        )
        if row is not None:
            db.delete(row)
            db.commit()

    def _read_manifest(
        self,
        sdir: Path,
        *,
        user_id: Any = None,
        session_id: Optional[str] = None,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        mf = sdir / "manifest.json"
        disk_manifest: Optional[Dict[str, Any]] = None
        if mf.is_file():
            try:
                disk_manifest = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                disk_manifest = None

        if db is not None and session_id is not None and user_id is not None:
            okey = owner_key(user_id)
            row = (
                db.query(DocumentPrepSession)
                .filter(DocumentPrepSession.id == session_id, DocumentPrepSession.owner_key == okey)
                .first()
            )
            if row is None:
                if sdir.exists():
                    shutil.rmtree(sdir, ignore_errors=True)
                raise SessionNotFound("This scanning session has expired or does not exist. Please start again.")
            if self._is_expired(row.updated_at):
                db.delete(row)
                db.commit()
                shutil.rmtree(sdir, ignore_errors=True)
                raise SessionNotFound("This scanning session has expired. Please start again.")
            db_manifest = json.loads(row.manifest_json)
            disk_ts = float(disk_manifest.get("updated_at", 0)) if disk_manifest else -1.0
            if disk_manifest is None or float(db_manifest.get("updated_at", 0)) > disk_ts:
                (sdir / "pages").mkdir(parents=True, exist_ok=True)
                _write_atomic(mf, json.dumps(db_manifest, indent=1, default=str).encode("utf-8"))
                return db_manifest
            return disk_manifest

        if disk_manifest is None:
            raise SessionNotFound("This scanning session has expired or does not exist. Please start again.")
        if self._is_expired(float(disk_manifest.get("updated_at", 0))):
            raise SessionNotFound("This scanning session has expired. Please start again.")
        return disk_manifest

    def _write_manifest(self, sdir: Path, manifest: Dict[str, Any], *, db: Optional[Session] = None) -> None:
        now = time.time()
        manifest["updated_at"] = now
        encoded = json.dumps(manifest, indent=1, default=str)
        _write_atomic(sdir / "manifest.json", encoded.encode("utf-8"))

        if db is not None:
            sid = manifest["session_id"]
            okey = manifest["owner"]
            row = (
                db.query(DocumentPrepSession)
                .filter(DocumentPrepSession.id == sid, DocumentPrepSession.owner_key == okey)
                .first()
            )
            if row is None:
                row = DocumentPrepSession(
                    id=sid,
                    owner_key=okey,
                    manifest_json=encoded,
                    created_at=float(manifest.get("created_at", now)),
                    updated_at=now,
                )
                db.add(row)
            else:
                row.manifest_json = encoded
                row.updated_at = now
            db.commit()

    # ---- sessions --------------------------------------------------------------------------
    def _evict_excess_sessions(self, user_id: Any, user_dir: Path, db: Optional[Session]) -> None:
        """Keep at most max_sessions_per_user - 1 active sessions, evicting empty ones first."""
        limit = max(1, int(self.config.max_sessions_per_user))
        okey = owner_key(user_id)

        if db is not None:
            rows = (
                db.query(DocumentPrepSession)
                .filter(DocumentPrepSession.owner_key == okey)
                .all()
            )
            if len(rows) < limit:
                return

            def _sort_key(row: DocumentPrepSession) -> Tuple[int, float]:
                try:
                    has_pages = 1 if json.loads(row.manifest_json).get("pages") else 0
                except ValueError:
                    has_pages = 0
                return (has_pages, float(row.updated_at or row.created_at or 0))

            ordered = sorted(rows, key=_sort_key)
            while len(ordered) >= limit:
                victim = ordered.pop(0)
                shutil.rmtree(user_dir / victim.id, ignore_errors=True)
                db.delete(victim)
            db.commit()
            return

        existing = [p for p in user_dir.iterdir() if p.is_dir() and _ID.match(p.name)]
        if len(existing) < limit:
            return

        def _disk_sort_key(p: Path) -> Tuple[int, float]:
            mf = p / "manifest.json"
            has_pages = 0
            ts = p.stat().st_mtime
            if mf.is_file():
                try:
                    data = json.loads(mf.read_text(encoding="utf-8"))
                    has_pages = 1 if data.get("pages") else 0
                    ts = float(data.get("updated_at", ts))
                except (OSError, ValueError):
                    pass
            return (has_pages, ts)

        ordered_dirs = sorted(existing, key=_disk_sort_key)
        while len(ordered_dirs) >= limit:
            shutil.rmtree(ordered_dirs.pop(0), ignore_errors=True)

    def create_session(self, user_id: Any, *, db: Optional[Session] = None) -> Dict[str, Any]:
        self.cleanup_expired(db=db)
        user_dir = self._safe(owner_key(user_id))
        user_dir.mkdir(parents=True, exist_ok=True)
        self._evict_excess_sessions(user_id, user_dir, db)
        sid = new_id()
        sdir = self._session_dir(user_id, sid)
        (sdir / "pages").mkdir(parents=True, exist_ok=False)
        manifest = {"session_id": sid, "owner": owner_key(user_id), "created_at": time.time(), "pages": []}
        self._write_manifest(sdir, manifest, db=db)
        return manifest

    def get_session(self, user_id: Any, session_id: str, *, db: Optional[Session] = None) -> Dict[str, Any]:
        sdir = self._session_dir(user_id, session_id)
        return self._read_manifest(sdir, user_id=user_id, session_id=session_id, db=db)

    def delete_session(self, user_id: Any, session_id: str, *, db: Optional[Session] = None) -> None:
        sdir = self._session_dir(user_id, session_id)
        okey = owner_key(user_id)
        found_disk = (sdir / "manifest.json").is_file()
        found_db = False
        if db is not None:
            row = (
                db.query(DocumentPrepSession)
                .filter(DocumentPrepSession.id == session_id, DocumentPrepSession.owner_key == okey)
                .first()
            )
            if row is not None:
                found_db = True
                db.delete(row)
                db.commit()
        if not found_disk and not found_db:
            raise SessionNotFound("Unknown session.")
        shutil.rmtree(sdir, ignore_errors=True)
        with self._locks_guard:
            self._locks.pop(session_id, None)

    def cleanup_expired(self, *, db: Optional[Session] = None) -> int:
        removed = 0
        now = time.time()
        cutoff = now - self.config.session_ttl_seconds

        if db is not None:
            expired_rows = (
                db.query(DocumentPrepSession)
                .filter(DocumentPrepSession.updated_at < cutoff)
                .all()
            )
            for row in expired_rows:
                shutil.rmtree(self.root / row.owner_key / row.id, ignore_errors=True)
                db.delete(row)
                removed += 1
            if expired_rows:
                db.commit()

        if not self.root.exists():
            return removed
        for user_dir in self.root.iterdir():
            if not user_dir.is_dir():
                continue
            for sdir in user_dir.iterdir():
                if not sdir.is_dir() or not _ID.match(sdir.name):
                    continue
                mf = sdir / "manifest.json"
                try:
                    age = now - (
                        json.loads(mf.read_text(encoding="utf-8")).get("updated_at", 0)
                        if mf.is_file()
                        else sdir.stat().st_mtime
                    )
                except (OSError, ValueError):
                    age = now - sdir.stat().st_mtime
                if age > self.config.session_ttl_seconds:
                    shutil.rmtree(sdir, ignore_errors=True)
                    removed += 1
        return removed

    # ---- pages -----------------------------------------------------------------------------
    def find_page_by_upload_id(
        self,
        user_id: Any,
        session_id: str,
        client_upload_id: Optional[str],
        *,
        db: Optional[Session] = None,
    ) -> Optional[Tuple[Dict[str, Any], int]]:
        if not client_upload_id:
            return None
        manifest = self.get_session(user_id, session_id, db=db)
        for index, page in enumerate(manifest.get("pages", [])):
            if page.get("client_upload_id") == client_upload_id:
                return page, index
        return None

    def reserve_page_slot(self, user_id: Any, session_id: str, *, db: Optional[Session] = None) -> None:
        manifest = self.get_session(user_id, session_id, db=db)
        if len(manifest["pages"]) >= self.config.max_pages_per_session:
            raise SessionLimitError(f"A scan can have at most {self.config.max_pages_per_session} pages.")

    def save_page(
        self,
        user_id: Any,
        session_id: str,
        original_bytes: bytes,
        filename: str,
        mime: str,
        variants: Dict[str, np.ndarray],
        recommended: str,
        metadata: Dict[str, Any],
        page_id: Optional[str] = None,
        client_upload_id: Optional[str] = None,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        """Store a processed page. With page_id, replaces the processed outputs of that page
        (re-processing) while keeping its original bytes and position."""
        sdir = self._session_dir(user_id, session_id)
        is_new = page_id is None

        # Fast-path idempotency check before encoding/writing variants on duplicate retries
        if is_new and client_upload_id:
            with self._lock(session_id):
                existing_manifest = self._read_manifest(sdir, user_id=user_id, session_id=session_id, db=db)
                dup = next(
                    (p for p in existing_manifest["pages"] if p.get("client_upload_id") == client_upload_id),
                    None,
                )
                if dup is not None:
                    return dup

        pid = page_id or new_id()
        pdir = self._page_dir(user_id, session_id, pid)
        pdir.mkdir(parents=True, exist_ok=True)
        if is_new:
            _write_atomic(pdir / "original.bin", original_bytes)
        _encode_and_write_variants(pdir, variants)

        okey = owner_key(user_id)
        with self._lock(session_id):
            manifest = self._read_manifest(sdir, user_id=user_id, session_id=session_id, db=db)
            pages: List[Dict[str, Any]] = manifest["pages"]
            if is_new and client_upload_id:
                dup = next((p for p in pages if p.get("client_upload_id") == client_upload_id), None)
                if dup is not None:
                    shutil.rmtree(pdir, ignore_errors=True)
                    return dup
            if is_new and len(pages) >= self.config.max_pages_per_session:
                shutil.rmtree(pdir, ignore_errors=True)
                raise SessionLimitError(f"A scan can have at most {self.config.max_pages_per_session} pages.")
            entry = next((p for p in pages if p["page_id"] == pid), None)
            now = time.time()
            record = {
                "page_id": pid,
                "filename": filename,
                "mime": mime,
                "size_bytes": len(original_bytes) if is_new else (entry or {}).get("size_bytes"),
                "sha256": hashlib.sha256(original_bytes).hexdigest() if is_new else (entry or {}).get("sha256"),
                "variants": [v for v in VARIANT_NAMES if v in variants],
                "recommended_variant": recommended,
                "selected_variant": recommended,
                "manual_rotation": 0,
                "metadata": metadata,
                "client_upload_id": client_upload_id if is_new else (entry or {}).get("client_upload_id"),
                "created_at": now if is_new else (entry or {}).get("created_at", now),
            }
            if is_new and db is not None:
                db_page = (
                    db.query(DocumentPrepPage)
                    .filter(DocumentPrepPage.id == pid, DocumentPrepPage.session_id == session_id)
                    .first()
                )
                if db_page is None:
                    db.add(
                        DocumentPrepPage(
                            id=pid,
                            session_id=session_id,
                            owner_key=okey,
                            original_bytes=original_bytes,
                            created_at=now,
                        )
                    )
            if entry is None:
                pages.append(record)
            else:
                pages[pages.index(entry)] = record
            self._write_manifest(sdir, manifest, db=db)
            return record

    def update_page(
        self,
        user_id: Any,
        session_id: str,
        page_id: str,
        *,
        rotation: Optional[int] = None,
        rotate_by: Optional[int] = None,
        selected_variant: Optional[str] = None,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        sdir = self._session_dir(user_id, session_id)
        check_id(page_id, "page")
        with self._lock(session_id):
            manifest = self._read_manifest(sdir, user_id=user_id, session_id=session_id, db=db)
            entry = next((p for p in manifest["pages"] if p["page_id"] == page_id), None)
            if entry is None:
                raise SessionNotFound("Unknown page.")
            if rotation is not None:
                if rotation % 90 != 0:
                    raise ValueError("Rotation must be a multiple of 90 degrees.")
                entry["manual_rotation"] = int(rotation) % 360
            if rotate_by is not None:
                if rotate_by % 90 != 0:
                    raise ValueError("Rotation must be a multiple of 90 degrees.")
                entry["manual_rotation"] = (int(entry.get("manual_rotation", 0)) + int(rotate_by)) % 360
            if selected_variant is not None:
                if selected_variant not in entry["variants"]:
                    raise ValueError(f"Version '{selected_variant}' is not available for this page.")
                entry["selected_variant"] = selected_variant
            self._write_manifest(sdir, manifest, db=db)
            return entry

    def delete_page(
        self,
        user_id: Any,
        session_id: str,
        page_id: str,
        *,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        sdir = self._session_dir(user_id, session_id)
        pdir = self._page_dir(user_id, session_id, page_id)
        okey = owner_key(user_id)
        with self._lock(session_id):
            manifest = self._read_manifest(sdir, user_id=user_id, session_id=session_id, db=db)
            before = len(manifest["pages"])
            manifest["pages"] = [p for p in manifest["pages"] if p["page_id"] != page_id]
            if len(manifest["pages"]) == before:
                raise SessionNotFound("Unknown page.")
            if db is not None:
                (
                    db.query(DocumentPrepPage)
                    .filter(
                        DocumentPrepPage.id == page_id,
                        DocumentPrepPage.session_id == session_id,
                        DocumentPrepPage.owner_key == okey,
                    )
                    .delete()
                )
            self._write_manifest(sdir, manifest, db=db)
        shutil.rmtree(pdir, ignore_errors=True)
        return manifest

    def reorder(
        self,
        user_id: Any,
        session_id: str,
        page_ids: List[str],
        *,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        sdir = self._session_dir(user_id, session_id)
        with self._lock(session_id):
            manifest = self._read_manifest(sdir, user_id=user_id, session_id=session_id, db=db)
            current = {p["page_id"]: p for p in manifest["pages"]}
            if sorted(page_ids) != sorted(current) or len(set(page_ids)) != len(page_ids):
                raise ValueError("The new order must list every page exactly once.")
            manifest["pages"] = [current[pid] for pid in page_ids]
            self._write_manifest(sdir, manifest, db=db)
            return manifest

    # ---- page data + lazy DB rehydration -----------------------------------------------------
    def page_entry(
        self,
        user_id: Any,
        session_id: str,
        page_id: str,
        *,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        manifest = self.get_session(user_id, session_id, db=db)
        entry = next((p for p in manifest["pages"] if p["page_id"] == check_id(page_id, "page")), None)
        if entry is None:
            raise SessionNotFound("Unknown page.")
        return entry

    def original_bytes(
        self,
        user_id: Any,
        session_id: str,
        page_id: str,
        *,
        db: Optional[Session] = None,
    ) -> Tuple[bytes, Dict[str, Any]]:
        entry = self.page_entry(user_id, session_id, page_id, db=db)
        orig_path = self._page_dir(user_id, session_id, page_id) / "original.bin"
        if orig_path.is_file():
            return orig_path.read_bytes(), entry
        if db is not None:
            okey = owner_key(user_id)
            row = (
                db.query(DocumentPrepPage)
                .filter(
                    DocumentPrepPage.id == page_id,
                    DocumentPrepPage.session_id == session_id,
                    DocumentPrepPage.owner_key == okey,
                )
                .first()
            )
            if row is not None:
                _write_atomic(orig_path, row.original_bytes)
                return row.original_bytes, entry
        raise SessionNotFound("Page image is missing.")

    def _rehydrate_variant_files(
        self,
        user_id: Any,
        session_id: str,
        entry: Dict[str, Any],
        *,
        db: Session,
        expected_path: Optional[Path] = None,
    ) -> None:
        """Regenerate cached variant PNG/JPEGs onto local disk from DB-backed original bytes."""
        from services.document_prep.pipeline import PrepOptions, prepare_page

        pid = entry["page_id"]
        with self._lock(f"rehydrate:{session_id}:{pid}"):
            if expected_path is not None and expected_path.is_file():
                return
            with heavy_ocr_slot(busy_detail="The scanner is busy regenerating page previews. Please try again in a moment."):
                if expected_path is not None and expected_path.is_file():
                    return
                prepared = None
                try:
                    data, _ = self.original_bytes(user_id, session_id, pid, db=db)
                    steps = {s.get("step"): s for s in (entry.get("metadata") or {}).get("steps", []) if isinstance(s, dict)}
                    auto_on = not (steps.get("orientation", {}).get("reason") == "turned off")
                    persp_on = not (steps.get("document_detection", {}).get("reason") == "turned off")
                    prepared = prepare_page(
                        data,
                        entry.get("filename"),
                        PrepOptions(auto_orientation=auto_on, perspective=persp_on),
                    )
                    del data
                    pdir = self._page_dir(user_id, session_id, pid)
                    pdir.mkdir(parents=True, exist_ok=True)
                    _encode_and_write_variants(pdir, prepared.variants)
                finally:
                    if prepared is not None:
                        prepared.variants.clear()
                        prepared = None
                    release_memory(collect=True)

    def variant_image(
        self,
        user_id: Any,
        session_id: str,
        page_id: str,
        variant: str,
        apply_rotation: bool = True,
        *,
        db: Optional[Session] = None,
    ) -> np.ndarray:
        entry = self.page_entry(user_id, session_id, page_id, db=db)
        if variant not in entry["variants"]:
            raise SessionNotFound("Unknown page version.")
        path = self._page_dir(user_id, session_id, page_id) / f"{variant}.png"
        if not path.is_file() and db is not None:
            self._rehydrate_variant_files(user_id, session_id, entry, db=db, expected_path=path)
        img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if img is None:
            raise SessionNotFound("Page image is missing.")
        if apply_rotation and int(entry.get("manual_rotation", 0)) % 360:
            rotated = rotate_cw(img, entry.get("manual_rotation", 0))
            del img
            return rotated
        return img

    def preview_jpeg(
        self,
        user_id: Any,
        session_id: str,
        page_id: str,
        variant: str,
        size: str = "preview",
        *,
        db: Optional[Session] = None,
    ) -> bytes:
        entry = self.page_entry(user_id, session_id, page_id, db=db)
        if variant not in entry["variants"]:
            raise SessionNotFound("Unknown page version.")
        suffix = ".thumb.jpg" if size == "thumb" else ".preview.jpg"
        path = self._page_dir(user_id, session_id, page_id) / f"{variant}{suffix}"
        if not path.is_file() and db is not None:
            self._rehydrate_variant_files(user_id, session_id, entry, db=db, expected_path=path)
        if not path.is_file():
            raise SessionNotFound("Page image is missing.")
        data = path.read_bytes()
        rot = int(entry.get("manual_rotation", 0)) % 360
        if rot:
            img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
            rotated = rotate_cw(img, rot)
            del img
            ok, enc = cv2.imencode(".jpg", rotated, [cv2.IMWRITE_JPEG_QUALITY, 88])
            del rotated
            data = enc.tobytes() if ok else data
            del enc
        return data

    # ---- archive -----------------------------------------------------------------------------
    def archive(
        self,
        user_id: Any,
        session_id: str,
        reference: str,
        pdf_bytes: bytes,
        extra: Optional[Dict[str, Any]] = None,
        *,
        db: Optional[Session] = None,
    ) -> str:
        """Keep the original uploads + the PDF sent to OCR after extraction (not web-served)."""
        manifest = self.get_session(user_id, session_id, db=db)
        safe_ref = re.sub(r"[^A-Za-z0-9_-]", "_", reference)[:64] or new_id()
        archive_root = Path(self.config.archive_dir).resolve()
        adir = (archive_root / owner_key(user_id) / f"{safe_ref}_{session_id[:8]}").resolve()
        if archive_root not in adir.parents:
            raise SessionNotFound("Invalid archive path.")
        adir.mkdir(parents=True, exist_ok=True)
        for i, page in enumerate(manifest["pages"], start=1):
            orig_bytes, _ = self.original_bytes(user_id, session_id, page["page_id"], db=db)
            ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/bmp": ".bmp",
                   "image/tiff": ".tif", "image/heic": ".heic", "image/heif": ".heif"}.get(page.get("mime", ""), ".bin")
            _write_atomic(adir / f"page{i:02d}_original{ext}", orig_bytes)
        _write_atomic(adir / "submitted_to_ocr.pdf", pdf_bytes)
        summary = {
            "session_id": session_id,
            "reference": reference,
            "archived_at": time.time(),
            "pages": [{k: p.get(k) for k in ("page_id", "filename", "sha256", "selected_variant", "manual_rotation",
                                             "recommended_variant")} for p in manifest["pages"]],
            **(extra or {}),
        }
        _write_atomic(adir / "manifest.json", json.dumps(summary, indent=1, default=str).encode("utf-8"))
        return adir.name
