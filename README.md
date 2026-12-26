# EXIF Stripper

Self-hosted, privacy-first web utility and REST API for complete metadata removal (**EXIF, XMP, IPTC, GPS, ICC/comments**), resizing, and format conversion across **JPEG, PNG, WebP, and HEIC** images.

Built on **FastAPI**, **Pillow / pillow-heif**, and **`exiftool`**, packaged in a non-root Docker container with a clean single-file web UI.

---

## Architecture

```mermaid
flowchart LR
    Client["Browser UI / API Client"] -->|"POST /clean (multipart)"| API["FastAPI (non-root UID 10001)"]
    API --> Decode["Pillow / pillow-heif Decode & EXIF Auto-Orient"]
    Decode --> Process["Optional Resize & Format / Size Target"]
    Process --> Exiftool["exiftool Second-Pass Strip & Verify"]
    Exiftool -->|"Clean Binary + X-Metadata headers"| Client
```

---

## Key Features

- **Multi-Format Support:** JPEG, PNG, WebP, and Apple HEIC/HEIF (`pillow-heif`).
- **Dual-Layer Sanitization:** decodes and rebuilds pixel data via Pillow (stripping hidden segments and containers), followed by `exiftool` verification/cleanup.
- **Smart Optimization:** optional resize (`width`/`height` preserving aspect ratio), target quality (`1–100`), target max file size in KB (`max_size_kb` with `min_quality` floor and optional downscaling), JPEG chroma subsampling (`4:4:4`, `4:2:2`, `4:2:0`), progressive JPEG, and PNG zlib compression level (`0–9`).
- **Hardened Container:** runs on `python:3.12-slim-bookworm` as non-root `appuser` (UID `10001`) with built-in Docker healthcheck.
- **Self-Contained UI:** zero build step — single `index.html` with drag-and-drop batch workflow served directly by FastAPI.

---

## API Endpoints

| Method | Path | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Web UI (`index.html`) |
| `GET` | `/health` | Container healthcheck endpoint |
| `GET` | `/brand-logo.mp4` | Animated header brand logo asset |
| `POST` | `/clean` | Upload image (`file` multipart field) and return sanitized binary |

### `POST /clean` Query Parameters

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `format` | `str` | `original` | Output format: `original`, `jpeg`, `png`, `webp`, `heic` |
| `quality` | `int` | `null` | Lossy quality target (`1–100`, default `95` internally) |
| `width` / `height` | `int` | `null` | Target dimensions in pixels (keeps aspect ratio) |
| `allow_upscale` | `bool` | `false` | Permit upscaling beyond original dimensions |
| `max_size_kb` | `int` | `null` | Target maximum file size in KB (`5–51200`) |
| `min_quality` | `int` | `25` | Minimum quality floor when fitting `max_size_kb` |
| `allow_downscale_for_size` | `bool` | `true` | Allow proportional downscaling if `min_quality` still exceeds `max_size_kb` |
| `chroma_subsampling` | `str` | `auto` | JPEG subsampling: `auto`, `4:4:4`, `4:2:2`, `4:2:0` |
| `progressive` | `bool` | `false` | Encode progressive JPEG |
| `png_compress_level` | `int` | `6` | PNG zlib compression level (`0–9`) |

Example:
```bash
curl -fSL -F "file=@photo.jpg" \
  "http://127.0.0.1:8000/clean?format=jpeg&quality=88&max_size_kb=500" \
  -o photo_clean.jpg
```

---

## Quick Start

```bash
git clone https://github.com/BkmzCh/exif-stripper.git
cd exif-stripper
cp .env.example .env
docker compose up -d --build
```

Open `http://127.0.0.1:8000` in your browser.

---

## License

MIT — see [LICENSE](LICENSE).
