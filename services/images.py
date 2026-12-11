"""Image storage and upload workflows for public submissions and admin routes."""

import hashlib
import io
import os
import sqlite3
import uuid
import warnings
from typing import BinaryIO, Optional

from flask import current_app, has_app_context
from markupsafe import escape
from PIL import Image, ImageOps

from config import (
    ALLOWED_EXT,
    MAX_FILE_MB,
    MAX_IMAGE_PIXELS,
    THUMB_DIR,
    THUMB_SIZE,
    UPLOAD_DIR,
)
from database import get_db
from models import subdir_path


def _setting(name: str, default):
    return current_app.config.get(name, default) if has_app_context() else default


def upload_dir() -> str:
    return _setting("UPLOAD_FOLDER", UPLOAD_DIR)


def thumb_dir() -> str:
    return _setting("THUMB_FOLDER", THUMB_DIR)


def image_path(filename: str) -> str:
    return subdir_path(upload_dir(), filename)


def thumbnail_path(filename: str) -> str:
    return subdir_path(thumb_dir(), filename)


def new_image_filename(ext: str) -> str:
    return f"{uuid.uuid4().hex}.{ext}"


def new_thumb_filename() -> str:
    return f"{uuid.uuid4().hex}_thumb.jpg"


def _save_thumbnail(img: Image.Image, filename: str) -> Optional[str]:
    try:
        side = max(THUMB_SIZE) * 2
        img.draft("RGB", (side, side))
        img = ImageOps.exif_transpose(img)
        ImageOps.fit(img.convert("RGB"), THUMB_SIZE, Image.LANCZOS).save(
            thumbnail_path(filename), "JPEG", quality=82, optimize=True
        )
        return filename
    except Exception:
        return None


def make_thumbnail(image_filename: str, thumb_filename: str) -> Optional[str]:
    """Create a thumbnail from a saved upload file."""
    try:
        with Image.open(image_path(image_filename)) as img:
            return _save_thumbnail(img, thumb_filename)
    except Exception:
        return None


