import io
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from PIL import Image, ImageOps, UnidentifiedImageError

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except Exception:
    HEIF_SUPPORTED = False

MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "50"))
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_DIMENSION = 16384
MIN_AUTO_DIMENSION = 64
EXIFTOOL_BIN = shutil.which("exiftool")

FORMAT_MAP = {
    "JPEG": ("JPEG", "image/jpeg", "jpg"),
    "JPG": ("JPEG", "image/jpeg", "jpg"),
    "PNG": ("PNG", "image/png", "png"),
    "WEBP": ("WEBP", "image/webp", "webp"),
    "HEIF": ("HEIF", "image/heic", "heic"),
    "HEIC": ("HEIF", "image/heic", "heic"),
}

RESAMPLE_MAP = {
    "lanczos": Image.Resampling.LANCZOS,
    "bicubic": Image.Resampling.BICUBIC,
    "bilinear": Image.Resampling.BILINEAR,
    "nearest": Image.Resampling.NEAREST,
}

SUBSAMPLING_MAP = {
    "auto": None,
    "4:4:4": 0,
    "4:2:2": 1,
    "4:2:0": 2,
}

app = FastAPI(title="EXIF / Metadata Stripper", version="1.1.0")
INDEX_HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
BRAND_LOGO_PATH = Path(__file__).parent / "brand-logo.mp4"


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(content=INDEX_HTML)


@app.get("/brand-logo.mp4")
async def brand_logo() -> FileResponse:
    return FileResponse(
        BRAND_LOGO_PATH,
        media_type="video/mp4",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "service": "exif-stripper",
        "version": app.version,
        "exiftool": bool(EXIFTOOL_BIN),
        "heif": HEIF_SUPPORTED,
        "max_file_size_mb": MAX_FILE_SIZE_MB,
    }


def _strip_with_exiftool(data: bytes, ext: str) -> bytes:
    if not EXIFTOOL_BIN:
        return data
    with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        res = subprocess.run(
            [EXIFTOOL_BIN, "-all=", "-overwrite_original", "-q", "-q", tmp_path],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0:
            return Path(tmp_path).read_bytes()
        return data
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _safe_stem(filename: Optional[str]) -> str:
    stem = Path(filename or "image").stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return cleaned[:80] or "image"


def _resize_proportional(
    img: Image.Image,
    width: Optional[int],
    height: Optional[int],
    allow_upscale: bool,
    resample_filter: Image.Resampling,
) -> Image.Image:
    if width is None and height is None:
        return img

    orig_w, orig_h = img.size
    if width is not None and height is not None:
        scale = min(width / orig_w, height / orig_h)
        if not allow_upscale and scale >= 1.0:
            return img
        new_w = max(1, min(width, round(orig_w * scale)))
        new_h = max(1, min(height, round(orig_h * scale)))
    elif width is not None:
        scale = width / orig_w
        if not allow_upscale and scale >= 1.0:
            return img
        new_w = width
        new_h = max(1, round(orig_h * scale))
    else:
        assert height is not None
        scale = height / orig_h
        if not allow_upscale and scale >= 1.0:
            return img
        new_h = height
        new_w = max(1, round(orig_w * scale))

    if (new_w, new_h) == (orig_w, orig_h):
        return img

    return img.resize((new_w, new_h), resample=resample_filter)


def _prepare_for_format(img: Image.Image, pil_fmt: str) -> Image.Image:
    if pil_fmt == "JPEG":
        if img.mode in ("RGBA", "LA"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1])
            return bg
        if img.mode != "RGB":
            return img.convert("RGB")
    elif pil_fmt == "HEIF":
        if img.mode not in ("RGB", "RGBA"):
            return img.convert("RGB")
    return img


