"""Spike-grade content validators (signature based, no native libmagic)."""
import io
import zipfile

from PIL import Image, UnidentifiedImageError

MAX_XLSX_ENTRIES = 200
MAX_XLSX_UNCOMPRESSED = 100 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000


class Invalid(Exception):
    def __init__(self, code, msg=""):
        super().__init__(f"{code}: {msg}")
        self.code = code


def validate_xlsx(data: bytes) -> None:
    if data[:4] != b"PK\x03\x04":
        raise Invalid("FILE_CONTENT_INVALID", "not a ZIP container")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise Invalid("FILE_CONTENT_INVALID", f"bad zip: {e}")
    infos = z.infolist()
    names = {i.filename for i in infos}
    if len(infos) > MAX_XLSX_ENTRIES:
        raise Invalid("FILE_CONTENT_INVALID", "too many entries")
    if sum(i.file_size for i in infos) > MAX_XLSX_UNCOMPRESSED:
        raise Invalid("FILE_CONTENT_INVALID", "uncompressed size too large")
    if "xl/workbook.xml" not in names or "[Content_Types].xml" not in names:
        raise Invalid("FILE_CONTENT_INVALID", "not an Excel workbook")
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        raise Invalid("FILE_CONTENT_INVALID", "macros not allowed")


def sniff_image(head: bytes):
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"heif", b"hevc"):
        raise Invalid("UNSUPPORTED_FILE_TYPE", "HEIC/HEIF not supported - convert to JPG")
    return None


def validate_image(data: bytes) -> str:
    kind = sniff_image(data[:16])
    if kind is None:
        raise Invalid("FILE_CONTENT_INVALID", "not a supported image")
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size  # header only, nothing decoded yet
        if w * h > MAX_IMAGE_PIXELS:
            raise Invalid("FILE_CONTENT_INVALID", f"image too large in pixels ({w}x{h})")
        if kind == "jpg":
            img.draft("RGB", (512, 512))  # decode at reduced scale: cheap full-stream check
        img.load()
    except Invalid:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as e:
        raise Invalid("FILE_CONTENT_INVALID", f"image failed to decode: {type(e).__name__}")
    return kind
