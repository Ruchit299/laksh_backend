"""File content validators (from the verified spike): signatures, zip-bomb and pixel limits, HEIC rejection."""
from __future__ import annotations

import io
import zipfile

from PIL import Image, UnidentifiedImageError

from app.core.errors import AppError

MAX_XLSX_ENTRIES = 200
MAX_XLSX_UNCOMPRESSED = 100 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
IMAGE_MIME = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
IMAGE_EXT = {".jpg", ".jpeg", ".jfif", ".png", ".webp"}


def validate_xlsx(data: bytes) -> None:
    if data[:4] != b"PK\x03\x04":
        raise AppError("FILE_CONTENT_INVALID", "Not an Excel .xlsx file")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise AppError("FILE_CONTENT_INVALID", "Corrupted Excel file") from None
    infos = z.infolist()
    names = {i.filename for i in infos}
    if len(infos) > MAX_XLSX_ENTRIES:
        raise AppError("FILE_CONTENT_INVALID", "Excel file has too many parts")
    if sum(i.file_size for i in infos) > MAX_XLSX_UNCOMPRESSED:
        raise AppError("FILE_CONTENT_INVALID", "Excel file expands too large")
    if "xl/workbook.xml" not in names or "[Content_Types].xml" not in names:
        raise AppError("FILE_CONTENT_INVALID", "Not an Excel workbook")
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        raise AppError("FILE_CONTENT_INVALID", "Macro-enabled workbooks are not allowed")


def sniff_image(head: bytes) -> str | None:
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"heif", b"hevc", b"msf1"):
        raise AppError("UNSUPPORTED_FILE_TYPE", "HEIC/HEIF photos are not supported. Set the camera to JPG or convert.")
    return None


def validate_image(data: bytes) -> str:
    kind = sniff_image(data[:16])
    if kind is None:
        raise AppError("UNSUPPORTED_FILE_TYPE", "Only JPG, PNG or WebP images are accepted")
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w * h > MAX_IMAGE_PIXELS:
            raise AppError("FILE_CONTENT_INVALID", f"Image too large in pixels ({w}x{h})")
        if kind == "jpg":
            img.draft("RGB", (512, 512))
        img.load()
    except AppError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise AppError("FILE_CONTENT_INVALID", "Image could not be decoded") from None
    return kind