def _encode_image(
    img: Image.Image,
    pil_fmt: str,
    quality: int,
    subsampling: Optional[int],
    progressive: bool,
    png_compress_level: int,
    webp_method: int,
    webp_lossless: bool,
) -> bytes:
    save_kwargs: dict = {}
    if pil_fmt == "JPEG":
        sub = subsampling if subsampling is not None else (0 if quality >= 90 else 2)
        save_kwargs = {
            "quality": quality,
            "optimize": True,
            "subsampling": sub,
            "progressive": progressive,
        }
    elif pil_fmt == "PNG":
        save_kwargs = {
            "optimize": True,
            "compress_level": png_compress_level,
        }
    elif pil_fmt == "WEBP":
        if webp_lossless:
            save_kwargs = {
                "lossless": True,
                "quality": quality,
                "method": webp_method,
            }
        else:
            save_kwargs = {
                "quality": quality,
                "method": webp_method,
            }
    elif pil_fmt == "HEIF":
        save_kwargs = {"quality": quality}

    buf = io.BytesIO()
    img.save(buf, format=pil_fmt, **save_kwargs)
    return buf.getvalue()


def _fit_to_target_size(
    img: Image.Image,
    pil_fmt: str,
    target_bytes: int,
    max_quality: int,
    min_quality: int,
    allow_downscale: bool,
    resample_filter: Image.Resampling,
    subsampling: Optional[int],
    progressive: bool,
    png_compress_level: int,
    webp_method: int,
    webp_lossless: bool,
) -> tuple[bytes, tuple[int, int], Optional[int], bool]:
    min_q = min(min_quality, max_quality)
    is_lossy = pil_fmt in ("JPEG", "HEIF") or (pil_fmt == "WEBP" and not webp_lossless)

    def encode(cur_img: Image.Image, q: int, compact: bool = False) -> bytes:
        cur_png_level = 9 if (compact and pil_fmt == "PNG") else png_compress_level
        cur_webp_method = 6 if (compact and pil_fmt == "WEBP") else webp_method
        return _encode_image(
            img=cur_img,
            pil_fmt=pil_fmt,
            quality=q,
            subsampling=subsampling,
            progressive=progressive,
            png_compress_level=cur_png_level,
            webp_method=cur_webp_method,
            webp_lossless=webp_lossless,
        )

    def bsearch_quality(cur_img: Image.Image) -> tuple[Optional[tuple[int, bytes]], bytes]:
        low_data = encode(cur_img, min_q)
        if len(low_data) > target_bytes:
            return None, low_data

        best_q = min_q
        best_data = low_data
        lo = min_q + 1
        hi = max_quality - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = encode(cur_img, mid)
            if len(cand) <= target_bytes:
                best_q = mid
                best_data = cand
                lo = mid + 1
            else:
                hi = mid - 1
        return (best_q, best_data), low_data

    initial_data = encode(img, max_quality)
    if len(initial_data) <= target_bytes:
        return initial_data, img.size, (max_quality if is_lossy else None), True

    if is_lossy:
        found, low_data = bsearch_quality(img)
        if found is not None:
            best_q, best_data = found
            return best_data, img.size, best_q, True
        smallest_data = low_data
        smallest_size = img.size
        smallest_q: Optional[int] = min_q
    else:
        compact_q = 100 if webp_lossless else max_quality
        compact_data = encode(img, compact_q, compact=True)
        if len(compact_data) <= target_bytes:
            return compact_data, img.size, None, True
        smallest_data = compact_data
        smallest_size = img.size
        smallest_q = None

    if not allow_downscale:
        return smallest_data, smallest_size, smallest_q, False

    orig_w, orig_h = img.size
    cur_scale = 1.0
    cur_size_bytes = len(smallest_data)

    for _ in range(8):
        ratio = math.sqrt(target_bytes / max(cur_size_bytes, 1)) * 0.93
        step = max(0.4, min(0.9, ratio))
        next_scale = cur_scale * step
        new_w = max(1, round(orig_w * next_scale))
        new_h = max(1, round(orig_h * next_scale))
        if max(new_w, new_h) < MIN_AUTO_DIMENSION or (new_w, new_h) == smallest_size:
            break

        cur_scale = next_scale
        scaled_img = img.resize((new_w, new_h), resample=resample_filter)

        if is_lossy:
            top_data = encode(scaled_img, max_quality)
            if len(top_data) <= target_bytes:
                return top_data, scaled_img.size, max_quality, True
            found, low_data = bsearch_quality(scaled_img)
            if found is not None:
                best_q, best_data = found
                return best_data, scaled_img.size, best_q, True
            smallest_data = low_data
            smallest_size = scaled_img.size
            smallest_q = min_q
            cur_size_bytes = len(low_data)
        else:
            compact_q = 100 if webp_lossless else max_quality
            cand = encode(scaled_img, compact_q, compact=True)
            if len(cand) <= target_bytes:
                return cand, scaled_img.size, None, True
            smallest_data = cand
            smallest_size = scaled_img.size
            cur_size_bytes = len(cand)

    return smallest_data, smallest_size, smallest_q, False