def make_thumbnail_from_bytes(
    image_bytes: bytes, thumb_filename: str
) -> Optional[str]:
    """Create a thumbnail from raw image bytes."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            return _save_thumbnail(img, thumb_filename)
    except Exception:
        return None


def store_image(data: bytes, ext: str) -> dict:
    """Write an image and its thumbnail to the configured storage directories."""
    filename = new_image_filename(ext)
    with open(image_path(filename), "wb") as image_handle:
        image_handle.write(data)

    thumb_filename = new_thumb_filename()
    thumb_ok = make_thumbnail(filename, thumb_filename)
    return {
        "filename": filename,
        "thumb": thumb_filename if thumb_ok else None,
    }


def delete_image_files(image_filename: str | None, thumb_filename: str | None) -> None:
    """Remove image files, ignoring files that have already been removed."""
    for path in (
        image_path(image_filename) if image_filename else None,
        thumbnail_path(thumb_filename) if thumb_filename else None,
    ):
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


def add_image_to_plaque(
    db: sqlite3.Connection,
    plaque_id: int,
    file_obj: BinaryIO,
    ext: str,
    is_primary: bool = False,
    sort_order: int = 0,
) -> dict:
    """Save an image and add its metadata to a plaque."""
    data = file_obj.read()
    image_hash = hashlib.sha256(data).hexdigest()
    existing = db.execute(
        "SELECT id FROM plaque_images WHERE plaque_id=? AND image_hash=?",
        (plaque_id, image_hash),
    ).fetchone()
    if existing:
        return {"image_file": None, "thumb_file": None, "duplicate": True}

    stored = store_image(data, ext)
    db.execute(
        "INSERT INTO plaque_images"
        " (plaque_id, image_file, thumb_file, image_hash, is_primary, sort_order)"
        " VALUES (?,?,?,?,?,?)",
        (
            plaque_id,
            stored["filename"],
            stored["thumb"],
            image_hash,
            1 if is_primary else 0,
            sort_order,
        ),
    )
    if is_primary:
        db.execute(
            "UPDATE plaques SET image_file=?, thumb_file=? WHERE id=?",
            (stored["filename"], stored["thumb"], plaque_id),
        )
    return {
        "image_file": stored["filename"],
        "thumb_file": stored["thumb"],
        "duplicate": False,
    }


def _validate_image(data: bytes, max_pixels: int) -> str | None:
    """Return an error message unless data is a complete, reasonably sized image."""
    try:
        # Treat Pillow's decompression-bomb warning as a hard failure as well as
        # enforcing our own, usually lower, application-level pixel limit.
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > max_pixels:
                    return (
                        f"image dimensions are too large ({width} × {height}); "
                        f"the limit is {max_pixels:,} pixels"
                    )
                image.verify()

            # verify() checks the file structure but does not fully decode pixels.
            # Reopen and load to reject truncated or otherwise corrupt image data.
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                if width * height > max_pixels:
                    return (
                        f"image dimensions are too large ({width} × {height}); "
                        f"the limit is {max_pixels:,} pixels"
                    )
                image.load()
    except Exception:
        # Pillow raises several format-specific exceptions for malformed or
        # truncated files; none should escape the upload validation boundary.
        return "file is not a valid, complete image"
    return None


def save_images(image_files: list) -> tuple[list[dict], list[str]]:
    """Validate, de-duplicate, and persist uploaded images.

    Returns metadata for files written to disk and user-facing validation errors.
    The caller must call cleanup_saved_images if the submission is rejected.
    """
    saved_images: list[dict] = []
    errors: list[str] = []
    allowed_ext = _setting("ALLOWED_EXT", ALLOWED_EXT)
    max_file_mb = _setting("MAX_FILE_MB", MAX_FILE_MB)
    max_image_pixels = _setting("MAX_IMAGE_PIXELS", MAX_IMAGE_PIXELS)
    image_files = [file for file in image_files if file and file.filename]
    if not image_files:
        return saved_images, ["At least one image is required."]

    validated_files: list[tuple[object, str, bytes]] = []
    for image_file in image_files:
        ext = image_file.filename.rsplit(".", 1)[-1].lower()
        if ext not in allowed_ext:
            errors.append(
                f"'{escape(image_file.filename)}': allowed types are "
                f"{', '.join(sorted(allowed_ext))}"
            )
            continue

        image_file.stream.seek(0, os.SEEK_END)
        size = image_file.stream.tell()
        image_file.stream.seek(0)
        if size > max_file_mb * 1024 * 1024:
            errors.append(
                f"'{escape(image_file.filename)}' is {size / 1048576:.1f} MB; "
                f"the limit is {max_file_mb} MB per photo."
            )
            continue

        data = image_file.read()
        image_file.stream.seek(0)
        image_error = _validate_image(data, max_image_pixels)
        if image_error:
            errors.append(f"'{escape(image_file.filename)}': {image_error}.")
            continue
        validated_files.append((image_file, ext, data))

    # Reject the whole upload before writing any files if any image is invalid.
    if errors:
        return saved_images, errors

    for image_file, ext, data in validated_files:
        image_hash = hashlib.sha256(data).hexdigest()

        with get_db() as db:
            duplicate = db.execute(
                "SELECT p.title AS title, p.slug AS slug "
                "FROM plaque_images pi "
                "JOIN plaques p ON pi.plaque_id = p.id "
                "WHERE pi.image_hash=?",
                (image_hash,),
            ).fetchone()

        if duplicate:
            errors.append(
                f"Image {escape(image_file.filename)} is a duplicate of "
                f'<a href="/plaque/{escape(duplicate["slug"])}">'
                f'{escape(duplicate["title"])}</a>.'
            )
            continue

        stored = store_image(data, ext)
        saved_images.append(
            {
                "filename": stored["filename"],
                "thumb": stored["thumb"],
                "hash": image_hash,
                "original_name": image_file.filename,
            }
        )

    return saved_images, errors


def cleanup_saved_images(saved_images: list[dict]) -> None:
    """Remove upload and thumbnail files when a submission cannot be saved."""
    for saved_image in saved_images:
        delete_image_files(saved_image.get("filename"), saved_image.get("thumb"))