@app.post("/clean")
async def clean_image(
    file: UploadFile = File(...),
    output_format: str = Query(
        default="original",
        alias="format",
        description="Output format: original, jpeg, png, webp, heic",
    ),
    quality: Optional[int] = Query(
        default=None,
        ge=1,
        le=100,
        description="Target/maximum output quality (1-100) for lossy formats (default: 95)",
    ),
    width: Optional[int] = Query(
        default=None,
        ge=1,
        le=MAX_DIMENSION,
        description="Target width in pixels (keeps aspect ratio)",
    ),
    height: Optional[int] = Query(
        default=None,
        ge=1,
        le=MAX_DIMENSION,
        description="Target height in pixels (keeps aspect ratio)",
    ),
    allow_upscale: bool = Query(
        default=False,
        description="Allow upscaling if target dimensions exceed original image size",
    ),
    max_size_kb: Optional[int] = Query(
        default=None,
        ge=5,
        le=51200,
        description="Target maximum output file size in KB",
    ),
    min_quality: int = Query(
        default=25,
        ge=1,
        le=100,
        description="Minimum quality floor (1-100) when fitting to max_size_kb",
    ),
    allow_downscale_for_size: bool = Query(
        default=True,
        description="Allow proportional downscaling if min_quality is still larger than max_size_kb",
    ),
    chroma_subsampling: str = Query(
        default="auto",
        description="JPEG chroma subsampling: auto, 4:4:4, 4:2:2, 4:2:0",
    ),
    progressive: bool = Query(
        default=False,
        description="Save progressive JPEG",
    ),
    png_compress_level: int = Query(
        default=6,
        ge=0,
        le=9,
        description="PNG zlib compression level (0-9)",
    ),
    webp_method: int = Query(
        default=4,
        ge=0,
        le=6,
        description="WEBP compression method/effort (0-6)",
    ),
    webp_lossless: bool = Query(
        default=False,
        description="Use lossless WEBP encoding",
    ),
    resample: str = Query(
        default="lanczos",
        description="Resampling filter: lanczos, bicubic, bilinear, nearest",
    ),
) -> Response:
    resample_key = resample.strip().lower()
    if resample_key not in RESAMPLE_MAP:
        raise HTTPException(
            status_code=400,
            detail="Invalid resample parameter. Use: lanczos, bicubic, bilinear, nearest.",
        )
    resample_filter = RESAMPLE_MAP[resample_key]

    sub_key = chroma_subsampling.strip().lower()
    if sub_key not in SUBSAMPLING_MAP:
        raise HTTPException(
            status_code=400,
            detail="Invalid chroma_subsampling parameter. Use: auto, 4:4:4, 4:2:2, 4:2:0.",
        )
    subsampling_val = SUBSAMPLING_MAP[sub_key]

    raw_bytes = await file.read(MAX_FILE_SIZE_BYTES + 1)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")
    if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum allowed size of {MAX_FILE_SIZE_MB} MB.",
        )

    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            orig_fmt = (opened.format or "").upper()
            if orig_fmt not in FORMAT_MAP:
                raise HTTPException(
                    status_code=415,
                    detail=f"Unsupported image format: {orig_fmt or 'unknown'}. Supported: JPEG, PNG, WEBP, HEIC.",
                )
            # Apply EXIF orientation physically to pixel data before stripping metadata
            transposed = ImageOps.exif_transpose(opened)
            transposed.load()
            if transposed.mode == "P":
                transposed = transposed.convert("RGBA")
            # Rebuild pixel buffer cleanly so zero metadata/info survives
            clean_img = Image.frombytes(
                transposed.mode, transposed.size, transposed.tobytes()
            )
    except HTTPException:
        raise
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="Uploaded file is not a valid image.")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to decode image: {exc}")

    orig_w, orig_h = clean_img.size

    req_fmt = output_format.strip().upper()
    if req_fmt == "ORIGINAL":
        target_key = orig_fmt
    elif req_fmt in FORMAT_MAP:
        target_key = req_fmt
    else:
        raise HTTPException(
            status_code=400,
            detail="Invalid format parameter. Use: original, jpeg, png, webp, heic.",
        )

    pil_fmt, mime_type, ext = FORMAT_MAP[target_key]
    if pil_fmt == "HEIF" and not HEIF_SUPPORTED:
        raise HTTPException(status_code=415, detail="HEIC/HEIF support is unavailable.")

    # Step 1: proportional resize if width/height requested
    clean_img = _resize_proportional(
        clean_img,
        width=width,
        height=height,
        allow_upscale=allow_upscale,
        resample_filter=resample_filter,
    )
    clean_img = _prepare_for_format(clean_img, pil_fmt)

    q = quality if quality is not None else 95
    is_lossy = pil_fmt in ("JPEG", "HEIF") or (pil_fmt == "WEBP" and not webp_lossless)

    target_bytes: Optional[int] = max_size_kb * 1024 if max_size_kb is not None else None
    applied_quality: Optional[int] = q if is_lossy else None
    target_met: Optional[bool] = None

    if target_bytes is not None:
        encoded_bytes, out_size, applied_quality, target_met = _fit_to_target_size(
            img=clean_img,
            pil_fmt=pil_fmt,
            target_bytes=target_bytes,
            max_quality=q,
            min_quality=min_quality,
            allow_downscale=allow_downscale_for_size,
            resample_filter=resample_filter,
            subsampling=subsampling_val,
            progressive=progressive,
            png_compress_level=png_compress_level,
            webp_method=webp_method,
            webp_lossless=webp_lossless,
        )
    else:
        encoded_bytes = _encode_image(
            img=clean_img,
            pil_fmt=pil_fmt,
            quality=q,
            subsampling=subsampling_val,
            progressive=progressive,
            png_compress_level=png_compress_level,
            webp_method=webp_method,
            webp_lossless=webp_lossless,
        )
        out_size = clean_img.size

    clean_bytes = _strip_with_exiftool(encoded_bytes, ext)
    if target_bytes is not None:
        target_met = len(clean_bytes) <= target_bytes

    out_w, out_h = out_size
    out_name = f"clean_{_safe_stem(file.filename)}.{ext}"
    headers = {
        "Content-Disposition": f'attachment; filename="{out_name}"',
        "X-Original-Format": orig_fmt,
        "X-Output-Format": pil_fmt,
        "X-Original-Size": str(len(raw_bytes)),
        "X-Clean-Size": str(len(clean_bytes)),
        "X-Original-Dimensions": f"{orig_w}x{orig_h}",
        "X-Output-Dimensions": f"{out_w}x{out_h}",
        "X-Applied-Quality": str(applied_quality) if applied_quality is not None else "lossless",
        "Cache-Control": "no-store",
    }
    if target_bytes is not None:
        headers["X-Target-Size-Bytes"] = str(target_bytes)
        headers["X-Target-Size-Met"] = "true" if target_met else "false"

    return Response(
        content=clean_bytes,
        media_type=mime_type,
        headers=headers,
    )
